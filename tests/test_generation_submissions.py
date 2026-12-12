import base64
import json
import sqlite3
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.db import connect
from backend.main import create_app
from backend.services import generation_queue as queue
from backend.services.generation_jobs import GenerationJobRepository
from backend.services.openai_compatible import OpenAICompatibleConfig, OpenAICompatibleProvider
from test_generation_jobs import png_bytes
from test_gallery_reaccept import staged

BASE = '/api/generation-jobs'
HEADERS = {'Idempotency-Key': 'action_82d011'}
PROMPT = '  Blue cup\n\nhand painted  '


@pytest.mark.parametrize('count', [1, 3])
def test_lost_submission_and_concurrent_requests_dispatch_only_original_batch(tmp_path, monkeypatch, count):
    library = tmp_path / 'library'
    client = TestClient(create_app(library_path=library))
    config = OpenAICompatibleConfig(library_path=library)
    config.save({'base_url': 'https://synthetic.invalid', 'api_key': 'synthetic', 'model': 'test-model'})
    pending = deque()
    posts = []

    def respond(request):
        posts.append((request.method, request.url.path))
        assert json.loads(request.content)['n'] == 1
        return httpx.Response(200, json={'data': [{'b64_json': base64.b64encode(png_bytes()).decode()}]})

    def submit(function, *args):
        pending.append((function, args))
        return Future()

    monkeypatch.setattr(queue._executor, 'submit', submit)
    for attr, empty in [('_active', set()), ('_active_providers', {}), ('_futures', {})]:
        monkeypatch.setattr(queue, attr, empty)
    job = {'provider': 'openai_compatible', 'model': 'test-model', 'prompt_text': PROMPT}
    path = BASE if count == 1 else BASE + '/sets'
    payload = job if count == 1 else {'count': count, 'job': job}
    def ids(response):
        assert response.status_code == 200, response.text
        record = response.json()
        return [j['id'] for j in record['jobs']] if count > 1 else [record['id']]
    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        provider = OpenAICompatibleProvider(config, transport)
        monkeypatch.setattr('backend.services.openai_compatible.OpenAICompatibleProvider', lambda **_: provider)
        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = pool.map(lambda _: client.post(path, headers=HEADERS, json=payload), range(2))
        assert ids(a) == ids(b)
        assert len(pending) == count
        while pending:
            function, args = pending.popleft()
            function(*args)
        other = TestClient(create_app(library_path=library))
        receipt = other.get(BASE + '/submissions/action_82d011')
        assert ids(receipt) == ids(a)
        results = receipt.json()['jobs'] if count > 1 else [receipt.json()]
        assert all(j['status'] == 'succeeded' and j['result_sha256'] for j in results)
        assert all(j['prompt_text'] == PROMPT and '_queued_target' not in j['metadata'] for j in results)
        assert all((library / j['result_path']).read_bytes() == png_bytes() for j in results)
        assert ids(other.post(path, headers=HEADERS, json=payload)) == ids(a)
        assert other.post(BASE, headers=HEADERS, json={**job, 'prompt_text': PROMPT.strip()}).status_code == 409
        assert other.post(BASE + '/sets', headers=HEADERS, json={'job': job, 'count': 5}).status_code == 409
        assert not pending
        assert posts == [('POST', '/v1/images/generations')] * count
    with connect(library) as db:
        assert db.execute('SELECT count(*) FROM generation_jobs').fetchone()[0] == count
        assert db.execute('SELECT count(*) FROM generation_sets').fetchone()[0] == int(count > 1)
        row = db.execute('SELECT * FROM generation_submissions').fetchone()
        assert len(row['fingerprint']) == 64 and 'Blue cup' not in str(tuple(row))


def test_identity_and_payload_conflicts_do_not_rebuild_references(tmp_path):
    client = TestClient(create_app(library_path=tmp_path / 'library'))
    data = {'prompt_text': PROMPT, 'parameters': {'output_compression': 0}, 'reference_image_ids': ['a', 'b']}
    original = client.post(BASE, headers=HEADERS, json=data).json()
    for change in [{'reference_image_ids': ['b','a']}, {'parameters': {}}, {'prompt_text': PROMPT.strip()}]:
        assert client.post(BASE, headers=HEADERS, json={**data, **change}).status_code == 409
    assert client.post(BASE, headers={'Idempotency-Key':'bad/key'}, json=data).status_code == 422
    assert client.get(BASE + '/submissions/not_found').status_code == 404
    assert client.post(BASE, headers={'Idempotency-Key': 'intentional_new'}, json=data).json()['id'] != original['id']
    assert client.get(BASE).json()['total'] == 2


def test_receipt_insert_and_job_rollback_together(tmp_path):
    library = tmp_path / 'library'
    client = TestClient(create_app(library_path=library))
    with connect(library) as db:
        db.execute("CREATE TRIGGER fail_job BEFORE INSERT ON generation_jobs BEGIN SELECT RAISE(ABORT, 'injected'); END")
    with pytest.raises(sqlite3.IntegrityError, match='injected'):
        client.post(BASE, headers=HEADERS, json={'prompt_text': PROMPT})
    with connect(library) as db:
        assert db.execute('SELECT count(*) FROM generation_submissions').fetchone()[0] == 0
        db.execute('DROP TRIGGER fail_job')
    assert client.post(BASE, headers=HEADERS, json={'prompt_text': PROMPT}).status_code == 200


