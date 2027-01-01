import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import ts from 'typescript';
import { submissionClient } from './frontend-generation-submission-fixture.mjs';

test('a mismatched local edit receipt stays pending across reload and resolves by GET only', async () => {
  const shared = new Map(), tab = new Map(), methods = [];
  const composer = 'local-edit-gen_original';
  const body = {mode:'image_edit', parameters:{local_edit:{version:1}}, prompt_text:'private'};
  let parent_id = 'gen_other';
  const fetch = async (_, init) => {
    methods.push(init.method);
    return Response.json({...body, id:'gen_edited', metadata:{gallery_edit:{parent_id}}});
  };
  const api = submissionClient(fetch, shared, tab);
  await assert.rejects(api.createGenerationJob(body, composer), e => !!e.pendingSubmission);
  const pending = api.pendingGeneration(composer);
  assert.ok(pending?.id);
  assert.equal(api.pendingGeneration('gallery'), undefined);
  assert.ok(!JSON.stringify([...tab]).includes('private'));
  const reload = submissionClient(fetch, shared, tab);
  await assert.rejects(reload.createGenerationJob(body, composer), e => e.pendingSubmission?.id === pending.id);
  parent_id = 'gen_original';
  assert.equal((await reload.checkSubmission(pending)).id, 'gen_edited');
  assert.equal(reload.pendingGeneration(composer), undefined);
  assert.deepEqual(methods, ['POST','GET','GET','GET']);
});

test('a lost masked edit remains bound to its parent after the tab closes, even with new strokes', async () => {
  const shared = new Map(), methods = [];
  const composer = 'local-edit-gen_original';
  const body = {mode:'image_edit', parameters:{local_edit:{version:1, strokes:[1]}}, prompt_text:'private'};
  let offline = true;
  const fetch = async (url, init) => {
    methods.push(init.method);
    if (offline) throw Error('lost response');
    return Response.json({...body, id:'gen_edited', metadata:{gallery_edit:{parent_id:'gen_original'}}});
  };
  const first = submissionClient(fetch, shared);
  await assert.rejects(first.createGenerationJob(body, composer), e => !!e.pendingSubmission);
  const original = first.pendingGeneration(composer);
  const next = submissionClient(fetch, shared);
  assert.deepEqual(next.pendingGeneration(composer), original);
  assert.equal(next.pendingGeneration('local-edit-gen_other'), undefined);
  assert.equal(next.pendingGeneration('gallery'), undefined);
  assert.ok(!JSON.stringify([...shared]).includes('private'));
  await assert.rejects(next.createGenerationJob({...body, prompt_text:'changed'}, composer),
    e => e.pendingSubmission?.id === original.id);
  offline = false;
  assert.equal((await next.checkSubmission(original)).id, 'gen_edited');
  assert.deepEqual(methods, ['POST','GET','GET']);
  assert.equal(shared.size, 0);

  // A late release from the first tab must not free a newer request.
  offline = true;
  await assert.rejects(next.createGenerationJob(body, composer));
  first.releaseSubmission(original);
  const pending = submissionClient(fetch, shared).pendingGeneration(composer);
  assert.ok(pending?.id && pending.id !== original.id);
  assert.equal(pending.id, next.pendingGeneration(composer).id);
});

test('an inline edit receipt left by an older tab prevents a new POST after switching to parent references', async () => {
  const composer = 'local-edit-gen_original';
  const shared = new Map(), calls = [];
  const local_edit = {version:1, strokes:[1]};
  const old = {mode:'image_edit', parameters:{local_edit, input_images:[{
    source:'uploaded', edit_parent_id:'gen_original', data_url:'data:image/png;base64,AAAA',
  }]}};
  const compact = {...old, parameters:{local_edit, input_images:[{
    source:'generated_result', edit_parent_id:'gen_original', edit_parent_sha256:'a'.repeat(64),
  }]}};
  let online = false, conversions = 0;
  const legacy = async () => { conversions++; return old; };
  const fetch = async (url, init) => {
    calls.push([init.method, url]);
    if (!online) throw Error('offline');
    return Response.json({...old, id:'edited', metadata:{gallery_edit:{parent_id:'gen_original'}}});
  };
  // Pre-upgrade browsers kept only the request hash locally after tab close.
  await assert.rejects(submissionClient(fetch, shared).createGenerationJob(old));
  const id = [...shared.values()][0];
  assert.equal(shared.size, 1);
  const current = submissionClient(fetch, shared);
  await assert.rejects(current.createGenerationJob(compact, composer, undefined, legacy),
    error => error.pendingSubmission?.id === id);
  assert.equal(conversions, 1);
  assert.equal(calls.filter(([method]) => method === 'POST').length, 1);
  online = true;
  const pending = current.pendingGeneration(composer);
  assert.equal((await current.checkSubmission(pending)).id, 'edited');
  assert.deepEqual(calls.at(-1), ['GET', '/api/generation-jobs/submissions/' + id]);
  assert.equal(shared.size, 0);
  await current.createGenerationJob(compact, composer, undefined, legacy);
  assert.equal(conversions, 1, 'the identical edit reuses its compatibility digest');
  assert.equal(calls.filter(([method]) => method === 'POST').length, 2);
});

