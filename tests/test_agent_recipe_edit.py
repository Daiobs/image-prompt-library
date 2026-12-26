"""An edited confirmed recipe is a new chat turn, never a new direct execution."""
import json
from threading import Event

import pytest
from fastapi.testclient import TestClient

from backend.agent_schemas import AgentPromptExecutionCreate, AgentTaskContextPatch
from backend.db import connect
from backend.main import create_app
from backend.services import agent_execution as execution
from backend.services.agent_repository import encoded
from backend.services.generation_queue import drain_generation_jobs, open_generation_queue
from test_agent_branch_submission import chain
from test_agent_context_correctness import capture_request, pixels
from test_agent_image_selection import body, repo, set_mode
from test_agent_recipe_execution import mock_provider
from test_agent_workspaces import image_bytes


def recipe_with_parents(repo, monkeypatch, *, native=False):
    if native:
        set_mode(repo, 'native')
    rows = chain(repo, 2)
    parent = rows[-1]
    refs = [repo.store_asset(image_bytes(color), None)['source'] for color in ('red', 'blue')]
    selected = repo.patch_task_context('conversation', AgentTaskContextPatch(
        expectedRevision=repo.snapshot('conversation')['revision'], branchRoundId=parent['id'],
        taskRevision=parent['taskContext']['revision'], operations=[
            {'op': 'set_prompt', 'kind': 'selected', 'text': parent['prompt'],
             'source': {'kind': 'user', 'roundId': parent['id'], 'messageId': parent['userMessageId']}},
            {'op': 'set_target', 'ref': refs[0]},
            {'op': 'set_auxiliaries', 'auxiliaries': [{'ref': refs[1], 'role': 'lighting'}]},
        ]))
    task = selected['taskContext']
    calls = mock_provider(monkeypatch, native=native)
    repo.create_prompt_execution('conversation', AgentPromptExecutionCreate(
        requestId='direct', expectedRevision=selected['revision'], branchRoundId=parent['id'],
        taskId=task['taskId'], taskRevision=task['revision'], promptVersionId=task['selectedPromptVersionId'],
        configRevision=repo.config()['revision'], confirmed=True, params={'size': '1024x1024'}))
    execution.run_request(repo.library, 'direct')
    direct = repo.request('direct')
    assert direct['state'] == 'completed' and direct['history'] == []
    assert [path for path, _ in calls] == ['/v1/responses' if native else '/v1/images/edits']
    assert direct['usage']['responseStepsStarted'] == 0
    scheduled = []
    monkeypatch.setattr('backend.routers.agent.schedule_request', lambda library, rid: scheduled.append(rid))
    payload = dict(body(repo, 'edit', images=False).model_dump(mode='json'), origin='edit', refs=refs,
                   parentRoundId=parent['id'], derivedFromRoundId=direct['round_id'],
                   taskRevision=direct['round']['taskContext']['revision'], prompt='  Edited lighting\nKeep subject  ')
    return rows, payload, calls, scheduled


def submit(repo, payload):
    client = TestClient(create_app(repo.library), base_url='http://127.0.0.1:8767')
    try:
        return client.post('/api/agent/conversations/conversation/rounds', json=payload)
    finally:
        client.close()


@pytest.mark.parametrize('usage_after_edit', [False, True])
def test_late_native_usage_updates_observers_without_invalidating_next_edit(repo, monkeypatch, usage_after_edit):
    from backend.services.agent_repository import AgentRepository
    delayed = []
    received = Event()
    original = AgentRepository.record_response_details

    def hold_last(self, request_id, step, payload=None, **kwargs):
        if request_id == 'direct' and payload and kwargs.get('native_job_id'):
            delayed.append((step, payload, kwargs))
            received.set()
            return
        return original(self, request_id, step, payload, **kwargs)

    monkeypatch.setattr(AgentRepository, 'record_response_details', hold_last)
    _, payload, calls, scheduled = recipe_with_parents(repo, monkeypatch, native=True)
    assert received.wait(5) and len(delayed) == 1
    direct = repo.request('direct')
    if usage_after_edit:
        accepted = submit(repo, payload)
        assert accepted.status_code == 202, accepted.text
        assert repo.request('direct') == direct
        edited = repo.request('edit')
    before = repo.progress_token('direct')
    step, response, kwargs = delayed[0]
    original(repo, 'direct', step, response, **kwargs)
    assert repo.progress_token('direct') != before
    observed = repo.request('direct')
    assert observed['round']['responseDetails']['steps'][0]['responseId'] == 'native-response'
    assert observed['updated_at'] > direct['updated_at']
    assert observed == {**direct, 'updated_at': observed['updated_at'], 'round': {
        **direct['round'], 'responseDetails': observed['round']['responseDetails']}}
    if usage_after_edit:
        assert repo.request('edit') == edited
    else:
        accepted = submit(repo, payload)
        assert accepted.status_code == 202, accepted.text
    assert submit(repo, payload).status_code == 200
    assert repo.request('direct') == observed
    assert len(calls) == 1 and scheduled == ['edit']


