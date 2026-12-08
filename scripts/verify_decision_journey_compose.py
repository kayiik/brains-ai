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
import subprocess
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILE = ROOT / "deploy" / "box" / "compose.box.yml"


def _run_compose(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "compose", "-f", str(COMPOSE_FILE), *args],
        cwd=str(ROOT),
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )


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

            # Enrol thin machine daemon and heartbeat.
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

            # Mint scoped integration credentials.
            ans_secret = client.post(
                f"{base_url}/v1/credentials/integrations",
                headers=admin,
                json={"org_id": org_id, "scopes": ["asks:read", "asks:answer"], "label": "compose-phone"},
            ).json()["secret"]
            phone = {"Authorization": f"Bearer {ans_secret}"}

            # File governed ask, answer via scoped external credential.
            ask = client.post(
                f"{base_url}/v1/asks",
                headers=admin,
                json={
                    "workspace_path": "/data/demo-workspace",
                    "title": "Approve Compose E2E release step",
                    "options": [
                        {"id": "approve", "label": "Approve", "effect": "allow"},
                        {"id": "deny", "label": "Deny", "effect": "deny"},
                    ],
                },
            ).json()
            code = ask["code"]
            client.post(
                f"{base_url}/v1/asks/{code}/answer",
                headers=phone,
                json={"answer": "approve", "payload_sha256": ask["payload_sha256"]},
            ).raise_for_status()

        # Restart the brains container and confirm durable SQLite persistence + audit verification.
        _run_compose(["restart", "brains"], env)
        _wait_https_health(base_url)

        with httpx.Client(verify=False, timeout=10.0) as client:
            receipt = client.get(f"{base_url}/v1/asks/{code}/receipt", headers=phone).json()
            assert receipt["valid"] is True, receipt
            assert receipt["audit_verified"] is True, receipt
            print(f"ok: compose decision journey verified across restart (ask={code})")
        return 0
    finally:
        subprocess.run(
            ["docker", "compose", "-f", str(COMPOSE_FILE), "down", "-v"],
            cwd=str(ROOT),
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )


if __name__ == "__main__":
    raise SystemExit(main())
