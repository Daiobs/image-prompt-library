"""Task tools cross the real worker and mocked Responses wire, without providers."""
import copy
import json

import httpx
import pytest

from backend.agent_schemas import AgentPromptExecutionCreate, AgentRef, AgentTaskContextPatch
from backend.db import connect
from backend.services import agent_execution as execution
from backend.services.agent_repository import AgentError, encoded
from test_agent_image_selection import repo, body, set_mode
from test_agent_execution_correctness import ScriptedStream, delta, image_result, terminal, text_result, transport
from test_agent_workspaces import image_bytes


def start(repo, request_id='current', *, prompt='Keep natural lighting', parent=None, refs=()):
    value = body(repo, request_id, images=False).model_copy(update={
        'prompt': prompt, 'parentRoundId': parent, 'refs': [AgentRef.model_validate(ref) for ref in refs]})
    repo.create_round('conversation', value)
    return repo.request(request_id)


def call(name, arguments, identity='tool-call'):
    return {'id': identity, 'call_id': identity, 'type': 'function_call', 'name': name,
            'arguments': encoded(arguments)}


def state_call(repo, operations, identity='state-call', request_id='current'):
    request = repo.request(request_id)
    state = request['round']['taskContext']
    return call('update_task_context', {'taskId': state['taskId'], 'taskRevision': state['revision'],
        'branchRoundId': request['round_id'], 'operations': operations}, identity)


def reply(*output):
    return {'id': 'mock-response', 'status': 'completed', 'output': list(output)}


def provider(monkeypatch, responses, *, sse=False):
    calls = []

    def respond(request):
        assert request.method == 'POST' and request.url.host == '127.0.0.1'
        assert request.url.path == '/v1/responses'
        sent = json.loads(request.content)
        calls.append(sent)
        assert len(calls) <= len(responses), 'An unnecessary model POST was dispatched'
        entry = responses[len(calls) - 1]
        response = entry(sent) if callable(entry) else entry
        if not sse:
            return httpx.Response(200, json=response)
        text = next((item for item in response['output'] if item.get('type') == 'message'), None)
        events = []
        if text:
            content = text['content'][0]['text']
            events.extend([{'type': 'response.output_item.added', 'item': {**text, 'content': []}},
                           delta(content, sequence=7, identity=text['id']),
                           delta(content, sequence=7, identity=text['id'])])
        events.append(terminal(response['output']))
        chunks = [('data: ' + json.dumps(event) + '\n\n').encode() for event in events]
        return httpx.Response(200, stream=ScriptedStream(chunks), headers={'content-type': 'text/event-stream'})

    monkeypatch.setattr(httpx, 'HTTPTransport', lambda **kw: httpx.MockTransport(respond))
    return calls


def pixels(sent):
    return [part['image_url'] for row in sent['input'] for part in row.get('content', []) if part.get('type') == 'input_image']


def receipt(request, identity):
    values = [item for item in request['round']['responseOutput']
              if item.get('type') == 'function_call_output' and item.get('call_id') == identity]
    assert len(values) == 1
    return json.loads(values[0]['output'])


@pytest.mark.parametrize('sse', [False, True])
def test_normal_answer_and_state_tool_share_one_model_post_and_receipt_is_idempotent(repo, monkeypatch, sse):
    original = start(repo)
    before = copy.deepcopy(original['round']['taskContext'])
    update = state_call(repo, [{'op': 'add_constraint', 'text': 'Natural lighting', 'sourceQuote': original['round']['prompt']},
                              {'op': 'set_prompt', 'text': 'Candidate Prompt\n  exact spacing', 'kind': 'candidate'}])
    calls = provider(monkeypatch, [reply(text_result('Visible answer exactly once.'), update)], sse=sse)
    execution.run_request(repo.library, 'current')
    current = repo.request('current')
    assert current['state'] == 'completed' and current['usage']['responseStepsStarted'] == 1
    assert len(calls) == 1 and current['round']['assistantContent'] == 'Visible answer exactly once.'
    names = {tool.get('name') for tool in calls[0]['tools']}
    assert {'update_task_context', 'read_task_history'} <= names
    changed = current['round']['taskContext']
    assert changed['taskId'] == before['taskId'] and changed['revision'] == before['revision'] + 1
    assert changed['constraints'][0]['status'] == 'active'
    assert changed['constraints'][0]['source']['quote'] == original['round']['prompt']
    assert changed['promptVersions'][-1]['text'] == 'Candidate Prompt\n  exact spacing'
    assert changed['selectedPromptVersionId'] is None and changed['executedPromptVersionId'] is None
    assert receipt(current, 'state-call')['taskContext'] == changed
    # A receipt replay while still active is a local read, never another state
    # revision or another upstream request. Completed workers also never replay.
    repo.update('current', state='running', outcome='known')
    execution.execute_calls(repo, 'current', 1, [update], execution.refs_for_request(repo, repo.request('current')))
    assert repo.request('current')['round']['taskContext'] == changed
    receipt(repo.request('current'), 'state-call')
    repo.update('current', state='completed', outcome='known')
    assert len(calls) == 1


