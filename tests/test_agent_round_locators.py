"""Whole-round addresses on the real, isolated Agent worker and mock wire."""
import pytest

from backend.agent_schemas import AgentRoundCreate
from backend.db import connect
from backend.services import agent_execution as execution
from backend.services.agent_context_pipeline import prepare_context
from test_agent_image_selection import repo, body, set_mode
from test_agent_task_context_tools import image_bytes, image_result, pixels, provider, reply, text_result


def submit(repo, rid, prompt, *, parent=None, color=None, selected=None, generate=False):
    data = body(repo, rid, images=generate).model_dump()
    data.update(prompt=prompt, parentRoundId=parent)
    if color:
        asset = repo.store_asset(image_bytes(color), {'kind': 'upload', 'uploadId': color})
        data['refs'] = [{'kind': 'upload', 'uploadId': asset['id']}]
    if selected:
        data.update(contextScope='selected', historyRoundIds=selected)
    repo.create_round('conversation', AgentRoundCreate.model_validate(data))
    execution.run_request(repo.library, rid)
    return repo.request(rid)


@pytest.mark.parametrize('message, selected, refer', [
    ('赛事海报上写“第一轮淘汰赛”。', True, False),
    ('海报上逐字写「请查看第一轮」。', True, False),
    ('赛事海报标题：第1轮报名开始。', True, False),
    ('第一轮淘汰赛海报。', True, False),
    ('不要参考第一轮的光线。', True, False),
    ('请不要参考第一轮。', True, False),
    ('只用蓝图，严禁参考第一轮的照片。', True, False),
    ('只用蓝图，禁止参考第一轮的照片。', True, False),
    ('海报文案：\n请参考第一轮的照片。', True, False),
    ("海报上放'请参考第一轮的照片。'", True, False),
    ('海报上写：请查看第一轮。', True, False),
    ('不要复用以前的图，海报上写“第一轮淘汰赛”。', False, False),
    ('参考第一轮的光线。', True, True),
    ('海报文案写“请查看第一轮”，实际参考第一轮的光线。', True, True),
    ('写实风格请参考第一轮的光线。', True, True),
    ('请参考第一轮的光线不要改构图。', True, True),
    ('请查看第 1 轮。', True, True),
])
def test_caption_does_not_expand_selected_history(repo, monkeypatch, message, selected, refer):
    calls = provider(monkeypatch, [reply(text_result('OK'))] * 3)
    first = submit(repo, 'a', 'old-sentinel-A', color='purple')
    second = submit(repo, 'b', '新任务：蓝图 B', color='blue', parent=first['round_id'])
    prompt = '新任务：' + message
    request = submit(repo, 'c', prompt, parent=second['round_id'],
                     selected=[second['round_id']] if selected else None)
    assert len(calls) == 3 and request['state'] == 'completed'
    expected = ([first] if refer else []) + ([second] if selected else [])
    assert pixels(calls[-1]) == [repo.data_url(row['round']['inputImageIds'][0]) for row in expected]
    assert ('old-sentinel-A' in str(calls[-1]['input'])) == refer
    assert any(part.get('text') == prompt for item in calls[-1]['input']
               if item.get('role') == 'user' for part in item['content'])
    assert all(not r['round']['outputTaskIds'] for r in (first, second, request))


def test_quoted_caption_in_empty_conversation_never_becomes_a_future_reference(repo, monkeypatch):
    calls = provider(monkeypatch, [reply(text_result('OK'))] * 3)
    parent = None
    for index, prompt in enumerate(('逐字写“第三轮报名开始”', '改成蓝色。', '微调字号。')):
        request = submit(repo, f'caption-{index}', prompt, parent=parent)
        assert request['state'] == 'completed' and len(calls) == index + 1
        assert pixels(calls[-1]) == []
        parent = request['round_id']


def test_legacy_large_address_cannot_wrap_to_a_real_ancestor(repo, monkeypatch):
    calls = provider(monkeypatch, [reply(text_result('OK')), reply(text_result('OK'))])
    first = submit(repo, 'first', '新任务：紫图', color='purple')
    missing = submit(repo, 'second', '新任务：请参考第4294967297轮的光线。', parent=first['round_id'])
    assert missing['state'] == 'failed' and missing['error']['code'] == 'reference_missing'
    with connect(repo.library) as conn:
        conn.execute("UPDATE agent_rounds SET data=json_remove(data,'$._roundSources') WHERE request_id='second'")
    followup = submit(repo, 'next', '继续调整。', parent=missing['round_id'])
    assert followup['state'] == 'failed' and followup['error']['code'] == 'reference_missing'
    assert len(calls) == 1


