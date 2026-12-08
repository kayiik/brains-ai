"""Reproducible Docker Compose end-to-end decision-journey proof (M5 / #19).

Brings up ``deploy/box/compose.box.yml`` (one SQLite Brains container + Caddy
HTTPS edge), enrols a daemon machine, attaches two sessions, files a governed
ask, answers it with a scoped ``asks:answer`` key, restarts the ``brains``
container, verifies state survival + receipt recomputation + HMAC audit chain,
and tears down cleanly.
"""

from __future__ import annotations

import os
import secrets
import shutil
import subprocess
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILE = ROOT / "deploy" / "box" / "compose.box.yml"


def _compose_binary() -> str:
    resolved = shutil.which("docker") or shutil.which("podman")
    if not resolved:
        raise RuntimeError("neither docker nor podman found in PATH")
    return resolved


def _run_compose(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        [_compose_binary(), "compose", "-f", str(COMPOSE_FILE), *args],
        cwd=str(ROOT),
        env=env,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"compose {' '.join(args)} failed (exit {proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


def _wait_https_health(base_url: str, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    with httpx.Client(verify=False, timeout=3.0) as client:
        while time.monotonic() < deadline:
            try:
                r = client.get(f"{base_url}/health")
                if r.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
    raise RuntimeError(f"box did not become healthy at {base_url}/health")


def main() -> int:
    https_port = int(os.environ.get("BRAINS_E2E_HTTPS_PORT", "18443"))
    http_port = int(os.environ.get("BRAINS_E2E_HTTP_PORT", "18080"))
    api_key = f"compose-e2e-{secrets.token_hex(12)}"
    base_url = f"https://localhost:{https_port}"

    env = {
        **os.environ,
        "BRAINS_DOMAIN": "localhost",
        "BRAINS_PUBLIC_URL": base_url,
        "BRAINS_API_KEY": api_key,
        "BRAINS_HTTP_PORT": str(http_port),
        "BRAINS_HTTPS_PORT": str(https_port),
    }

    try:
        _run_compose(["up", "-d", "--build"], env)
        _wait_https_health(base_url)

        admin = {"Authorization": f"Bearer {api_key}"}
        with httpx.Client(verify=False, timeout=10.0) as client:
            org_id = client.get(f"{base_url}/v1/orgs", headers=admin).json()["data"][0]["id"]

            # Verify plugin kernel and HTTPS /mcp edge routing.
            plugins = client.get(f"{base_url}/v1/plugins", headers=admin)
            plugins.raise_for_status()
            plugin_kinds = {p["kind"] for p in plugins.json()["plugins"]}
            assert plugin_kinds == {"harness", "channel", "retrieval", "launcher"}, plugin_kinds

            # Enrol thin machine daemon and send heartbeat.
            client.post(
                f"{base_url}/v1/machines/enrol",
                headers=admin,
                json={"machine_id": "compose-workstation", "max_sessions": 4},
            ).raise_for_status()
            client.post(
                f"{base_url}/v1/machines/compose-workstation/heartbeat",
                headers=admin,
                json={"status": "online"},
            ).raise_for_status()

            # Mint least-privilege scoped credentials: asks + requests.
            ans_secret = client.post(
                f"{base_url}/v1/credentials/integrations",
                headers=admin,
                json={
                    "org_id": org_id,
                    "scopes": ["asks:read", "asks:answer"],
                    "label": "compose-phone",
                },
            ).json()["secret"]
            req_secret = client.post(
                f"{base_url}/v1/credentials/integrations",
                headers=admin,
                json={
                    "org_id": org_id,
                    "scopes": ["requests:create", "requests:read"],
                    "label": "compose-windmill",
                },
            ).json()["secret"]
            phone = {"Authorization": f"Bearer {ans_secret}"}
            windmill = {"Authorization": f"Bearer {req_secret}"}

            # Negative controls: wrong scope returns 403.
            assert (
                client.post(
                    f"{base_url}/v1/requests",
                    headers=phone,
                    json={"title": "wrong scope"},
                ).status_code
                == 403
            )

            # Create idempotent incoming request and verify 409 on payload mismatch.
            req_r = client.post(
                f"{base_url}/v1/requests",
                headers={**windmill, "Idempotency-Key": "compose-req-1"},
                json={
                    "title": "Ship v2.0.0a1 box",
                    "body": "Verify HTTPS edge and restart durability",
                    "workspace_path": "/data/demo-workspace",
                },
            )
            req_r.raise_for_status()
            req_code = req_r.json()["code"]
            assert (
                client.post(
                    f"{base_url}/v1/requests",
                    headers={**windmill, "Idempotency-Key": "compose-req-1"},
                    json={"title": "Different payload", "workspace_path": "/data/demo-workspace"},
                ).status_code
                == 409
            )

            # Start two sessions inside the container and attach both to the enrolled machine.
            sess_out = _run_compose(
                [
                    "exec",
                    "-T",
                    "brains",
                    "python",
                    "-c",
                    (
                        "import json; from pathlib import Path; "
                        "Path('/data/demo-workspace').mkdir(parents=True, exist_ok=True); "
                        "from brains.control.sessions import start_session; "
                        "s1 = start_session('/data/demo-workspace', tool='codex')['session_id']; "
                        "s2 = start_session('/data/demo-workspace', tool='claude-code')['session_id']; "
                        "print(json.dumps([s1, s2]))"
                    ),
                ],
                env,
            ).stdout.strip()
            import json as _json

            s1, s2 = _json.loads(sess_out.splitlines()[-1])
            client.post(
                f"{base_url}/v1/machines/compose-workstation/attach",
                headers=admin,
                json={"session_id": s1, "request_code": req_code},
            ).raise_for_status()
            client.post(
                f"{base_url}/v1/machines/compose-workstation/attach",
                headers=admin,
                json={"session_id": s2},
            ).raise_for_status()

            # File governed ask on s1; teardown guard refuses close (409 PENDING_APPROVAL).
            ask = client.post(
                f"{base_url}/v1/asks",
                headers=admin,
                json={
                    "workspace_path": "/data/demo-workspace",
                    "session_id": s1,
                    "title": "Approve Compose E2E release step",
                    "options": [
                        {"id": "approve", "label": "Approve", "effect": "allow"},
                        {"id": "deny", "label": "Deny", "effect": "deny"},
                    ],
                },
            ).json()
            code = ask["code"]
            payload_sha = ask["payload_sha256"]

            blocked = client.post(f"{base_url}/v1/sessions/{s1}/close", headers=admin, json={})
            assert blocked.status_code == 409, blocked.text
            assert blocked.json()["error"]["code"] == "PENDING_APPROVAL"

            # Negative controls on ask answer: wrong scope (403) + bad payload_sha256 (409).
            assert (
                client.post(
                    f"{base_url}/v1/asks/{code}/answer",
                    headers=windmill,
                    json={"answer": "approve", "payload_sha256": payload_sha},
                ).status_code
                == 403
            )
            assert (
                client.post(
                    f"{base_url}/v1/asks/{code}/answer",
                    headers=phone,
                    json={"answer": "approve", "payload_sha256": "0" * 64},
                ).status_code
                == 409
            )

            # Valid external scoped answer + double-answer conflict check (409).
            ans = client.post(
                f"{base_url}/v1/asks/{code}/answer",
                headers=phone,
                json={"answer": "approve", "payload_sha256": payload_sha},
            )
            ans.raise_for_status()
            receipt_sha = ans.json()["receipt_sha256"]
            assert (
                client.post(
                    f"{base_url}/v1/asks/{code}/answer",
                    headers=phone,
                    json={"answer": "deny", "payload_sha256": payload_sha},
                ).status_code
                == 409
            )

        # Restart the brains container and confirm durable SQLite persistence, resume, & audit chain.
        _run_compose(["restart", "brains"], env)
        _wait_https_health(base_url)

        resumed_out = _run_compose(
            [
                "exec",
                "-T",
                "brains",
                "python",
                "-c",
                (
                    "import json; from brains.control.decisions import wait_decision; "
                    f"print(json.dumps(wait_decision({code!r}, timeout_seconds=1.0)))"
                ),
            ],
            env,
        ).stdout.strip()
        resumed = _json.loads(resumed_out.splitlines()[-1])
        assert resumed["resumed"] is True and resumed["receipt_sha256"] == receipt_sha, resumed

        with httpx.Client(verify=False, timeout=10.0) as client:
            receipt = client.get(f"{base_url}/v1/asks/{code}/receipt", headers=phone).json()
            assert receipt["valid"] is True, receipt
            assert receipt["audit_verified"] is True, receipt

            client.post(
                f"{base_url}/v1/requests/{req_code}/complete",
                headers=admin,
                json={
                    "status": "completed",
                    "result_summary": "Compose E2E passed across restart",
                    "evidence": {"ask_code": code, "receipt_sha256": receipt_sha},
                },
            ).raise_for_status()
            assert (
                client.get(f"{base_url}/v1/requests/{req_code}", headers=windmill).json()["status"]
                == "completed"
            )
            assert (
                client.post(
                    f"{base_url}/v1/sessions/{s1}/close", headers=admin, json={}
                ).status_code
                == 200
            )
            assert (
                client.post(
                    f"{base_url}/v1/sessions/{s2}/close", headers=admin, json={}
                ).status_code
                == 200
            )
            print(
                f"ok: compose decision journey verified across restart "
                f"(ask={code}, request={req_code}, sessions={s1},{s2}, receipt={receipt_sha[:12]}...)"
            )
        return 0
    finally:
        subprocess.run(
            [_compose_binary(), "compose", "-f", str(COMPOSE_FILE), "down", "-v"],
            cwd=str(ROOT),
            env=env,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )


if __name__ == "__main__":
    raise SystemExit(main())
