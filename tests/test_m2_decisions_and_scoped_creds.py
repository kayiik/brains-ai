"""M2 tests: Decision Records, policy-before-prompt, and scoped credentials (#16 / #3)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from brains import audit
from brains.authz import credentials as creds_ctl
from brains.authz.principal import (
    SCOPE_ASKS_ANSWER,
    SCOPE_ASKS_READ,
    SCOPE_REQUESTS_CREATE,
)
from brains.control import decision_policy as policy_ctl
from brains.control import decisions as decisions_ctl
from brains.control import operators as operators_ctl
from brains.control import sessions as sessions_ctl
from brains.main import app
from brains.storage.db import SessionLocal, engine
from brains.storage.migrations import init_db
from brains.storage.models import ApprovalRequest, DecisionEnvelope, Org


def utc_now() -> datetime:
    return datetime.now(UTC)


@pytest.fixture
def isolated_m2_env(tmp_path, auth_headers):
    """Initialized DB + API TestClient with the test bootstrap admin key."""
    init_db()
    operators_ctl.ensure_admin_operator()
    ws_dir = tmp_path / "repo"
    ws_dir.mkdir(parents=True, exist_ok=True)
    with SessionLocal() as session:
        org = session.query(Org).first()
        assert org is not None
        org_id = org.id
    client = TestClient(app)
    return {
        "ws_dir": str(ws_dir),
        "org_id": org_id,
        "client": client,
        "admin_headers": auth_headers,
    }


def test_decision_record_options_hash_cas_and_negative_controls(isolated_m2_env):
    client = isolated_m2_env["client"]
    admin_headers = isolated_m2_env["admin_headers"]
    ws_dir = isolated_m2_env["ws_dir"]
    org_id = isolated_m2_env["org_id"]

    # Mint scoped integration credentials: one read+answer, one read-only, one requests:create only.
    mint_ans = client.post(
        "/v1/credentials/integrations",
        headers=admin_headers,
        json={"org_id": org_id, "scopes": [SCOPE_ASKS_READ, SCOPE_ASKS_ANSWER], "label": "bot-ans"},
    )
    assert mint_ans.status_code == 200, mint_ans.text
    ans_secret = mint_ans.json()["secret"]
    ans_cred_id = mint_ans.json()["credential"]["credential_id"]

    mint_ro = client.post(
        "/v1/credentials/integrations",
        headers=admin_headers,
        json={"org_id": org_id, "scopes": [SCOPE_ASKS_READ], "label": "bot-ro"},
    )
    assert mint_ro.status_code == 200
    ro_secret = mint_ro.json()["secret"]

    mint_req = client.post(
        "/v1/credentials/integrations",
        headers=admin_headers,
        json={"org_id": org_id, "scopes": [SCOPE_REQUESTS_CREATE], "label": "bot-req"},
    )
    assert mint_req.status_code == 200
    req_secret = mint_req.json()["secret"]

    # Mint an agent_session credential — must NEVER be able to mint or use asks:answer.
    sess = sessions_ctl.start_session(ws_dir)
    with pytest.raises(creds_ctl.CredentialError):
        creds_ctl.mint_agent_session_credential(
            org_id=org_id,
            session_id=sess["session_id"],
            scopes=[SCOPE_ASKS_READ, SCOPE_ASKS_ANSWER],
            label="agent-worker-forbidden",
        )
    _, agent_secret = creds_ctl.mint_agent_session_credential(
        org_id=org_id,
        session_id=sess["session_id"],
        scopes=[SCOPE_ASKS_READ],
        label="agent-worker",
    )

    # Create a Decision Record with typed options, explicit payload, and TTL.
    create_resp = client.post(
        "/v1/asks",
        headers=admin_headers,
        json={
            "workspace_path": ws_dir,
            "title": "Run production migration?",
            "body": "Apply schema 157 on prod cluster",
            "session_id": sess["session_id"],
            "options": [
                {"id": "approve", "label": "Approve migration", "effect": "allow"},
                {"id": "deny", "label": "Deny migration", "effect": "deny"},
            ],
            "payload": {"tool": "db.migrate", "target": "prod"},
            "ttl_seconds": 600,
        },
    )
    assert create_resp.status_code == 200, create_resp.text
    ask = create_resp.json()
    code = ask["code"]
    payload_sha = ask["payload_sha256"]
    assert payload_sha and len(payload_sha) == 64
    assert len(ask["options"]) == 2

    # Scoped asks:read can list and inspect the ask; requests:create cannot.
    assert (
        client.get("/v1/asks", headers={"Authorization": f"Bearer {ro_secret}"}).status_code == 200
    )
    assert (
        client.get(f"/v1/asks/{code}", headers={"Authorization": f"Bearer {ro_secret}"}).status_code
        == 200
    )
    assert (
        client.get("/v1/asks", headers={"Authorization": f"Bearer {req_secret}"}).status_code == 403
    )

    # Negative control: agent_session credential cannot answer even if scopes were requested.
    r_agent = client.post(
        f"/v1/asks/{code}/answer",
        headers={"Authorization": f"Bearer {agent_secret}"},
        json={"answer": "approve", "payload_sha256": payload_sha},
    )
    assert r_agent.status_code == 403, r_agent.text

    # Negative control: integration credential without asks:answer -> 403.
    r_ro = client.post(
        f"/v1/asks/{code}/answer",
        headers={"Authorization": f"Bearer {ro_secret}"},
        json={"answer": "approve", "payload_sha256": payload_sha},
    )
    assert r_ro.status_code == 403, r_ro.text

    # Negative control: mismatched payload_sha256 -> 409 STALE_DECISION.
    r_stale = client.post(
        f"/v1/asks/{code}/answer",
        headers={"Authorization": f"Bearer {ans_secret}"},
        json={"answer": "approve", "payload_sha256": "0" * 64},
    )
    assert r_stale.status_code == 409, r_stale.text
    assert r_stale.json()["error"]["code"] == "STALE_DECISION"

    # Negative control: undeclared option id -> 400.
    r_bad_opt = client.post(
        f"/v1/asks/{code}/answer",
        headers={"Authorization": f"Bearer {ans_secret}"},
        json={"answer": "skip_everything", "payload_sha256": payload_sha},
    )
    assert r_bad_opt.status_code == 400

    # Valid external scoped integration answer succeeds with a verifiable receipt.
    r_ok = client.post(
        f"/v1/asks/{code}/answer",
        headers={"Authorization": f"Bearer {ans_secret}"},
        json={
            "answer": "approve",
            "reasoning": "change window confirmed",
            "payload_sha256": payload_sha,
        },
    )
    assert r_ok.status_code == 200, r_ok.text
    resolved = r_ok.json()
    assert resolved["status"] == "resolved"
    assert resolved["chosen"] == "approve"
    assert resolved["payload_sha256"] == payload_sha
    assert resolved["receipt_sha256"] and len(resolved["receipt_sha256"]) == 64

    # Negative control: second answer on the same ask -> 409 APPROVAL_CONFLICT.
    r_second = client.post(
        f"/v1/asks/{code}/answer",
        headers={"Authorization": f"Bearer {ans_secret}"},
        json={"answer": "deny", "payload_sha256": payload_sha},
    )
    assert r_second.status_code == 409, r_second.text
    assert r_second.json()["error"]["code"] == "APPROVAL_CONFLICT"

    # Receipt verification & audit chain check.
    r_receipt = client.get(
        f"/v1/asks/{code}/receipt", headers={"Authorization": f"Bearer {ro_secret}"}
    )
    assert r_receipt.status_code == 200, r_receipt.text
    receipt = r_receipt.json()
    assert receipt["valid"] is True
    assert receipt["audit_verified"] is True
    assert receipt["receipt_sha256"] == resolved["receipt_sha256"]

    # Negative control: revoking the integration credential immediately yields 401.
    r_revoke = client.post(
        f"/v1/credentials/integrations/{ans_cred_id}/revoke",
        headers=admin_headers,
    )
    assert r_revoke.status_code == 200
    assert r_revoke.json()["revoked"] is True
    r_after_revoke = client.get("/v1/asks", headers={"Authorization": f"Bearer {ans_secret}"})
    assert r_after_revoke.status_code == 401


def test_expiry_fails_closed_and_blocks_answer(isolated_m2_env):
    client = isolated_m2_env["client"]
    admin_headers = isolated_m2_env["admin_headers"]
    ws_dir = isolated_m2_env["ws_dir"]

    ask = decisions_ctl.file_decision_request(
        ws_dir,
        title="Timed secret rotation",
        body="Must approve before TTL",
        ttl_seconds=60,
    )
    code = ask["code"]
    # Force expiry in the past to test deterministic fail-closed transition.
    with SessionLocal() as session:
        row = session.query(ApprovalRequest).filter(ApprovalRequest.code == code).one()
        env = session.get(DecisionEnvelope, row.id)
        assert env is not None
        env.expires_at = utc_now() - timedelta(seconds=5)
        session.commit()

    # Answering an expired ask fails closed with 409 STALE_DECISION.
    resp = client.post(
        f"/v1/asks/{code}/answer",
        headers=admin_headers,
        json={"answer": "approve", "payload_sha256": ask["payload_sha256"]},
    )
    assert resp.status_code == 409, resp.text
    assert resp.json()["error"]["code"] == "STALE_DECISION"

    state = decisions_ctl.get_decision(code)
    assert state is not None
    assert state["status"] == "expired"
    waited = decisions_ctl.wait_decision(code, timeout_seconds=0.1)
    assert waited["expired"] is True
    assert waited["resumed"] is False


def test_policy_before_prompt_and_prior_decision_reuse(isolated_m2_env):
    ws_dir = isolated_m2_env["ws_dir"]
    org_id = isolated_m2_env["org_id"]
    client = isolated_m2_env["client"]
    admin_headers = isolated_m2_env["admin_headers"]

    # Create auto_approve and deny policies via API.
    p_allow = client.post(
        "/v1/decision-policies",
        headers=admin_headers,
        json={
            "org_id": org_id,
            "tool_name": "git.status",
            "action_pattern": "read*",
            "decision": "auto_approve",
            "reason": "read-only git status is always safe",
        },
    )
    assert p_allow.status_code == 200, p_allow.text

    p_deny = client.post(
        "/v1/decision-policies",
        headers=admin_headers,
        json={
            "org_id": org_id,
            "tool_name": "shell.exec",
            "action_pattern": "*rm -rf*",
            "decision": "deny",
            "reason": "destructive rm -rf is never permitted",
        },
    )
    assert p_deny.status_code == 200, p_deny.text

    # Auto-approve resolves immediately without opening a human prompt.
    auto = decisions_ctl.file_decision_request(
        ws_dir,
        title="Check git status",
        tool_name="git.status",
        action_summary="read working tree",
    )
    assert auto["status"] == "resolved"
    assert auto["policy_decision"] == "auto_approve"
    assert auto["receipt_sha256"]
    assert decisions_ctl.verify_decision_receipt(auto["code"])["valid"] is True

    # Deny rejects immediately without opening a human prompt.
    denied = decisions_ctl.file_decision_request(
        ws_dir,
        title="Run cleanup command",
        tool_name="shell.exec",
        action_summary="rm -rf /tmp/data",
    )
    assert denied["status"] == "rejected"
    assert denied["policy_decision"] == "deny"
    assert denied["receipt_sha256"]
    assert decisions_ctl.verify_decision_receipt(denied["code"])["valid"] is True

    # Unmatched tool falls through to escalate (fail closed).
    escalated = decisions_ctl.file_decision_request(
        ws_dir,
        title="Deploy canary",
        body="roll out v2.0.0a1",
        tool_name="deploy.canary",
        action_summary="canary prod",
    )
    assert escalated["status"] == "open"
    assert escalated["policy_decision"] == "escalate"

    # Resolve the escalated ask once, then reuse identical decision when reuse_prior=True.
    decisions_ctl.resolve_decision(
        escalated["code"],
        chosen="approve",
        reasoning="verified metrics",
        expected_payload_sha256=escalated["payload_sha256"],
    )
    reused = decisions_ctl.file_decision_request(
        ws_dir,
        title="Deploy canary",
        body="roll out v2.0.0a1",
        tool_name="deploy.canary",
        action_summary="canary prod",
        reuse_prior=True,
    )
    assert reused["reused"] is True
    assert reused["code"] == escalated["code"]
    assert reused["chosen"] == "approve"

    # Policy precedence check: deny beats auto_approve.
    p_allow_shell = policy_ctl.create_policy(
        org_id=org_id,
        tool_name="shell.exec",
        action_pattern="*",
        decision="auto_approve",
        reason="broad allow",
    )
    esc_state = decisions_ctl.get_decision(escalated["code"])
    assert esc_state is not None
    evaluated = policy_ctl.evaluate_policy(
        workspace_id=esc_state["workspace_id"],
        tool_name="shell.exec",
        action_summary="rm -rf /",
    )
    assert evaluated["decision"] == "deny"
    assert p_allow_shell["id"] != evaluated["policy_id"]
    assert audit.verify_chain() is None


def test_end_to_end_ask_external_answer_restart_resume_and_audit(isolated_m2_env):
    """End-to-end M2 journey: ask -> scoped external answer -> restart -> resume -> receipt."""
    client = isolated_m2_env["client"]
    ws_dir = isolated_m2_env["ws_dir"]
    org_id = isolated_m2_env["org_id"]

    _, ext_secret = creds_ctl.mint_integration_credential(
        org_id=org_id,
        scopes=[SCOPE_ASKS_READ, SCOPE_ASKS_ANSWER],
        label="external-approver",
    )

    sess = sessions_ctl.start_session(ws_dir)
    ask = decisions_ctl.file_decision_request(
        ws_dir,
        title="Approve external release action",
        body="Tag v2.0.0a1",
        session_id=sess["session_id"],
        options=[
            {"id": "yes", "label": "Approve", "effect": "allow"},
            {"id": "no", "label": "Reject", "effect": "deny"},
        ],
    )
    code = ask["code"]

    # Simulate process restart BEFORE answer is submitted by disposing SQLAlchemy connections.
    engine.dispose()

    # External integration answers using scoped credential and exact payload_sha256.
    ans = client.post(
        f"/v1/asks/{code}/answer",
        headers={"Authorization": f"Bearer {ext_secret}"},
        json={
            "answer": "yes",
            "reasoning": "signed off from external channel",
            "payload_sha256": ask["payload_sha256"],
        },
    )
    assert ans.status_code == 200, ans.text
    expected_receipt = ans.json()["receipt_sha256"]

    # Simulate another process restart AFTER answer, BEFORE session resumes via wait_decision.
    engine.dispose()

    resumed = decisions_ctl.wait_decision(code, timeout_seconds=1.0)
    assert resumed["resumed"] is True
    assert resumed["status"] == "resolved"
    assert resumed["chosen"] == "yes"
    assert resumed["receipt_sha256"] == expected_receipt

    # Recompute receipt and verify the full audit hash chain.
    verification = decisions_ctl.verify_decision_receipt(code)
    assert verification["valid"] is True
    assert verification["audit_verified"] is True
    assert verification["recomputed_receipt_sha256"] == expected_receipt
    assert audit.verify_chain() is None
