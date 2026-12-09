"""Single-decision end-to-end demo recorded directly from the built brains-ai artifact (M5 / #19)."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx


def _wait_health(base_url: str, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            r = httpx.get(f"{base_url}/health", timeout=1.0)
            if r.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"Brains server did not become healthy at {base_url}")


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def run_demo() -> dict[str, object]:
    import brains

    with tempfile.TemporaryDirectory(prefix="brains-v2-demo-", ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        state_dir = root / "state"
        repo_dir = root / "demo-repo"
        state_dir.mkdir(parents=True, exist_ok=True)
        repo_dir.mkdir(parents=True, exist_ok=True)
        db_url = f"sqlite:///{(state_dir / 'brains.db').as_posix()}"
        port = _free_port()
        base_url = f"http://127.0.0.1:{port}"
        api_key = "demo-admin-key-v200a1"
        admin_headers = {"Authorization": f"Bearer {api_key}"}

        env = {
            **os.environ,
            "BRAINS_STATE_DIR": str(state_dir),
            "BRAINS_DB_URL": db_url,
            "BRAINS_API_KEY": api_key,
            "BRAINS_PUBLIC_URL": base_url,
            "BRAINS_PREWARM_INDEX_ON_SESSION": "0",
        }

        def start_server() -> subprocess.Popen[str]:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "brains.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                ],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            _wait_health(base_url)
            return proc

        print(f"=== Brains AI {brains.__version__} — Single-Decision Journey Demo ===")
        proc = start_server()
        try:
            orgs = httpx.get(f"{base_url}/v1/orgs", headers=admin_headers, timeout=5.0)
            orgs.raise_for_status()
            org_id = orgs.json()["data"][0]["id"]

            # 1. Mint least-privilege scoped key for an external approver (e.g., phone/bot).
            mint = httpx.post(
                f"{base_url}/v1/credentials/integrations",
                headers=admin_headers,
                json={
                    "org_id": org_id,
                    "scopes": ["asks:read", "asks:answer"],
                    "label": "phone-approver",
                },
                timeout=5.0,
            )
            mint.raise_for_status()
            phone_headers = {"Authorization": f"Bearer {mint.json()['secret']}"}
            print("[1/5] Minted scoped asks:read + asks:answer key for external channel")

            # 2. Agent session files a governed Decision Record with typed options.
            ask_resp = httpx.post(
                f"{base_url}/v1/asks",
                headers=admin_headers,
                json={
                    "workspace_path": str(repo_dir),
                    "title": "Promote v2.0.0a1 release build?",
                    "body": "All automated gates passed; ready to tag.",
                    "options": [
                        {"id": "approve", "label": "Approve promotion", "effect": "allow"},
                        {"id": "deny", "label": "Hold release", "effect": "deny"},
                    ],
                    "payload": {"action": "release.promote", "version": "2.0.0a1"},
                    "ttl_seconds": 300,
                },
                timeout=5.0,
            )
            ask_resp.raise_for_status()
            ask = ask_resp.json()
            code = ask["code"]
            payload_sha = ask["payload_sha256"]
            print(f"[2/5] Filed governed ask {code} (payload_sha256={payload_sha[:12]}...)")

            # 3. External scoped approver answers with exact payload_sha256.
            ans = httpx.post(
                f"{base_url}/v1/asks/{code}/answer",
                headers=phone_headers,
                json={
                    "answer": "approve",
                    "reasoning": "approved from mobile",
                    "payload_sha256": payload_sha,
                },
                timeout=5.0,
            )
            ans.raise_for_status()
            receipt_sha = ans.json()["receipt_sha256"]
            print(f"[3/5] External scoped answer accepted (receipt_sha256={receipt_sha[:12]}...)")

            # 4. Hard restart the Brains server process to prove durable SQLite recovery.
            proc.terminate()
            proc.wait(timeout=10)
            proc = start_server()
            print("[4/5] Hard-restarted Brains server process against persistent SQLite volume")

            # 5. Session resumes and verifies the recomputed receipt + HMAC audit chain.
            verify = httpx.get(
                f"{base_url}/v1/asks/{code}/receipt", headers=phone_headers, timeout=5.0
            )
            verify.raise_for_status()
            receipt = verify.json()
            assert receipt["valid"] is True and receipt["audit_verified"] is True
            print(
                f"[5/5] Resumed after restart: chosen={receipt['chosen']} valid={receipt['valid']} audit_verified={receipt['audit_verified']}"
            )
            return {
                "version": brains.__version__,
                "ask_code": code,
                "payload_sha256": payload_sha,
                "receipt_sha256": receipt_sha,
                "valid": receipt["valid"],
                "audit_verified": receipt["audit_verified"],
            }
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)


if __name__ == "__main__":
    run_demo()
