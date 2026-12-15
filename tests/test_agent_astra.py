"""Terra/Astra wire contracts. All traffic goes to an isolated mock transport."""
import hashlib

import pytest
from fastapi.testclient import TestClient

from backend.agent_schemas import AgentConfigSave, AgentPromptExecutionCreate
from backend.db import connect
from backend.main import create_app
from backend.services.agent_execution import run_request
from backend.services.agent_repository import AgentRepository, encoded
from backend.services.agent_skills import default_skill_sections
from backend.services.openai_compatible import OpenAICompatibleConfig
from test_agent_image_selection import repo
from test_agent_recipe_execution import EXACT, mock_provider, prepare
from test_agent_workflow_execution import answer, application, pixels, skill_call, submit, upload
from test_agent_workspaces import isolated, payload


TERRA = 'gpt-6.1-terra'
ASTRA = 'gpt-6.3-astra'


def select(client, model, effort=None, **changes):
    doc = client.get('/api/agent/config').json()
    result = client.put('/api/agent/config', json={'expectedRevision': doc['revision'],
        'config': {**doc['config'], 'textModel': model, 'reasoningEffort': effort, **changes}})
    assert result.status_code == 200, result.text
    return result.json()


def test_first_run_defaults_to_terra_without_selecting_credentials(isolated):
    with TestClient(create_app(isolated)) as client:
        doc = client.get('/api/agent/config').json()
        assert doc['config']['textModel'] == TERRA and doc['config']['reasoningEffort'] is None
        assert not doc['ready'] and not doc['config']['textProfileId'] and not doc['config']['imageModel']
        assert select(client, '')['config']['textModel'] == ''
        assert client.get('/api/agent/config').json()['config']['textModel'] == ''


@pytest.mark.parametrize('model,effort', [(ASTRA, 'none'), (' '+ASTRA+' ', 'minimal'), (TERRA, 'minimal')])
def test_invalid_effort_rejected_before_save_or_enqueue_legacy_config_readable(isolated, monkeypatch, model, effort):
    with application(isolated, monkeypatch) as (client, calls, _):
        existing = select(client, TERRA, 'none')
        bad = dict(existing['config'], textModel=model, reasoningEffort=effort)
        result = client.put('/api/agent/config', json={'expectedRevision': existing['revision'], 'config': bad})
        assert result.status_code == 400 and result.json()['detail']['code'] == 'invalid_reasoning_effort'
        assert client.get('/api/agent/config').json() == existing
        with connect(isolated) as conn:
            conn.execute('UPDATE agent_config SET config=? WHERE singleton=1', (encoded(bad),))
        doc = client.get('/api/agent/config').json()
        assert doc['config'] == bad and not doc['ready']
        assert doc['imageReady']  # The Hybrid queue does not consume a text effort.
        assert any(issue['field'] == 'reasoningEffort' for issue in doc['issues'])
        snapshot = client.get('/api/agent/conversations/conv').json()
        result = client.post('/api/agent/conversations/conv/rounds', json=payload(snapshot, doc))
        assert result.status_code == 400 and result.json()['detail']['code'] == 'invalid_reasoning_effort'
        assert not calls
        with connect(isolated) as conn:
            assert conn.execute('SELECT count(*) FROM agent_requests').fetchone()[0] == 0
        assert select(client, ASTRA, 'low')['ready']


def test_incompatible_frozen_legacy_step_stops_before_transport(isolated, monkeypatch):
    with application(isolated, monkeypatch) as (client, calls, _):
        select(client, ASTRA)
        submit(client, isolated, 'Synthetic question', run=False)
        with connect(isolated) as conn:
            conn.execute("UPDATE agent_requests SET frozen=json_set(frozen, '$.reasoningEffort', 'none')")
        run_request(isolated, 'request')
        req = AgentRepository(isolated).request('request')
        assert not calls and req['state'] == 'failed' and req['upstream_outcome'] == 'known'
        assert req['error']['code'] == 'invalid_reasoning_effort'
        assert req['frozen']['reasoningEffort'] == 'none'


