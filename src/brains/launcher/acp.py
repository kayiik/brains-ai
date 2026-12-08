"""Generic Agent Client Protocol (ACP) launcher plugin (M4 / #4, #18).

Launches any ACP-compatible coding agent over JSON-RPC 2.0 stdio, attaches a
repository + task or incoming request, isolates optional per-task git worktrees,
scrubs ALL host secrets from the child process environment, and translates
native ACP ``session/request_permission`` calls into durable Brains Decision
Records whose answers become the ACP JSON-RPC response.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from brains.control import decisions as decisions_ctl
from brains.control import requests as requests_ctl
from brains.control import sessions as sessions_ctl
from brains.control.worktrees import create_worktree
from brains.daemon.thin import attach_session_to_machine, set_session_turn

# Allowlisted non-secret baseline environment variables safe to forward to a
# spawned agent child process. Everything else — especially API keys, tokens,
# credentials, audit keys, and cloud secrets — is stripped by default.
SAFE_ENV_ALLOWLIST = frozenset(
    {
        "PATH",
        "HOME",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TERM",
        "TMP",
        "TEMP",
        "TMPDIR",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "COMMONPROGRAMFILES",
        "LOCALAPPDATA",
        "APPDATA",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "PYTHONIOENCODING",
        "PYTHONUTF8",
    }
)

_SECRET_SUBSTRINGS = (
    "SECRET",
    "TOKEN",
    "KEY",
    "PASSWORD",
    "PASSWD",
    "CREDENTIAL",
    "AUTH",
    "COOKIE",
    "PRIVATE",
    "CERT",
)


def build_sanitized_env(
    *,
    source_env: dict[str, str] | None = None,
    session_id: str,
    workspace_path: str,
    request_code: str | None = None,
    extra_non_secret_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Return a clean child environment guaranteed free of host secrets."""
    raw = source_env if source_env is not None else dict(os.environ)
    clean: dict[str, str] = {}
    for k, v in raw.items():
        upper = k.upper()
        if upper in SAFE_ENV_ALLOWLIST and not any(s in upper for s in _SECRET_SUBSTRINGS):
            clean[k] = v

    if extra_non_secret_env:
        for k, v in extra_non_secret_env.items():
            upper = k.upper()
            if any(s in upper for s in _SECRET_SUBSTRINGS):
                raise ValueError(f"refusing to pass secret-like env var {k!r} into ACP child")
            clean[k] = v

    clean["BRAINS_SESSION_ID"] = session_id
    clean["BRAINS_WORKSPACE"] = workspace_path
    if request_code:
        clean["BRAINS_REQUEST_CODE"] = request_code
    return clean


def _acp_options_to_decision_options(acp_options: list[dict[str, Any]]) -> list[dict[str, Any]]:
    mapped: list[dict[str, Any]] = []
    for opt in acp_options:
        opt_id = str(opt.get("optionId") or opt.get("id") or "").strip()
        if not opt_id:
            continue
        label = str(opt.get("name") or opt.get("label") or opt_id).strip()
        kind = str(opt.get("kind") or "").lower()
        if "allow" in kind:
            effect = "allow"
        elif "reject" in kind or "deny" in kind:
            effect = "deny"
        else:
            effect = "custom"
        mapped.append({"id": opt_id, "label": label, "effect": effect})
    return mapped


