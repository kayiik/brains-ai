"""Idempotent incoming work requests (M4 / #2, #18).

External systems (Windmill flows, founder agents, GitHub webhooks) submit a
request — a task, question, or review — using a scoped ``requests:create``
credential, track status using ``requests:read``, and receive an
evidence-bearing result once a session completes it.

Idempotency contract:
* Repeating ``(org_id, idempotency_key)`` with an identical canonical payload
  returns the existing request (``idempotent_replay=True``).
* Repeating ``(org_id, idempotency_key)`` with a DIFFERENT payload raises
  :class:`IdempotencyConflictError` (HTTP 409) and never returns a mismatched
  request.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
from typing import Any

from brains import audit
from brains.control.common import insert_coded_row_in_session, utc_now
from brains.control.sessions import register_workspace
from brains.control.worktrees import create_worktree
from brains.storage.db import SessionLocal
from brains.storage.migrations import init_db
from brains.storage.models import IncomingRequest, Org

VALID_KINDS = frozenset({"task", "question", "review"})
VALID_STATUSES = frozenset({"pending", "claimed", "running", "completed", "failed", "cancelled"})
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})


class IdempotencyConflictError(ValueError):
    """Raised when an idempotency key is reused with a different request payload (HTTP 409)."""


class RequestStateError(ValueError):
    """Raised on an invalid incoming-request lifecycle transition (HTTP 409)."""


def canonical_request_sha256(
    *,
    kind: str,
    title: str,
    body: str,
    workspace_path: str | None,
    source: str | None,
    metadata: dict[str, Any] | None,
) -> str:
    canonical = json.dumps(
        {
            "kind": kind.strip(),
            "title": title.strip(),
            "body": body,
            "workspace_path": workspace_path.strip() if workspace_path else None,
            "source": source.strip() if source else None,
            "metadata": metadata or {},
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _next_request_code(session) -> str:
    rows = session.query(IncomingRequest.code).all()
    hi = 0
    for (code,) in rows:
        if code and code.startswith("REQ-"):
            with contextlib.suppress(ValueError):
                hi = max(hi, int(code.split("-", 1)[1]))
    return f"REQ-{hi + 1:04d}"


def _row_to_dict(row: IncomingRequest, *, idempotent_replay: bool = False) -> dict[str, Any]:
    evidence = json.loads(row.evidence_json) if row.evidence_json else None
    metadata = json.loads(row.metadata_json) if row.metadata_json else {}
    return {
        "code": row.code,
        "org_id": row.org_id,
        "workspace_id": row.workspace_id,
        "idempotency_key": row.idempotency_key,
        "payload_sha256": row.payload_sha256,
        "kind": row.kind,
        "title": row.title,
        "body": row.body,
        "status": row.status,
        "source": row.source,
        "session_id": row.session_id,
        "machine_id": row.machine_id,
        "worktree_path": row.worktree_path,
        "result_summary": row.result_summary,
        "evidence": evidence,
        "metadata": metadata,
        "created_by": row.created_by,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "completed_at": row.completed_at.isoformat() if row.completed_at else None,
        "idempotent_replay": idempotent_replay,
    }


def create_request(
    *,
    org_id: int | None = None,
    title: str,
    body: str = "",
    kind: str = "task",
    workspace_path: str | None = None,
    source: str | None = None,
    idempotency_key: str | None = None,
    metadata: dict[str, Any] | None = None,
    isolate_worktree: bool = False,
    created_by: str = "local",
) -> dict[str, Any]:
    """Create an incoming request idempotently with canonical payload hashing."""
    cleaned_kind = (kind or "task").strip().lower()
    if cleaned_kind not in VALID_KINDS:
        raise ValueError(f"kind must be one of {sorted(VALID_KINDS)}")
    cleaned_title = (title or "").strip()
    if not cleaned_title:
        raise ValueError("title is required")
    idem = (
        idempotency_key.strip()
        if isinstance(idempotency_key, str) and idempotency_key.strip()
        else None
    )
    payload_sha = canonical_request_sha256(
        kind=cleaned_kind,
        title=cleaned_title,
        body=body or "",
        workspace_path=workspace_path,
        source=source,
        metadata=metadata,
    )

    init_db()
    workspace_id: int | None = None
    resolved_org_id = org_id
    if workspace_path:
        ws = register_workspace(workspace_path)
        workspace_id = ws.id
        if resolved_org_id is None:
            resolved_org_id = ws.org_id
    with SessionLocal() as session:
        if resolved_org_id is None:
            default_org = session.query(Org).order_by(Org.id.asc()).first()
            if default_org is None:
                raise ValueError("no org exists in store")
            resolved_org_id = default_org.id

        if idem is not None:
            existing = (
                session.query(IncomingRequest)
                .filter(
                    IncomingRequest.org_id == resolved_org_id,
                    IncomingRequest.idempotency_key == idem,
                )
                .one_or_none()
            )
            if existing is not None:
                if existing.payload_sha256 != payload_sha:
                    raise IdempotencyConflictError(
                        f"IDEMPOTENCY_CONFLICT: idempotency_key {idem!r} was already used with a different payload"
                    )
                return _row_to_dict(existing, idempotent_replay=True)

        now = utc_now()
        row = insert_coded_row_in_session(
            session,
            lambda: _next_request_code(session),
            lambda code: IncomingRequest(
                code=code,
                org_id=resolved_org_id,
                workspace_id=workspace_id,
                idempotency_key=idem,
                payload_sha256=payload_sha,
                kind=cleaned_kind,
                title=cleaned_title,
                body=body or "",
                status="pending",
                source=source.strip() if source else None,
                metadata_json=json.dumps(metadata or {}, sort_keys=True),
                created_by=created_by,
                created_at=now,
                updated_at=now,
            ),
        )
        if isolate_worktree and workspace_path:
            wt = create_worktree(workspace_path, row.code)
            row.worktree_path = str(wt["worktree_path"])

        audit.append_in_session(
            session,
            actor=created_by,
            action="incoming_request.created",
            payload={
                "code": row.code,
                "org_id": resolved_org_id,
                "kind": cleaned_kind,
                "payload_sha256": payload_sha,
                "idempotency_key": idem,
                "worktree_path": row.worktree_path,
            },
            workspace_id=workspace_id,
        )
        session.commit()
        session.refresh(row)
        return _row_to_dict(row, idempotent_replay=False)


def get_request(code: str) -> dict[str, Any] | None:
    init_db()
    with SessionLocal() as session:
        row = session.query(IncomingRequest).filter(IncomingRequest.code == code).one_or_none()
        if row is None:
            return None
        return _row_to_dict(row)


def list_requests(
    *,
    org_id: int | None = None,
    status: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    init_db()
    with SessionLocal() as session:
        query = session.query(IncomingRequest)
        if org_id is not None:
            query = query.filter(IncomingRequest.org_id == org_id)
        if status is not None:
            query = query.filter(IncomingRequest.status == status)
        rows = (
            query.order_by(IncomingRequest.created_at.desc(), IncomingRequest.id.desc())
            .limit(max(1, min(limit, 500)))
            .all()
        )
        return [_row_to_dict(r) for r in rows]


def claim_request(
    code: str,
    *,
    session_id: str,
    machine_id: str | None = None,
    worktree_path: str | None = None,
    actor: str = "local",
) -> dict[str, Any]:
    init_db()
    with SessionLocal() as session:
        row = session.query(IncomingRequest).filter(IncomingRequest.code == code).one_or_none()
        if row is None:
            raise ValueError(f"unknown request: {code}")
        if row.status in TERMINAL_STATUSES:
            raise RequestStateError(f"request {code} is already terminal ({row.status})")
        if row.status in {"claimed", "running"} and row.session_id and row.session_id != session_id:
            raise RequestStateError(
                f"request {code} is already claimed by session {row.session_id}"
            )
        row.status = "running"
        row.session_id = session_id
        if machine_id:
            row.machine_id = machine_id
        if worktree_path:
            row.worktree_path = worktree_path
        row.updated_at = utc_now()
        audit.append_in_session(
            session,
            actor=actor,
            action="incoming_request.claimed",
            payload={"code": code, "session_id": session_id, "machine_id": row.machine_id},
            workspace_id=row.workspace_id,
        )
        session.commit()
        session.refresh(row)
        return _row_to_dict(row)


def complete_request(
    code: str,
    *,
    status: str = "completed",
    result_summary: str,
    evidence: dict[str, Any] | None = None,
    actor: str = "local",
) -> dict[str, Any]:
    if status not in TERMINAL_STATUSES:
        raise ValueError(f"terminal status must be one of {sorted(TERMINAL_STATUSES)}")
    if status == "completed" and (not evidence or not isinstance(evidence, dict)):
        raise ValueError("completed requests must include a non-empty evidence dictionary")
    init_db()
    with SessionLocal() as session:
        row = session.query(IncomingRequest).filter(IncomingRequest.code == code).one_or_none()
        if row is None:
            raise ValueError(f"unknown request: {code}")
        if row.status in TERMINAL_STATUSES:
            raise RequestStateError(f"request {code} is already terminal ({row.status})")
        now = utc_now()
        row.status = status
        row.result_summary = result_summary
        row.evidence_json = json.dumps(evidence or {}, sort_keys=True)
        row.updated_at = now
        row.completed_at = now
        audit.append_in_session(
            session,
            actor=actor,
            action=f"incoming_request.{status}",
            payload={
                "code": code,
                "status": status,
                "evidence_keys": sorted((evidence or {}).keys()),
            },
            workspace_id=row.workspace_id,
        )
        session.commit()
        session.refresh(row)
        return _row_to_dict(row)
