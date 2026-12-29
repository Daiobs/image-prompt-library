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
