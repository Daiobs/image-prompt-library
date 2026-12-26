"""Bounded visual projection of synthetic old chat evidence, without pixel loss."""
import copy
import json
import time

import pytest

from backend.services import agent_task_state
from backend.services.agent_context_pipeline import prepare_context
from backend.services.agent_context_scope import numeric_sources
from backend.services.agent_protocol import response_body
from backend.services.agent_repository import AgentError, encoded
from test_agent_context_correctness import add_round, asset, pixels
from test_agent_image_selection import repo


def chat_with_state_receipts(repo, count):
    add_round(repo, 'source', 'Synthetic conversation')
    request = repo.request('source')
    history, task = [], None
    for index in range(1, count + 2):
        rid = f'round-{index:03d}'
        prompt = f'  Original supplement {index}.\nKeep the exact spacing.  '
        task = agent_task_state.advance(task, None, prompt=prompt, branch_id=rid)
        call_id = f'update-{index}'
        args = {'taskId': task['taskId'], 'taskRevision': task['revision'], 'branchRoundId': rid,
                'operations': [{'op': 'set_task_type', 'taskType': 'chat'}]}
        task = agent_task_state.apply(task, args['operations'], actor='model', branch_id=rid,
                                      select_asset=None, validate_source=None, user_text=prompt)
        items = [{'type': 'function_call', 'name': 'update_task_context', 'call_id': call_id,
                  'arguments': encoded(args)},
                 {'type': 'function_call_output', 'call_id': call_id, 'output': encoded({'taskContext': task})}]
        history.append({**request['round'], 'index': index, 'id': rid, 'prompt': prompt,
                        'responseOutput': items, 'taskContext': task})
    current = history.pop()
    request.update(history=history, round=current, round_id=current['id'])
    return request


@pytest.mark.parametrize('locator', ['第 3 轮', '第三轮', '第 三 轮', '第3轮图1'])
def test_explicit_round_keeps_original_receipts_and_only_its_requested_pixels(repo, locator):
    request = chat_with_state_receipts(repo, 10)
    wanted, unrelated = asset(repo, 'orange'), asset(repo, 'green')
    request['history'][2]['inputImageIds'] = [wanted]
    request['history'][3]['inputImageIds'] = [unrelated]
    request['round']['prompt'] = f'请查看{locator}'
    frozen = copy.deepcopy(request)
    projection = prepare_context(repo, request)
    body, *_ = response_body(request, projection.input, None, 'synthetic-only')
    assert [m for m in body['input'] if m.get('type') == 'function_call_output'] == [
        r['responseOutput'][1] for r in [*request['history'][1:], request['round']]]
    assert pixels(body) == [repo.data_url(wanted)]
    assert [m['content'][0]['text'] for m in body['input'] if m.get('role') == 'user'][-1] == request['round']['prompt']
    assert request == frozen


@pytest.mark.parametrize('locator, include_old', [('第一轮', True), ('第 1 轮', True), ('前几轮', False)])
def test_round_locator_restores_only_the_named_older_task_alongside_new_input(repo, locator, include_old):
    request = chat_with_state_receipts(repo, 10)
    old, other, current = [asset(repo, color) for color in ('orange', 'green', 'blue')]
    request['history'][0]['inputImageIds'] = [old]
    request['history'][1]['inputImageIds'] = [other]
    prompt = f'新图参考{locator}的光线。'
    request['round'].update(prompt=prompt, inputImageIds=[current], responseOutput=[],
                            taskContext=agent_task_state.new(prompt, request['round_id']))
    projection = prepare_context(repo, request)
    assert projection.diagnostics['includedHistoryRoundCount'] == int(include_old)
    expected = [old, current] if include_old else [current]
    assert pixels({'input': projection.input}) == [repo.data_url(aid) for aid in expected]


def test_overlapping_visual_evidence_parses_locators_once_per_projection(repo, monkeypatch):
    from backend.services import agent_context_scope as scope

    request = chat_with_state_receipts(repo, 6)
    originals = [asset(repo, color) for color in ('red', 'orange', 'yellow', 'green', 'blue', 'purple')]
    dependencies = []
    for row, aid in zip(request['history'], originals):
        row.update(prompt='Compare @图1', inputImageIds=[aid])
        row['taskContext']['historyDependencies'] = list(dependencies)
        dependencies.append({'roundId': row['id'], 'reason': 'legacy_requirements_in_history'})
    request['round']['taskContext']['historyDependencies'] = dependencies
    frozen = copy.deepcopy(request)
    parsed = []
    parse = scope.exact_text_locators
    traversed = []
    visual = scope._SourceIndex.visual

    def count(row, *args, **kwargs):
        parsed.append(row['id'])
        return parse(row, *args, **kwargs)

    def visit(index, row):
        traversed.append(row['id'])
        return visual(index, row)

    monkeypatch.setattr(scope, 'exact_text_locators', count)
    monkeypatch.setattr(scope._SourceIndex, 'visual', visit)
    projection = prepare_context(repo, request)
    assert pixels({'input': projection.input}) == [repo.data_url(aid) for aid in originals]
    assert projection.attached_refs == [f'round-{n}-reference-1' for n in range(1, 7)]
    assert request == frozen
    assert sorted(parsed) == sorted(row['id'] for row in request['history'])
    assert sorted(traversed) == sorted(parsed)
    # Identical round IDs on a second pass cannot reuse the prior authorization.
    missing = dict(projection.refs)
    del missing['round-2-reference-1']
    with pytest.raises(AgentError) as invalid:
        prepare_context(repo, request, missing)
    assert invalid.value.code == 'reference_missing'