test('an older tab finds the pending masked edit by its inline hash without posting again', async () => {
  const shared = new Map(), posts = [], reads = [];
  const composer = 'local-edit-gen_original';
  const local_edit = {version:1, strokes:[1]};
  const old = {mode:'image_edit', parameters:{local_edit, input_images:[{
    source:'uploaded', edit_parent_id:'gen_original', data_url:'data:image/png;base64,AAAA',
  }]}};
  const compact = {...old, parameters:{local_edit, input_images:[{
    source:'generated_result', edit_parent_id:'gen_original', edit_parent_sha256:'a'.repeat(64),
  }]}};
  const fetch = async (url, init) => {
    if (init.method === 'POST') posts.push(init);
    else reads.push(url);
    throw Error('unconfirmed');
  };
  const current = submissionClient(fetch, shared);
  await assert.rejects(current.createGenerationJob(compact, composer, undefined, async () => old));
  const original = current.pendingGeneration(composer);
  // An old tab knows the inline body hash only, never the new parent scope.
  await assert.rejects(submissionClient(fetch, shared).createGenerationJob(old));
  assert.equal(posts.length, 1);
  assert.deepEqual(JSON.parse(posts[0].body), compact);
  assert.deepEqual(reads, Array(2).fill('/api/generation-jobs/submissions/' + original.id));
  current.releaseSubmission(original);
  assert.equal(shared.size, 0);
});

const source = await readFile(new URL('../frontend/src/utils/editCanvas.ts', import.meta.url), 'utf8');
const js = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;
const editor = {};
new Function('exports', js)(editor);

test('a captured stroke exits at the first crossed edge, including diagonal and corner exits', () => {
  assert.deepEqual(editor.strokeEnd([.5, .5], [1.5, 1]), [1, .75]);
  assert.deepEqual(editor.strokeEnd([0, .75], [-1, 1]), [0, .75]);
  assert.deepEqual(editor.strokeEnd([.25, .25], [-.5, -.5]), [0, 0]);
  assert.deepEqual(editor.strokeEnd([1, .5], [1, -.2]), [1, 0]);
  assert.equal(editor.inside([1, 0]), true);
  assert.equal(editor.inside([1.01, 0]), false);
});

test('pinch keeps the source point under the moving midpoint, clamps pan and resets on fit', () => {
  const move = (camera, scale, start, end) => editor.moveCamera(camera, scale, start, end, [640, 480], [720, 480]);
  const zoomed = move(editor.fit, 2, [50, -30], [60, -20]);
  assert.deepEqual(zoomed, { x: -40, y: 40, zoom: 2 });
  assert.deepEqual(move(zoomed, 1, [0, 0], [-600, 600]), { x: -280, y: 240, zoom: 2 });
  assert.deepEqual(move(zoomed, .1, [30, 25], [0, 0]), editor.fit);
  assert.equal(move(zoomed, 10, [0, 0], [0, 0]).zoom, 8);
});

test('mask follows original pixel centres with inclusive brush diameter in either orientation', () => {
  assert.deepEqual(editor.pixelPoint([.5, .5], 80, 60), [40.5, 30.5]);
  assert.deepEqual(editor.pixelPoint([0, 1], 60, 80), [.5, 79.5]);
  assert.equal(editor.brushDiameter(.025, 80, 60), 5);
  assert.equal(editor.brushDiameter(.025, 60, 80), 5);
  assert.equal(editor.brushDiameter(.001, 80, 60), 3);
});
