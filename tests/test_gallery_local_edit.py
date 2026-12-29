"""Local edits use the paid queue once, only after a verified selection."""
import base64
import hashlib
import io
import sqlite3
import time

import pytest
from PIL import Image

from backend.schemas import GenerationJobCreate
from backend.services.generation_jobs import GenerationJobRepository
from scripts import preview_agent
from test_agent_recipe_asset_cycle import capture_provider
from test_preview_agent import preview

BASE = '/api/generation-jobs'
HEADERS = {'Idempotency-Key': 'local_edit_test'}


def inline(data):
    return 'data:image/png;base64,' + base64.b64encode(data).decode()


def example(library, source=None):
    repo = GenerationJobRepository(library)
    root = repo.create_job(GenerationJobCreate(prompt_text='original', provider='manual_upload'))
    source = source or preview_agent.synthetic_png()
    with Image.open(io.BytesIO(source)) as decoded:
        fmt = decoded.format.lower()
    root = repo.stage_result(root.id, source, 'source.' + fmt)
    return root, dict(provider='openai_compatible', mode='image_edit', model='gpt-image-preview',
                      prompt_text='  paint this area\n', parameters=dict(
                          compatible_profile_id='preview', protocol='openai_compatible', service_preset='generic',
                          output_format='png', size='auto', quality='auto',
                          input_images=[dict(source='uploaded', edit_parent_id=root.id,
                                             data_url=inline(source).replace('image/png', 'image/' + fmt))],
                          local_edit=dict(version=1, width=384, height=256, strokes=[
                              dict(action='paint', radius=.12, points=[[.25, .5]]),
                              dict(action='erase', radius=.02, points=[[.25, .5]])])))


def submit(client, body):
    response = client.post(BASE, json=body, headers=HEADERS)
    return wait_job(client, response)


def wait_job(client, response):
    assert response.status_code == 200, response.text
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        job = client.get(BASE + '/' + response.json()['id']).json()
        if job['status'] not in ('queued', 'running') or job['metadata'].get('local_result_recovery'):
            return job
        time.sleep(.025)
    raise AssertionError('worker did not finish')


def test_local_edit_queue_mask_protected_pixels_versions_and_collection(preview, monkeypatch):
    client, provider, _, library = preview
    calls = capture_provider(provider, monkeypatch)
    root, body = example(library)
    job = submit(client, body)
    assert job['status'] == 'succeeded', job.get('error')
    assert submit(client, body)['id'] == job['id']
    assert len(calls) == 1 and calls[0][0].endswith('/images/edits')
    parts = dict(calls[0][1])
    source = (library / root.result_path).read_bytes()
    assert parts['image[]'] == source == preview_agent.synthetic_png()
    assert parts['prompt'].decode() == job['prompt_text'] == body['prompt_text']
    assert 'partial_images' not in parts and 'stream' not in parts
    mask = Image.open(io.BytesIO(parts['mask'])).getchannel('A')
    assert mask.getpixel((96, 128)) == 255 and mask.getpixel((110, 128)) == 0
    assert hashlib.sha256(parts['mask']).hexdigest() == job['metadata']['gallery_edit']['mask_sha256']
    assert job['parameters']['local_edit'] == body['parameters']['local_edit']
    poll = client.get(BASE, params={'prepare_references': False, 'gallery': True}).json()
    summary = next(row for row in poll['jobs'] if row['id'] == job['id'])
    assert summary['parameters']['local_edit'] == {'summary': True}
    assert 'strokes' not in str(summary)
    frozen = job['parameters']['input_images'][0]
    assert 'data_url' not in frozen and (library / frozen['result_path']).read_bytes() == source
    output = library / job['result_path']
    before = Image.open(io.BytesIO(source)).convert('RGBA')
    actual = Image.open(output).convert('RGBA')
    assert before.size == actual.size
    assert before.getpixel((110, 128)) != actual.getpixel((110, 128))
    assert Image.composite(before, actual, mask).tobytes() == actual.tobytes()
    assert not list(output.parent.glob('edit-proposal-*'))
    path = BASE + '/' + job['id']
    versions = client.get(path + '/versions').json()
    assert [(v['id'], v['parent_id']) for v in versions] == [(root.id, None), (job['id'], root.id)]
    saved = client.post(path + '/accept-as-new-item', headers={'Idempotency-Key':'save_edit'}).json()
    assert saved['item']['prompts'][0]['text'] == body['prompt_text']
    assert (library / saved['item']['images'][0]['original_path']).read_bytes() == output.read_bytes()
    assert provider.counts['images'] == 1 and provider.counts['responses'] == 0


