ALTER TABLE agent_runs
    ADD COLUMN IF NOT EXISTS stop_reason  TEXT,
    ADD COLUMN IF NOT EXISTS flagged      TEXT,
    ADD COLUMN IF NOT EXISTS resumed_from INT,
    ADD COLUMN IF NOT EXISTS scenario     TEXT,
    ADD COLUMN IF NOT EXISTS seed         INT,
    ADD COLUMN IF NOT EXISTS model        TEXT;

ALTER TABLE agent_messages ADD COLUMN IF NOT EXISTS run_id INT;

CREATE TABLE IF NOT EXISTS agent_spans (
    id                BIGSERIAL PRIMARY KEY,
    run_id            INT NOT NULL,
    parent_id         BIGINT,
    kind              TEXT NOT NULL,
    name              TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'ok',
    started_at        TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    duration_ms       INT,
    prompt_tokens     INT,
    completion_tokens INT,
    attributes        JSONB NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS agent_spans_run ON agent_spans (run_id, id);

CREATE TABLE IF NOT EXISTS agent_approvals (
    id              SERIAL PRIMARY KEY,
    run_id          INT NOT NULL,
    conversation_id TEXT NOT NULL,
    tool            TEXT NOT NULL,
    arguments       JSONB NOT NULL DEFAULT '{}',
    status          TEXT NOT NULL DEFAULT 'pending',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    decided_at      TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS agent_outbox (
    id              SERIAL PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    robot_id        TEXT,
    content         TEXT NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    delivered_at    TIMESTAMPTZ
);

CREATE OR REPLACE TRIGGER agent_approvals_changes AFTER INSERT OR UPDATE ON agent_approvals
    FOR EACH ROW EXECUTE FUNCTION record_change('conversation_id');
