-- Migration 158: incoming_requests, enrolled_machines, and session_turn_states (M4 / #18).

CREATE TABLE IF NOT EXISTS incoming_requests (
    id SERIAL PRIMARY KEY,
    code VARCHAR(32) NOT NULL UNIQUE,
    org_id INTEGER NOT NULL REFERENCES orgs(id),
    workspace_id INTEGER REFERENCES workspaces(id),
    idempotency_key VARCHAR(128),
    payload_sha256 VARCHAR(64) NOT NULL,
    kind VARCHAR(32) NOT NULL DEFAULT 'task',
    title VARCHAR(256) NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    status VARCHAR(32) NOT NULL DEFAULT 'pending',
    source VARCHAR(128),
    session_id VARCHAR(32) REFERENCES agent_sessions(id),
    machine_id VARCHAR(64),
    worktree_path VARCHAR(1024),
    result_summary TEXT,
    evidence_json TEXT,
    metadata_json TEXT,
    created_by VARCHAR(128) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    completed_at TIMESTAMPTZ
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_incoming_requests_org_idem
    ON incoming_requests (org_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS ix_incoming_requests_org_status
    ON incoming_requests (org_id, status);

CREATE TABLE IF NOT EXISTS enrolled_machines (
    machine_id VARCHAR(64) PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id),
    label VARCHAR(128),
    os VARCHAR(32),
    max_sessions INTEGER NOT NULL DEFAULT 4,
    status VARCHAR(16) NOT NULL DEFAULT 'online',
    credential_id VARCHAR(64),
    last_heartbeat_at TIMESTAMPTZ NOT NULL,
    enrolled_at TIMESTAMPTZ NOT NULL,
    metadata_json TEXT
);

CREATE INDEX IF NOT EXISTS ix_enrolled_machines_org
    ON enrolled_machines (org_id, status);

CREATE TABLE IF NOT EXISTS session_turn_states (
    session_id VARCHAR(32) PRIMARY KEY REFERENCES agent_sessions(id),
    machine_id VARCHAR(64) REFERENCES enrolled_machines(machine_id),
    request_code VARCHAR(32),
    worktree_path VARCHAR(1024),
    active_turn_id VARCHAR(128),
    updated_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_session_turn_states_machine
    ON session_turn_states (machine_id);