@pytest.mark.parametrize('sse', [False, True])
def test_commentary_alone_is_not_a_final_answer_and_never_replays(repo, monkeypatch, sse):
    start(repo)
    progress = dict(text_result('Preparing the revision.', 'progress'), phase='commentary')
    calls = provider(monkeypatch, [reply(progress)], sse=sse)
    execution.run_request(repo.library, 'current')
    current = repo.request('current')
    assert current['state'] == 'failed' and current['upstream_outcome'] == 'known'
    assert current['error']['code'] == 'missing_final_answer'
    assert current['steps'][-1]['state'] == 'completed'  # The provider's receipt is still valid.
    assert current['round']['responseOutput'] == [progress] and current['round']['assistantContent'] == ''
    snapshot = repo.snapshot('conversation')['conversation']['rounds'][0]
    for row in (snapshot, repo.progress_view('current')['round']):
        assert row['status'] == 'error' and '未收到最终回答' in row['failure']['detail']
        assert row['resultSummary']['outcome'] == 'failed' and not row['resultSummary']['textCompleted']
        assert not row['resultSummary']['outcomeUnknown']
    execution.run_request(repo.library, 'current')
    assert len(calls) == 1 and not current['round']['outputTaskIds']


def test_final_answer_uses_last_step_and_last_version_of_each_message(repo, monkeypatch):
    start(repo)
    skill = call('read_agent_skill', {'skill': 'gpt-image', 'section': 'composition'})
    earlier = dict(text_result('Earlier step.', 'earlier'), phase='final_answer')
    provisional = dict(text_result('Superseded text.', 'progress'), phase='final_answer')
    progress = dict(text_result('Still preparing.', 'progress'), phase='commentary')
    empty = dict(text_result('  ', 'empty'), phase='final_answer')
    calls = provider(monkeypatch, [reply(earlier, skill), reply(provisional, progress, empty)])
    execution.run_request(repo.library, 'current')
    current = repo.request('current')
    assert current['state'] == 'failed' and current['error']['code'] == 'missing_final_answer'
    assert len(calls) == 2 and current['round']['responseOutput'][-2:] == [progress, empty]
    assert not current['round']['assistantContent'].strip()


@pytest.mark.parametrize('sse', [False, True])
@pytest.mark.parametrize('ending', ['empty_after_tool', 'citation', 'whitespace', 'refusal', 'answer'])
def test_answer_completion_requires_actual_terminal_body_or_refusal(repo, monkeypatch, ending, sse):
    start(repo)
    progress = dict(text_result('Preparing.', 'progress'), phase='commentary')
    final = dict(text_result('  \n', 'final'), phase='final_answer')
    if ending == 'citation':
        final['content'][0]['annotations'] = [{'type': 'url_citation', 'url': 'https://example.invalid/'}]
    elif ending == 'refusal':
        final['content'] = [{'type': 'refusal', 'refusal': 'Unable to assist.'}]
    elif ending == 'answer':
        final['content'][0]['text'] = 'A final answer.'
        final['content'][0]['annotations'] = [{'type': 'url_citation', 'url': 'https://example.invalid/'}]
    skill = call('read_agent_skill', {'skill': 'gpt-image', 'section': 'composition'})
    replies = [reply(progress, skill), reply()] if ending == 'empty_after_tool' else [reply(progress, final)]
    calls = provider(monkeypatch, replies, sse=sse)
    execution.run_request(repo.library, 'current')
    current = repo.request('current')
    if ending in ('answer', 'refusal'):
        assert current['state'] == 'completed'
        assert current['round']['assistantContent'] == ('Unable to assist.' if ending == 'refusal' else
            'A final answer.\n\n[https://example.invalid/](https://example.invalid/)')
    else:
        assert current['state'] == 'failed' and current['error']['code'] == 'missing_final_answer'
        assert current['round']['assistantContent'] == '' and current['upstream_outcome'] == 'known'
        for row in (repo.snapshot('conversation')['conversation']['rounds'][0], repo.progress_view('current')['round']):
            assert row['resultSummary']['outcome'] == 'failed' and not row['resultSummary']['textCompleted']
            assert row['failure']['kind'] == 'missing_final_answer'
        if ending == 'empty_after_tool':
            assert 'error' not in receipt(current, 'tool-call')
    execution.run_request(repo.library, 'current')
    assert len(calls) == len(replies) and not current['round']['outputTaskIds']
    assert repo.request('current') == current


def select_and_queue(repo, operation):
    snapshot = repo.snapshot('conversation')
    branch = snapshot['conversation']['activeRoundId']
    if operation:
        snapshot = repo.patch_task_context('conversation', AgentTaskContextPatch(expectedRevision=snapshot['revision'],
            branchRoundId=branch, taskRevision=snapshot['taskContext']['revision'], operations=[operation]))
    state = snapshot['taskContext']
    body = AgentPromptExecutionCreate(requestId='direct', expectedRevision=snapshot['revision'],
        branchRoundId=branch, taskId=state['taskId'], taskRevision=state['revision'],
        promptVersionId=state['selectedPromptVersionId'], configRevision=repo.config()['revision'], imageCount=1,
        confirmed=True, params={'size': '1024x1024', 'quality': 'auto', 'output_format': 'png'})
    queued, created = repo.create_prompt_execution('conversation', body)
    assert created and queued['request']['state'] == 'queued'
    assert not repo.create_prompt_execution('conversation', body)[1]
    return queued['conversation']['rounds'][-1]['directRecipe']


