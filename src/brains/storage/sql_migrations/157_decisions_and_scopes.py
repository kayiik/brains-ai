"""Scoped credentials, Decision Record fields, and policy-before-prompt rules."""

from __future__ import annotations

import sqlite3


def _add_column_if_missing(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    cols = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
    if column not in cols:
        conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {definition}')


def upgrade(conn: sqlite3.Connection) -> None:
    _add_column_if_missing(conn, "api_credentials", "scopes_json", "TEXT")
    _add_column_if_missing(conn, "api_credentials", "session_id", "VARCHAR(32)")

    _add_column_if_missing(conn, "approval_requests", "options_json", "TEXT")
    _add_column_if_missing(conn, "approval_requests", "payload_sha256", "VARCHAR(64)")
    _add_column_if_missing(conn, "approval_requests", "expires_at", "DATETIME")
    _add_column_if_missing(conn, "approval_requests", "reuse_key", "VARCHAR(64)")
    _add_column_if_missing(conn, "approval_requests", "policy_rule_id", "INTEGER")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_approval_requests_payload_sha256 "
        "ON approval_requests (payload_sha256)"
    )

    _add_column_if_missing(conn, "approval_decisions", "payload_sha256", "VARCHAR(64)")
    _add_column_if_missing(conn, "approval_decisions", "receipt_sha256", "VARCHAR(64)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS decision_policies (
            id INTEGER NOT NULL PRIMARY KEY,
            org_id INTEGER NOT NULL REFERENCES orgs(id),
            workspace_id INTEGER REFERENCES workspaces(id),
            tool_name VARCHAR(128) NOT NULL,
            action_pattern VARCHAR(256) NOT NULL DEFAULT '*',
            decision VARCHAR(24) NOT NULL,
            reason TEXT NOT NULL,
            enabled BOOLEAN NOT NULL DEFAULT 1,
            created_by_operator_id INTEGER REFERENCES operators(id),
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            CONSTRAINT ck_decision_policies_decision CHECK (
                decision IN ('auto_approve', 'deny', 'escalate')
            )
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_decision_policies_org_tool "
        "ON decision_policies (org_id, tool_name)"
    )
