CREATE TABLE IF NOT EXISTS agent_run_traces (
    owner TEXT NOT NULL,
    thread_id TEXT NOT NULL REFERENCES chat_conversations(thread_id) ON DELETE CASCADE,
    run_id TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    document JSONB NOT NULL,
    PRIMARY KEY (owner, thread_id, run_id)
);
CREATE INDEX IF NOT EXISTS agent_run_traces_recent
    ON agent_run_traces(owner, thread_id, created_at DESC);
