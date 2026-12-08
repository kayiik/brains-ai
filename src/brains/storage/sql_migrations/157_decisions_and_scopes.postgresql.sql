-- Retained compatibility only; SQLite remains the supported local store.
ALTER TABLE api_credentials
    ADD COLUMN IF NOT EXISTS scopes_json TEXT,
    ADD COLUMN IF NOT EXISTS session_id VARCHAR(32);

CREATE TABLE IF NOT EXISTS decision_envelopes (
    approval_request_id INTEGER NOT NULL PRIMARY KEY REFERENCES approval_requests(id),
    options_json TEXT,
    payload_sha256 VARCHAR(64),
    expires_at TIMESTAMP WITH TIME ZONE,
    reuse_key VARCHAR(64),
    policy_rule_id INTEGER
);

CREATE INDEX IF NOT EXISTS ix_decision_envelopes_payload_sha256
    ON decision_envelopes (payload_sha256);

CREATE TABLE IF NOT EXISTS decision_receipts (
    approval_decision_id INTEGER NOT NULL PRIMARY KEY REFERENCES approval_decisions(id),
    payload_sha256 VARCHAR(64),
    receipt_sha256 VARCHAR(64)
);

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