def test_chinese_round_is_checked_against_frozen_branch_before_projection(repo):
    request = chat_with_state_receipts(repo, 10)
    request['round']['prompt'] = '请参考第十二轮的光线。'
    with pytest.raises(AgentError) as missing:
        prepare_context(repo, request)
    assert missing.value.code == 'reference_missing'


@pytest.mark.parametrize('prompt, expected', [
    ('第一轮、第十轮、第十一轮、第九十九轮、第一百零三轮和第二百轮', {1, 10, 11, 99, 103, 200}),
    ('对照第 2 轮、第十二轮、第一百二十轮和第一千零二十一轮', {2, 12, 120, 1021}),
    ('@第3轮图1 和 @第三轮图一', set()),
    ('@第3轮图1\u2063\u2065第三轮封面\u2064', set()),
    ('上一轮、前几轮、第三四轮、第一百二轮、第十十轮、第零三轮、第七八轮', set()),
])
def test_round_locators_exclude_slots_and_ambiguous_numbers(prompt, expected):
    assert numeric_sources(prompt) == expected


@pytest.mark.parametrize('count', [5, 25, 50, 100, 200])
def test_old_text_supplements_reuse_repeated_snapshot_lists_without_losing_one_entry(repo, count):
    request = chat_with_state_receipts(repo, count)
    frozen = copy.deepcopy(request)
    projection = prepare_context(repo, request)
    body, *_ = response_body(request, projection.input, None, 'synthetic-only')
    messages = [m['content'][0]['text'] for m in body['input'] if m.get('role') == 'user']
    evidence = request['history'][1:]  # The original is already a named Prompt.
    rows = [*evidence, request['round']]
    assert messages == [r['prompt'] for r in rows]
    assert [m for m in body['input'] if m.get('name') == 'update_task_context'] == [
        r['responseOutput'][0] for r in rows]
    outputs = {m['call_id']: m['output'] for m in body['input'] if m.get('type') == 'function_call_output'}
    assert len(outputs) == len(rows)
    original = {r['responseOutput'][1]['call_id']: r['responseOutput'][1]['output'] for r in rows}
    baseline = copy.deepcopy(body)
    for item in baseline['input']:
        if item.get('type') == 'function_call_output':
            item['output'] = original[item['call_id']]
    before = projection.summary(baseline)['requestJsonBytes']
    after = projection.summary(body)['requestJsonBytes']
    print(json.dumps({'turns': count, 'full_receipts_bytes': before, 'projected_bytes': after}))
    assert after < before
    if count >= 100:
        assert after < before / 2
    for key, value in outputs.items():
        if key in {f'update-{i}' for i in (count - 1, count, count + 1)}:
            assert value == original[key]
            continue
        # The model can recover every historical array exactly from its
        # frozen, still-present reference. No summarized or truncated text.
        receipt = json.loads(value)
        reference = receipt.pop('listPrefixes')
        assert reference['callId'] == f'update-{count}'
        target = json.loads(outputs[reference['callId']])['taskContext']
        assert reference['branchRoundId'] == target['branchRoundId']
        for field, length in reference['lengths'].items():
            receipt['taskContext'][field] = target[field][:length]
        assert encoded(receipt) == original[key]
    assert request == frozen


@pytest.mark.parametrize('override', ['branch', 'selected', 'unresolved', 'read', 'numeric', 'mismatch',
                                      'other_tool', 'no_pair', 'failed', 'other_task', 'visual'])
def test_requested_history_and_unproven_tool_results_retain_original_receipt(repo, override):
    request = chat_with_state_receipts(repo, 6)
    row, current = request['history'][2], request['round']
    if override in {'branch', 'selected'}:
        current.update(contextScope=override, historyRoundIds=[row['id']])
    elif override == 'unresolved':
        current['taskContext']['unresolvedItems'] = ['Ambiguous prior source']
    elif override == 'read':
        current['contextEvidenceRoundIds'] = [row['id']]
    elif override == 'numeric':
        current['prompt'] = '请查看第 3 轮'
    elif override == 'mismatch':
        row['taskContext']['revision'] += 1
    elif override == 'no_pair':
        for later in request['history'][3:]:
            later['responseOutput'] = later['responseOutput'][1:]
    elif override == 'failed':
        row['responseOutput'][1]['output'] = encoded({'error': 'Synthetic failure', 'code': 'invalid_task_context'})
    elif override == 'other_task':
        row['taskContext']['taskId'] = 'earlier-task'
        row['responseOutput'][1]['output'] = encoded({'taskContext': row['taskContext']})
    elif override == 'visual':
        current['taskContext']['historyDependencies'].append({'roundId': row['id'], 'reason': 'visual_evidence'})
    else:
        row['responseOutput'][0]['name'] = 'read_task_history'
    assert row['responseOutput'][1] in prepare_context(repo, request).input