@pytest.mark.parametrize('source', ['missing', 'old_snapshot', 'user', 'answer', 'previously_selected'])
def test_unfinished_prompt_block_cannot_be_newly_selected_or_queued(repo, monkeypatch, source):
    raw = '  Original user wording.\n'
    start(repo, prompt=raw)
    draft = '  Earlier candidate.\n'
    fenced = '```prompt\n' + draft + '\n```'
    first = dict(text_result(fenced, 'earlier'), phase='final_answer')
    skill = call('read_agent_skill', {'skill': 'gpt-image', 'section': 'composition'})
    progress = dict(text_result('Still preparing.', 'progress'), phase='commentary')
    final = dict(text_result('   ', 'final'), phase='final_answer')
    if source in ('answer', 'previously_selected'):
        final['content'][0]['text'] = fenced
    calls = provider(monkeypatch, [reply(first, skill), reply(progress, final)])
    execution.run_request(repo.library, 'current')
    row = repo.request('current')['round']
    assert row['responseOutput'][0] == first and 'error' not in receipt(repo.request('current'), 'tool-call')
    operation = {'op': 'set_prompt', 'text': raw if source == 'user' else draft, 'kind': 'selected',
                 'source': {'kind': 'user' if source == 'user' else 'model', 'roundId': row['id'],
                            'messageId': row['userMessageId' if source == 'user' else 'assistantMessageId']}}
    if source == 'old_snapshot':
        # Before the fix, assistantContent still contained a draft after missing_final_answer.
        repo.update('current', text=fenced)
        execution.run_request(repo.library, 'current')
    if source == 'previously_selected':
        snapshot = repo.snapshot('conversation')
        repo.patch_task_context('conversation', AgentTaskContextPatch(expectedRevision=snapshot['revision'],
            branchRoundId=row['id'], taskRevision=snapshot['taskContext']['revision'], operations=[operation]))
        repo.update('current', state='failed', error={'code': 'missing_final_answer', 'message': 'Incomplete.'})
        operation = None
    if source in ('missing', 'old_snapshot'):
        before = repo.snapshot('conversation')
        with pytest.raises(AgentError) as invalid:
            select_and_queue(repo, operation)
        assert invalid.value.code == 'invalid_task_source'
        assert repo.snapshot('conversation') == before
    else:
        recipe = select_and_queue(repo, operation)
        assert recipe['prompt'] == (raw if source == 'user' else draft)
    with connect(repo.library) as conn:
        assert conn.execute('SELECT count(*) FROM generation_jobs').fetchone()[0] == int(source not in ('missing', 'old_snapshot'))
    assert len(calls) == 2
    if source == 'previously_selected':
        from test_agent_recipe_execution import mock_provider
        images = mock_provider(monkeypatch)
        execution.run_request(repo.library, 'direct')
        direct = repo.request('direct')
        assert direct['state'] == 'completed' and direct['usage']['responseStepsStarted'] == 0
        edit = body(repo, 'edit', images=False).model_copy(update={'origin': 'edit', 'refs': [],
            'parentRoundId': row['id'], 'derivedFromRoundId': direct['round_id'],
            'taskRevision': direct['round']['taskContext']['revision'], 'prompt': 'Adjust composition.'})
        assert repo.create_round('conversation', edit)[1]
        assert not repo.request('edit')['body']['authorization']['allowImageGeneration']
        assert [path for path, _ in images] == ['/v1/images/generations']


@pytest.mark.parametrize('operation', ['select_prompt', 'restore_prompt'])
def test_unfinished_model_candidate_id_cannot_bypass_source_guard(repo, monkeypatch, operation):
    start(repo)
    update = state_call(repo, [{'op': 'set_prompt', 'kind': 'candidate', 'text': 'Unfinished candidate.'}])
    progress = dict(text_result('Preparing.', 'progress'), phase='commentary')
    calls = provider(monkeypatch, [reply(progress, update), reply(progress)])
    execution.run_request(repo.library, 'current')
    before = repo.snapshot('conversation')
    candidate = before['taskContext']['promptVersions'][-1]
    assert candidate['source']['kind'] == 'model' and candidate['confirmedBy'] is None
    with pytest.raises(AgentError) as invalid:
        select_and_queue(repo, {'op': operation, 'id': candidate['id']})
    assert invalid.value.code == 'invalid_task_source'
    assert repo.snapshot('conversation') == before and len(calls) == 2


@pytest.mark.parametrize('status', ['failed', 'incomplete', None])
def test_commentary_never_replaces_a_failure_or_unknown_outcome(repo, monkeypatch, status):
    start(repo)
    progress = dict(text_result('Thinking.', 'progress'), phase='commentary')
    events = [{'type': 'response.output_item.done', 'item': progress, 'output_index': 0}]
    if status:
        events.append(terminal([progress], status=status))
    calls = transport(monkeypatch, events=events)
    execution.run_request(repo.library, 'current')
    current = repo.request('current')
    assert current['state'] == ('failed' if status else 'unknown')
    assert current['error']['code'] == ('upstream_error' if status else 'upstream_outcome_unknown')
    execution.run_request(repo.library, 'current')
    assert repo.request('current') == current
    assert current['round']['assistantContent'] == '' and len(calls) == 1


def test_sparse_stream_receipt_keeps_the_commentary_phase(repo, monkeypatch):
    start(repo)
    progress = dict(text_result('Thinking.', 'progress'), phase='commentary')
    calls = transport(monkeypatch, events=[
        {'type': 'response.output_item.added', 'item': {**progress, 'content': []}, 'output_index': 0},
        delta('Thinking.', identity='progress'), terminal([text_result('Thinking.', 'progress')])])
    execution.run_request(repo.library, 'current')
    current = repo.request('current')
    assert current['state'] == 'failed' and current['error']['code'] == 'missing_final_answer'
    assert current['round']['responseOutput'] == [progress] and len(calls) == 1


