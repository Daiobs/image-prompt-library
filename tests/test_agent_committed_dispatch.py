"""A lost presentation read cannot strand an already accepted request."""
import sqlite3

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.main import create_app
from backend.services import agent_execution
from backend.services.agent_repository import AgentRepository
from test_agent_image_selection import body, repo
from test_agent_recipe_execution import mock_provider, prepare


@pytest.mark.parametrize("recipe", [False, True])
def test_committed_work_is_scheduled_once_before_fallible_receipt(repo, monkeypatch, recipe):
    if recipe:
        payload, _ = prepare(repo)
        endpoint, reader = "prompt-executions", "prompt_execution_receipt"
        calls = mock_provider(monkeypatch)
    else:
        payload = body(repo, images=False).model_dump(mode="json")
        endpoint, reader = "rounds", "snapshot"
        calls = []

        def reply(request):
            calls.append((request.url.path, request.method))
            return httpx.Response(200, json={"status": "completed", "output": [{
                "type": "message", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": "Synthetic answer"}]}]})

        monkeypatch.setattr(httpx, "HTTPTransport", lambda **kw: httpx.MockTransport(reply))
    rid = payload["requestId"]
    url = f"/api/agent/conversations/conversation/{endpoint}"
    scheduled = []

    def schedule(library, request_id):
        assert library == repo.library and repo.request(request_id)["state"] == "queued"
        scheduled.append(request_id)

    def lost_read(*args, **kwargs):
        assert repo.request(rid)["upstream_outcome"] == "not_sent"
        raise sqlite3.OperationalError("synthetic receipt read failed")

    monkeypatch.setattr("backend.routers.agent.schedule_request", schedule)
    client = TestClient(create_app(repo.library))
    try:
        with monkeypatch.context() as fault:
            fault.setattr(AgentRepository, reader, lost_read)
            with pytest.raises(sqlite3.OperationalError, match="synthetic receipt"):
                client.post(url, json=payload)
        assert scheduled == [rid]
        assert client.post(url, json=payload).status_code == 200
        assert client.get(f"/api/agent/requests/{rid}").status_code == 200
        assert scheduled == [rid] and calls == []
        agent_execution.run_request(repo.library, scheduled[0])
        assert client.post(url, json=payload).status_code == 200
        assert repo.request(rid)["state"] == "completed"
        assert scheduled == [rid]
        assert [path for path, _ in calls] == ["/v1/images/edits" if recipe else "/v1/responses"]
    finally:
        client.close()