@pytest.mark.parametrize('model,effort', [(TERRA, None), (TERRA, 'none'), (ASTRA, None), ('custom-'+ASTRA, 'minimal')])
def test_same_synthetic_visual_task_through_api_worker_and_followup(isolated, monkeypatch, model, effort):
    with application(isolated, monkeypatch) as (client, calls, replies):
        select(client, model, effort)
        analysis = answer('Reading the supplied image.')['output'][0]
        analysis.update(id='progress', phase='commentary')
        reasoning = {'type': 'reasoning', 'id': 'private-id', 'encrypted_content': 'opaque-state', 'summary': []}
        replies.append({'id': 'first', 'status': 'completed', 'output': [analysis, reasoning, skill_call()]})
        final = answer('Exact answer.\n\n  Preserve spacing. ')
        final['output'][0]['phase'] = 'final_answer'
        replies.append(final)
        result, original = submit(client, isolated, '反推这张图', rid='a', refs=[upload(client)])
        assert result['request']['state'] == 'completed', result['request']
        assert client.post('/api/agent/conversations/conv/rounds', json=original).status_code == 200
        assert len(calls) == 2
        follow, _ = submit(client, isolated, '改成英文，保留光线', rid='b')
        assert follow['request']['state'] == 'completed'
        assert [path for path, _ in calls] == ['/v1/responses'] * 3
        first, second, third = [sent for _, sent in calls]
        assert len(pixels(first)) == 1 and pixels(second) == pixels(first)
        assert not result['jobs'] and not follow['jobs']
        for sent in (first, second, third):
            assert sent['model'] == model
            if effort is None:
                assert 'reasoning' not in sent
            else:
                assert sent['reasoning'] == {'effort': effort}
            assert not {'service_tier', 'temperature', 'top_p', 'prompt_cache_key'} & sent.keys()
            assert not any(t.get('name', '').startswith('generate_image') for t in sent['tools'])
            assert 'Image generation mode is OFF' in sent['instructions']
            if model == ASTRA:
                developer = sent['input'][0]
                assert developer['role'] == 'developer' and developer == first['input'][0]
                assert sum(i.get('role') == 'developer' for i in sent['input']) == 1
                fixed = developer['content'][0]['text']
                assert '反推这张图' not in fixed and 'remaining_image_jobs' not in fixed
                assert all(s['content'] in fixed and s['content'] not in sent['instructions']
                           for s in default_skill_sections())
            else:
                assert sent['input'][0]['role'] == 'user'
                assert all(s['content'] in sent['instructions'] for s in default_skill_sections())
        assert [i.get('phase') for i in second['input'] if i.get('role') == 'assistant'] == ['commentary']
        assert [i.get('phase') for i in third['input'] if i.get('role') == 'assistant'] == ['commentary', 'final_answer']
        assert [i for i in third['input'] if i.get('role') == 'assistant'][-1]['content'] == final['output'][0]['content']
        for sent in (second, third):
            assert reasoning in sent['input']
            assert [i.get('type') for i in sent['input'] if i.get('call_id') == 'read-skill'] == [
                'function_call', 'function_call_output']
        assert 'opaque-state' not in encoded(follow)
        assert 'opaque-state' not in encoded(AgentRepository(isolated).progress_view('b'))
        row = follow['conversation']['rounds'][-1]
        receipt = row['contextDiagnostics']
        assert receipt['messageCount'] == len(third['input'])
        assert receipt['serializedInputBytes'] == len(encoded(third['input']).encode())
        assert receipt['providerCacheVerified'] is False
        print(model, effort, 'requests:', len(calls), 'wire JSON bytes:', [len(encoded(r).encode()) for _, r in calls],
              'attached images:', [len(pixels(r)) for _, r in calls])


@pytest.mark.parametrize('model,location', [(TERRA, 'instructions'), (ASTRA, 'developer')])
def test_repeated_skill_overview_points_to_actual_guidance(isolated, monkeypatch, model, location):
    with application(isolated, monkeypatch) as (client, calls, replies):
        select(client, model)
        replies.append({'id': 'first', 'status': 'completed', 'output': [skill_call('overview')]})
        result, _ = submit(client, isolated, 'Review the image prompt.')
        assert result['request']['state'] == 'completed' and len(calls) == 2
        receipt, = [i['output'] for i in calls[-1][1]['input'] if i.get('type') == 'function_call_output']
        assert f'"content_available_in":"{location}"' in receipt


@pytest.mark.parametrize('change', ['model', 'profile', 'credentials'])
def test_historical_reasoning_stays_bound_to_model_and_profile(isolated, monkeypatch, change):
    with application(isolated, monkeypatch) as (client, calls, replies):
        select(client, TERRA)
        initial = answer('Exact old answer')
        initial['output'].insert(0, {'type': 'reasoning', 'id': 'old', 'encrypted_content': 'opaque-state'})
        replies.append(initial)
        result, _ = submit(client, isolated, 'Reflect on an orange square', rid='a')
        assert 'opaque-state' not in encoded(AgentRepository(isolated).progress_view('a'))
        if change == 'model':
            select(client, ASTRA)
        else:
            identity = 'other' if change == 'profile' else 'mock'
            OpenAICompatibleConfig(library_path=isolated).save({
                'base_url': 'http://127.0.0.1:1/v1', 'api_key': 'synthetic-rotated',
                'display_name': 'Replacement', 'model': 'gpt-image-2'}, profile_id=identity)
            select(client, TERRA, textProfileId=identity)
        submit(client, isolated, 'Shorten the previous answer', rid='b')
        assert 'Exact old answer' in encoded(calls[-1][1])
        assert 'opaque-state' not in encoded(calls[-1][1])
        assert AgentRepository(isolated).request('a')['round']['responseOutput'] == initial['output']
        assert len(calls) == 2 and not result['jobs']


