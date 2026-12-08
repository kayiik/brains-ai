-- Retained compatibility only; SQLite remains the supported local store.
ALTER TABLE api_credentials
    ADD COLUMN IF NOT EXISTS scopes_json TEXT,
    ADD COLUMN IF NOT EXISTS session_id VARCHAR(32);

ALTER TABLE approval_requests
    ADD COLUMN IF NOT EXISTS options_json TEXT,
    ADD COLUMN IF NOT EXISTS payload_sha256 VARCHAR(64),
    ADD COLUMN IF NOT EXISTS expires_at TIMESTAMP WITH TIME ZONE,
    ADD COLUMN IF NOT EXISTS reuse_key VARCHAR(64),
    ADD COLUMN IF NOT EXISTS policy_rule_id INTEGER;

CREATE INDEX IF NOT EXISTS ix_approval_requests_payload_sha256
    ON approval_requests (payload_sha256);

ALTER TABLE approval_decisions
    ADD COLUMN IF NOT EXISTS payload_sha256 VARCHAR(64),
    ADD COLUMN IF NOT EXISTS receipt_sha256 VARCHAR(64);

CREATE TABLE IF NOT EXISTS decision_policies (
    id SERIAL PRIMARY KEY,
    org_id INTEGER NOT NULL REFERENCES orgs(id),
    workspace_id INTEGER REFERENCES workspaces(id),
    tool_name VARCHAR(128) NOT NULL,
    action_pattern VARCHAR(256) NOT NULL DEFAULT '*',
    decision VARCHAR(24) NOT NULL,
    reason TEXT NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    created_by_operator_id INTEGER REFERENCES operators(id),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    CONSTRAINT ck_decision_policies_decision CHECK (
        decision IN ('auto_approve', 'deny', 'escalate')
    )
);

CREATE INDEX IF NOT EXISTS ix_decision_policies_org_tool
    ON decision_policies (org_id, tool_name);