@pytest.mark.parametrize('late_id', ['delta', 'duplicate_delta', 'done', 'terminal', 'aligned_idless_terminal'])
def test_sparse_commentary_without_initial_id_stays_on_its_stream_slot(repo, monkeypatch, late_id):
    start(repo)
    added = {'type': 'response.output_item.added', 'output_index': 0,
             'item': {'type': 'message', 'role': 'assistant', 'phase': 'commentary', 'content': []}}
    progress = text_result('Preparing.', 'progress')
    events = [added, delta('Preparing.', identity='progress' if late_id == 'delta' else None)]
    if late_id == 'duplicate_delta':
        events.append(delta('Preparing.', identity='progress'))
    if late_id == 'done':
        events.append({'type': 'response.output_item.done', 'output_index': 0, 'item': progress})
    if late_id == 'aligned_idless_terminal':
        progress.pop('id')
    calls = transport(monkeypatch, events=[*events, terminal([progress])])
    execution.run_request(repo.library, 'current')
    current = repo.request('current')
    assert current['state'] == 'failed' and current['error']['code'] == 'missing_final_answer'
    [saved] = current['round']['responseOutput']
    assert saved['phase'] == 'commentary' and saved['content'] == progress['content']
    assert current['round']['assistantContent'] == '' and len(calls) == 1


@pytest.mark.parametrize('receipt', ['reordered', 'compacted', 'new_step', 'explicit_final'])
def test_sparse_phase_is_not_guessed_for_another_message_or_step(repo, monkeypatch, receipt):
    start(repo)
    progress = text_result('Preparing.', 'progress')
    answer = text_result('Answer.', 'answer')
    added = {'type': 'response.output_item.added', 'output_index': 0,
             'item': {'type': 'message', 'role': 'assistant', 'phase': 'commentary', 'content': []}}
    if receipt == 'new_step':
        skill = call('read_agent_skill', {'skill': 'gpt-image', 'section': 'composition'})
        calls = provider(monkeypatch, [reply(dict(progress, phase='commentary'), skill),
                                      reply(dict(answer, id='progress'))], sse=True)
    else:
        events = [added, delta('Preparing.', identity='progress')]
        if receipt == 'explicit_final':
            output = [dict(answer, phase='final_answer', id='progress')]
        else:
            events.append(delta('Answer.', identity='answer', slot=1))
            answer.pop('id')
            output = [answer, progress] if receipt == 'reordered' else [answer]
        calls = transport(monkeypatch, events=[*events, terminal(output)])
    execution.run_request(repo.library, 'current')
    current = repo.request('current')
    assert current['state'] == 'completed' and current['round']['assistantContent'] == 'Answer.'
    assert len(calls) == (2 if receipt == 'new_step' else 1)


@pytest.mark.parametrize('reverse', [False, True])
def test_sparse_terminal_never_moves_phase_between_anonymous_messages(repo, monkeypatch, reverse):
    start(repo)
    events = []
    output = []
    for i, (phase, text) in enumerate([('commentary', 'Considering.'), ('final_answer', 'Final.')]):
        events.append({'type': 'response.output_item.added', 'output_index': i,
                       'item': {'type': 'message', 'role': 'assistant', 'phase': phase, 'content': []}})
        events.append(delta(text, slot=i, identity=f'id-{i}'))
        item = text_result(text)
        item.pop('id')
        output.append(item)
    if reverse:
        output.reverse()
    calls = transport(monkeypatch, events=[*events, terminal(output)])
    execution.run_request(repo.library, 'current')
    current = repo.request('current')
    assert current['state'] == 'completed' and len(calls) == 1
    assert current['round']['assistantContent'] == 'Final.'
    final = json.loads(current['steps'][-1]['output'])
    if reverse:
        assert all('phase' not in item and not item['id'].startswith('id-') for item in final)
    else:
        assert [item['phase'] for item in final] == ['commentary', 'final_answer']
        assert current['round']['assistantContent'] == 'Final.'


@pytest.mark.parametrize('variant', ['no_annotations', 'empty_annotations', 'known_id', 'late_id',
                                     'two_messages', 'reordered', 'candidate', 'citations', 'explicit_final', 'plain'])
def test_sparse_sse_only_the_answer_can_be_copied_or_selected(repo, monkeypatch, variant):
    start(repo)
    draft = '```prompt\nDraft only\n```'
    final = '```prompt\nFinal only\n```'
    added = dict(text_result('', 'm'), phase='commentary', content=[])
    if variant == 'late_id':
        added.pop('id')
    if variant == 'plain':
        added.pop('phase')
    events = [{'type': 'response.output_item.added', 'output_index': 0, 'item': added},
              delta(draft, identity=None if variant == 'late_id' else 'm')]
    item = text_result(draft, 'm')
    if variant not in ('known_id', 'late_id'):
        item.pop('id')
    if variant == 'explicit_final':
        item['phase'] = 'final_answer'
    output = [item]
    if variant in ('two_messages', 'reordered', 'candidate'):
        events += [{'type': 'response.output_item.added', 'output_index': 1,
                    'item': dict(text_result('', 'end'), phase='final_answer', content=[])},
                   delta(final, identity='end', slot=1)]
        answer = text_result(final)
        answer.pop('id')
        output.append(answer)
    if variant != 'no_annotations':
        output[-1]['content'][0]['annotations'] = []
    if variant == 'citations':
        output[0]['content'][0]['annotations'] = [{'type': 'url_citation', 'url': 'https://example.invalid/'}]
    if variant in ('reordered', 'candidate'):
        output.reverse()
    if variant == 'candidate':
        output.append(state_call(repo, [{'op': 'set_prompt', 'kind': 'candidate', 'text': 'Draft only\n'}]))
    calls = transport(monkeypatch, events=[*events, terminal(output)])
    execution.run_request(repo.library, 'current')
    current = repo.request('current')
    row = current['round']
    explicit = variant in ('plain', 'explicit_final')
    expected = draft if explicit else final if len(output) > 1 else ''
    assert row['assistantContent'] == expected
    if not expected:
        assert current['state'] == 'failed' and current['error']['code'] == 'missing_final_answer'
    else:
        assert current['state'] == 'completed'
    if variant == 'citations':
        assert row['responseOutput'][0]['content'] == output[0]['content']
    if variant == 'reordered':
        assert all('phase' not in m and m['id'] not in ('m', 'end') for m in row['responseOutput'])
        assert row['responseOutput'][1]['content'][0]['text'] == draft
        assert row['responseOutput'][1]['unverifiedCommentary'] is True
        assert 'Draft only' not in encoded(execution.history_items(row['responseOutput']))
    snapshot = repo.snapshot('conversation')
    assert snapshot['conversation']['messages'][-1]['content'] == expected
    op = {'op': 'set_prompt', 'text': 'Draft only\n', 'kind': 'selected',
          'source': {'kind': 'model', 'roundId': row['id'], 'messageId': row['assistantMessageId']}}
    if not explicit:
        with pytest.raises(AgentError) as invalid:
            select_and_queue(repo, op)
        assert invalid.value.code == 'invalid_task_source'
        assert snapshot == repo.snapshot('conversation')
    if variant == 'candidate':
        candidate = snapshot['taskContext']['promptVersions'][-1]
        assert candidate['text'] == 'Draft only\n'
        with pytest.raises(AgentError) as invalid:
            select_and_queue(repo, {'op': 'restore_prompt', 'id': candidate['id']})
        assert invalid.value.code == 'invalid_task_source'
    if expected:
        chosen = 'Draft only\n' if explicit else 'Final only\n'
        assert select_and_queue(repo, dict(op, text=chosen))['prompt'] == chosen
    with connect(repo.library) as conn:
        assert conn.execute('SELECT count(*) FROM generation_jobs').fetchone()[0] == int(bool(expected))
    assert len(calls) == 1