@pytest.mark.parametrize('fmt', ['jpeg', 'webp'])
def test_local_edit_normalizes_wire_format_only(preview, monkeypatch, fmt):
    client, provider, _, library = preview
    calls = capture_provider(provider, monkeypatch)
    original = preview_agent.synthetic_image(0, output_format=fmt)
    root, body = example(library, original)
    job = submit(client, body)
    assert job['status'] == 'succeeded'
    assert len(calls) == 1
    parts = dict(calls[0][1])
    source = Image.open(io.BytesIO(original)).convert('RGBA')
    sent = Image.open(io.BytesIO(parts['image[]']))
    mask = Image.open(io.BytesIO(parts['mask']))
    assert sent.format == mask.format == 'PNG' and sent.size == mask.size == source.size
    assert sent.convert('RGBA').tobytes() == source.tobytes()
    assert (library / job['parameters']['input_images'][0]['result_path']).read_bytes() == original
    assert (library / root.result_path).read_bytes() == original


def test_invalid_edits_blocked_before_dispatch(preview):
    client, provider, _, library = preview
    root, body = example(library)
    params = body['parameters']
    assert client.post(BASE, json=body).status_code == 409
    assert client.post(BASE + '/sets', headers=HEADERS, json=dict(job=body, count=3)).status_code == 409
    for override in [dict(input_images=[]), dict(input_images=params['input_images'] * 2),
                     dict(input_images=[dict(params['input_images'][0], data_url=inline(preview_agent.synthetic_png(2)))]),
                     dict(local_edit=dict(params['local_edit'], strokes=[])), dict(size='1024x1024'),
                     dict(service_preset='muse')]:
        result = client.post(BASE, headers=HEADERS, json=dict(body, parameters=dict(params, **override)))
        assert result.status_code == 409, result.text
    assert provider.counts['images'] == 0 and provider.counts['responses'] == 0
    assert (library / root.result_path).read_bytes() == preview_agent.synthetic_png()


def test_local_edit_keeps_uncomposed_proposal_without_replay(preview, monkeypatch):
    client, provider, _, library = preview
    root, body = example(library)
    output = io.BytesIO()
    Image.new('RGB', (80, 80), 'lime').save(output, 'PNG')
    monkeypatch.setattr(preview_agent, 'synthetic_image', lambda *a, **kw: output.getvalue())
    job = submit(client, body)
    assert job['status'] == 'failed' and not job['result_path']
    assert job['metadata']['failure']['outcomeUnknown']
    assert job['metadata']['error_diagnostics']['http_status'] == 200
    assert '未能安全合成' in job['metadata']['failure']['message']
    assert submit(client, body)['id'] == job['id']
    assert [p.read_bytes() for p in library.rglob('edit-proposal-*')] == [output.getvalue()]
    assert client.post(BASE + '/' + job['id'] + '/run').status_code == 409
    for action in ('retry', 'discard-and-retry'):
        assert client.post(BASE + '/' + job['id'] + '/' + action).status_code == 409
    assert provider.counts['images'] == 1 and provider.counts['responses'] == 0


def test_explicit_retry_after_refusal_keeps_original_and_selection(preview, monkeypatch):
    client, provider, _, library = preview
    calls = capture_provider(provider, monkeypatch)
    root, body = example(library)
    body['prompt_text'] = 'preview-fail-once-local'
    failed = submit(client, body)
    assert failed['status'] == 'failed' and len(calls) == 1
    retry = wait_job(client, client.post(BASE + '/' + failed['id'] + '/retry'))
    assert retry['status'] == 'succeeded', retry.get('error')
    assert retry['metadata']['gallery_edit']['parent_id'] == root.id
    assert len(calls) == 2 and provider.counts['responses'] == 0
    assert calls[0] == calls[1]


def test_local_edit_recovers_composite_not_raw_proposal(preview, monkeypatch):
    client, provider, _, library = preview
    root, body = example(library)
    def locked(*args, **kwargs):
        raise sqlite3.OperationalError('synthetic lock')
    with monkeypatch.context() as patch:
        patch.setattr(GenerationJobRepository, '_register_local_result', locked)
        job = submit(client, body)
        assert job['metadata']['local_result_recovery']['can_recover']
    repo = GenerationJobRepository(library)
    recovered = repo.recover_local_result(job['id'])
    assert recovered.status == 'succeeded'
    assert repo.recover_local_result(job['id']).result_sha256 == recovered.result_sha256
    original = Image.open(library / root.result_path).convert('RGBA')
    result = Image.open(library / recovered.result_path).convert('RGBA')
    assert original.getpixel((100, 180)) == result.getpixel((100, 180))
    assert original.getpixel((110, 128)) != result.getpixel((110, 128))
    assert provider.counts['images'] == 1 and provider.counts['responses'] == 0
