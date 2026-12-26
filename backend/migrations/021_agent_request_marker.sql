-- SSE observers read all historical update stamps on each structural check.
-- Keep these small columns together and leave frozen request payloads in place.
CREATE INDEX IF NOT EXISTS idx_agent_request_marker
ON agent_requests(conversation_id, id, updated_at);