@pytest.mark.parametrize('ending', ['commentary', 'empty', 'answer', 'no_receipt', 'bad_receipt', 'later_attempt'])
def test_old_completed_round_without_error_code_is_checked_read_only(repo, monkeypatch, ending):
    start(repo)
    draft = '```prompt\nUnfinished version\n```'
    early = dict(text_result(draft, 'early'), phase='final_answer')
    skill = call('read_agent_skill', {'skill': 'gpt-image', 'section': 'composition'})
    update = state_call(repo, [{'op': 'set_prompt', 'kind': 'candidate', 'text': 'Unfinished version'}])
    last = (reply() if ending == 'empty' else reply(dict(text_result('Continuing.', 'progress'), phase='commentary'))
            if ending == 'commentary' else reply(text_result('Valid final answer.', 'end')))
    # Reconstruct main@50400f5 through the real worker. It accepted a no-call
    # completion unconditionally and stored all phases in assistantContent.
    with monkeypatch.context() as old:
        old_text = execution.output_text
        old.setattr(execution, 'has_answer_text', lambda messages: True)
        old.setattr(execution, 'output_text', lambda items: old_text([dict(m, phase=None) for m in items]))
        calls = provider(old, [reply(early, skill, update), last])
        execution.run_request(repo.library, 'current')
    if ending in ('no_receipt', 'bad_receipt', 'later_attempt'):
        with connect(repo.library) as conn:
            if ending == 'no_receipt':
                conn.execute("DELETE FROM agent_steps WHERE request_id='current' AND step=2")
            elif ending == 'bad_receipt':
                conn.execute("UPDATE agent_steps SET output=? WHERE request_id='current' AND step=2",
                             (encoded([{'type': 'message', 'content': 'invalid'}]),))
            else:
                conn.execute("UPDATE agent_steps SET output='[]' WHERE request_id='current' AND step=2")
                conn.execute("INSERT INTO agent_steps(request_id,step,state) VALUES('current',3,'sending')")
    if ending == 'empty':
        with connect(repo.library) as conn:
            conn.execute("UPDATE agent_requests SET error='null' WHERE id='current'")
    stored = repo.request('current')
    assert stored['state'] == 'completed' and stored['error'] is None
    assert stored['round']['status'] == 'done' and draft in stored['round']['assistantContent']
    assert len(calls) == 2 and stored['usage']['responseStepsStarted'] == 2
    assert 'error' not in receipt(stored, 'state-call') and 'error' not in receipt(stored, 'tool-call')
    reopened = type(repo)(repo.library)
    snapshot, progress = reopened.snapshot('conversation'), reopened.progress_view('current')
    row = snapshot['conversation']['rounds'][0]
    assert progress['round'] == row and snapshot['request'] == progress['request']
    assert row['responseOutput'] == stored['round']['responseOutput']
    candidate = snapshot['taskContext']['promptVersions'][-1]
    assert candidate['confirmedBy'] is None and candidate['source']['kind'] == 'model'
    missing = ending in ('commentary', 'empty')
    if missing:
        assert snapshot['request']['state'] == 'failed' and row['failure']['kind'] == 'missing_final_answer'
        assert not row['resultSummary']['textCompleted'] and row['resultSummary']['outcome'] == 'failed'
        assert progress['messages'][-1]['content'] == ''
        for op in ({'op': 'set_prompt', 'text': 'Unfinished version', 'kind': 'selected',
                    'source': {'kind': 'model', 'roundId': row['id'], 'messageId': row['assistantMessageId']}},
                   {'op': 'select_prompt', 'id': candidate['id']}, {'op': 'restore_prompt', 'id': candidate['id']}):
            with pytest.raises(AgentError) as invalid:
                select_and_queue(reopened, op)
            assert invalid.value.code == 'invalid_task_source'
        assert reopened.snapshot('conversation') == snapshot
    else:
        assert snapshot['request']['state'] == 'completed' and row['resultSummary']['textCompleted']
        assert row['failure'] is None and 'Valid final answer.' in progress['messages'][-1]['content']
    assert reopened.request('current') == stored
    with connect(repo.library) as conn:
        assert conn.execute('SELECT count(*) FROM generation_jobs').fetchone()[0] == 0