def test_save_receipt_preserves_original_item_and_respects_deletion(tmp_path, monkeypatch):
    library = tmp_path / 'library'
    client = TestClient(create_app(library_path=library))
    job, prompt, _ = staged(client)
    notifications = []
    monkeypatch.setattr('backend.routers.generation_jobs.enqueue_metadata_jobs', notifications.append)
    endpoint = BASE + '/' + job['id'] + '/accept-as-new-item'
    payload = {'title': 'blue'}
    first = client.post(endpoint, headers=HEADERS, json=payload).json()
    replay = client.post(endpoint, headers=HEADERS, json=payload)
    assert replay.status_code == 200
    receipt = client.get(BASE + '/submissions/action_82d011').json()
    assert receipt['item']['id'] == replay.json()['item']['id'] == first['item']['id']
    assert receipt['item']['prompts'][0]['text'] == prompt
    assert len(notifications) == 1
    assert client.post(endpoint, headers=HEADERS, json={'title':'other'}).status_code == 409
    assert client.post(endpoint, json=payload).status_code == 409
    assert client.get('/api/items').json()['total'] == 1
    item = '/api/items/' + first['item']['id']
    assert client.delete(item).status_code == 200
    assert client.delete(item + '/permanent', params={'confirmed':True}).status_code == 200
    assert client.post(endpoint, headers=HEADERS, json=payload).status_code == 409
    assert client.get('/api/items').json()['total'] == 0
    assert client.post(endpoint, headers={'Idempotency-Key':'new_save'}, json=payload).status_code == 200


def test_replayed_batch_does_not_include_later_retries(tmp_path):
    library = tmp_path / 'library'
    client = TestClient(create_app(library_path=library))
    data = {'job': {'prompt_text': PROMPT, 'provider': 'test_provider'}, 'count': 3}
    first = client.post(BASE + '/sets', headers=HEADERS, json=data).json()
    original = [j['id'] for j in first['jobs']]
    repo = GenerationJobRepository(library)
    repo.mark_failed(original[1], 'synthetic failure')
    replacement = repo.retry_failed_job(original[1])
    for result in (client.get(BASE + '/submissions/action_82d011'),
                   client.post(BASE + '/sets', headers=HEADERS, json=data)):
        assert [j['id'] for j in result.json()['jobs']] == original
        assert result.json()['failed'] == 1
    history = client.get(BASE + '/sets/' + first['generation_group_id']).json()
    assert len(history['jobs']) == 4 and replacement.id in {j['id'] for j in history['jobs']}


def test_same_pixels_accepted_twice_keep_each_original_job(tmp_path):
    library = tmp_path / 'library'
    client = TestClient(create_app(library_path=library))
    seed, _, _ = staged(client, 'red')
    target = client.post(BASE + '/' + seed['id'] + '/accept-as-new-item').json()['item']['id']
    outputs = []
    for key in ['left', 'right']:
        job, _, _ = staged(client, 'blue')
        response = client.post(BASE + '/' + job['id'] + '/accept-into-item',
                               json={'item_id': target}, headers={'Idempotency-Key':key})
        assert response.status_code == 200, response.text
        outputs.append(response.json()['job'])
    assert outputs[0]['accepted_image_id'] == outputs[1]['accepted_image_id']
    for key, job in zip(['left', 'right'], outputs):
        receipt = client.get(BASE + '/submissions/' + key).json()
        assert receipt['job']['id'] == job['id'] and receipt['item']['id'] == target


def test_stale_save_claim_cannot_change_recipe_and_action_id_is_hashed(tmp_path):
    from backend.services.generation_submissions import Submission
    from backend.schemas import GenerationJobAcceptAsNewItemRequest
    library = tmp_path / 'library'
    client = TestClient(create_app(library_path=library))
    job, _, _ = staged(client)
    repo = GenerationJobRepository(library)
    payload = GenerationJobAcceptAsNewItemRequest(title='Synthetic title')
    action = Submission.for_action('action_82d011', 'accept', [job['id'], 'new', payload.model_dump()])
    repo._claim_acceptance(job['id'], require_source_item=False, submission=action)
    with connect(library) as db:
        db.execute("""UPDATE generation_jobs SET metadata=json_set(metadata,
                      '$._generation_accept_claim_at','2020-01-01T00:00:00Z') WHERE id=?""", (job['id'],))
    path = BASE + '/' + job['id'] + '/accept-as-new-item'
    assert client.post(path, headers=HEADERS, json={'title':'changed'}).status_code == 409
    assert 'action_82d011' not in json.dumps(repo.get_job(job['id']).metadata)
    assert client.post(path, headers=HEADERS, json=payload.model_dump()).status_code == 200
    with connect(library) as db:
        assert len(db.execute('SELECT request_id FROM generation_submissions').fetchone()[0]) == 64
    assert client.get('/api/items').json()['total'] == 1