def test_chinese_and_decimal_references_freeze_same_target_with_prior_native_result(repo, monkeypatch):
    set_mode(repo, 'native')
    prompts = ('请参考第1轮的光线。', '请参考第一轮的光线。', '请参考第1轮的原图。',
               '请参考第1轮的配色。', '请特别参考第1轮的照片。', '请重点参考第1轮的照片。')
    calls = provider(monkeypatch, [reply(text_result('OK')), reply(image_result())]
                     + [reply(text_result('OK'))] * len(prompts))
    first = submit(repo, 'a', '第一张合成图', color='green')
    second = submit(repo, 'b', '新任务：合成图', parent=first['round_id'], color='purple', generate=True)
    assert second['state'] == 'completed' and len(second['round']['outputTaskIds']) == 1
    references = [repo.data_url(r['round']['inputImageIds'][0]) for r in (first, second)]
    for index, prompt in enumerate(prompts):
        request = submit(repo, f'c-{index}', prompt, parent=second['round_id'])
        assert request['state'] == 'completed' and len(calls) == 3 + index
        target = request['round']['taskContext']['target']
        assert target['source']['kind'] == 'upload' and target['assetId'] == second['round']['inputImageIds'][0]
        assert pixels(calls[-1]) == references
        assert [row['role'] for row in prepare_context(repo, request).diagnostics['pixelBindings']] == [
            'reference', 'editing_target']


@pytest.mark.parametrize('number', ['二', '2'])
@pytest.mark.parametrize('deleted', [0, 1])
@pytest.mark.parametrize('legacy', ['none', 'before', 'after'])
def test_whole_round_binding_survives_reindex_or_fails_for_removed_source(
        repo, monkeypatch, number, deleted, legacy):
    calls = provider(monkeypatch, [reply(text_result('OK'))] * 5)
    rows = []
    for color in ('red', 'blue', 'green'):
        rows.append(submit(repo, color, f'新任务：{color}', color=color,
                           parent=rows[-1]['round_id'] if rows else None))
    prompt = f'新任务：请参考第{number}轮的光线。'
    fourth = submit(repo, 'd', prompt, parent=rows[-1]['round_id'])
    blue = repo.data_url(rows[1]['round']['inputImageIds'][0])
    assert len(calls) == 4 and pixels(calls[-1]) == [blue]
    if legacy == 'after':
        # Old installations already renumbered the conversation before this
        # version. Only the original request still names the true ancestors.
        repo.delete('conversation', rows[deleted]['round_id'])
    if legacy != 'none':
        with connect(repo.library) as conn:
            conn.execute("UPDATE agent_rounds SET data=json_remove(data,'$._roundSources') WHERE request_id='d'")
    if legacy != 'after':
        repo.delete('conversation', rows[deleted]['round_id'])
    followup = submit(repo, 'e', '调整细节。', parent=fourth['round_id'])
    assert repo.request('d')['round']['prompt'] == prompt
    assert repo.request('d')['history'] == fourth['history']
    if deleted == 1:
        assert followup['state'] == 'failed' and followup['error']['code'] == 'reference_missing'
        assert len(calls) == 4
    else:
        assert followup['state'] == 'completed' and len(calls) == 5
        assert pixels(calls[-1]) == [blue]
        assert '新任务：green' not in str(calls[-1]['input'])
        assert '"originalToCurrentRound":{"2":1}' in str(calls[-1]['input'])


def test_same_index_on_sibling_branch_cannot_replace_a_deleted_round(repo, monkeypatch):
    calls = provider(monkeypatch, [reply(text_result('OK'))] * 5)
    root = submit(repo, 'root', '新任务：红色', color='red')
    blue = submit(repo, 'blue', '新任务：蓝色', parent=root['round_id'], color='blue')
    green = submit(repo, 'green', '新任务：绿色', parent=root['round_id'], color='green')
    branch = submit(repo, 'branch', '新任务：参考第二轮的光线。', parent=blue['round_id'])
    assert pixels(calls[-1]) == [repo.data_url(blue['round']['inputImageIds'][0])]
    repo.delete('conversation', blue['round_id'])
    followup = submit(repo, 'missing', '继续调整细节。', parent=branch['round_id'])
    assert followup['state'] == 'failed' and followup['error']['code'] == 'reference_missing'
    assert len(calls) == 4
    other = submit(repo, 'other', '新任务：参考第二轮的光线。', parent=green['round_id'])
    assert other['state'] == 'completed' and len(calls) == 5
    assert pixels(calls[-1]) == [repo.data_url(green['round']['inputImageIds'][0])]