@pytest.mark.parametrize('omit_output', [True, False])
def test_explicit_empty_terminal_is_not_a_stream_preview(repo, monkeypatch, omit_output):
    start(repo)
    calls = transport(monkeypatch, events=[delta('Preview.'), terminal(None if omit_output else [])])
    execution.run_request(repo.library, 'current')
    current = repo.request('current')
    if omit_output:
        assert current['state'] == 'completed' and current['round']['assistantContent'] == 'Preview.'
    else:
        assert current['state'] == 'failed' and current['error']['code'] == 'missing_final_answer'
        assert current['round']['assistantContent'] == ''
    assert len(calls) == 1


@pytest.mark.parametrize('phase', [None, 'final_answer'])
def test_commentary_does_not_contaminate_visible_final_text(repo, monkeypatch, phase):
    start(repo)
    progress = dict(text_result('Preparing.', 'progress'), phase='commentary')
    final = text_result('  Exact answer.\n', 'answer')
    if phase:
        final['phase'] = phase
    calls = provider(monkeypatch, [reply(progress, final)])
    execution.run_request(repo.library, 'current')
    current = repo.request('current')
    assert current['state'] == 'completed' and len(calls) == 1
    assert current['round']['assistantContent'] == '  Exact answer.\n'
    assert current['round']['responseOutput'] == [progress, final]


def test_commentary_with_successful_native_image_needs_no_final_text(repo, monkeypatch):
    set_mode(repo, 'native')
    repo.create_round('conversation', body(repo, 'current'))
    progress = dict(text_result('Rendering.', 'progress'), phase='commentary')
    calls = provider(monkeypatch, [reply(progress, image_result())])
    execution.run_request(repo.library, 'current')
    current = repo.request('current')
    assert current['state'] == 'completed' and len(calls) == 1
    [job] = current['round']['outputTaskIds']
    assert repo.jobs.get_job(job).status == 'succeeded' and current['round']['assistantContent'] == ''


@pytest.mark.parametrize('sse', [False, True])
def test_commentary_with_state_update_is_not_a_final_answer(repo, monkeypatch, sse):
    start(repo)
    update = state_call(repo, [{'op': 'set_task_type', 'taskType': 'prompt_optimization'}])
    progress = dict(text_result('Preparing the revision.', 'progress'), phase='commentary')
    final = dict(text_result('Final revised prompt.', 'final'), phase='final_answer')
    calls = provider(monkeypatch, [reply(progress, update), reply(final)], sse=sse)
    execution.run_request(repo.library, 'current')
    current = repo.request('current')
    assert current['state'] == 'completed' and len(calls) == 2
    assert current['round']['responseOutput'][-1] == final
    assert current['round']['assistantContent'] == 'Final revised prompt.'
    assert [i.get('phase') for i in calls[1]['input'] if i.get('role') == 'assistant'] == ['commentary']
    assert current['usage']['imageJobsCreated'] == 0


def test_state_tool_without_visible_answer_uses_the_normal_next_step(repo, monkeypatch):
    start(repo)
    update = state_call(repo, [{'op': 'set_task_type', 'taskType': 'prompt_optimization'}])
    calls = provider(monkeypatch, [reply(update), reply(text_result('The normal visible result.'))])
    execution.run_request(repo.library, 'current')
    current = repo.request('current')
    assert current['state'] == 'completed' and len(calls) == 2
    assert current['usage']['responseStepsStarted'] == 2
    assert current['round']['taskContext']['taskType'] == 'prompt_optimization'
    assert current['round']['assistantContent'] == 'The normal visible result.'
    outputs = [row for row in calls[1]['input'] if row.get('type') == 'function_call_output' and row.get('call_id') == 'state-call']
    assert len(outputs) == 1 and json.loads(outputs[0]['output'])['taskContext']['taskType'] == 'prompt_optimization'


def historical_request(repo, *, generated=False, sibling=False):
    image = repo.store_asset(image_bytes('red'), None)['id']
    first_value = body(repo, 'ancestor', images=generated).model_copy(update={'prompt': 'Exact ancestor visual evidence',
        'refs': [] if generated else [AgentRef(kind='upload', uploadId=image)]})
    repo.create_round('conversation', first_value)
    first = repo.request('ancestor')
    source_job = None
    if generated:
        source_job = execution.create_image_job(repo, 'ancestor', 1, 'source-image', 'one', 'Synthetic source image', {})
        repo.jobs.stage_result(source_job.id, image_bytes('red'), 'red.png')
    repo.update('ancestor', state='completed', outcome='known')
    if sibling:
        other = repo.store_asset(image_bytes('blue'), None)['id']
        branch = start(repo, 'sibling', prompt='Sibling source', parent=first['round_id'],
                       refs=[{'kind': 'upload', 'uploadId': other}])
        repo.update('sibling', state='completed', outcome='known')
    snapshot = repo.snapshot('conversation')
    repo.patch_task_context('conversation', AgentTaskContextPatch(expectedRevision=snapshot['revision'],
        branchRoundId=first['round_id'], taskRevision=first['round']['taskContext']['revision'],
        operations=[{'op': 'new_task', 'text': 'Current independent prompt task', 'taskType': 'prompt'}]))
    current = start(repo, parent=first['round_id'], prompt='Find the specifically requested source before continuing')
    if generated:
        image = current['history'][0]['frozenOutputImages'][0]
        repo.jobs.discard_job(source_job.id)
    return current, image