def test_switching_model_keeps_tool_pairs_without_gateway_continuation(isolated, monkeypatch):
    with application(isolated, monkeypatch) as (client, calls, replies):
        select(client, TERRA)
        tool = {**skill_call(), 'encrypted_content': 'gateway-continuation'}
        replies.extend([{'id': 'first', 'status': 'completed', 'output': [tool]}, answer('Original answer')])
        first, _ = submit(client, isolated, 'Check composition', rid='a')
        assert 'gateway-continuation' not in encoded(first)
        assert 'gateway-continuation' not in encoded(calls[1][1])
        select(client, ASTRA)
        second, _ = submit(client, isolated, 'Shorten that answer', rid='b')
        assert second['request']['state'] == 'completed' and len(calls) == 3
        pair = [i for i in calls[-1][1]['input'] if i.get('call_id') == tool['call_id']]
        assert [i['type'] for i in pair] == ['function_call', 'function_call_output']
        assert pair[0]['arguments'] == tool['arguments']
        assert 'gateway-continuation' not in encoded(calls[-1][1])
        original = AgentRepository(isolated).request('a')['round']['responseOutput']
        assert original[0]['encrypted_content'] == 'gateway-continuation'


@pytest.mark.parametrize('effort', ['low', 'medium', 'high', 'xhigh', 'max'])
def test_astra_supported_efforts_remain_explicit(isolated, monkeypatch, effort):
    with application(isolated, monkeypatch) as (client, calls, _):
        select(client, ASTRA, effort, professionalPromptWorkflows=False)
        submit(client, isolated, 'Synthetic text only')
        assert len(calls) == 1
        sent = calls[0][1]
        assert sent['reasoning'] == {'effort': effort}
        assert 'Professional prompt workflows are disabled' in sent['input'][0]['content'][0]['text']
        assert all(t.get('name') != 'read_agent_skill' for t in sent['tools'])


def test_astra_fixed_guidance_independent_of_authorization(isolated, monkeypatch):
    with application(isolated, monkeypatch) as (client, calls, _):
        select(client, ASTRA)
        first, _ = submit(client, isolated, 'Describe the shape', refs=[upload(client)])
        second, _ = submit(client, isolated, 'Only explain, do not generate', rid='b', images=True)
        assert len(calls) == 2 and not second['jobs']
        a, b = (request for _, request in calls)
        assert a['input'][0]['role'] == 'developer' and a['input'][0] == b['input'][0]
        assert 'mode is OFF' in a['instructions'] and 'mode is ON' in b['instructions']
        assert not any(t.get('name') == 'generate_image' for t in a['tools'])
        assert any(t.get('name') == 'generate_image' for t in b['tools'])
        prefix = first['conversation']['rounds'][0]['contextDiagnostics']['stablePrefixSha256']
        assert prefix == hashlib.sha256(a['input'][0]['content'][0]['text'].encode()).hexdigest()
        assert prefix == second['conversation']['rounds'][-1]['contextDiagnostics']['stablePrefixSha256']


@pytest.mark.parametrize('model', [TERRA, ASTRA])
@pytest.mark.parametrize('native', [False, True])
def test_direct_recipe_dispatches_once_without_planning(repo, monkeypatch, model, native):
    value, _ = prepare(repo, native=native, refs=1)
    config = repo.config()
    saved = repo.save_config(AgentConfigSave(expectedRevision=config['revision'],
        config={**config['config'], 'textModel': model, 'reasoningEffort': 'high'}))
    value['configRevision'] = saved['revision']
    body = AgentPromptExecutionCreate.model_validate(value)
    calls = mock_provider(monkeypatch, native=native)
    assert repo.create_prompt_execution('conversation', body)[1]
    run_request(repo.library, 'direct')
    assert not repo.create_prompt_execution('conversation', body)[1]
    run_request(repo.library, 'direct')
    request = repo.request('direct')
    assert request['state'] == 'completed' and request['round']['directRecipe']['prompt'] == EXACT
    assert request['usage'] == {'responseStepsStarted': 0, 'imageJobsCreated': 1}
    (path, sent), = calls
    if native:
        assert path == '/v1/responses' and sent['model'] == model
        assert sent['tool_choice'] == {'type': 'image_generation'} and sent['max_tool_calls'] == 1
        assert sent['input'][0]['content'][0]['text'] == EXACT
    else:
        assert path == '/v1/images/edits'
        assert next(data for name, data in sent if name == 'prompt').decode() == EXACT