def remove_compact_binding(repo):
    # Simulate the earlier format, which stored only the execution kind,
    # request parent, recipe and independent job receipts.
    with connect(repo.library) as conn:
        conn.execute("UPDATE agent_requests SET frozen=json_remove(frozen, '$._recipeBranch') WHERE id='direct'")


@pytest.mark.parametrize('legacy', [True, False])
@pytest.mark.parametrize('native', [True, False])
def test_edit_confirmed_recipe_forks_chat_with_original_ancestors_and_no_inherited_permission(repo, monkeypatch, legacy, native):
    rows, payload, calls, scheduled = recipe_with_parents(repo, monkeypatch, native=native)
    # The image is published before the worker's final usage receipt. Take
    # the immutable comparison baseline after that writer has finished.
    drain_generation_jobs(repo.library)
    open_generation_queue(repo.library)
    if legacy:
        remove_compact_binding(repo)
    direct = repo.request('direct')
    if native:
        assert direct['round']['responseDetails']['steps'][0]['responseId'] == 'native-response'
    response = submit(repo, payload)
    assert response.status_code == 202, response.text
    assert submit(repo, payload).status_code == 200
    assert scheduled == ['edit']
    request = repo.request('edit')
    assert request['body']['prompt'] == payload['prompt']
    assert not request['body']['authorization']['allowImageGeneration']
    assert '_executionKind' not in request['frozen'] and 'directRecipe' not in request['round']
    assert [r['id'] for r in request['history']] == [r['id'] for r in rows]
    assert request['round']['inputImageIds'] == direct['round']['inputImageIds']
    task = request['round']['taskContext']
    assert task['target']['assetId'] == payload['refs'][0]['uploadId']
    assert task['auxiliaries'][0]['role'] == 'lighting'
    assert not task['executedPromptVersionId']
    wire = encoded(execution.build_input(repo, request, execution.refs_for_request(repo, request)))
    for aid in direct['round']['inputImageIds']:
        assert repo.data_url(aid) in wire
    assert direct['round']['outputTaskIds'][0] not in wire
    assert len(calls) == 1 and repo.request('direct') == direct


@pytest.mark.parametrize('legacy', [True, False])
def test_older_recipe_omits_following_chat_and_later_retry_slots(repo, monkeypatch, legacy):
    from backend.schemas import GenerationJobCreate
    from test_agent_editing_task import turn, done

    rows, payload, calls, scheduled = recipe_with_parents(repo, monkeypatch)
    if legacy:
        remove_compact_binding(repo)
    future = turn(repo, 'future', 'Later message', parent=payload['derivedFromRoundId'])
    done(repo, 'future')
    # _rounds projects image retries dynamically, even onto historical rows.
    repo.jobs.create_job(GenerationJobCreate(model='gpt-image-agent', provider='openai_compatible',
        prompt_text='Later attempt', parameters={'compatible_profile_id': 'image_a'}),
        metadata={'agentRetry': {'conversationId': 'conversation', 'roundId': rows[0]['id']}})
    latest = repo.snapshot('conversation')
    assert latest['conversation']['activeRoundId'] == future['round_id']
    assert latest['conversation']['rounds'][0]['retryTaskIds']
    payload['expectedRevision'] = latest['revision']
    response = submit(repo, payload)
    assert response.status_code == 202, response.text
    history = repo.request('edit')['history']
    assert [r['id'] for r in history] == [r['id'] for r in rows]
    assert not history[0]['retryTaskIds'] and 'Later message' not in encoded(history)
    assert scheduled == ['edit'] and len(calls) == 1


@pytest.mark.parametrize('legacy', [True, False])
def test_deleted_ancestor_cannot_be_reparented_into_recipe_edit(repo, monkeypatch, legacy):
    rows, payload, calls, scheduled = recipe_with_parents(repo, monkeypatch)
    if legacy:
        remove_compact_binding(repo)
    snapshot = repo.delete('conversation', rows[0]['id'])
    payload['expectedRevision'] = snapshot['revision']
    assert payload['parentRoundId'] == rows[1]['id']
    response = submit(repo, payload)
    assert response.status_code == 400
    assert response.json()['detail']['code'] == 'invalid_reference'
    assert not scheduled and len(calls) == 1