@pytest.mark.parametrize('generated', [False, True])
def test_read_ancestor_attaches_actual_frozen_pixels_to_next_model_wire(repo, monkeypatch, generated):
    original, image = historical_request(repo, generated=generated)
    read = call('read_task_history', {'roundNumbers': [1]}, 'history-call')
    calls = provider(monkeypatch, [reply(read), reply(text_result('Observed the actual requested source.'))])
    execution.run_request(repo.library, 'current')
    current = repo.request('current')
    assert current['state'] == 'completed' and len(calls) == 2
    assert pixels(calls[0]) == []
    assert pixels(calls[1]) == [repo.data_url(image)]
    assert current['history'] == original['history']
    evidence = receipt(current, 'history-call')
    assert evidence['pixelsAttachedOnNextStep'] is True
    assert evidence['history'][0]['roundId'] == original['history'][0]['id']
    assert evidence['history'][0]['user'] == 'Exact ancestor visual evidence'
    assert evidence['history'][0]['refs']
    assert current['round']['contextEvidenceRoundIds'] == [original['history'][0]['id']]
    repo.update('current', state='running', outcome='known')
    execution.execute_calls(repo, 'current', 1, [read], execution.refs_for_request(repo, repo.request('current')))
    replayed = repo.request('current')
    assert receipt(replayed, 'history-call') == evidence
    assert replayed['round']['contextEvidenceRoundIds'] == current['round']['contextEvidenceRoundIds']
    assert len(calls) == 2
    repo.update('current', state='completed', outcome='known')


@pytest.mark.parametrize('numbers', [[2], [99]])
def test_history_tool_cannot_read_sibling_or_missing_round(repo, monkeypatch, numbers):
    original, _ = historical_request(repo, sibling=True)
    calls = provider(monkeypatch, [reply(call('read_task_history', {'roundNumbers': numbers}, 'bad-history'))])
    execution.run_request(repo.library, 'current')
    current = repo.request('current')
    assert current['state'] == 'failed' and current['error']['code'] == 'reference_missing'
    assert len(calls) == 1 and not current['round'].get('contextEvidenceRoundIds')
    assert current['round']['taskContext'] == original['round']['taskContext']
    assert 'Sibling source' not in json.dumps(calls[0])
    assert not any(row.get('call_id') == 'bad-history' and row.get('type') == 'function_call_output'
                   for row in current['round']['responseOutput'])


def test_missing_requested_history_pixels_fail_before_another_model_post(repo, monkeypatch):
    original, image = historical_request(repo)
    (repo.library / repo.asset(image)['path']).unlink()
    calls = provider(monkeypatch, [reply(call('read_task_history', {'roundNumbers': [1]}, 'missing-pixels'))])
    execution.run_request(repo.library, 'current')
    current = repo.request('current')
    assert len(calls) == 1
    assert current['state'] in {'failed', 'unknown'}
    assert current['error']['code'] in {'reference_missing', 'frozen_reference_invalid'}
    assert current['round']['taskContext'] == original['round']['taskContext']


@pytest.mark.parametrize('terminal_state', ['unknown', 'stopped'])
def test_unknown_and_stopped_requests_never_dispatch_or_apply_task_tools(repo, monkeypatch, terminal_state):
    original = start(repo)
    update = state_call(repo, [{'op': 'set_prompt', 'text': 'Must not be persisted', 'kind': 'candidate'}])
    if terminal_state == 'unknown':
        repo.update('current', state='unknown', outcome='unknown')
    else:
        repo.stop('current')
    calls = provider(monkeypatch, [])
    with pytest.raises(AgentError):
        execution.execute_calls(repo, 'current', 1, [update], {})
    with pytest.raises(AgentError):
        execution.execute_calls(repo, 'current', 1, [call('read_task_history', {'roundNumbers': [1]})], {})
    execution.run_request(repo.library, 'current')
    current = repo.request('current')
    assert calls == [] and current['state'] == terminal_state
    assert current['round']['taskContext'] == original['round']['taskContext']
    assert current['round']['responseOutput'] == []
    with pytest.raises(AgentError) as unsafe:
        repo.resume('current', 'must-not-resume')
    assert unsafe.value.code == 'resume_not_safe'


def test_unterminated_sse_task_call_never_updates_state_or_replays_the_submission(repo, monkeypatch):
    original = start(repo)
    update = state_call(repo, [{'op': 'set_prompt', 'text': 'Unconfirmed partial candidate', 'kind': 'candidate'}])
    calls = []

    def respond(request):
        calls.append(json.loads(request.content))
        events = [
            {'type': 'response.created', 'response': {'id': 'partial-response', 'status': 'in_progress'}},
            {'type': 'response.output_item.added', 'item': update},
            {'type': 'response.output_item.done', 'item': update},
        ]
        chunks = [('data: ' + json.dumps(event) + '\n\n').encode() for event in events]
        return httpx.Response(200, stream=ScriptedStream(chunks), headers={'content-type': 'text/event-stream'})

    monkeypatch.setattr(httpx, 'HTTPTransport', lambda **kw: httpx.MockTransport(respond))
    execution.run_request(repo.library, 'current')
    current = repo.request('current')
    assert len(calls) == 1 and current['state'] == 'unknown'
    assert current['error']['code'] == 'upstream_outcome_unknown'
    assert current['round']['taskContext'] == original['round']['taskContext']
    assert not any(item.get('type') == 'function_call_output' for item in current['round']['responseOutput'])
    execution.recover_agent_requests(repo.library)
    execution.run_request(repo.library, 'current')
    assert len(calls) == 1 and repo.request('current')['state'] == 'unknown'
    with pytest.raises(AgentError) as unsafe:
        repo.resume('current', 'unknown-stream-must-not-resume')
    assert unsafe.value.code == 'resume_not_safe'


