-- The mutable receipt columns follow the potentially very large history field
-- in agent_requests. Keep those columns together for snapshot reads. Do not
-- duplicate prompts, frozen inputs or transcripts in the index.
CREATE INDEX IF NOT EXISTS idx_agent_request_snapshot
ON agent_requests(conversation_id, id, state, stop_requested, upstream_outcome, updated_at, usage, error);
