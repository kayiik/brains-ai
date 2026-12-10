"""M5 end-to-end decision journey and v2.0.0a1 release-readiness suite (#19)."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import yaml

import brains
from scripts.check_release_verdict import validate_verdict

ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_health(base_url: str, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            r = httpx.get(f"{base_url}/health", timeout=1.0)
            if r.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.15)
    raise RuntimeError(f"server failed to become healthy at {base_url}")


def test_full_multi_process_decision_journey_with_hard_restart(tmp_path: Path):
    """M5 acceptance: box server, daemon, 2 sessions, governed ask, scoped answer, restart, resume, audit."""
    state_dir = tmp_path / "box-volume"
    repo_dir = tmp_path / "project-repo"
    state_dir.mkdir(parents=True)
    repo_dir.mkdir(parents=True)
    db_url = f"sqlite:///{(state_dir / 'brains.db').as_posix()}"
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    api_key = "m5-e2e-admin-key-200a1"
    admin = {"Authorization": f"Bearer {api_key}"}

    child_env = {
        **os.environ,
        "BRAINS_STATE_DIR": str(state_dir),
        "BRAINS_DB_URL": db_url,
        "BRAINS_API_KEY": api_key,
        "BRAINS_PUBLIC_URL": "https://brains.example.test",
        "BRAINS_PREWARM_INDEX_ON_SESSION": "0",
    }

    def _spawn_box() -> subprocess.Popen[str]:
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
            env=child_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        _wait_health(base_url)
        return proc

    def _run_in_box_env(py_snippet: str) -> str:
        res = subprocess.run(
            [sys.executable, "-c", py_snippet],
            env=child_env,
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return res.stdout.strip()

    proc = _spawn_box()
    try:
        # 1. Discover org and enrol thin machine daemon + heartbeat.
        orgs = httpx.get(f"{base_url}/v1/orgs", headers=admin, timeout=5.0)
        orgs.raise_for_status()
        org_id = orgs.json()["data"][0]["id"]

        enrol = httpx.post(
            f"{base_url}/v1/machines/enrol",
            headers=admin,
            json={"machine_id": "m5-workstation", "label": "Laptop", "max_sessions": 4},
            timeout=5.0,
        )
        enrol.raise_for_status()
        hb = httpx.post(
            f"{base_url}/v1/machines/m5-workstation/heartbeat",
            headers=admin,
            json={"status": "online"},
            timeout=5.0,
        )
        hb.raise_for_status()

        # 2. Mint scoped credentials: requests:create+read and asks:read+answer.
        req_secret = httpx.post(
            f"{base_url}/v1/credentials/integrations",
            headers=admin,
            json={
                "org_id": org_id,
                "scopes": ["requests:create", "requests:read"],
                "label": "windmill-flow",
            },
            timeout=5.0,
        ).json()["secret"]
        ans_secret = httpx.post(
            f"{base_url}/v1/credentials/integrations",
            headers=admin,
            json={
                "org_id": org_id,
                "scopes": ["asks:read", "asks:answer"],
                "label": "mobile-phone",
            },
            timeout=5.0,
        ).json()["secret"]
        req_headers = {"Authorization": f"Bearer {req_secret}"}
        phone_headers = {"Authorization": f"Bearer {ans_secret}"}

        # 3. Create incoming request idempotently and verify 409 on payload mismatch.
        req_resp = httpx.post(
            f"{base_url}/v1/requests",
            headers={**req_headers, "Idempotency-Key": "m5-req-1"},
            json={
                "title": "Verify release artifact",
                "body": "Ship v2.0.0a1 after approval",
                "workspace_path": str(repo_dir),
            },
            timeout=5.0,
        )
        req_resp.raise_for_status()
        req_code = req_resp.json()["code"]

        mismatch = httpx.post(
            f"{base_url}/v1/requests",
            headers={**req_headers, "Idempotency-Key": "m5-req-1"},
            json={"title": "Mismatched task", "workspace_path": str(repo_dir)},
            timeout=5.0,
        )
        assert mismatch.status_code == 409

        # 4. Start TWO sessions against the shared SQLite volume and attach both to the daemon.
        sess_json = _run_in_box_env(
            "import json; from brains.control.sessions import start_session; "
            f"s1 = start_session({str(repo_dir)!r}, tool='codex')['session_id']; "
            f"s2 = start_session({str(repo_dir)!r}, tool='claude-code')['session_id']; "
            "print(json.dumps([s1, s2]))"
        )
        s1, s2 = json.loads(sess_json)

        httpx.post(
            f"{base_url}/v1/machines/m5-workstation/attach",
            headers=admin,
            json={"session_id": s1, "request_code": req_code},
            timeout=5.0,
        ).raise_for_status()
        httpx.post(
            f"{base_url}/v1/machines/m5-workstation/attach",
            headers=admin,
            json={"session_id": s2},
            timeout=5.0,
        ).raise_for_status()

        # 5. Session 1 files a governed Decision Record; teardown guard blocks closing s1.
        ask = httpx.post(
            f"{base_url}/v1/asks",
            headers=admin,
            json={
                "workspace_path": str(repo_dir),
                "session_id": s1,
                "title": "Approve production tag v2.0.0a1?",
                "options": [
                    {"id": "approve", "label": "Approve", "effect": "allow"},
                    {"id": "deny", "label": "Deny", "effect": "deny"},
                ],
                "payload": {"tag": "v2.0.0a1"},
                "ttl_seconds": 600,
            },
            timeout=5.0,
        ).json()
        ask_code = ask["code"]
        payload_sha = ask["payload_sha256"]

        blocked_close = httpx.post(
            f"{base_url}/v1/sessions/{s1}/close", headers=admin, json={}, timeout=5.0
        )
        assert blocked_close.status_code == 409
        assert blocked_close.json()["error"]["code"] == "PENDING_APPROVAL"

        # 6. External scoped key answers the ask; double-answer returns 409.
        answer_resp = httpx.post(
            f"{base_url}/v1/asks/{ask_code}/answer",
            headers=phone_headers,
            json={
                "answer": "approve",
                "reasoning": "approved from external scoped phone client",
                "payload_sha256": payload_sha,
            },
            timeout=5.0,
        )
        answer_resp.raise_for_status()
        expected_receipt = answer_resp.json()["receipt_sha256"]

        second_answer = httpx.post(
            f"{base_url}/v1/asks/{ask_code}/answer",
            headers=phone_headers,
            json={"answer": "deny", "payload_sha256": payload_sha},
            timeout=5.0,
        )
        assert second_answer.status_code == 409

        # 7. HARD RESTART the Brains server process to prove durable recovery.
        proc.terminate()
        proc.wait(timeout=10)
        proc = _spawn_box()

        # 8. Resume session via wait_decision, verify receipt + audit chain, complete request, close sessions.
        resumed_json = _run_in_box_env(
            "import json; from brains.control.decisions import wait_decision; "
            f"print(json.dumps(wait_decision({ask_code!r}, timeout_seconds=1.0)))"
        )
        resumed = json.loads(resumed_json)
        assert resumed["resumed"] is True
        assert resumed["chosen"] == "approve"
        assert resumed["receipt_sha256"] == expected_receipt

        receipt_resp = httpx.get(
            f"{base_url}/v1/asks/{ask_code}/receipt", headers=phone_headers, timeout=5.0
        )
        receipt_resp.raise_for_status()
        receipt = receipt_resp.json()
        assert receipt["valid"] is True
        assert receipt["audit_verified"] is True
        assert receipt["recomputed_receipt_sha256"] == expected_receipt

        httpx.post(
            f"{base_url}/v1/requests/{req_code}/complete",
            headers=admin,
            json={
                "status": "completed",
                "result_summary": "decision approved and verified after restart",
                "evidence": {"ask_code": ask_code, "receipt_sha256": expected_receipt},
            },
            timeout=5.0,
        ).raise_for_status()
        req_done = httpx.get(f"{base_url}/v1/requests/{req_code}", headers=req_headers, timeout=5.0)
        assert req_done.status_code == 200
        assert req_done.json()["status"] == "completed"

        assert (
            httpx.post(
                f"{base_url}/v1/sessions/{s1}/close", headers=admin, json={}, timeout=5.0
            ).status_code
            == 200
        )
        assert (
            httpx.post(
                f"{base_url}/v1/sessions/{s2}/close", headers=admin, json={}, timeout=5.0
            ).status_code
            == 200
        )

        # Verify full HMAC audit chain on disk after restart and completion.
        audit_ok = _run_in_box_env(
            "from brains import audit; print('OK' if audit.verify_chain() is None else 'FAIL')"
        )
        assert audit_ok == "OK"
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def test_v200a1_version_verdict_release_notes_and_registry_manifests(tmp_path: Path):
    """M5 acceptance: clean install resolves 2.0.0a1, release gate wiring, registries & demo ready."""
    from scripts.run_pytest_shard import discover_test_files, partition_files

    assert brains.__version__ == "2.0.0a1"

    # The checker still fails closed if an operator runs it by hand on the unsigned file.
    pending_errs = validate_verdict("v2.0.0a1", root=ROOT)
    assert pending_errs, "pending verdict must fail closed when the checker is invoked"

    # Negative control: placeholder reviewer and self-authored verdict are rejected.
    bad_root = tmp_path / "bad_repo"
    (bad_root / "docs" / "releases").mkdir(parents=True)
    (bad_root / "docs" / "releases" / "v2.0.0a1-verdict.md").write_text(
        "- release_tag: v2.0.0a1\n"
        "- release_author: alice\n"
        "- independent_reviewer: release-gate-reviewer\n"
        "- reviewed_commit: " + ("a" * 40) + "\n"
        "- review_reference: https://github.com/kayiik/brains-ai/pull/20\n"
        "- verdict: ships\n",
        encoding="utf-8",
    )
    placeholder_errs = validate_verdict("v2.0.0a1", root=bad_root, check_git_author=False)
    assert any("placeholder" in e for e in placeholder_errs)

    (bad_root / "docs" / "releases" / "v2.0.0a1-verdict.md").write_text(
        "- release_tag: v2.0.0a1\n"
        "- release_author: alice\n"
        "- independent_reviewer: alice\n"
        "- reviewed_commit: " + ("a" * 40) + "\n"
        "- review_reference: https://github.com/kayiik/brains-ai/pull/20\n"
        "- verdict: ships\n",
        encoding="utf-8",
    )
    self_errs = validate_verdict("v2.0.0a1", root=bad_root, check_git_author=False)
    assert any("must not equal release_author" in e for e in self_errs)

    # Positive control: genuine non-author verdict passes.
    (bad_root / "docs" / "releases" / "v2.0.0a1-verdict.md").write_text(
        "- release_tag: v2.0.0a1\n"
        "- release_author: alice\n"
        "- independent_reviewer: bob\n"
        "- reviewed_commit: " + ("b" * 40) + "\n"
        "- review_reference: https://github.com/kayiik/brains-ai/pull/20#pullrequestreview-1\n"
        "- verdict: ships-with-caveats\n",
        encoding="utf-8",
    )
    assert validate_verdict("v2.0.0a1", root=bad_root, check_git_author=False) == []

    # Curated release notes include upgrade path from legacy 0.0.1, and recorded demo exists.
    notes = (ROOT / "docs" / "releases" / "v2.0.0a1.md").read_text(encoding="utf-8")
    assert "0.0.1" in notes and "2.0.0a1" in notes and "brains-ai backup" in notes
    # The upgrade steps must name commands that exist: `backup` is top-level (there is
    # no `db backup` group command) and `db migrate` applies while `db migrations` only
    # reports readiness.
    assert "brains-ai db backup" not in notes
    assert "brains-ai db migrate" in notes

    demo_asset = (ROOT / "docs" / "releases" / "v2.0.0a1-demo.txt").read_text(encoding="utf-8")
    assert "Brains AI 2.0.0a1" in demo_asset
    assert "valid=True audit_verified=True" in demo_asset

    # Release directly requires exact-candidate native qualification. The independent
    # non-author verdict remains manual under the single-maintainer policy.
    release_wf = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    release_jobs = yaml.safe_load(release_wf)["jobs"]
    assert release_jobs["native"]["uses"] == "./.github/workflows/native-matrix.yml"
    assert release_jobs["native"]["with"]["qualified-release"] is True
    assert release_jobs["qualify"]["needs"] == "native"
    assert "--verify-binding dist/qualified-ci-run.json" in release_wf
    assert "Verify independent non-author release verdict" not in release_wf
    assert 'check_release_verdict.py "$GITHUB_REF_NAME"' not in release_wf
    assert '--notes-file "docs/releases/${TAG}.md"' in release_wf
    assert "docs/releases/${TAG}-demo." in release_wf

    # Pytest sharding partitions 100% of test files disjointly across 4 shards.
    all_files = discover_test_files()
    shards = [partition_files(all_files, shard_index=i, shard_total=4) for i in range(1, 5)]
    assert all(len(s) > 0 for s in shards)
    assert sorted(p for s in shards for p in s) == sorted(all_files)

    # MCP & ACP registry manifests point to brains-ai 2.0.0a1.
    mcp_reg = json.loads((ROOT / "registry" / "mcp-server.json").read_text(encoding="utf-8"))
    assert mcp_reg["version"] == "2.0.0a1"
    assert mcp_reg["packages"][0]["identifier"] == "brains-ai"
    assert mcp_reg["packages"][0]["version"] == "2.0.0a1"

    acp_reg = json.loads((ROOT / "registry" / "acp-launcher.json").read_text(encoding="utf-8"))
    assert acp_reg["version"] == "2.0.0a1"
    assert acp_reg["package"]["name"] == "brains-ai"
    assert acp_reg["package"]["entry_point_group"] == "brains.plugins.launcher"
    assert acp_reg["package"]["entry_point_name"] == "acp"


def test_demo_script_runs_cleanly_from_built_artifact():
    from scripts.demo_decision_journey import run_demo

    summary = run_demo()
    assert summary["version"] == "2.0.0a1"
    assert summary["valid"] is True
    assert summary["audit_verified"] is True