@pytest.mark.parametrize('malformation', ['invalid_json', 'stale_revision', 'forged_quote', 'missing_ref', 'confirm_candidate'])
def test_invalid_model_state_tool_keeps_last_valid_state_and_returns_local_error(repo, monkeypatch, malformation):
    start(repo)
    accepted = state_call(repo, [{'op': 'add_constraint', 'text': 'Keep lighting', 'sourceQuote': 'Keep natural lighting'}], 'accepted')
    execution.execute_calls(repo, 'current', 1, [accepted], {})
    valid = copy.deepcopy(repo.request('current')['round']['taskContext'])
    operation = {'op': 'set_prompt', 'text': 'Candidate only', 'kind': 'candidate'}
    invalid = state_call(repo, [operation], 'invalid')
    arguments = json.loads(invalid['arguments'])
    if malformation == 'invalid_json':
        invalid['arguments'] = '{'
    elif malformation == 'stale_revision':
        arguments['taskRevision'] -= 1
    elif malformation == 'forged_quote':
        arguments['operations'] = [{'op': 'update_constraint', 'id': valid['constraints'][0]['id'],
                                    'text': 'Remove lighting', 'sourceQuote': 'Not the user instruction'}]
    elif malformation == 'missing_ref':
        arguments['operations'] = [{'op': 'set_target', 'ref': 'round-99-reference-1'}]
    else:
        arguments['operations'] = [{'op': 'set_prompt', 'text': 'May not be selected by model', 'kind': 'selected'}]
    if malformation != 'invalid_json':
        invalid['arguments'] = encoded(arguments)
    calls = provider(monkeypatch, [])
    execution.execute_calls(repo, 'current', 2, [invalid], {})
    current = repo.request('current')
    assert current['round']['taskContext'] == valid
    assert receipt(current, 'invalid')['error']
    execution.execute_calls(repo, 'current', 2, [invalid], {})
    assert repo.request('current')['round']['taskContext'] == valid
    receipt(repo.request('current'), 'invalid')
    assert calls == []


def test_new_attachment_keeps_prior_composition_evidence_and_confirmed_constraints_on_wire(repo, monkeypatch):
    first_image = repo.store_asset(image_bytes('red'), None)['id']
    first = start(repo, 'ancestor', prompt='旧图确立构图，保持人物姿势。',
                  refs=[{'kind': 'upload', 'uploadId': first_image}])
    repo.update('ancestor', state='completed', outcome='known')
    snapshot = repo.snapshot('conversation')
    selected = repo.patch_task_context('conversation', AgentTaskContextPatch(expectedRevision=snapshot['revision'],
        branchRoundId=first['round_id'], taskRevision=first['round']['taskContext']['revision'],
        operations=[{'op': 'add_constraint', 'text': '保持人物姿势'}]))
    next_image = repo.store_asset(image_bytes('blue'), None)['id']
    current = start(repo, prompt='帮她换衣服，保留之前那张的构图。', parent=first['round_id'],
                    refs=[{'kind': 'upload', 'uploadId': next_image}])
    calls = provider(monkeypatch, [reply(text_result('I can see both the new subject and the original composition.'))])
    execution.run_request(repo.library, 'current')
    state = repo.request('current')['round']['taskContext']
    assert state['taskId'] == selected['taskContext']['taskId']
    assert state['constraints'] == selected['taskContext']['constraints']
    assert state['target']['assetId'] == next_image
    assert len(calls) == 1 and set(pixels(calls[0])) == {repo.data_url(first_image), repo.data_url(next_image)}
    wire_text = '\n'.join(part.get('text', '') for row in calls[0]['input'] for part in row.get('content', []))
    assert '旧图确立构图' in wire_text and '保持人物姿势' in wire_text


def test_undo_archived_working_prompt_in_same_normal_answer(repo, monkeypatch):
    first = start(repo, request_id='ancestor', prompt='Write a candidate image prompt')
    original = '  ARCHIVED_WORKING\nkeep exact punctuation: ,.!  '
    state = repo.update_task_context('ancestor', json.loads(state_call(repo, [
        {'op': 'set_prompt', 'text': original, 'kind': 'candidate'}],
        request_id='ancestor')['arguments']), {})
    old_id = state['workingPromptVersionId']
    for index in range(28):
        request = repo.request('ancestor')
        state = request['round']['taskContext']
        repo.update_task_context('ancestor', {
            'taskId': state['taskId'], 'taskRevision': state['revision'],
            'branchRoundId': request['round_id'],
            'operations': [{'op': 'set_prompt', 'text': f'Candidate {index}', 'kind': 'candidate'}]}, {})
    assert old_id not in {p['id'] for p in state['promptVersions']}
    repo.update('ancestor', state='completed', outcome='known')
    start(repo, prompt='Undo the previous change and restore the first candidate', parent=first['round_id'])
    undo = state_call(repo, [{'op': 'restore_working_prompt', 'id': old_id,
        'sourceQuote': 'Undo the previous change and restore the first candidate'}])
    calls = provider(monkeypatch, [reply(text_result('Restored the previous discussion version.'), undo)])
    execution.run_request(repo.library, 'current')
    current = repo.request('current')
    final = current['round']['taskContext']
    assert len(calls) == 1 and current['usage']['responseStepsStarted'] == 1
    assert final['workingPromptVersionId'] == old_id
    assert final['selectedPromptVersionId'] is None
    assert next(p for p in final['promptVersions'] if p['id'] == old_id)['text'] == original
    assert current['usage']['imageJobsCreated'] == 0
