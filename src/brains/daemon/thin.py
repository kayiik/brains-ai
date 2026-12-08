"""Thin machine daemon control plane: enrolment, heartbeat, bounded attach, teardown guard (M4 / #1, #18)."""

from __future__ import annotations

import json
import platform
from typing import Any

from brains import audit
from brains.control.common import utc_now
from brains.control.requests import claim_request
from brains.control.sessions import end_session
from brains.control.worktrees import cleanup_worktree, create_worktree
from brains.storage.db import SessionLocal
from brains.storage.migrations import init_db
from brains.storage.models import (
    AgentSession,
    ApprovalRequest,
    EnrolledMachine,
    Org,
    SessionTurnState,
)


class MachineCapacityError(RuntimeError):
    """Raised when a machine has reached its bounded concurrent session attach limit (HTTP 409)."""


class SessionTeardownBlockedError(RuntimeError):
    """Raised when teardown refuses to kill an active turn or pending approval (HTTP 409)."""

    def __init__(self, reason_code: str, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.reason_code = reason_code
        self.details = details or {}


def _machine_to_dict(row: EnrolledMachine, *, active_sessions: int = 0) -> dict[str, Any]:
    return {
        "machine_id": row.machine_id,
        "org_id": row.org_id,
        "label": row.label,
        "os": row.os,
        "max_sessions": row.max_sessions,
        "active_sessions": active_sessions,
        "status": row.status,
        "credential_id": row.credential_id,
        "last_heartbeat_at": row.last_heartbeat_at.isoformat() if row.last_heartbeat_at else None,
        "enrolled_at": row.enrolled_at.isoformat() if row.enrolled_at else None,
        "metadata": json.loads(row.metadata_json) if row.metadata_json else {},
    }


def enrol_machine(
    *,
    machine_id: str,
    org_id: int | None = None,
    label: str | None = None,
    os_name: str | None = None,
    max_sessions: int = 4,
    credential_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    actor: str = "local",
) -> dict[str, Any]:
    """Register or re-enrol a machine running the thin Brains daemon."""
    cleaned_id = (machine_id or "").strip()
    if not cleaned_id:
        raise ValueError("machine_id is required")
    if max_sessions < 1 or max_sessions > 64:
        raise ValueError("max_sessions must be between 1 and 64")

    init_db()
    with SessionLocal() as session:
        resolved_org = org_id
        if resolved_org is None:
            org = session.query(Org).order_by(Org.id.asc()).first()
            if org is None:
                raise ValueError("no org exists in store")
            resolved_org = org.id
        now = utc_now()
        row = session.get(EnrolledMachine, cleaned_id)
        if row is None:
            row = EnrolledMachine(
                machine_id=cleaned_id,
                org_id=resolved_org,
                label=label or cleaned_id,
                os=os_name or platform.system().lower(),
                max_sessions=max_sessions,
                status="online",
                credential_id=credential_id,
                last_heartbeat_at=now,
                enrolled_at=now,
                metadata_json=json.dumps(metadata or {}, sort_keys=True),
            )
            session.add(row)
        else:
            row.label = label or row.label
            row.os = os_name or row.os
            row.max_sessions = max_sessions
            row.status = "online"
            row.credential_id = credential_id or row.credential_id
            row.last_heartbeat_at = now
            if metadata is not None:
                row.metadata_json = json.dumps(metadata, sort_keys=True)
        audit.append_in_session(
            session,
            actor=actor,
            action="machine.enrolled",
            payload={
                "machine_id": cleaned_id,
                "org_id": resolved_org,
                "max_sessions": max_sessions,
            },
        )
        session.commit()
        session.refresh(row)
        return _machine_to_dict(row, active_sessions=_count_attached_active(session, cleaned_id))


def _count_attached_active(session, machine_id: str) -> int:
    return (
        session.query(SessionTurnState)
        .join(AgentSession, AgentSession.id == SessionTurnState.session_id)
        .filter(
            SessionTurnState.machine_id == machine_id,
            AgentSession.ended_at.is_(None),
        )
        .count()
    )


def heartbeat_machine(
    machine_id: str,
    *,
    status: str = "online",
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    init_db()
    with SessionLocal() as session:
        row = session.get(EnrolledMachine, machine_id)
        if row is None:
            raise ValueError(f"unknown enrolled machine: {machine_id}")
        row.status = status
        row.last_heartbeat_at = utc_now()
        if metadata is not None:
            row.metadata_json = json.dumps(metadata, sort_keys=True)
        session.commit()
        session.refresh(row)
        return _machine_to_dict(row, active_sessions=_count_attached_active(session, machine_id))


def list_machines(*, org_id: int | None = None) -> list[dict[str, Any]]:
    init_db()
    with SessionLocal() as session:
        query = session.query(EnrolledMachine)
        if org_id is not None:
            query = query.filter(EnrolledMachine.org_id == org_id)
        rows = query.order_by(EnrolledMachine.machine_id.asc()).all()
        return [
            _machine_to_dict(r, active_sessions=_count_attached_active(session, r.machine_id))
            for r in rows
        ]


def attach_session_to_machine(
    *,
    machine_id: str,
    session_id: str,
    request_code: str | None = None,
    workspace_path: str | None = None,
    isolate_worktree: bool = False,
    actor: str = "local",
) -> dict[str, Any]:
    """Attach an active session to an enrolled machine, enforcing bounded capacity."""
    init_db()
    with SessionLocal() as session:
        machine = session.get(EnrolledMachine, machine_id)
        if machine is None:
            raise ValueError(f"unknown enrolled machine: {machine_id}")
        agent_sess = session.get(AgentSession, session_id)
        if agent_sess is None:
            raise ValueError(f"unknown session: {session_id}")
        if agent_sess.ended_at is not None:
            raise ValueError(f"session {session_id} has already ended")

        existing = session.get(SessionTurnState, session_id)
        active_count = _count_attached_active(session, machine_id)
        if (existing is None or existing.machine_id != machine_id) and (
            active_count >= machine.max_sessions
        ):
            raise MachineCapacityError(
                f"CAPACITY_EXCEEDED: machine {machine_id} already has "
                f"{active_count}/{machine.max_sessions} attached active sessions"
            )

        wt_path: str | None = None
        if isolate_worktree and workspace_path:
            wt_code = request_code or f"sess-{session_id}"
            wt = create_worktree(workspace_path, wt_code)
            wt_path = str(wt["worktree_path"])

        now = utc_now()
        if existing is None:
            state = SessionTurnState(
                session_id=session_id,
                machine_id=machine_id,
                request_code=request_code,
                worktree_path=wt_path,
                active_turn_id=None,
                updated_at=now,
            )
            session.add(state)
        else:
            existing.machine_id = machine_id
            if request_code is not None:
                existing.request_code = request_code
            if wt_path is not None:
                existing.worktree_path = wt_path
            existing.updated_at = now
            state = existing

        agent_sess.machine_id = machine_id
        audit.append_in_session(
            session,
            actor=actor,
            action="machine.session_attached",
            payload={
                "machine_id": machine_id,
                "session_id": session_id,
                "request_code": request_code,
                "worktree_path": state.worktree_path,
            },
            workspace_id=agent_sess.workspace_id,
        )
        session.commit()
        result = {
            "machine_id": machine_id,
            "session_id": session_id,
            "request_code": state.request_code,
            "worktree_path": state.worktree_path,
            "active_turn_id": state.active_turn_id,
            "active_sessions": _count_attached_active(session, machine_id),
            "max_sessions": machine.max_sessions,
        }

    if request_code:
        wt_val = result["worktree_path"]
        claim_request(
            request_code,
            session_id=session_id,
            machine_id=machine_id,
            worktree_path=str(wt_val) if wt_val is not None else None,
            actor=actor,
        )
    return result


def set_session_turn(session_id: str, turn_id: str | None) -> dict[str, Any]:
    """Record whether a session currently has an active in-flight turn."""
    init_db()
    with SessionLocal() as session:
        agent_sess = session.get(AgentSession, session_id)
        if agent_sess is None:
            raise ValueError(f"unknown session: {session_id}")
        now = utc_now()
        state = session.get(SessionTurnState, session_id)
        if state is None:
            state = SessionTurnState(
                session_id=session_id,
                active_turn_id=turn_id,
                updated_at=now,
            )
            session.add(state)
        else:
            state.active_turn_id = turn_id
            state.updated_at = now
        session.commit()
        return {
            "session_id": session_id,
            "active_turn_id": state.active_turn_id,
            "updated_at": now.isoformat(),
        }


def close_session_guarded(
    session_id: str,
    *,
    summary: str = "",
    cleanup_task_worktree: bool = False,
    workspace_path: str | None = None,
    actor: str = "local",
) -> dict[str, Any]:
    """Close a session ONLY when no active turn or pending approval would be killed.

    Raises :class:`SessionTeardownBlockedError` with a named reason code
    (``ACTIVE_TURN_IN_PROGRESS`` or ``PENDING_APPROVAL``) when unsafe.
    """
    init_db()
    with SessionLocal() as session:
        agent_sess = session.get(AgentSession, session_id)
        if agent_sess is None:
            raise ValueError(f"unknown session: {session_id}")

        turn_state = session.get(SessionTurnState, session_id)
        if turn_state is not None and turn_state.active_turn_id:
            raise SessionTeardownBlockedError(
                "ACTIVE_TURN_IN_PROGRESS",
                f"refusing to close session {session_id}: active turn {turn_state.active_turn_id!r} is still in progress",
                details={"session_id": session_id, "active_turn_id": turn_state.active_turn_id},
            )

        open_asks = (
            session.query(ApprovalRequest.code)
            .filter(
                ApprovalRequest.session_id == session_id,
                ApprovalRequest.status == "open",
            )
            .all()
        )
        if open_asks:
            codes = [c for (c,) in open_asks]
            raise SessionTeardownBlockedError(
                "PENDING_APPROVAL",
                f"refusing to close session {session_id}: pending approval(s) {', '.join(codes)} awaiting decision",
                details={"session_id": session_id, "pending_asks": codes},
            )

        worktree_code = turn_state.request_code if turn_state else None
        worktree_path = turn_state.worktree_path if turn_state else None

    ended = end_session(session_id, summary=summary or "closed via guarded teardown")
    cleaned_worktree = None
    if cleanup_task_worktree and worktree_path and workspace_path:
        cleaned_worktree = cleanup_worktree(
            workspace_path, worktree_code or f"sess-{session_id}", force=True
        )
    return {
        "session_id": session_id,
        "status": "closed",
        "ended": ended,
        "worktree_cleaned": cleaned_worktree,
    }