def test_historical_prompt_and_resolved_dependencies_with_different_content_stay_verbatim(repo):
    request = chat_with_state_receipts(repo, 8)
    source = request['history'][4]
    previous = source['taskContext']
    previous['promptVersions'][0]['text'] = 'Older exact version.  \n' * 256
    previous['historyDependencies'][0]['reason'] = 'legacy_requirements_in_history'
    source['responseOutput'][1]['output'] = encoded({'taskContext': previous})
    output = next(m for m in prepare_context(repo, request).input
                  if m.get('call_id') == 'update-5' and m['type'] == 'function_call_output')
    state = json.loads(output['output'])['taskContext']
    for key in ('promptVersions', 'historyDependencies'):
        assert state[key] == previous[key]


@pytest.mark.parametrize('count', [5, 25, 50, 100, 200])
def test_long_chat_projects_recent_pixels_and_new_task_drops_only_old_evidence(repo, count):
    aid = asset(repo, 'blue')
    add_round(repo, 'source', 'Preserved geometric source.', assets=[aid])
    request = repo.request('source')
    original_row = request['round']
    old_id = original_row['taskContext']['taskId']
    history = []
    for index in range(1, count + 1):
        row = copy.deepcopy(original_row)
        row.update(id=f'old-{index}', index=index, prompt=f'Exact old requirement {index}.',
                   outputTaskIds=[], frozenOutputImages=[], assistantContent='', responseOutput=[])
        row['taskContext'].update(taskId=old_id, taskType='chat', target=None, auxiliaries=[],
                                  branchRoundId=row['id'], unresolvedItems=[])
        history.append(row)
    current = copy.deepcopy(original_row)
    current.update(id='current', index=count + 1, prompt='生成一张猫咪的图', inputImageIds=[],
                   taskImageIds=[aid], outputTaskIds=[], frozenOutputImages=[], responseOutput=[])
    current['taskContext'].update(taskType='chat', target=None, auxiliaries=[], branchRoundId='current',
        unresolvedItems=[], historyDependencies=[{'roundId': row['id'], 'reason': 'unreconciled_user_addition'} for row in history])
    current['editingTask'] = None
    request.update(history=history, round=current, round_id='current')
    frozen = copy.deepcopy(request)
    before_started = time.perf_counter()
    before = prepare_context(repo, request)
    before_ms = (time.perf_counter() - before_started) * 1000
    # Exact textual evidence stays; repeated old aliases do not all become
    # necessary picture uploads merely because the task type is chat.
    assert len(pixels({'input': before.input})) == 2
    assert before.diagnostics['includedHistoryRoundCount'] == count
    assert not before.diagnostics['experimentalImageDeduplication']
    assert before.diagnostics['serializedDeduplicatedOccurrences'] == 0
    for row in history:
        assert row['prompt'] in [p.get('text') for m in before.input for p in m.get('content', [])]
    assert request == frozen

    updated = agent_task_state.apply(current['taskContext'], [{
        'op': 'start_task', 'taskType': 'image_generation', 'sourceQuote': current['prompt']}],
        actor='model', branch_id='current', select_asset=lambda value: pytest.fail('No image may be substituted'),
        validate_source=lambda *args: pytest.fail('No source rewrite'), user_text=current['prompt'], history=history)
    projected_request = {**request, 'round': {**current, 'taskContext': updated, 'editingTask': None}}
    after_started = time.perf_counter()
    after = prepare_context(repo, projected_request)
    after_ms = (time.perf_counter() - after_started) * 1000
    assert pixels({'input': after.input}) == []
    assert after.diagnostics['includedHistoryRoundCount'] == 0
    assert after.diagnostics['uniqueAssetCount'] == 0
    assert projected_request['history'] == frozen['history'] and request == frozen
    for model in (request['frozen']['textModel'], 'gpt-6.1-terra', 'gpt-6.3-astra'):
        config = {**request['frozen'], 'textModel': model}
        before_body, *_ = response_body({**request, 'frozen': config}, before.input, None, 'synthetic-only')
        after_body, *_ = response_body({**projected_request, 'frozen': config}, after.input, None, 'synthetic-only')
        assert pixels(before_body) == pixels({'input': before.input}) and not pixels(after_body)
        assert before_body['input'][-len(before.input):] == before.input
        assert after_body['input'][-len(after.input):] == after.input
        before_bytes = before.summary(before_body)['requestJsonBytes']
        after_bytes = after.summary(after_body)['requestJsonBytes']
        assert after_bytes < before_bytes
        print(json.dumps({'model': model, 'turns': count, 'before_images': 2, 'after_images': 0,
                          'before_json_bytes': before_bytes, 'after_json_bytes': after_bytes,
                          'before_prepare_ms': round(before_ms, 3), 'after_prepare_ms': round(after_ms, 3),
                          'real_provider_latency': 'not measured'}))
    assert request == frozen
