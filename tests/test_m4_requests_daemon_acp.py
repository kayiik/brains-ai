"""M4 tests: /v1/requests idempotency & scopes, thin daemon teardown guard, ACP launcher (#18, #2, #4)."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from brains import audit
from brains.authz import credentials as creds_ctl
from brains.authz.principal import (
    SCOPE_ASKS_ANSWER,
    SCOPE_ASKS_READ,
    SCOPE_REQUESTS_CREATE,
    SCOPE_REQUESTS_READ,
)
from brains.control import decisions as decisions_ctl
from brains.control import operators as operators_ctl
from brains.control import requests as requests_ctl
from brains.control import sessions as sessions_ctl
from brains.main import app
from brains.plugins import get_plugin
from brains.storage.db import SessionLocal
from brains.storage.migrations import init_db
from brains.storage.models import Org


@pytest.fixture
def m4_env(tmp_path: Path, auth_headers):
    init_db()
    operators_ctl.ensure_admin_operator()
    with SessionLocal() as session:
        org = session.query(Org).first()
        assert org is not None
        org_id = org.id
    repo_dir = tmp_path / "sample-repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo_dir), check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=str(repo_dir), check=True
    )
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True)
    (repo_dir / "README.md").write_text("# sample\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo_dir), check=True)
    return {
        "tmp_path": tmp_path,
        "repo_dir": repo_dir,
        "org_id": org_id,
        "client": TestClient(app),
        "admin_headers": auth_headers,
    }


def test_requests_api_idempotency_conflict_scopes_and_evidence(m4_env):
    client = m4_env["client"]
    admin_headers = m4_env["admin_headers"]
    org_id = m4_env["org_id"]
    repo_dir = str(m4_env["repo_dir"])

    _, create_only = creds_ctl.mint_integration_credential(
        org_id=org_id, scopes=[SCOPE_REQUESTS_CREATE], label="windmill-create"
    )
    _, read_only = creds_ctl.mint_integration_credential(
        org_id=org_id, scopes=[SCOPE_REQUESTS_READ], label="windmill-read"
    )
    _, asks_only = creds_ctl.mint_integration_credential(
        org_id=org_id, scopes=[SCOPE_ASKS_READ], label="asks-only"
    )

    # Negative controls: missing scopes return 403.
    r_no_create = client.post(
        "/v1/requests",
        headers={"Authorization": f"Bearer {read_only}"},
        json={"title": "Fix flaky build", "body": "investigate timeout"},
    )
    assert r_no_create.status_code == 403

    r_no_read = client.get(
        "/v1/requests",
        headers={"Authorization": f"Bearer {create_only}"},
    )
    assert r_no_read.status_code == 403

    r_asks_only = client.post(
        "/v1/requests",
        headers={"Authorization": f"Bearer {asks_only}"},
        json={"title": "Should fail"},
    )
    assert r_asks_only.status_code == 403

    # Scoped requests:create creates an incoming request with Idempotency-Key.
    body_v1 = {
        "title": "Run release readiness check",
        "body": "Verify v2.0.0a1 tag preconditions",
        "kind": "task",
        "workspace_path": repo_dir,
        "source": "windmill",
    }
    r1 = client.post(
        "/v1/requests",
        headers={"Authorization": f"Bearer {create_only}", "Idempotency-Key": "wm-job-42"},
        json=body_v1,
    )
    assert r1.status_code == 200, r1.text
    req = r1.json()
    code = req["code"]
    assert req["status"] == "pending"
    assert req["idempotent_replay"] is False

    # Identical idempotency key + identical payload replays the exact same request.
    r2 = client.post(
        "/v1/requests",
        headers={"Authorization": f"Bearer {create_only}", "Idempotency-Key": "wm-job-42"},
        json=body_v1,
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["code"] == code
    assert r2.json()["idempotent_replay"] is True

    # Negative control: repeated idempotency key with DIFFERENT payload -> 409 IDEMPOTENCY_CONFLICT.
    r_conflict = client.post(
        "/v1/requests",
        headers={"Authorization": f"Bearer {create_only}", "Idempotency-Key": "wm-job-42"},
        json={**body_v1, "title": "Different task reusing same key"},
    )
    assert r_conflict.status_code == 409, r_conflict.text
    assert r_conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"

    # Completion requires non-empty evidence when status == completed.
    r_no_ev = client.post(
        f"/v1/requests/{code}/complete",
        headers=admin_headers,
        json={"status": "completed", "result_summary": "done without proof"},
    )
    assert r_no_ev.status_code == 400

    # Complete with evidence-bearing result and read back using scoped requests:read.
    r_done = client.post(
        f"/v1/requests/{code}/complete",
        headers=admin_headers,
        json={
            "status": "completed",
            "result_summary": "all release checks passed",
            "evidence": {"commit": "abc1234", "tests_passed": 42},
        },
    )
    assert r_done.status_code == 200, r_done.text

    r_get = client.get(
        f"/v1/requests/{code}",
        headers={"Authorization": f"Bearer {read_only}"},
    )
    assert r_get.status_code == 200, r_get.text
    fetched = r_get.json()
    assert fetched["status"] == "completed"
    assert fetched["evidence"] == {"commit": "abc1234", "tests_passed": 42}
    assert audit.verify_chain() is None


def test_thin_machine_daemon_bounded_attach_and_teardown_guard(m4_env):
    client = m4_env["client"]
    admin_headers = m4_env["admin_headers"]
    repo_dir = str(m4_env["repo_dir"])

    # Enrol machine with bounded capacity max_sessions=2 and send heartbeat.
    enrol = client.post(
        "/v1/machines/enrol",
        headers=admin_headers,
        json={"machine_id": "workstation-alpha", "label": "Dev Box", "max_sessions": 2},
    )
    assert enrol.status_code == 200, enrol.text
    assert enrol.json()["max_sessions"] == 2

    hb = client.post(
        "/v1/machines/workstation-alpha/heartbeat",
        headers=admin_headers,
        json={"status": "online"},
    )
    assert hb.status_code == 200, hb.text
    assert hb.json()["status"] == "online"

    # Attach 2 sessions cleanly; 3rd exceeds bounded capacity -> 409 CAPACITY_EXCEEDED.
    s1 = sessions_ctl.start_session(repo_dir, tool="codex")["session_id"]
    s2 = sessions_ctl.start_session(repo_dir, tool="claude-code")["session_id"]
    s3 = sessions_ctl.start_session(repo_dir, tool="opencode")["session_id"]

    a1 = client.post(
        "/v1/machines/workstation-alpha/attach",
        headers=admin_headers,
        json={"session_id": s1},
    )
    assert a1.status_code == 200, a1.text
    a2 = client.post(
        "/v1/machines/workstation-alpha/attach",
        headers=admin_headers,
        json={"session_id": s2},
    )
    assert a2.status_code == 200, a2.text

    a3 = client.post(
        "/v1/machines/workstation-alpha/attach",
        headers=admin_headers,
        json={"session_id": s3},
    )
    assert a3.status_code == 409, a3.text
    assert a3.json()["error"]["code"] == "CAPACITY_EXCEEDED"

    # Teardown guard 1: active turn in progress -> 409 ACTIVE_TURN_IN_PROGRESS.
    t_on = client.post(
        f"/v1/sessions/{s1}/turn",
        headers=admin_headers,
        json={"turn_id": "turn-001"},
    )
    assert t_on.status_code == 200

    c_active_turn = client.post(f"/v1/sessions/{s1}/close", headers=admin_headers, json={})
    assert c_active_turn.status_code == 409, c_active_turn.text
    assert c_active_turn.json()["error"]["code"] == "ACTIVE_TURN_IN_PROGRESS"

    # Clear active turn, then file an open Decision Record for s1.
    client.post(f"/v1/sessions/{s1}/turn", headers=admin_headers, json={"turn_id": None})
    ask = decisions_ctl.file_decision_request(
        repo_dir, title="Approve prod restart?", session_id=s1
    )

    # Teardown guard 2: pending approval -> 409 PENDING_APPROVAL.
    c_pending_ask = client.post(f"/v1/sessions/{s1}/close", headers=admin_headers, json={})
    assert c_pending_ask.status_code == 409, c_pending_ask.text
    assert c_pending_ask.json()["error"]["code"] == "PENDING_APPROVAL"

    # Once approval is resolved, teardown succeeds cleanly.
    decisions_ctl.resolve_decision(
        ask["code"], chosen="approve", expected_payload_sha256=ask["payload_sha256"]
    )
    c_ok = client.post(f"/v1/sessions/{s1}/close", headers=admin_headers, json={})
    assert c_ok.status_code == 200, c_ok.text
    assert c_ok.json()["status"] == "closed"


def test_acp_launcher_permission_roundtrip_secret_scrubbing_and_worktree(
    m4_env, monkeypatch: pytest.MonkeyPatch
):
    """M4 acceptance: ACP permission round-trip via Decision Record, zero host secrets, worktree isolation."""
    tmp_path = m4_env["tmp_path"]
    repo_dir = m4_env["repo_dir"]
    org_id = m4_env["org_id"]

    # Inject decoy host secrets that MUST NOT reach the spawned ACP agent process.
    monkeypatch.setenv("BRAINS_AUDIT_KEY", "super-secret-audit-key-do-not-leak")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-openai-do-not-leak")
    monkeypatch.setenv("GH_TOKEN", "ghp_secret_github_token_do_not_leak")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret-do-not-leak")

    # Minimal compliant ACP JSON-RPC 2.0 agent script over stdio.
    mock_acp_script = tmp_path / "mock_acp_agent.py"
    mock_acp_script.write_text(
        """
