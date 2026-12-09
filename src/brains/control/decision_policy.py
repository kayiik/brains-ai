"""Policy-before-prompt rules for governed tool decisions.

Each rule binds a tool name (and optional action pattern) inside an Org or
Workspace to one of ``auto_approve``, ``deny``, or ``escalate``. Default when
no rule matches is ``escalate`` (fail-closed -> require human Decision Record).
Every automatic policy decision is written to the hash-chained audit log with
its reason and rule id.
"""

from __future__ import annotations

import fnmatch
from typing import Any

from brains import audit
from brains.control.common import utc_now
from brains.storage.db import SessionLocal
from brains.storage.migrations import init_db
from brains.storage.models import DecisionPolicy, Workspace

POLICY_DECISIONS = frozenset({"auto_approve", "deny", "escalate"})


def _to_dict(row: DecisionPolicy) -> dict[str, Any]:
    return {
        "id": row.id,
        "org_id": row.org_id,
        "workspace_id": row.workspace_id,
        "tool_name": row.tool_name,
        "action_pattern": row.action_pattern,
        "decision": row.decision,
        "reason": row.reason,
        "enabled": bool(row.enabled),
        "created_by_operator_id": row.created_by_operator_id,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def create_policy(
    *,
    org_id: int,
    tool_name: str,
    decision: str,
    reason: str,
    workspace_id: int | None = None,
    action_pattern: str = "*",
    enabled: bool = True,
    principal=None,
) -> dict[str, Any]:
    """Create a per-tool decision policy and record it in the audit chain."""
    tool = tool_name.strip()
    if not tool:
        raise ValueError("tool_name is required")
    if decision not in POLICY_DECISIONS:
        raise ValueError(f"decision must be one of {sorted(POLICY_DECISIONS)}")
    cleaned_reason = reason.strip()
    if not cleaned_reason:
        raise ValueError("reason is required")
    pattern = (action_pattern or "*").strip() or "*"
    actor = principal.describe() if principal is not None else "operator:admin"
    op_id = getattr(principal, "operator_id", None)

    init_db()
    now = utc_now()
    with SessionLocal() as session:
        if workspace_id is not None:
            ws = session.get(Workspace, workspace_id)
            if ws is None:
                raise ValueError(f"unknown workspace_id: {workspace_id}")
        row = DecisionPolicy(
            org_id=org_id,
            workspace_id=workspace_id,
            tool_name=tool,
            action_pattern=pattern,
            decision=decision,
            reason=cleaned_reason,
            enabled=enabled,
            created_by_operator_id=op_id,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.flush()
        audit.append_in_session(
            session,
            actor=actor,
            action="decision_policy.created",
            payload={
                "policy_id": row.id,
                "org_id": org_id,
                "workspace_id": workspace_id,
                "tool_name": tool,
                "action_pattern": pattern,
                "decision": decision,
                "reason": cleaned_reason,
            },
            workspace_id=workspace_id,
        )
        session.commit()
        session.refresh(row)
        return _to_dict(row)


def list_policies(
    *,
    org_id: int | None = None,
    workspace_id: int | None = None,
    tool_name: str | None = None,
    enabled_only: bool = False,
) -> list[dict[str, Any]]:
    init_db()
    with SessionLocal() as session:
        q = session.query(DecisionPolicy)
        if org_id is not None:
            q = q.filter(DecisionPolicy.org_id == org_id)
        if workspace_id is not None:
            q = q.filter(DecisionPolicy.workspace_id == workspace_id)
        if tool_name is not None:
            q = q.filter(DecisionPolicy.tool_name == tool_name.strip())
        if enabled_only:
            q = q.filter(DecisionPolicy.enabled.is_(True))
        rows = q.order_by(DecisionPolicy.id.asc()).all()
        return [_to_dict(r) for r in rows]


def delete_policy(policy_id: int, *, principal=None) -> bool:
    actor = principal.describe() if principal is not None else "operator:admin"
    init_db()
    with SessionLocal() as session:
        row = session.get(DecisionPolicy, policy_id)
        if row is None:
            return False
        ws_id = row.workspace_id
        payload = {"policy_id": row.id, "tool_name": row.tool_name, "decision": row.decision}
        session.delete(row)
        audit.append_in_session(
            session,
            actor=actor,
            action="decision_policy.deleted",
            payload=payload,
            workspace_id=ws_id,
        )
        session.commit()
        return True


def evaluate_policy(
    *,
    workspace_id: int,
    tool_name: str,
    action_summary: str = "",
) -> dict[str, Any]:
    """Evaluate per-tool policy before prompting a human.

    Workspace-specific rules take precedence over Org-wide rules; within the
    same scope, ``deny`` wins over ``escalate`` which wins over ``auto_approve``
    (fail-closed precedence). Unmatched tools default to ``escalate``.
    """
    tool = tool_name.strip()
    if not tool:
        return {
            "decision": "escalate",
            "reason": "no tool_name supplied (fail-closed default)",
            "policy_id": None,
        }
    init_db()
    with SessionLocal() as session:
        ws = session.get(Workspace, workspace_id)
        if ws is None or ws.org_id is None:
            return {
                "decision": "escalate",
                "reason": "workspace or org unresolved (fail-closed default)",
                "policy_id": None,
            }
        rows = (
            session.query(DecisionPolicy)
            .filter(
                DecisionPolicy.org_id == ws.org_id,
                DecisionPolicy.enabled.is_(True),
                DecisionPolicy.tool_name.in_([tool, "*"]),
            )
            .order_by(DecisionPolicy.id.asc())
            .all()
        )
        ws_matches: list[DecisionPolicy] = []
        org_matches: list[DecisionPolicy] = []
        for row in rows:
            if row.workspace_id is not None and row.workspace_id != workspace_id:
                continue
            pattern = row.action_pattern or "*"
            if pattern != "*" and not fnmatch.fnmatchcase(action_summary, pattern):
                continue
            if row.workspace_id == workspace_id:
                ws_matches.append(row)
            else:
                org_matches.append(row)

        candidates = ws_matches or org_matches
        if not candidates:
            return {
                "decision": "escalate",
                "reason": "no matching policy rule (fail-closed default)",
                "policy_id": None,
            }
        precedence = {"deny": 0, "escalate": 1, "auto_approve": 2}
        winner = min(candidates, key=lambda r: (precedence.get(r.decision, 1), r.id))
        return {
            "decision": winner.decision,
            "reason": winner.reason,
            "policy_id": winner.id,
        }