def _handle_acp_permission_request(
    *,
    workspace_path: str,
    session_id: str,
    params: dict[str, Any],
    permission_timeout_seconds: float,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Convert one ACP ``session/request_permission`` into a Decision Record and wait."""
    raw_tc = params.get("toolCall")
    tool_call: dict[str, Any] = raw_tc if isinstance(raw_tc, dict) else {}
    title = str(tool_call.get("title") or params.get("title") or "ACP permission request")
    tool_name = str(tool_call.get("kind") or tool_call.get("toolName") or "acp.tool")
    raw_opts = params.get("options")
    raw_options: list[dict[str, Any]] = (
        [o for o in raw_opts if isinstance(o, dict)] if isinstance(raw_opts, list) else []
    )
    decision_options = _acp_options_to_decision_options(raw_options)

    ask = decisions_ctl.file_decision_request(
        workspace_path,
        title=title,
        body=json.dumps(tool_call, sort_keys=True),
        session_id=session_id,
        options=decision_options or None,
        payload={"acp_tool_call": tool_call, "options": decision_options},
        tool_name=tool_name,
        action_summary=title,
        ttl_seconds=max(1, int(permission_timeout_seconds) + 60),
    )

    code = ask["code"]
    if ask.get("status") == "open":
        outcome = decisions_ctl.wait_decision(
            code, timeout_seconds=permission_timeout_seconds, poll_interval=0.05
        )
    else:
        outcome = ask

    chosen = outcome.get("chosen")
    status = outcome.get("status")
    if status == "resolved" and chosen:
        if decision_options and chosen not in {o["id"] for o in decision_options}:
            allow_opt = next((o["id"] for o in decision_options if o["effect"] == "allow"), None)
            chosen_opt_id = allow_opt or decision_options[0]["id"]
        else:
            chosen_opt_id = str(chosen)
        acp_result: dict[str, Any] = {
            "outcome": {"outcome": "selected", "optionId": chosen_opt_id}
        }
    else:
        acp_result = {"outcome": {"outcome": "cancelled"}}

    record = {
        "ask_code": code,
        "title": title,
        "tool_name": tool_name,
        "status": status,
        "chosen": chosen,
        "payload_sha256": ask.get("payload_sha256"),
        "receipt_sha256": outcome.get("receipt_sha256"),
        "acp_outcome": acp_result["outcome"],
    }
    return acp_result, record


def launch_acp_session(spec: dict[str, Any]) -> dict[str, Any]:
    """Launch an ACP agent process, drive one prompt turn, and bridge permission asks."""
    command = spec.get("command")
    if not isinstance(command, list) or not command or not all(isinstance(c, str) for c in command):
        raise ValueError("spec.command must be a non-empty list of strings")

    workspace_path = str(spec.get("workspace_path") or "").strip()
    if not workspace_path:
        raise ValueError("spec.workspace_path is required")

    request_code = spec.get("request_code")
    prompt_text = str(spec.get("prompt") or "")
    if request_code and not prompt_text:
        req = requests_ctl.get_request(str(request_code))
        if req is None:
            raise ValueError(f"unknown request_code: {request_code}")
        prompt_text = f"{req['title']}\n\n{req['body']}".strip()
    if not prompt_text:
        raise ValueError("spec.prompt or spec.request_code is required")

    isolate_worktree = bool(spec.get("isolate_worktree", False))
    machine_id = spec.get("machine_id")
    permission_timeout = float(spec.get("permission_timeout_seconds", 15.0))
    process_timeout = float(spec.get("process_timeout_seconds", 30.0))

    sess = sessions_ctl.start_session(workspace_path, tool="acp")
    session_id = str(sess["session_id"])

    run_cwd = Path(workspace_path).resolve()
    worktree_path: str | None = None
    if machine_id:
        attached = attach_session_to_machine(
            machine_id=str(machine_id),
            session_id=session_id,
            request_code=str(request_code) if request_code else None,
            workspace_path=workspace_path,
            isolate_worktree=isolate_worktree,
        )
        if attached.get("worktree_path"):
            worktree_path = str(attached["worktree_path"])
            run_cwd = Path(worktree_path)
    elif isolate_worktree:
        wt = create_worktree(workspace_path, str(request_code or f"acp-{session_id}"))
        worktree_path = str(wt["worktree_path"])
        run_cwd = Path(worktree_path)
        if request_code:
            requests_ctl.claim_request(
                str(request_code), session_id=session_id, worktree_path=worktree_path
            )
    elif request_code:
        requests_ctl.claim_request(str(request_code), session_id=session_id)

    child_env = build_sanitized_env(
        session_id=session_id,
        workspace_path=str(run_cwd),
        request_code=str(request_code) if request_code else None,
        extra_non_secret_env=spec.get("extra_env"),
    )

    turn_id = f"acp-turn-{session_id}"
    set_session_turn(session_id, turn_id)

    permission_records: list[dict[str, Any]] = []
    agent_updates: list[dict[str, Any]] = []
    final_prompt_result: dict[str, Any] | None = None
    acp_session_id = session_id

    proc = subprocess.Popen(
        command,
        cwd=str(run_cwd),
        env=child_env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        bufsize=1,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

    def _send(msg: dict[str, Any]) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(msg, separators=(",", ":")) + "\n")
        proc.stdin.flush()

    def _read_until_response(expected_id: int) -> dict[str, Any]:
        assert proc.stdout is not None and proc.stderr is not None
        while True:
            line = proc.stdout.readline()
            if not line:
                err_tail = proc.stderr.read().strip()
                raise RuntimeError(
                    f"ACP agent exited before responding to id={expected_id}: {err_tail}"
                )
            line = line.strip()
            if not line:
                continue
            msg = json.loads(line)
            if "method" in msg and "id" in msg:
                method = msg["method"]
                req_id = msg["id"]
                if method == "session/request_permission":
                    res, rec = _handle_acp_permission_request(
                        workspace_path=workspace_path,
                        session_id=session_id,
                        params=msg.get("params") or {},
                        permission_timeout_seconds=permission_timeout,
                    )
                    permission_records.append(rec)
                    _send({"jsonrpc": "2.0", "id": req_id, "result": res})
                else:
                    _send(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {
                                "code": -32601,
                                "message": f"unsupported ACP client method: {method}",
                            },
                        }
                    )
                continue
            if "method" in msg and "id" not in msg:
                agent_updates.append(msg)
                continue
            if msg.get("id") == expected_id:
                if "error" in msg:
                    raise RuntimeError(f"ACP agent error for id={expected_id}: {msg['error']}")
                return dict(msg.get("result") or {})

    try:
        _send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": 1, "clientCapabilities": {"permissions": True}},
            }
        )
        _read_until_response(1)

        _send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/new",
                "params": {"cwd": str(run_cwd), "mcpServers": []},
            }
        )
        new_res = _read_until_response(2)
        if isinstance(new_res.get("sessionId"), str) and new_res["sessionId"]:
            acp_session_id = new_res["sessionId"]

        _send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {
                    "sessionId": acp_session_id,
                    "prompt": [{"type": "text", "text": prompt_text}],
                },
            }
        )
        final_prompt_result = _read_until_response(3)
        proc.stdin.close()
        proc.wait(timeout=process_timeout)
    finally:
        set_session_turn(session_id, None)
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    result_payload = {
        "session_id": session_id,
        "acp_session_id": acp_session_id,
        "request_code": request_code,
        "machine_id": machine_id,
        "cwd": str(run_cwd),
        "worktree_path": worktree_path,
        "exit_code": proc.returncode,
        "stop_reason": (final_prompt_result or {}).get("stopReason"),
        "output": final_prompt_result,
        "permissions": permission_records,
        "updates": agent_updates,
        "env_keys_passed": sorted(child_env.keys()),
    }

    if request_code and proc.returncode == 0:
        requests_ctl.complete_request(
            str(request_code),
            status="completed",
            result_summary=str(
                (final_prompt_result or {}).get("summary") or "ACP prompt completed"
            ),
            evidence={
                "session_id": session_id,
                "acp_session_id": acp_session_id,
                "worktree_path": worktree_path,
                "permissions": permission_records,
                "exit_code": proc.returncode,
            },
            actor=f"launcher:acp:{session_id}",
        )
    return result_payload