import json, os, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": 1}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": "acp-sess-1"}})
    elif method == "session/prompt":
        # Request permission from the ACP client (Brains launcher).
        send({
            "jsonrpc": "2.0",
            "id": 99,
            "method": "session/request_permission",
            "params": {
                "sessionId": "acp-sess-1",
                "toolCall": {
                    "toolCallId": "call-1",
                    "title": "Run pytest release check",
                    "kind": "execute",
                },
                "options": [
                    {"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
                    {"optionId": "reject_once", "name": "Reject once", "kind": "reject_once"},
                ],
            },
        })
        perm_reply = json.loads(sys.stdin.readline())
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "stopReason": "end_turn",
                "summary": "ACP task executed after permission approval",
                "observed_cwd": os.getcwd(),
                "observed_env_keys": sorted(os.environ.keys()),
                "permission_outcome": perm_reply.get("result", {}).get("outcome"),
            },
        })
        break
""",
        encoding="utf-8",
    )

    # Create an incoming request to attach to the ACP launcher.
    req = requests_ctl.create_request(
        org_id=org_id,
        title="Run release smoke via ACP",
        body="Execute tests inside isolated worktree",
        workspace_path=str(repo_dir),
        idempotency_key="acp-launch-1",
    )

    # Mint external scoped asks:answer credential to answer the ACP permission ask asynchronously.
    _, answer_secret = creds_ctl.mint_integration_credential(
        org_id=org_id,
        scopes=[SCOPE_ASKS_READ, SCOPE_ASKS_ANSWER],
        label="mobile-approver",
    )
    client = m4_env["client"]

    def _external_approver():
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            asks = decisions_ctl.list_open_decisions()
            target = next((a for a in asks if "Run pytest release check" in a["title"]), None)
            if target is not None:
                resp = client.post(
                    f"/v1/asks/{target['code']}/answer",
                    headers={"Authorization": f"Bearer {answer_secret}"},
                    json={
                        "answer": "allow_once",
                        "reasoning": "approved from external channel",
                        "payload_sha256": target["payload_sha256"],
                    },
                )
                assert resp.status_code == 200, resp.text
                return
            time.sleep(0.05)

    approver_thread = threading.Thread(target=_external_approver, daemon=True)
    approver_thread.start()

    launcher = get_plugin("launcher", "acp")
    launch_result = launcher.launch(
        {
            "command": [sys.executable, str(mock_acp_script)],
            "workspace_path": str(repo_dir),
            "request_code": req["code"],
            "isolate_worktree": True,
            "permission_timeout_seconds": 10.0,
        }
    )
    approver_thread.join(timeout=5.0)

    # Verify ACP round-trip permission outcome & verifiable receipt.
    assert launch_result["exit_code"] == 0
    assert launch_result["stop_reason"] == "end_turn"
    assert len(launch_result["permissions"]) == 1
    perm = launch_result["permissions"][0]
    assert perm["acp_outcome"] == {"outcome": "selected", "optionId": "allow_once"}
    assert perm["receipt_sha256"] and len(perm["receipt_sha256"]) == 64
    assert decisions_ctl.verify_decision_receipt(perm["ask_code"])["valid"] is True

    # Verify isolated per-task git worktree was created and used as child cwd.
    wt_path = launch_result["worktree_path"]
    assert wt_path is not None
    assert Path(wt_path).resolve() != repo_dir.resolve()
    assert Path(launch_result["output"]["observed_cwd"]).resolve() == Path(wt_path).resolve()

    # Verify ZERO host secrets reached the spawned process.
    observed_keys = set(launch_result["output"]["observed_env_keys"])
    for secret_key in (
        "BRAINS_API_KEY",
        "BRAINS_AUDIT_KEY",
        "OPENAI_API_KEY",
        "GH_TOKEN",
        "AWS_SECRET_ACCESS_KEY",
    ):
        assert secret_key not in observed_keys, f"host secret {secret_key} leaked to ACP child"

    # Verify the incoming request transitioned to completed with evidence-bearing result.
    completed_req = requests_ctl.get_request(req["code"])
    assert completed_req is not None
    assert completed_req["status"] == "completed"
    assert completed_req["evidence"]["permissions"][0]["ask_code"] == perm["ask_code"]
    assert audit.verify_chain() is None