@pytest.mark.parametrize('fault', ['source', 'binding', 'bytes', 'scope', 'omitted', 'regenerate'])
def test_recipe_edit_never_substitutes_damaged_images_or_unproven_sources(repo, monkeypatch, fault):
    rows, payload, calls, scheduled = recipe_with_parents(repo, monkeypatch)
    if fault == 'source':
        remove_compact_binding(repo)
        with connect(repo.library) as conn:
            data = json.loads(conn.execute('SELECT data FROM agent_rounds WHERE id=?', (rows[-1]['id'],)).fetchone()[0])
            data['userMessageId'] = 'different-user-source'
            repo._save_round(conn, data)
    elif fault == 'binding':
        with connect(repo.library) as conn:
            data = json.loads(conn.execute("SELECT data FROM agent_rounds WHERE request_id='direct'").fetchone()[0])
            data['directRecipe']['references'][0]['assetId'] = payload['refs'][1]['uploadId']
            repo._save_round(conn, data)
    elif fault == 'bytes':
        aid = payload['refs'][0]['uploadId']
        (repo.library / repo.asset(aid)['path']).write_bytes(image_bytes('orange'))
    elif fault == 'scope':
        payload.update(contextScope='selected', historyRoundIds=[payload['derivedFromRoundId']])
    elif fault == 'omitted':
        payload.pop('refs')
    else:
        payload.update(origin='regenerate', prompt=rows[-1]['prompt'], refs=[])
    response = submit(repo, payload)
    assert response.status_code == 400, response.text
    assert response.json()['detail']['code'] == {
        'source': 'invalid_task_source', 'binding': 'recipe_changed', 'bytes': 'frozen_reference_invalid',
        'scope': 'invalid_context_scope', 'omitted': 'invalid_reference', 'regenerate': 'invalid_reference'}[fault]
    assert scheduled == [] and len(calls) == 1


@pytest.mark.parametrize('remove_all', [True, False])
def test_recipe_edit_removes_old_inputs_and_keeps_only_explicit_new_ones(repo, monkeypatch, remove_all):
    _, payload, calls, scheduled = recipe_with_parents(repo, monkeypatch)
    new = repo.store_asset(image_bytes('green'), None)
    payload['refs'] = [] if remove_all else [new['source']]
    response = submit(repo, payload)
    assert response.status_code == 202, response.text
    request = repo.request('edit')
    assert request['round']['inputImageIds'] == ([] if remove_all else [new['id']])
    assert not request['round']['taskImageIds']
    assert request['round']['taskContext']['auxiliaries'] == []
    target = request['round']['taskContext']['target']
    assert (target is None if remove_all else target['assetId'] == new['id'])
    assert scheduled == ['edit'] and len(calls) == 1


@pytest.mark.parametrize('selection', ['remove_all', 'replace', 'keep_original_order'])
def test_recipe_edit_images_override_later_manual_target_on_the_wire(repo, monkeypatch, selection):
    _, payload, calls, scheduled = recipe_with_parents(repo, monkeypatch)
    manual = repo.store_asset(image_bytes('green'), None)
    selected_text = 'Preserve the selected text only'
    draft = repo.patch_task_context('conversation', AgentTaskContextPatch(
        expectedRevision=payload['expectedRevision'], branchRoundId=payload['derivedFromRoundId'],
        taskRevision=payload['taskRevision'], operations=[
            {'op': 'set_target', 'ref': manual['source']},
            {'op': 'set_prompt', 'kind': 'selected', 'text': selected_text},
        ]))
    source = next(row for row in draft['conversation']['rounds'] if row['id'] == payload['derivedFromRoundId'])
    payload.update(expectedRevision=draft['revision'], taskRevision=source['branchTaskRevision'])
    if selection == 'remove_all':
        payload['refs'] = []
    elif selection == 'replace':
        payload['refs'] = [repo.store_asset(image_bytes('purple'), None)['source']]
    expected = [ref['uploadId'] for ref in payload['refs']]
    response = submit(repo, payload)
    assert response.status_code == 202, response.text
    request = repo.request('edit')
    assert not request['body']['authorization']['allowImageGeneration']
    assert scheduled == ['edit'] and len(calls) == 1
    assert request['round']['inputImageIds'] == expected
    wire = capture_request(repo, monkeypatch, 'edit')
    assert pixels(wire) == [repo.data_url(aid) for aid in expected]
    assert not request['round']['taskImageIds']
    state = request['round']['taskContext']
    assert next(p['text'] for p in state['promptVersions'] if p['id'] == state['selectedPromptVersionId']) == selected_text
    assert (state.get('target') or {}).get('assetId') == (expected[0] if expected else None)
    assert [(a['assetId'], a['role']) for a in state['auxiliaries']] == [(aid, 'lighting') for aid in expected[1:]]
