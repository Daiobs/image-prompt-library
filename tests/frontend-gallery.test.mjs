import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import ts from 'typescript';
import { IDBFactory, IDBObjectStore } from 'fake-indexeddb';
import { zipSync, unzipSync } from 'fflate';
import { clientCode, setReceipt, submissionClient } from './frontend-generation-submission-fixture.mjs';

const modules = new Map();
async function loadTs(relative) {
  const url = new URL(relative, import.meta.url);
  if (modules.has(url.href)) return modules.get(url.href);
  const source = await readFile(url, 'utf8');
  const js = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } }).outputText;
  const dependencies = new Map();
  for (const match of js.matchAll(/require\("([^"]+)"\)/g)) {
    const dependency = new URL(`${match[1]}.ts`, url);
    dependencies.set(match[1], await loadTs(dependency.href));
  }
  const module = { exports: {} };
  new Function('require', 'module', 'exports', js)(name => dependencies.get(name), module, module.exports);
  modules.set(url.href, module.exports);
  return module.exports;
}
const recipe = await loadTs('../frontend/src/utils/galleryRecipe.ts');
const agentGalleryBridge = await loadTs('../frontend/src/utils/agentGalleryBridge.ts');
const drafts = await loadTs('../frontend/src/utils/galleryDraft.ts');
const localRecovery = await loadTs('../frontend/src/utils/localResultRecovery.ts');
const compatible = await loadTs('../frontend/src/utils/compatibleRecipe.ts');
const references = await loadTs('../frontend/src/utils/recipeInputs.ts');
const preferences = await loadTs('../frontend/src/utils/generationPreferences.ts');
const profileSettings = await loadTs('../frontend/src/utils/profileSettings.ts');
const templates = await loadTs('../frontend/src/utils/promptTemplateVariables.ts');
const generationSiblings = await loadTs('../frontend/src/utils/generationSiblings.ts');
const history = await loadTs('../frontend/src/utils/galleryHistory.ts');
const queueHistory = await loadTs('../frontend/src/utils/generationQueueHistory.ts');
const allGalleryStatuses = 'queued,running,succeeded,accepted,failed,cancelled';
const isAllGallery = params => params.statuses === allGalleryStatuses;
const originalPrompt = '  原文\r\n\nB & <tag>\t ';
const historicalJob = (change = {}) => ({
  id: 'historical', provider: 'openai_compatible', mode: 'text_to_image', prompt_text: originalPrompt,
  status: 'succeeded', model: 'gateway-original-alias', created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z',
  parameters: { compatible_profile_id: 'original-api', model: 'gateway-original-alias', quality: 'max', size: '2560x3840', background: 'opaque', output_format: 'webp', output_compression: 0 },
  ...change,
});
const input = (id, extra = {}) => ({ id, name: id, source: 'uploaded', previewUrl: `data:image/png;base64,${id}`, dataUrl: `data:image/png;base64,${id}`, ...extra });

test('history restoration and submission preserve original provider, exact prompt, custom pixels and zero compression', () => {
  const job = historicalJob();
  const frozen = [input('first'), input('second')];
  const draft = recipe.draftFromJob(job, frozen);
  const payload = recipe.galleryPayload(draft, 4);
  assert.equal(payload.prompt_text, originalPrompt);
  assert.equal(payload.provider, job.provider);
  assert.equal(payload.parameters.compatible_profile_id, 'original-api');
  assert.equal(payload.model, 'gateway-original-alias');
  assert.equal(payload.parameters.size, '2560x3840');
  assert.equal(payload.parameters.output_compression, 0);
  assert.equal(payload.parameters.output_format, 'webp');
  assert.equal(payload.parameters.quality, 'max');
  assert.deepEqual(payload.parameters.input_images.map(image => image.id), ['first', 'second']);
  assert.deepEqual(payload.parameters.input_images.map(image => image.data_url), frozen.map(image => image.dataUrl));
  assert.equal(payload.mode, 'image_edit');
  assert.equal(recipe.galleryJobPrompt({ ...job, edited_prompt_text: '' }), '');
});

test('recorded request metadata wins over newer defaults and a deleted API never follows another profile', () => {
  const draft = recipe.draftFromJob(historicalJob({ metadata: { requested: { compatible_profile_id: 'deleted-original', model: 'full-model-original', size: '2048x1152', output_compression: 0 } } }), []);
  const payload = recipe.galleryPayload(draft, 4);
  assert.equal(draft.profileId, 'deleted-original');
  assert.equal(payload.model, 'full-model-original');
  assert.equal(payload.parameters.size, '2048x1152');
  assert.equal(payload.parameters.output_compression, 0);
  assert.equal(recipe.draftFromJob(historicalJob({ parameters: {} }), []).profileId, 'legacy');
});

test('missing and over-limit original references stop submission without dropping or reordering slots', () => {
  const missing = [input('first', { missing: true }), input('second')];
  const draft = recipe.draftFromJob(historicalJob(), missing);
  assert.throws(() => recipe.galleryPayload(draft, 4), /参考图缺失/);
  assert.deepEqual(draft.inputs, missing);
  const tooMany = recipe.draftFromJob(historicalJob(), [input('a'), input('b'), input('c')]);
  assert.throws(() => recipe.galleryPayload(tooMany, 2), /最多接受 2/);
  assert.equal(tooMany.inputs.length, 3);
});

test('auto4k resolves before submission, conflicting ratios stop locally, PNG omits compression', () => {
  const draft = recipe.draftFromJob(historicalJob(), []);
  draft.prompt = '宽高比 9:16'; draft.recipe.size_mode = 'auto4k'; draft.recipe.output_format = 'png';
  const payload = recipe.galleryPayload(draft, 4);
  assert.equal(payload.parameters.size, '2160x3840');
  assert.equal(payload.parameters.output_compression, undefined);
  assert.equal(payload.parameters.size_mode, 'auto4k');
  assert.equal(draft.recipe.size, '2560x3840', 'building a request must not mutate the saved recipe');
  draft.prompt = '9:16 and 16:9';
  assert.throws(() => recipe.galleryPayload(draft, 4), /冲突比例/);
});

test('history search respects edited prompt and exact status without mutating jobs', () => {
  const job = historicalJob({ edited_prompt_text: '  New prompt\n' });
  assert.equal(recipe.galleryMatches(job, 'NEW', 'succeeded'), true);
  assert.equal(recipe.galleryMatches(job, '原文', ''), false);
  assert.equal(recipe.galleryMatches(job, '', 'accepted'), false);
  assert.equal(job.prompt_text, originalPrompt);
});

test('enabled templates retain exact source, language and values while resolving the request and auto4k ratio', () => {
  const template = '  {{subject}}\r\n宽高比 {{ratio}}\t ';
  const draft = recipe.draftFromJob(historicalJob(), []);
  draft.prompt = template; draft.promptLanguage = 'zh_hans';
  draft.templateValues = { subject: '  猫  ', ratio: '9:16', unused: 'not-a-variable' };
  draft.recipe.size = 'auto'; draft.recipe.size_mode = 'auto4k';
  const payload = recipe.galleryPayload(draft, 4, undefined, true);
  const resolved = '    猫  \r\n宽高比 9:16\t ';
  assert.equal(payload.prompt_text, template);
  assert.equal(payload.edited_prompt_text, resolved);
  assert.equal(payload.prompt_language, 'zh_hans');
  assert.equal(payload.parameters.prompt_template, template);
  assert.equal(payload.parameters.prompt_template_resolved_text, resolved);
  assert.deepEqual(payload.parameters.prompt_template_values, { subject: '  猫  ', ratio: '9:16' });
  assert.equal(payload.parameters.size, '2160x3840');
  const restored = recipe.draftFromJob({ ...historicalJob(), ...payload }, []);
  assert.equal(restored.prompt, template);
  assert.equal(restored.promptLanguage, 'zh_hans');
  assert.deepEqual(restored.templateValues, payload.parameters.prompt_template_values);
  assert.equal(recipe.galleryJobPrompt({ ...historicalJob(), ...payload }), resolved);
});

test('disabled templates preserve literal braces and enabled empty variables block before submission', () => {
  const draft = recipe.draftFromJob(historicalJob(), []);
  draft.prompt = '\n {{subject}}\t ';
  const literal = recipe.galleryPayload(draft, 4, undefined, false);
  assert.equal(literal.prompt_text, draft.prompt);
  assert.equal(literal.edited_prompt_text, undefined);
  assert.equal(literal.parameters.prompt_template, undefined);
  assert.throws(() => recipe.galleryPayload(draft, 4, undefined, true), /填写所有提示词变量/);
  draft.templateValues = { subject: '   ' };
  assert.throws(() => recipe.galleryPayload(draft, 4, undefined, true), /填写所有提示词变量/);
});

test('restored auto-size requests retain the recorded aspect ratio and prompt-injection policy', () => {
  const job = historicalJob({ parameters: { ...historicalJob().parameters, size: 'auto', requested_aspect_ratio: '9:16', aspect_ratio_prompt_injection: true } });
  const payload = recipe.galleryPayload(recipe.draftFromJob(job, []), 4);
  assert.equal(payload.parameters.size, 'auto');
  assert.equal(payload.parameters.requested_aspect_ratio, '9:16');
  assert.equal(payload.parameters.aspect_ratio_prompt_injection, true);
  const metadataJob = { ...job, metadata: { requested: { requested_aspect_ratio: '3:4', aspect_ratio_prompt_injection: false } } };
  const recorded = recipe.galleryPayload(recipe.draftFromJob(metadataJob, []), 4);
  assert.equal(recorded.parameters.requested_aspect_ratio, '3:4');
  assert.equal(recorded.parameters.aspect_ratio_prompt_injection, false);
});

test('optional composer draft round-trips ordered references without making API requests, then can be cleared', async t => {
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'indexedDB');
  Object.defineProperty(globalThis, 'indexedDB', { configurable: true, value: new IDBFactory() });
  t.after(() => { if (previous) Object.defineProperty(globalThis, 'indexedDB', previous); else delete globalThis.indexedDB; });
  t.mock.method(globalThis, 'fetch', () => { throw Error('drafts must never call a service'); });
  const draft = { ...recipe.draftFromJob(historicalJob(), [input('first'), input('second')]), aspectRatio: '9:16', aspectInjection: false };
  draft.recipe.size = 'auto';
  assert.equal(await drafts.readGalleryDraft(), undefined);
  await drafts.saveGalleryDraft(draft);
  const restored = await drafts.readGalleryDraft();
  assert.deepEqual(JSON.parse(JSON.stringify(recipe.galleryPayload(restored, 4))), JSON.parse(JSON.stringify(recipe.galleryPayload(draft, 4))));
  await drafts.saveGalleryDraft(undefined);
  assert.equal(await drafts.readGalleryDraft(), undefined);
});

test('malformed stored drafts do not reach the composer and unknown fields are not restored', async t => {
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'indexedDB');
  Object.defineProperty(globalThis, 'indexedDB', { configurable: true, value: new IDBFactory() });
  t.after(() => { if (previous) Object.defineProperty(globalThis, 'indexedDB', previous); else delete globalThis.indexedDB; });
  // Simulate an old/corrupt value outside the application's typed write path.
  await drafts.readGalleryDraft();
  const db = await new Promise((resolve, reject) => { const request = indexedDB.open('image-prompt-library-workspace-draft', 1); request.onsuccess = () => resolve(request.result); request.onerror = () => reject(request.error); });
  for (const value of [{}, { prompt: 'old', inputs: 'invalid' }, { ...recipe.emptyGalleryDraft(), recipe: null }]) {
    await new Promise((resolve, reject) => { const tx = db.transaction('draft', 'readwrite'); tx.objectStore('draft').put(value, 'current'); tx.oncomplete = resolve; tx.onerror = () => reject(tx.error); });
    const safe = await drafts.readGalleryDraft();
    if (safe) {
      assert.equal(typeof safe.prompt, 'string');
      assert.equal(typeof safe.recipe.output_format, 'string');
      assert.ok(Array.isArray(safe.inputs));
    }
  }
  db.close();
  await drafts.saveGalleryDraft({ ...recipe.emptyGalleryDraft(), prompt: originalPrompt, api_key: 'synthetic-secret', unrelated: 'not-a-draft-field' });
  const restored = await drafts.readGalleryDraft();
  assert.equal(restored.prompt, originalPrompt);
  assert.equal(restored.api_key, undefined);
  assert.equal(restored.unrelated, undefined);
});

// Exercise the actual component callbacks with mock hooks/API. This does not
// replace the desktop/mobile browser checks; no DOM or provider is contacted.
const inputSource = await readFile(new URL('../frontend/src/components/gallery/InputBar.tsx', import.meta.url), 'utf8');
const inputJs = ts.transpileModule(inputSource, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX } }).outputText;
function children(node) { return !node || typeof node !== 'object' ? [] : [node, ...[node.props?.children].flat(Infinity).flatMap(children)]; }
function deferred() { let resolve, reject; const promise = new Promise((yes, no) => { resolve = yes; reject = no; }); return { promise, resolve, reject }; }
function inputHarness(t, overrides = {}, apiOverrides = {}, environment = {}) {
  const slots = [], effects = []; let cursor = 0, dirty = false, tree;
  const state = { created: 0, settings: 0, posts: [], persisted: [] };
  const store = new Map();
  const oldStorage = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: { getItem: key => store.get(key) ?? null, setItem: (key, value) => store.set(key, value), removeItem: key => store.delete(key) } });
  const OldImage = globalThis.Image;
  const OldReader = globalThis.FileReader;
  if (environment.readFile) globalThis.FileReader = class { readAsDataURL(file) { Promise.resolve(environment.readFile(file)).then(value => { this.result = value; this.onload?.(); }, () => this.onerror?.()); } };
  globalThis.Image = class { naturalWidth = 1024; naturalHeight = 1024; async decode() { await environment.decode?.(this.src); } };
  const hooks = {
    useState(initial) { const i = cursor++; if (!(i in slots)) slots[i] = typeof initial === 'function' ? initial() : initial; return [slots[i], value => { slots[i] = typeof value === 'function' ? value(slots[i]) : value; dirty = true; }]; },
    useRef(initial) { const i = cursor++; if (!(i in slots)) slots[i] = { current: initial }; return slots[i]; },
    useEffect(effect, deps) { const i = cursor++, old = slots[i]; if (!old || !deps || deps.some((value, index) => !Object.is(value, old.deps[index]))) { effects.push(() => { old?.cleanup?.(); slots[i].cleanup = effect(); }); slots[i] = { deps, cleanup: undefined }; } },
  };
  const api = {
    pendingGeneration: () => undefined,
    generationProviders: async () => [{ provider: 'openai_compatible', display_name: 'Compatible', max_input_images: 4, can_generate: true }],
    openAICompatibleProfiles: async () => ({ profiles: [{ id: 'original-api', display_name: 'Original API', model: 'gateway-original-alias', configured: true }], default_profile_id: 'original-api' }),
    createGenerationJob: async payload => { state.posts.push(payload); return historicalJob(); },
    createGenerationSet: async payload => { state.posts.push(payload); return { jobs: [historicalJob()] }; },
    ...apiOverrides,
  };
  const jsx = (type, props) => ({ type, props });
  const deps = {
    react: hooks, 'react/jsx-runtime': { jsx, jsxs: jsx, Fragment: 'fragment' }, 'lucide-react': new Proxy({}, { get: (_, key) => key }),
    '../../api/client': { api, mediaUrl: path => `/media/${path}` }, '../../utils/compatibleRecipe': compatible,
    '../../utils/generationPreferences': preferences, '../../utils/recipeInputs': references, '../../utils/galleryRecipe': recipe,
    '../../utils/agentGalleryBridge': agentGalleryBridge,
    '../../utils/profileSettings': profileSettings,
    '../../utils/localPreferences': { readLocalPreferences: environment.readLocalPreferences || (() => props.preferences) },
    '../../utils/promptTemplateVariables': templates,
    '../../utils/galleryDraft': { readGalleryDraft: environment.readGalleryDraft || (async () => undefined), saveGalleryDraft: environment.saveGalleryDraft || (async value => state.persisted.push(value)) },
    './ReferencePicker': { __esModule: true, default: 'ReferencePicker' },
    './SizeDialog': { __esModule: true, default: 'SizeDialog' },
    '../NativeImageParameters': { __esModule: true, default: 'NativeImageParameters' },
    './InputBar.css': {},
  };
  const module = { exports: {} };
  const eventTarget = new EventTarget();
  new Function('require', 'module', 'exports', 'window', inputJs)(name => { assert.ok(name in deps, `unmocked component dependency: ${name}`); return deps[name]; }, module, module.exports, eventTarget);
  let props = { active: true, t: key => key, preferences: { enterSubmit: false, clearInputAfterSubmit: false, persistInputOnRestart: false, notifyOnCompletion: false }, onCreated: () => state.created++, onOpenSettings: () => state.settings++, configurationRevision: 0, ...overrides };
  const render = () => { dirty = false; cursor = 0; tree = module.exports.default(props); effects.splice(0).forEach(effect => effect()); };
  const flush = async () => { for (let i = 0; i < 15; i++) { if (dirty) render(); await Promise.resolve(); } if (dirty) render(); };
  const find = (type, label) => { const node = children(tree).find(node => node.type === type && (node.props['aria-label'] === label || node.props.children === label)); assert.ok(node, `${type} ${label} exists`); return node.props; };
  render();
  t.after(() => { slots.forEach(slot => slot?.cleanup?.()); if (oldStorage) Object.defineProperty(globalThis, 'localStorage', oldStorage); else delete globalThis.localStorage; if (OldImage) globalThis.Image = OldImage; else delete globalThis.Image; if (OldReader) globalThis.FileReader = OldReader; else delete globalThis.FileReader; });
  return { state, flush, find, emitCatalogChanged: profileId => eventTarget.dispatchEvent(new CustomEvent('ipl:model-catalog-changed', { detail: { profileId } })), emitModelSaved: (profileId, model) => eventTarget.dispatchEvent(new CustomEvent('ipl:profile-model-saved', { detail: { profileId, model } })), emitPreferenceReset: profileId => eventTarget.dispatchEvent(new CustomEvent('ipl:generation-preference-reset', { detail: { profileId } })), update: value => { props = { ...props, ...value }; render(); }, get tree() { return tree; } };
}

async function chooseCount(h, count) {
  const text = value => Array.isArray(value) ? value.map(text).join('') : typeof value === 'object' ? text(value?.props?.children) : String(value ?? '');
  h.find('button', '生成数量').onClick(); await h.flush();
  const panel = children(h.tree).find(node => node.props?.['data-panel'] === 'count');
  assert.ok(panel);
  const options = children(panel).filter(node => node.type === 'button' && /^\d+ 张$/.test(text(node.props.children)));
  assert.deepEqual(options.map(node => text(node.props.children)), ['1 张', '3 张', '5 张', '10 张']);
  options.find(node => text(node.props.children) === `${count} 张`).props.onClick(); await h.flush();
  assert.equal(h.find('button', '生成数量')['aria-expanded'], false);
  assert.equal(children(h.tree).find(node => node.props?.['data-panel'] === 'count'), undefined);
}

const museProfileStore = async () => ({profiles:[{id:'original-api',display_name:'Muse',model:'muse-image',service_preset:'muse',configured:true}],default_profile_id:'original-api'});
const museHistory = ratio => historicalJob({model:'muse-image',parameters:{...compatible.museRecipeDefaults(),compatible_profile_id:'original-api',requested_aspect_ratio:ratio}});

test('Muse ratio and count controls submit the chosen recipe without duplicate settings or changing prompt/references', async t => {
  const h=inputHarness(t,{command:{id:501,job:museHistory('9:16')}},{openAICompatibleProfiles:museProfileStore});await h.flush();
  const text=value=>Array.isArray(value)?value.map(text).join(''):typeof value==='object'?text(value?.props?.children):String(value??'');
  assert.ok(!children(h.tree).some(node=>node.type==='button'&&node.props.className?.includes('pg-param-more')));
  assert.ok(!children(h.tree).some(node=>node.type==='button'&&node.props.className?.includes('pg-param-quality')));
  assert.equal(text(h.find('button','画面比例 9:16').children),'比例9:16');
  h.find('button','画面比例 9:16').onClick();await h.flush();
  assert.equal(h.find('textarea','画廊提示词').value,originalPrompt);
  const panel=children(h.tree).find(node=>node.props?.['aria-label']==='Muse 画面比例');
  const options=children(panel).filter(node=>node.type==='button');
  assert.deepEqual(options.map(node=>text(node.props.children)),['服务默认','1:1','16:9','9:16','4:3','3:4']);
  assert.equal(options.find(node=>text(node.props.children)==='9:16').props['aria-pressed'],true);
  options.find(node=>text(node.props.children)==='3:4').props.onClick();await h.flush();
  assert.equal(h.find('button','画面比例 3:4')['aria-expanded'],false);
  await chooseCount(h,3);
  h.find('button','添加参考图').onClick();await h.flush();h.find('button','从 Library 或画廊选择参考图').onClick();await h.flush();
  const picked=[input('first'),input('second')];
  for(const reference of picked){children(h.tree).find(node=>node.type==='ReferencePicker').props.onSelect(reference);await h.flush();}
  h.find('button','生成图片').onClick();await h.flush();
  assert.equal(h.state.posts.length,1);const submission=h.state.posts[0],payload=submission.job;
  assert.equal(submission.count,3);assert.equal(payload.prompt_text,originalPrompt);assert.equal(payload.model,'muse-image');
  assert.equal(payload.parameters.service_preset,'muse');assert.equal(payload.parameters.requested_aspect_ratio,'3:4');assert.equal(payload.parameters.size,'auto');
  assert.deepEqual(payload.parameters.input_images.map(value=>value.data_url),picked.map(value=>value.dataUrl));
  assert.equal(h.find('textarea','画廊提示词').value,originalPrompt);
});

test('Muse keeps unsupported history visible and busy ratio callbacks cannot change a submitted request', async t => {
  const pending=deferred();const h=inputHarness(t,{command:{id:502,job:museHistory('1:2')}},{openAICompatibleProfiles:museProfileStore,createGenerationJob:()=>pending.promise});await h.flush();
  h.find('button','画面比例 1:2').onClick();await h.flush();
  const text=value=>Array.isArray(value)?value.map(text).join(''):typeof value==='object'?text(value?.props?.children):String(value??'');
  const options=()=>children(h.tree).filter(node=>node.type==='button'&&node.props['aria-pressed']!==undefined);
  const unsupported=options().find(node=>text(node.props.children)==='1:2 · 不支持');assert.ok(unsupported?.props.disabled);
  assert.equal(h.state.posts.length,0);assert.equal(h.find('textarea','画廊提示词').value,originalPrompt);
  options().find(node=>text(node.props.children)==='1:1').props.onClick();await h.flush();
  h.find('button','生成图片').onClick();await h.flush();assert.equal(h.find('button','生成图片')['aria-busy'],true);
  h.find('button','画面比例 1:1').onClick();await h.flush();const choice=options().find(node=>text(node.props.children)==='3:4');
  assert.equal(choice.props.disabled,true);choice.props.onClick();await h.flush();
  assert.equal(h.find('button','画面比例 1:1')['aria-expanded'],true);
  pending.resolve(historicalJob());await h.flush();
});

for (const count of [1, 3, 5, 10]) test(`confirmed creation immediately delivers returned jobs to the gallery (${count})`, async t => {
  const pending = deferred(), created = [];
  const records = Array.from({ length: count }, (_, index) => historicalJob({ id: `new-${index}`, status: 'queued' }));
  const h = inputHarness(t, { onCreated: jobs => created.push(jobs) }, {
    createGenerationJob: () => pending.promise,
    createGenerationSet: () => pending.promise,
  });
  await h.flush();
  h.find('textarea', '画廊提示词').onChange({ target: { value: originalPrompt } }); await h.flush();
  await chooseCount(h, count);
  h.find('button', '生成图片').onClick(); await h.flush();
  assert.deepEqual(created, [], 'never invent a queued job before the server confirms creation');
  pending.resolve(count === 1 ? records[0] : { jobs: records }); await h.flush();
  assert.deepEqual(created, [records], 'the gallery receives exact confirmed jobs without another history read');
  assert.equal(h.find('textarea', '画廊提示词').value, originalPrompt);
});

test('continue editing keeps the selected job binding through draft restore and drops it with the image', async t => {
  const original = globalThis.fetch;
  t.after(()=>{globalThis.fetch=original;});
  globalThis.fetch=async url=>{assert.equal(url,'/media/generation-results/parent/original.png');return new Response('fixture');};
  const job = historicalJob({id:'parent',result_path:'generation-results/parent/original.png'});
  const h = inputHarness(t, {command:{id:1,job,editResult:true}}, {}, {readFile:()=> 'data:image/png;base64,AAAA'});
  await h.flush();await h.flush();
  h.find('button','生成图片').onClick();await h.flush();
  const image=h.state.posts[0].parameters.input_images[0];
  assert.equal(image.data_url,'data:image/png;base64,AAAA');assert.equal(image.edit_parent_id,job.id);
  const restored=drafts.validateGalleryDraft(recipe.draftFromJob(job,[input('selected',{editParentId:job.id})]));
  assert.equal(recipe.galleryPayload(restored,4).parameters.input_images[0].edit_parent_id,job.id);
  assert.equal(recipe.galleryPayload({...restored,inputs:[input('another')]},4).parameters.input_images[0].edit_parent_id,undefined);
});

test('actual InputBar submit callback locks two same-tick clicks and clears input only after confirmed creation', async t => {
  const pending = deferred(); const calls = [];
  const harness = inputHarness(t, { preferences: { clearInputAfterSubmit: true } }, { createGenerationJob: payload => { calls.push(payload); return pending.promise; } });
  await harness.flush(); harness.find('textarea', '画廊提示词').onChange({ target: { value: originalPrompt } }); await harness.flush();
  const send = harness.find('button', '生成图片').onClick; send(); send(); await harness.flush();
  assert.equal(calls.length, 1); assert.equal(calls[0].prompt_text, originalPrompt);
  assert.equal(harness.find('textarea', '画廊提示词').value, originalPrompt);
  pending.resolve(historicalJob()); await harness.flush();
  assert.equal(harness.find('textarea', '画廊提示词').value, ''); assert.equal(harness.state.created, 1);
});

for (const count of [1, 3]) test(`late confirmed submission preserves a newer Library recipe and its attachments (${count})`, async t => {
  const pending = deferred(), posts = [], created = [];
  const h = inputHarness(t, { preferences: { clearInputAfterSubmit: true }, onCreated: jobs => created.push(jobs) }, {
    createGenerationJob: payload => { posts.push(payload); return pending.promise; },
    createGenerationSet: payload => { posts.push(payload.job); return pending.promise; },
  });
  await h.flush();
  h.find('textarea', '画廊提示词').onChange({ target: { value: 'old submitted prompt' } }); await h.flush();
  await chooseCount(h, count);
  h.find('button', '生成图片').onClick(); await h.flush();
  h.update({ active: false }); await h.flush();
  const item = { id: 'new-library-item', title: 'New source', prompts: [{ text: '  new Library prompt\n', is_original: true, language: 'en' }], images: [{ id: 'new-library-image', role: 'reference_image', original_path: 'originals/new.png' }] };
  h.update({ active: true, command: { id: 90401, item, imageId: 'new-library-image' } }); await h.flush();
  h.find('button', '请求模型 gateway-original-alias').onClick(); await h.flush();
  const before = h.find('textarea', '画廊提示词').value;
  const imagesBefore = children(h.tree).filter(node => node.type === 'img').map(node => node.props.src);
  const records = Array.from({ length: count }, (_, index) => historicalJob({ id: `confirmed-old-${index}` }));
  pending.resolve(count === 1 ? records[0] : { jobs: records }); await h.flush();
  assert.deepEqual(created, [records], 'the old request still reports its confirmed jobs exactly once');
  assert.equal(h.find('textarea', '画廊提示词').value, before);
  assert.equal(before, item.prompts[0].text);
  assert.deepEqual(children(h.tree).filter(node => node.type === 'img').map(node => node.props.src), imagesBefore);
  assert.deepEqual(imagesBefore, ['/media/originals/new.png']);
  h.find('button', '解除关联');
  assert.equal(h.find('input', '请求模型完整 ID').value, 'gateway-original-alias', 'the old reply must not close a newly opened panel');
  assert.equal(h.find('button', '生成图片')['aria-busy'], false);
  assert.equal(h.find('button', '生成图片').disabled, false);
  assert.equal(posts.length, 1, 'restoration and receipt handling never submit a second job');
});

for (const phase of ['metadata', 'reference']) test(`old submission cannot clear the draft while a newer ${phase} restore is pending`, async t => {
  const submit = deferred(), restore = deferred();
  const h = inputHarness(t, { preferences: { clearInputAfterSubmit: true } }, {
    createGenerationJob: () => submit.promise,
    generationJobForImage: () => restore.promise,
  }, { decode: () => phase === 'reference' ? restore.promise : undefined });
  await h.flush();
  h.find('textarea', '画廊提示词').onChange({ target: { value: 'submitted prompt still visible' } }); await h.flush();
  h.find('button', '生成图片').onClick(); await h.flush();
  const job = historicalJob({ prompt_text: 'new restored prompt', parameters: { ...historicalJob().parameters, input_images: [{ id: 'new-ref', data_url: 'data:image/png;base64,new-reference' }] } });
  const item = { id: 'new-item', images: [{ id: 'new-image', role: 'reference_image', generation_provider: 'openai_compatible' }], prompts: [] };
  h.update({ command: phase === 'metadata' ? { id: 90402, item, imageId: 'new-image' } : { id: 90402, job } }); await h.flush();
  submit.resolve(historicalJob()); await h.flush();
  assert.equal(h.find('textarea', '画廊提示词').value, 'submitted prompt still visible', 'an accepted pending command already owns this draft');
  assert.equal(h.find('button', '生成图片')['aria-busy'], false);
  assert.equal(h.find('button', '生成图片').disabled, true, 'pending recipe restoration remains active');
  restore.resolve(phase === 'metadata' ? job : undefined); await h.flush();
  assert.equal(h.find('textarea', '画廊提示词').value, 'new restored prompt');
  assert.deepEqual(children(h.tree).filter(node => node.type === 'img').map(node => node.props.src), ['data:image/png;base64,new-reference']);
  assert.equal(h.find('button', '生成图片').disabled, false);
  assert.equal(h.state.created, 1);
});

test('a model edit during submission preserves the entire draft and the new model after receipt', async t => {
  const pending = deferred(), posts = [];
  const job = historicalJob({ parameters: { ...historicalJob().parameters, stream: false, partial_images: 0, response_format: 'auto', base_url_mode: 'custom', input_images: [{ id: 'keep-ref', data_url: 'data:image/png;base64,keep-ref' }] } });
  const h = inputHarness(t, { preferences: { clearInputAfterSubmit: true }, command: { id: 90403, job } }, { createGenerationJob: payload => { posts.push(payload); return pending.promise; } });
  await h.flush();
  h.find('button', '生成图片').onClick(); await h.flush();
  h.find('button', '请求模型 gateway-original-alias').onClick(); await h.flush();
  h.find('input', '请求模型完整 ID').onChange({ target: { value: 'newly-selected-model' } }); await h.flush();
  pending.resolve(historicalJob()); await h.flush();
  assert.equal(h.find('textarea', '画廊提示词').value, originalPrompt);
  assert.equal(h.find('input', '请求模型完整 ID').value, 'newly-selected-model');
  assert.deepEqual(children(h.tree).filter(node => node.type === 'img').map(node => node.props.src), ['data:image/png;base64,keep-ref']);
  assert.equal(h.find('button', '生成图片').disabled, false);
  assert.equal(h.state.created, 1);
  h.find('button', '生成图片').onClick(); await h.flush();
  assert.equal(posts.length, 2);
  assert.equal(posts[1].prompt_text, originalPrompt);
  assert.equal(posts[1].model, 'newly-selected-model');
  assert.deepEqual(posts[1].parameters.input_images.map(image => image.id), ['keep-ref']);
  assert.equal(posts[1].parameters.stream, false);
  assert.equal(posts[1].parameters.partial_images, 0);
  assert.equal(posts[1].parameters.response_format, 'auto');
  assert.equal(posts[1].parameters.base_url_mode, 'custom');
  assert.equal(posts[1].parameters.size, job.parameters.size);
  assert.equal(posts[1].parameters.quality, job.parameters.quality);
});

test('gallery model suggestions follow the current API list and retain a restored historical model', async t => {
  const harness = inputHarness(t, { command: { id: 971, job: historicalJob({ model: 'historical-model', parameters: { ...historicalJob().parameters, model: 'historical-model' } }) } }, {
    openAICompatibleProfiles: async () => ({ profiles: [{ id: 'original-api', display_name: 'Original API', model: 'configured-default', models: ['model-one', 'model-two', 'model-one'], configured: true }], default_profile_id: 'original-api' }),
  });
  await harness.flush();
  harness.find('button', '请求模型 historical-model').onClick(); await harness.flush();
  const choices = () => children(harness.tree).filter(node => node.type === 'button' && node.props['data-model-id']).map(node => node.props['data-model-id']);
  assert.deepEqual(choices(), ['historical-model','configured-default','model-one','model-two']);
  harness.find('input', '请求模型完整 ID').onChange({ target: { value: 'custom-entered-model' } }); await harness.flush();
  assert.deepEqual(choices(), ['custom-entered-model','configured-default','model-one','model-two']);
  assert.equal(harness.state.posts.length, 0, 'browsing and editing the model never submits a request');
});

test('an explicit saved default updates only the matching gallery model and preserves the full draft', async t => {
  const harness = inputHarness(t, { command: { id: 981, job: historicalJob({ parameters: { ...historicalJob().parameters, stream: false, partial_images: 0, response_format: 'auto', base_url_mode: 'custom' } }) } });
  await harness.flush();
  harness.emitModelSaved('another-api', 'wrong-model'); await harness.flush();
  harness.find('button', '请求模型 gateway-original-alias');
  harness.emitModelSaved('original-api', 'provider-new-alias'); await harness.flush();
  harness.find('button', '请求模型 provider-new-alias');
  assert.equal(harness.find('textarea', '画廊提示词').value, originalPrompt);
  assert.equal(harness.state.posts.length, 0);
  harness.find('button', '生成图片').onClick(); await harness.flush();
  const payload = harness.state.posts[0];
  assert.equal(payload.model, 'provider-new-alias');
  assert.equal(payload.prompt_text, originalPrompt);
  assert.equal(payload.parameters.size, '2560x3840');
  assert.equal(payload.parameters.quality, 'max');
  assert.equal(payload.parameters.stream, false);
  assert.equal(payload.parameters.partial_images, 0);
  assert.equal(payload.parameters.response_format, 'auto');
  assert.equal(payload.parameters.base_url_mode, 'custom');
});

test('model choices stay visible across aliases and submit the exact selected or custom ID', async t => {
  const harness = inputHarness(t, {}, {openAICompatibleProfiles: async () => ({profiles: [{id: 'original-api', display_name: 'Original API', configured: true, model: 'gpt-image-vendor-flare', models: ['gpt-image-vendor-1k', 'gpt-image-vendor-4k']}], default_profile_id: 'original-api'})});
  await harness.flush();
  harness.find('textarea', '画廊提示词').onChange({target: {value: '  synthetic prompt\n'}}); await harness.flush();
  harness.find('button', '请求模型 gpt-image-vendor-flare').onClick(); await harness.flush();
  harness.find('input', '请求模型完整 ID').onChange({target: {value: 'old-sunburst'}}); await harness.flush();
  const choices = children(harness.tree).filter(node => node.type === 'button' && node.props['data-model-id']);
  assert.deepEqual(choices.map(node => node.props['data-model-id']), ['old-sunburst', 'gpt-image-vendor-flare', 'gpt-image-vendor-1k', 'gpt-image-vendor-4k']);
  choices.find(node => node.props['data-model-id'] === 'gpt-image-vendor-4k').props.onClick(); await harness.flush();
  harness.find('button', '生成图片').onClick(); await harness.flush();
  assert.equal(harness.state.posts[0].model, 'gpt-image-vendor-4k');
  harness.find('button', '请求模型 gpt-image-vendor-4k').onClick(); await harness.flush();
  harness.find('input', '请求模型完整 ID').onChange({target: {value: 'tomorrow-new-alias'}}); await harness.flush();
  harness.find('button', '生成图片').onClick(); await harness.flush();
  assert.equal(harness.state.posts[1].model, 'tomorrow-new-alias');
  assert.equal(harness.state.posts[1].prompt_text, '  synthetic prompt\n');
});

test('empty API model lists do not invent supported models and allow adopting its saved default', async t => {
  const harness = inputHarness(t, {command: {id: 982, job: historicalJob()}}, {openAICompatibleProfiles: async () => ({profiles: [{id: 'original-api', display_name: 'Original API', configured: true, model: 'gpt-image-new-default', models: []}], default_profile_id: 'original-api'})});
  await harness.flush();
  harness.find('button', '请求模型 gateway-original-alias').onClick(); await harness.flush();
  assert.deepEqual(children(harness.tree).filter(node => node.type === 'button' && node.props['data-model-id']).map(node => node.props['data-model-id']), ['gateway-original-alias', 'gpt-image-new-default']);
  harness.find('button', '使用此配置的默认模型').onClick(); await harness.flush();
  harness.find('button', '请求模型 gpt-image-new-default');
  assert.equal(harness.find('textarea', '画廊提示词').value, originalPrompt);
});

test('saving a model invalidates pending historical lookup without replaying it on settings refresh', async t => {
  const lookup = deferred();
  const harness = inputHarness(t, {}, {generationJobForImage: () => lookup.promise});
  await harness.flush();
  harness.find('textarea', '画廊提示词').onChange({target: {value: 'keep this draft'}}); await harness.flush();
  harness.update({command: {id: 983, item: {id: 'item', prompts: [], images: [{id: 'image', generation_provider: 'openai_compatible', original_path: 'original.png'}]}, imageId: 'image'}});
  await harness.flush();
  harness.emitModelSaved('original-api', 'saved-default'); await harness.flush();
  lookup.resolve(historicalJob()); await harness.flush();
  harness.update({configurationRevision: 1}); await harness.flush();
  harness.find('button', '请求模型 saved-default');
  assert.equal(harness.find('textarea', '画廊提示词').value, 'keep this draft');
  assert.equal(harness.find('button', '生成图片').disabled, false);
  assert.equal(harness.state.posts.length, 0);
});

test('clearing the optional default does not write the obsolete model back into browser memory', async t => {
  const harness = inputHarness(t); await harness.flush();
  harness.emitModelSaved('original-api', ''); await harness.flush();
  harness.find('button', '请求模型 未选择');
  assert.equal(preferences.readGenerationPreference(localStorage, 'original-api').model, '');
  assert.equal(harness.state.posts.length, 0);
});

test('discovered gpt-image models preserve a missing historical selection and survive refresh failure', async t => {
  let catalog = {models: [{id: 'unknown-alias', image_generation: null}, {id: 'text-model', image_generation: false}, {id: 'gpt-image-new-model', image_generation: true}], fetched_at: '2026-10-20T00:00:00Z', checked_at: '2026-10-20T00:00:00Z', error: null};
  const harness = inputHarness(t, {command: {id: 984, job: historicalJob()}}, {openAICompatibleProfiles: async () => ({profiles: [{id: 'original-api', display_name: 'Original API', configured: true, model: 'default-model', models: ['manual-alias'], model_catalog: catalog}], default_profile_id: 'original-api'})});
  await harness.flush();
  harness.find('button', '请求模型 gateway-original-alias').onClick(); await harness.flush();
  const choices=()=>children(harness.tree).filter(node=>node.type==='button'&&node.props['data-model-id']);
  assert.deepEqual(choices().map(node=>node.props['data-model-id']), ['gateway-original-alias','gpt-image-new-model','default-model','manual-alias','unknown-alias']);
  assert.ok(children(harness.tree).some(node=>node.props?.role==='status'&&String(node.props.children).includes('未找到当前模型')));
  assert.equal(harness.find('textarea','画廊提示词').value,originalPrompt);
  catalog={...catalog,error:'Models request timed out.'};
  harness.update({configurationRevision:1}); await harness.flush();
  assert.equal(choices().length,5);
  harness.find('button','请求模型 gateway-original-alias');
  choices().find(node=>node.props['data-model-id']==='gpt-image-new-model').props.onClick(); await harness.flush();
  harness.find('button','生成图片').onClick(); await harness.flush();
  assert.equal(harness.state.posts[0].model,'gpt-image-new-model');
  assert.equal(harness.state.posts[0].prompt_text,originalPrompt);
});

test('gallery accepts image outputs from any family, searches unknown aliases and preserves draft inputs', async t => {
  const models = [
    ['claude-opus-5', null], ['gemini-3.1-flash-lite-preview', null], ['gpt-6-astra', null],
    ['gpt-image-2-4k', null], ['google/nano-banana-pro', null], ['gemini-3-pro-image-preview', null],
    ['midjourney-v7', null], ['google/imagen-4', null], ['black-forest-labs/FLUX.1-schnell', null],
    ['stable-diffusion-xl', null], ['custom-output-image', true], ['manual-unknown', null], ['gpt-image-declared', true],
    ['gpt-image-disabled', false], ['manual-disabled', false],
  ].map(([id, image_generation]) => ({id, image_generation, text_generation:['claude-opus-5','gemini-3.1-flash-lite-preview','gpt-6-astra'].includes(id)?true:null}));
  const catalog = {models, fetched_at: '2026-10-20T00:00:00Z', checked_at: '2026-10-20T00:00:00Z', error: null};
  const harness = inputHarness(t, {command: {id: 985, job: historicalJob()}}, {
    openAICompatibleProfiles: async () => ({profiles: [{id: 'original-api', display_name: 'Original API', configured: true, model: 'gpt-6-astra', models: ['manual-unknown', 'manual-disabled'], model_catalog: catalog}], default_profile_id: 'original-api'}),
  });
  await harness.flush();
  harness.find('button', '请求模型 gateway-original-alias').onClick(); await harness.flush();
  const choices = () => children(harness.tree).filter(node => node.type === 'button' && node.props['data-model-id']);
  assert.deepEqual(choices().map(node => node.props['data-model-id']), [
    'gateway-original-alias','custom-output-image','gpt-image-declared','manual-unknown','gpt-image-2-4k',
    'google/nano-banana-pro','gemini-3-pro-image-preview','midjourney-v7','google/imagen-4',
    'black-forest-labs/FLUX.1-schnell','stable-diffusion-xl',
  ]);
  assert.match(choices().find(node => node.props['data-model-id'] === 'gpt-image-2-4k').props.title, /图片能力待确认/, 'a familiar name does not prove image output');
  assert.equal(choices().some(node => node.props['data-model-id'] === 'custom-output-image'), true);
  assert.equal(children(harness.tree).some(node => node.props?.children === '使用此配置的默认模型'), false);
  assert.equal(models.find(model => model.id === 'google/nano-banana-pro').image_generation, null, 'UI recommendations never mutate capability metadata');
  assert.equal(catalog.models.length, 15, 'gallery filtering leaves the settings catalog intact');
  harness.find('input','搜索生图模型').onChange({target:{value:'CUSTOM-output'}}); await harness.flush();
  assert.deepEqual(choices().map(node=>node.props['data-model-id']),['custom-output-image']);
  assert.equal(harness.state.posts.length,0,'searching never creates a task');
  assert.equal(harness.find('textarea','画廊提示词').value,originalPrompt);
  choices()[0].props.onClick(); await harness.flush();
  harness.find('button', '生成图片').onClick(); await harness.flush();
  assert.equal(harness.state.posts[0].model, 'custom-output-image');
  assert.equal(harness.state.posts[0].prompt_text, originalPrompt);

  harness.find('button', '请求模型 custom-output-image').onClick(); await harness.flush();
  harness.find('input', '请求模型完整 ID').onChange({target: {value: 'gpt-image-disabled'}}); await harness.flush();
  assert.equal(choices()[0].props['data-model-id'], 'gpt-image-disabled', 'an intentional custom selection stays editable');
  assert.match(choices()[0].props.title, /非图片输出.*保留当前选择/);
  harness.find('input', '请求模型完整 ID').onChange({target: {value: 'tomorrows-custom-image-alias'}}); await harness.flush();
  assert.equal(choices().some(node => node.props['data-model-id'] === 'gpt-image-disabled'), false);
  harness.find('button', '生成图片').onClick(); await harness.flush();
  assert.equal(harness.state.posts[1].model, 'tomorrows-custom-image-alias');
});

test('API gallery family filtering does not restrict OAuth account image model options', async t => {
  const harness = inputHarness(t, {preferredProvider: 'xai_grok_oauth'}, {
    generationProviders: async () => [{provider: 'xai_grok_oauth', display_name: 'Grok', can_generate: true, default_image_model: 'grok-image-default', image_models: ['grok-image-default', 'grok-image-alternate']}],
  });
  await harness.flush();
  harness.find('button', '请求模型 grok-image-default').onClick(); await harness.flush();
  const choices = children(harness.tree).filter(node => node.type === 'button' && node.props['data-model-id']);
  assert.deepEqual(choices.map(node => node.props['data-model-id']), ['grok-image-default', 'grok-image-alternate']);
  choices[1].props.onClick(); await harness.flush();
  harness.find('button', '请求模型 grok-image-alternate');
  assert.equal(harness.state.posts.length, 0);
});

test('parameter chips display complete model and exact pixels and preserve edits in a three-job request', async t => {
  const model = 'gpt-image-2.5-sunburst-enterprise';
  const job = historicalJob({ model, parameters: { ...historicalJob().parameters, model } });
  const harness = inputHarness(t, { command: { id: 72, job } }); await harness.flush();
  const text = value => typeof value === 'string' || typeof value === 'number' ? String(value) : Array.isArray(value) ? value.map(text).join('') : value?.props ? text(value.props.children) : '';
  assert.ok(text(harness.find('button', `请求模型 ${model}`).children).includes(model));
  assert.ok(text(harness.find('button', '请求尺寸 2560x3840').children).includes('2560 × 3840'));
  harness.find('button', `请求模型 ${model}`).onClick(); await harness.flush();
  harness.find('input', '请求模型完整 ID').onChange({ target: { value: 'image-model-custom' } }); await harness.flush();
  harness.find('button', '请求尺寸 2560x3840').onClick(); await harness.flush();
  const sizeDialog=children(harness.tree).find(node=>node.type==='SizeDialog');
  assert.equal(sizeDialog.props.recipe.size, '2560x3840');
  sizeDialog.props.onApply({size:'2048x3072',size_mode:undefined});sizeDialog.props.onClose();await harness.flush();
  harness.find('button', '质量 max').onClick(); await harness.flush();
  children(harness.tree).find(node => node.type === 'button' && text(node.props.children) === '超高 · xhigh').props.onClick(); await harness.flush();
  harness.find('button', '更多 WEBP · 透明 false · 审核 auto · 压缩 0').onClick(); await harness.flush();
  harness.find('select', '图片背景').onChange({ target: { value: 'transparent' } });
  harness.find('select', '输出格式').onChange({ target: { value: 'webp' } });
  harness.find('input', '输出压缩').onChange({ target: { value: '0' } });
  harness.find('select', '审核强度').onChange({ target: { value: 'low' } });
  await chooseCount(harness, 3);
  harness.find('button', '生成图片').onClick(); await harness.flush();
  assert.equal(harness.state.posts.length, 1);
  const request = harness.state.posts[0]; assert.equal(request.count, 3);
  assert.equal(request.job.prompt_text, originalPrompt); assert.equal(request.job.model, 'image-model-custom');
  assert.equal(request.job.parameters.size, '2048x3072'); assert.equal(request.job.parameters.quality, 'xhigh');
  assert.equal(request.job.parameters.background, 'transparent'); assert.equal(request.job.parameters.output_format, 'webp'); assert.equal(request.job.parameters.output_compression, 0);
  assert.equal(request.job.parameters.moderation, 'low');
});

test('add-image menu opens original upload and Library/history paths without submitting', async t => {
  const harness = inputHarness(t); await harness.flush();
  let fileOpened = 0;
  children(harness.tree).find(node => node.type === 'input' && node.props.type === 'file').props.ref.current = { click: () => fileOpened++ };
  harness.find('button', '添加参考图').onClick(); await harness.flush();
  assert.equal(harness.find('button', '添加参考图')['aria-expanded'], true);
  harness.find('button', '上传参考图').onClick(); await harness.flush(); assert.equal(fileOpened, 1);
  harness.find('button', '添加参考图').onClick(); await harness.flush();
  harness.find('button', '从 Library 或画廊选择参考图').onClick(); await harness.flush();
  const picker = children(harness.tree).find(node => node.type === 'ReferencePicker'); assert.ok(picker);
  picker.props.onSelect(input('original-bytes')); await harness.flush();
  assert.equal(children(harness.tree).find(node => node.type === 'img').props.src, 'data:image/png;base64,original-bytes');
  assert.equal(harness.state.posts.length, 0);
});

for (const scenario of ['library', 'generated_result', 'three-image set']) test(
  `a lost ${scenario} submission survives draft hydration and reload without another POST`, async t => {
    const selected = scenario === 'library'
      ? { id: 'library-img', name: 'private', source: 'library', sourceItemId: 'item', imageId: 'img' }
      : { id: 'result-gen', name: 'private', source: 'generated_result', resultPath: 'generation-results/gen/final.png' };
    const count = scenario === 'three-image set' ? 3 : 1;
    const draft = recipe.draftFromJob(historicalJob(), count === 1 ? [selected] : []);
    const originalJob = index => historicalJob({ id: 'original-' + index });
    const batch = count === 1 ? undefined : setReceipt(count, originalJob);
    const original = batch?.jobs ?? [originalJob(0)];
    const shared = new Map(), tab = new Map(), calls = [], received = [];
    let online = false;
    const fetch = async (url, init) => {
      calls.push({ url, method: init.method, id: init.headers?.['Idempotency-Key'] });
      if (!online) throw Error('reply lost');
      return Response.json(batch ?? original[0]);
    };
    const first = submissionClient(fetch, shared, tab);
    const job = recipe.galleryPayload(draft, 4);
    await assert.rejects(count === 1 ? first.createGenerationJob(job, 'gallery')
      : first.createGenerationSet({ job, count }, 'gallery'), error => !!error.pendingSubmission);
    assert.ok(!JSON.stringify([...tab, ...shared]).includes('private'));
    online = true;
    const second = submissionClient(fetch, shared, tab);
    t.mock.method(globalThis, 'fetch', async () => ({ ok: true, blob: async () => ({ dataUrl: 'data:image/png;base64,original' }) }));
    const h = inputHarness(t, { preferences: { persistInputOnRestart: true }, onCreated: rows => received.push(rows) }, {
      item: async () => ({ images: [{ id: 'img', original_path: 'originals/image.png' }] }),
      pendingGeneration: second.pendingGeneration,
      createGenerationJob: second.createGenerationJob, createGenerationSet: second.createGenerationSet,
      checkSubmission: second.checkSubmission, releaseSubmission: second.releaseSubmission,
    }, { readGalleryDraft: async () => drafts.validateGalleryDraft(draft), readFile: blob => blob.dataUrl });
    await h.flush(); await h.flush();
    if (count === 1) assert.equal(children(h.tree).find(node => node.type === 'img').props.src, 'data:image/png;base64,original');
    assert.equal(h.find('button', '生成图片').disabled, true);
    h.find('button', '生成图片').onClick();
    h.find('textarea', '画廊提示词').onChange({ target: { value: 'newer draft' } }); await h.flush();
    h.find('button', '检查原回执').onClick(); await h.flush();
    assert.deepEqual(calls.map(c => c.method), ['POST', 'GET', 'GET']);
    assert.equal(calls[2].url, '/api/generation-jobs/submissions/' + calls[0].id);
    assert.deepEqual(received, [original]);
    assert.equal(h.find('textarea', '画廊提示词').value, 'newer draft');
    assert.equal(h.find('button', '生成图片').disabled, false);
    assert.equal(tab.size + shared.size, 0);
  });

test('checking an uncertain receipt does not submit again or clear a newer draft', async t => {
  const original = historicalJob({id:'original'}), calls=[], received=[];
  const pendingSubmission = {key:'opaque',id:'id_1'};
  const h = inputHarness(t, {onCreated:rows => received.push(rows)}, {
    createGenerationJob: async () => {
      calls.push('post');
      throw Object.assign(new Error('response lost'), {pendingSubmission});
    },
    checkSubmission: async action => {
      calls.push('read');
      assert.deepEqual(action,pendingSubmission);
      return {jobs:[original]};
    },
  });
  await h.flush();
  h.find('textarea','画廊提示词').onChange({target:{value:originalPrompt}}); await h.flush();
  h.find('button','生成图片').onClick(); await h.flush();
  h.find('textarea','画廊提示词').onChange({target:{value:'next draft'}}); await h.flush();
  const read=h.find('button','检查原回执').onClick;
  read();read();await h.flush();
  assert.deepEqual(calls,['post','read']);
  assert.deepEqual(received,[[original]]);
  assert.equal(h.find('textarea','画廊提示词').value,'next draft');
  assert.equal(h.find('button','生成图片').disabled,false);
});

test('actual InputBar failed POST preserves input, blocks retries, and does not send from ordinary Enter or IME', async t => {
  const calls = [];
  const harness = inputHarness(t, {}, { createGenerationJob: async payload => { calls.push(payload); throw Error('uncertain network'); } });
  await harness.flush(); harness.find('textarea', '画廊提示词').onChange({ target: { value: originalPrompt } }); await harness.flush();
  const keyboard = { key: 'Enter', ctrlKey: false, metaKey: false, shiftKey: false, nativeEvent: { isComposing: false }, preventDefault() {} };
  harness.find('textarea', '画廊提示词').onKeyDown(keyboard);
  harness.find('textarea', '画廊提示词').onKeyDown({ ...keyboard, ctrlKey: true, nativeEvent: { isComposing: true } });
  assert.equal(calls.length, 0);
  harness.find('button', '生成图片').onClick(); await harness.flush();
  assert.equal(calls.length, 1); assert.equal(harness.find('button', '生成图片').disabled, true);
  harness.find('button', '生成图片').onClick(); await harness.flush();
  assert.equal(calls.length, 1); assert.equal(harness.find('textarea', '画廊提示词').value, originalPrompt);
});

test('actual restored deleted-profile handler stays blocked instead of silently using the current default API', async t => {
  const harness = inputHarness(t, { command: { id: 1, job: historicalJob({ parameters: { ...historicalJob().parameters, compatible_profile_id: 'removed-api' } }) } });
  await harness.flush();
  assert.equal(harness.find('textarea', '画廊提示词').value, originalPrompt);
  assert.equal(harness.find('button', '生成图片').disabled, true);
  harness.find('button', '生成图片').onClick(); await harness.flush();
  assert.equal(harness.state.posts.length, 0);
});

test('actual settings navigation calls the settings callback without creating a generation task', async t => {
  const harness = inputHarness(t); await harness.flush();
  harness.find('button', 'Original API').onClick(); await harness.flush();
  harness.find('button', '管理 API 配置').onClick();
  assert.equal(harness.state.settings, 1); assert.equal(harness.state.posts.length, 0);
});

test('actual API refresh after settings does not replay an already consumed history command over new edits', async t => {
  const harness = inputHarness(t, { command: { id: 17, job: historicalJob() } });
  await harness.flush();
  harness.find('textarea', '画廊提示词').onChange({ target: { value: '  changed after restore\n' } }); await harness.flush();
  harness.update({ configurationRevision: 1 }); await harness.flush();
  assert.equal(harness.find('textarea', '画廊提示词').value, '  changed after restore\n');
  assert.equal(harness.state.posts.length, 0);
});

test('actual uncertain submission remains blocked across settings refresh for a restored recipe', async t => {
  const calls = [];
  const harness = inputHarness(t, { command: { id: 18, job: historicalJob() } }, { createGenerationJob: async value => { calls.push(value); throw Error('uncertain network'); } });
  await harness.flush(); harness.find('button', '生成图片').onClick(); await harness.flush();
  assert.equal(calls.length, 1); assert.equal(harness.find('button', '生成图片').disabled, true);
  harness.update({ configurationRevision: 1 }); await harness.flush();
  assert.equal(harness.find('button', '生成图片').disabled, true);
  harness.find('button', '生成图片').onClick(); await harness.flush(); assert.equal(calls.length, 1);
});

test('actual late historical lookup failure cannot overwrite a more recently restored recipe', async t => {
  const lookup = deferred();
  const item = { id: 'library-a', title: 'A', prompts: [{ text: 'old library prompt', is_original: true }], images: [{ id: 'image-a', role: 'reference_image', generation_provider: 'openai_compatible' }] };
  const harness = inputHarness(t, { command: { id: 30, item, imageId: 'image-a' } }, { generationJobForImage: () => lookup.promise });
  await harness.flush();
  harness.update({ command: { id: 31, job: historicalJob({ prompt_text: 'newest recipe' }) } }); await harness.flush();
  lookup.reject(Error('old lookup missing')); await harness.flush();
  assert.equal(harness.find('textarea', '画廊提示词').value, 'newest recipe');
  assert.equal(harness.find('button', '生成图片').disabled, false);
});

test('pending historical metadata cannot overwrite newer typed prompt', async t => {
  const lookup = deferred();
  const item = { id: 'library-a', title: 'A', prompts: [{ text: 'old library prompt', is_original: true }], images: [{ id: 'image-a', role: 'reference_image', generation_provider: 'openai_compatible' }] };
  const h = inputHarness(t, { command: { id: 1001, item, imageId: 'image-a' } }, { generationJobForImage: () => lookup.promise }); await h.flush();
  h.find('textarea', '画廊提示词').onChange({ target: { value: 'new user prompt' } }); await h.flush();
  lookup.resolve(historicalJob()); await h.flush();
  assert.equal(h.find('textarea', '画廊提示词').value, 'new user prompt');
  assert.equal(h.find('button', '生成图片').disabled, false);
  assert.equal(h.state.posts.length, 0);
});

test('pending original reference restoration cannot overwrite newer model edits', async t => {
  const decode = deferred();
  const job = historicalJob({ parameters: { ...historicalJob().parameters, input_images: [{ id: 'ref', data_url: 'data:image/png;base64,original' }] } });
  const h = inputHarness(t, { command: { id: 1002, job } }, {}, { decode: () => decode.promise }); await h.flush();
  h.find('button', '请求模型 gateway-original-alias').onClick(); await h.flush();
  h.find('input', '请求模型完整 ID').onChange({ target: { value: 'new-model' } }); await h.flush();
  decode.resolve(); await h.flush();
  assert.equal(h.find('input', '请求模型完整 ID').value, 'new-model');
  assert.equal(h.state.posts.length, 0);
});

for (const phase of ['providers', 'stored-draft']) test(`late ${phase} initialization preserves user edits`, async t => {
  const pending = deferred();
  const profiles = { profiles: [{ id: 'original-api', display_name: 'Original API', model: 'gateway-original-alias', configured: true }], default_profile_id: 'original-api' };
  const h = inputHarness(t, { preferences: { persistInputOnRestart: true } }, phase === 'providers' ? { openAICompatibleProfiles: () => pending.promise } : {}, { readGalleryDraft: () => phase === 'stored-draft' ? pending.promise : Promise.resolve(undefined) }); await h.flush();
  h.find('textarea', '画廊提示词').onChange({ target: { value: 'typed during initialization' } }); await h.flush();
  pending.resolve(phase === 'providers' ? profiles : { ...recipe.emptyGalleryDraft(), prompt: 'old persisted draft' }); await h.flush();
  assert.equal(h.find('textarea', '画廊提示词').value, 'typed during initialization');
  assert.equal(h.state.posts.length, 0);
});

const persistedLibraryDraft = (inputs = [1, 2].map(index => ({ id: `library-slot-${index}`, name: `Library reference ${index}`, source: 'library', sourceItemId: `local-item-${index}`, imageId: `local-image-${index}`, previewUrl: `https://untrusted.invalid/old-preview-${index}.png` }))) => drafts.validateGalleryDraft({
  ...recipe.draftFromJob(historicalJob({ parameters: { ...historicalJob().parameters, stream: false, partial_images: 0, response_format: 'auto', base_url_mode: 'custom' } }), inputs),
  sourceItemId: 'source-item', promptLanguage: 'en', templateValues: { subject: 'unchanged subject' },
});
const localImageItem = index => ({ id: `local-item-${index}`, images: [{ id: `local-image-${index}`, original_path: `originals/synthetic-${index}.png` }] });

for (const count of [1,3]) test(`a restored saved draft in another tab checks its ${count}-image receipt before any new POST`, async t => {
  const draftId = crypto.randomUUID(), shared = new Map(), calls = [], received = [];
  const draft = { ...persistedLibraryDraft(), draftId };
  draft.inputs[1] = {id:'gallery', name:'other', source:'generated_result', resultPath:'generation-results/job/image.png'};
  const receipt = count === 1 ? historicalJob() : setReceipt(count);
  let offline = true;
  const send = async (url, init) => {
    calls.push({url, method:init.method, id:init.headers?.['Idempotency-Key'], body:init.body});
    if (offline) throw Error('response lost');
    return Response.json(receipt);
  };
  const first = submissionClient(send, shared), second = submissionClient(send, shared);
  const submit = (api, job) => count === 1
    ? api.createGenerationJob(job, 'gallery', draftId)
    : api.createGenerationSet({job, count}, 'gallery', draftId);
  const payload = recipe.galleryPayload(draft, 4);
  await assert.rejects(submit(first, payload), e => !!e.pendingSubmission);
  const action = first.pendingGeneration('gallery');
  assert.equal(second.pendingGeneration('gallery', crypto.randomUUID()), undefined);
  assert.deepEqual(second.pendingGeneration('gallery', draftId), action);
  assert.equal(action.setCount ?? 1, count);
  assert.ok(!JSON.stringify([...shared]).includes('Library reference'));
  // A changed count or language must not bypass the original receipt.
  await assert.rejects(second.createGenerationJob({...payload,prompt_language:'zh_hans'}, 'gallery', draftId),
    e => e.pendingSubmission?.id === action.id);
  assert.deepEqual(calls.map(c => c.method), ['POST','GET']);
  offline = false;
  t.mock.method(globalThis, 'fetch', async () => ({ok:true, blob:async()=>({dataUrl:'data:image/png;base64,QUJD'})}));
  const h = inputHarness(t, {preferences:{persistInputOnRestart:true}, onCreated:rows=>received.push(rows)}, {
    item:async()=>localImageItem(1), pendingGeneration:second.pendingGeneration, checkSubmission:second.checkSubmission,
    createGenerationJob:second.createGenerationJob, createGenerationSet:second.createGenerationSet,
  }, {readGalleryDraft:async()=>drafts.validateGalleryDraft(structuredClone(draft)), readFile:file=>file.dataUrl});
  await h.flush(); await h.flush();
  assert.equal(h.find('button','生成图片').disabled, true);
  h.find('button','生成图片').onClick(); await h.flush();
  h.find('button','检查原回执').onClick(); await h.flush();
  assert.deepEqual(calls.map(c => c.method), ['POST','GET','GET']);
  assert.equal(calls.at(-1).url,'/api/generation-jobs/submissions/' + action.id);
  assert.deepEqual(received, [receipt.jobs ?? [receipt]]);
  assert.equal(h.find('button','生成图片').disabled, false);
  assert.deepEqual(first.pendingGeneration('gallery'), action, 'the original tab still owns its receipt');
  const inputs = await references.restoreRecipeInputs(draft.inputs, async()=> 'data:image/png;base64,QUJD');
  await submit(second, recipe.galleryPayload({...draft,inputs}, 4));
  assert.equal(calls.at(-1).method, 'POST');
  assert.notEqual(calls.at(-1).id, action.id, 'an explicitly submitted new job has a new operation ID');
  assert.equal(calls.at(-1).body, calls[0].body, 'hydration preserves the request bytes for both pickers');
  const body = JSON.parse(calls.at(-1).body);
  const images = (body.job ?? body).parameters.input_images;
  assert.equal(images[0].image_id, 'local-image-1');
  assert.equal(images[1].result_path, 'generation-results/job/image.png');
  assert.ok(images.every(image => !('data_url' in image)));
});

async function seedLegacyDraft(t) {
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'indexedDB');
  Object.defineProperty(globalThis, 'indexedDB', { configurable: true, value: new IDBFactory() });
  t.after(() => { if (previous) Object.defineProperty(globalThis, 'indexedDB', previous); else delete globalThis.indexedDB; });
  const legacy = recipe.draftFromJob(historicalJob(), [input('first'),input('second')]);
  delete legacy.draftId;
  const db = await new Promise((resolve, reject) => {
    const request = indexedDB.open('image-prompt-library-workspace-draft', 1);
    request.onupgradeneeded = () => request.result.createObjectStore('draft');
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
  t.after(() => db.close());
  await new Promise((resolve, reject) => {
    const tx = db.transaction('draft', 'readwrite');
    tx.objectStore('draft').put(legacy, 'current');
    tx.oncomplete = resolve;
    tx.onabort = () => reject(tx.error);
  });
  const stored = () => new Promise((resolve, reject) => {
    const request = db.transaction('draft').objectStore('draft').get('current');
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
  return {legacy, stored};
}

for (const phase of ['before autosave', 'after a competing edit']) test('a new saved Gallery composer retains its first paid receipt ' + phase, async t => {
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'indexedDB');
  Object.defineProperty(globalThis, 'indexedDB', { configurable: true, value: new IDBFactory() });
  t.after(() => { if (previous) Object.defineProperty(globalThis, 'indexedDB', previous); else delete globalThis.indexedDB; });
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const shared = new Map(), calls = [], sent = [], writes = [];
  let online = false;
  const open = async () => {
    const client = submissionClient(async (url, init) => {
      calls.push([init.method, url]);
      if (!online) throw Error('lost receipt');
      return Response.json(setReceipt(3));
    }, shared);
    let read;
    const track = fn => (...args) => { const result = fn(...args); sent.push(result); return result; };
    const h = inputHarness(t, { preferences: { persistInputOnRestart: true } }, {
      pendingGeneration: client.pendingGeneration, checkSubmission: track(client.checkSubmission),
      createGenerationJob: track(client.createGenerationJob), createGenerationSet: track(client.createGenerationSet),
    }, {
      readGalleryDraft: version => read = drafts.readGalleryDraft(version),
      saveGalleryDraft: (...args) => { const result = drafts.saveGalleryDraft(...args); writes.push(result); return result; },
    });
    await read; await h.flush();
    return h;
  };
  const type = async h => {
    h.find('textarea', '画廊提示词').onChange({ target: { value: 'same new prompt' } }); await h.flush();
    if (phase === 'after a competing edit') {
      t.mock.timers.tick(400); await h.flush(); await Promise.allSettled(writes); await h.flush();
    }
  };
  const submit = async h => {
    h.find('button', '生成图片').onClick(); await h.flush(); await Promise.allSettled(sent); await h.flush();
  };
  const first = await open();
  const other = phase === 'after a competing edit' ? await open() : undefined;
  await type(first);
  if (other) {
    await type(other);
    assert.match(JSON.stringify(other.tree), /其他页面已修改画廊草稿/);
  }
  await chooseCount(first, 3);
  await submit(first);
  assert.deepEqual(calls.map(([method]) => method), ['POST', 'GET']);
  const second = other ?? await open();
  if (!other) {
    assert.equal(writes.length, 0);
    await type(second);
    assert.equal(second.find('button', '生成图片').disabled, true);
  }
  await submit(second);
  assert.deepEqual(calls.map(([method]) => method), ['POST', 'GET']);
  assert.equal(second.find('textarea', '画廊提示词').value, 'same new prompt');
  online = true;
  second.find('button', '检查原回执').onClick(); await second.flush();
  await Promise.allSettled(sent); await second.flush();
  assert.deepEqual(calls[2], calls[1]);
  assert.equal(second.state.created, 1);
  assert.equal(second.find('button', '生成图片').disabled, false);
});

test('concurrent legacy draft readers share a committed ID before a batch can race a single image', async t => {
  const {legacy,stored} = await seedLegacyDraft(t);
  const [a,b] = await Promise.all([drafts.readGalleryDraft(),drafts.readGalleryDraft()]);
  const calls = [], shared = new Map();
  const send = async (url, init) => {
    calls.push([init.method, url]);
    if (calls.length < 3) throw Error('lost POST and first check');
    return Response.json(init.method === 'POST' ? historicalJob() : setReceipt(3));
  };
  const first = submissionClient(send,shared), second = submissionClient(send,shared);
  await assert.rejects(first.createGenerationSet({job:recipe.galleryPayload(a,4),count:3},'gallery',a.draftId),
    error => error.pendingSubmission?.setCount === 3);
  const action = first.pendingGeneration('gallery');
  await assert.rejects(second.createGenerationJob(recipe.galleryPayload(b,4),'gallery',b.draftId),
    error => error.pendingSubmission?.id === action.id);
  assert.match(a.draftId,/^[a-f0-9-]{36}$/);
  assert.equal(a.draftId,b.draftId);
  assert.equal((await stored()).draftId,a.draftId);
  assert.deepEqual(recipe.galleryPayload(a,4),recipe.galleryPayload(legacy,4));
  const reopened = await drafts.readGalleryDraft();
  const third = submissionClient(send,shared);
  assert.deepEqual(await third.checkSubmission(third.pendingGeneration('gallery',reopened.draftId)),setReceipt(3));
  assert.deepEqual(calls.map(([method])=>method),['POST','GET','GET']);
  assert.equal(calls[2][1],'/api/generation-jobs/submissions/'+action.id);
});

test('an aborted legacy draft ID write cannot publish a provisional ID or overwrite the saved draft', async t => {
  const {legacy,stored} = await seedLegacyDraft(t);
  const put = IDBObjectStore.prototype.put;
  const abort = t.mock.method(IDBObjectStore.prototype,'put',function(...args) {
    const request = put.apply(this,args);
    request.onsuccess = () => this.transaction.abort();
    return request;
  });
  await assert.rejects(drafts.readGalleryDraft());
  assert.deepEqual(await stored(),legacy);
  abort.mock.restore();
  assert.ok((await drafts.readGalleryDraft()).draftId);
});

test('out-of-bounds autosave retains the last usable draft and makes a later edit possible', async t => {
  const { stored } = await seedLegacyDraft(t);
  const saved = await drafts.readGalleryDraft(), previous = await stored();
  const rejected = await drafts.saveGalleryDraft({ ...saved, prompt: 'x'.repeat(200001) }).then(() => false, () => true);
  assert.deepEqual(await stored(), previous);
  assert.equal(rejected, true);
  await drafts.saveGalleryDraft({ ...saved, prompt: 'restored' });
  assert.equal((await stored()).prompt, 'restored');
  await drafts.saveGalleryDraft(undefined);
  assert.equal(await stored(), undefined);
});

for (const key of ['current','currentVersion']) test('aborted autosave of ' + key + ' releases the writer without advancing the version', async t => {
  const { stored } = await seedLegacyDraft(t);
  const version = {}, saved = await drafts.readGalleryDraft(version), previous = await stored();
  const oldToken = version.token;
  const put = IDBObjectStore.prototype.put, aborted = deferred();
  const fault = t.mock.method(IDBObjectStore.prototype, 'put', function(...args) {
    const request = put.apply(this, args);
    if (args[1] === key) {
      this.transaction.addEventListener('abort', () => setImmediate(aborted.resolve));
      request.onsuccess = () => this.transaction.abort();
    }
    return request;
  });
  const write = drafts.saveGalleryDraft({ ...saved, prompt: 'unfinished' }, version).then(() => 'success', () => 'failed');
  await aborted.promise;
  fault.mock.restore();
  assert.deepEqual(await stored(), previous);
  assert.equal(await Promise.race([write, Promise.resolve('still pending')]), 'failed');
  assert.equal(version.token, oldToken);
  await drafts.saveGalleryDraft({ ...saved, prompt: 'later' }, version);
  assert.equal((await stored()).prompt, 'later');
  assert.notEqual(version.token, oldToken);
});

test('a later draft write clears its own failure without hiding an unresolved paid receipt', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const writes = [], posts = [];
  const h = inputHarness(t, { preferences: { persistInputOnRestart: true } }, {
    createGenerationJob: async body => { posts.push(body); throw Error('response lost'); },
  }, {
    saveGalleryDraft: async value => { writes.push(value); if (writes.length === 1) throw Error('storage full'); },
  });
  await h.flush();
  const text = () => children(h.tree).filter(node => node.props?.role === 'status').map(node => node.props.children).join(' ');
  const type = async value => { h.find('textarea', '画廊提示词').onChange({ target: { value } }); await h.flush(); };
  await type('first');
  h.find('button', '生成图片').onClick(); await h.flush();
  t.mock.timers.tick(400); await h.flush();
  assert.match(text(), /草稿未能写入/);
  assert.match(text(), /未自动重试/);
  await type('next');
  t.mock.timers.tick(400); await h.flush();
  assert.doesNotMatch(text(), /草稿未能写入/);
  assert.match(text(), /未自动重试/);
  assert.deepEqual(writes.map(d => d.prompt), ['first', 'next']);
  assert.equal(posts.length, 1);
});

test('legacy draft storage failure blocks generation and automatic writes without discarding the original', async t => {
  t.mock.timers.enable({apis:['setTimeout']});
  let settings;
  const h = inputHarness(t,{preferences:{persistInputOnRestart:true}, onImageSettingsChange:value=>settings=value}, {}, {
    readGalleryDraft:async()=>{throw Error('draft transaction aborted');},
  });
  await h.flush();
  h.find('textarea','画廊提示词').onChange({target:{value:originalPrompt}}); await h.flush();
  h.find('button','生成图片').onClick(); await h.flush();
  t.mock.timers.tick(400); await h.flush();
  assert.equal(h.find('button','生成图片').disabled,true);
  assert.match(children(h.tree).find(node=>node.props?.role==='status'&&node.type==='p').props.children,/草稿/);
  assert.deepEqual(h.state.persisted,[]);
  assert.deepEqual(h.state.posts,[]);
  assert.equal(settings.unavailable,undefined,'a Gallery draft failure does not disable independent Agent image settings');
  h.update({preferences:{persistInputOnRestart:false}}); await h.flush();
  t.mock.timers.tick(400); await h.flush();
  assert.equal(h.find('button','生成图片').disabled,false);
  assert.deepEqual(h.state.persisted,[]);
});

test('the same persisted draft cannot be submitted concurrently with a different image count', async () => {
  const draftId = crypto.randomUUID(), shared = new Map(), posts = [];
  const started = deferred(), complete = deferred();
  const fetch = async (_url, init) => {
    if (init.method === 'GET') return new Response(null, {status:404});
    posts.push(init.headers['Idempotency-Key']); started.resolve();
    return complete.promise;
  };
  const first = submissionClient(fetch,shared), second = submissionClient(fetch,shared);
  const job = recipe.galleryPayload(persistedLibraryDraft(),4);
  const active = first.createGenerationSet({job,count:3}, 'gallery', draftId);
  await started.promise;
  assert.equal(second.pendingGeneration('gallery', draftId).setCount,3);
  await assert.rejects(second.createGenerationJob(job, 'gallery', draftId),
    e => !!e.rejectedSubmission || e.pendingSubmission?.id === posts[0]);
  assert.equal(posts.length, 1);
  complete.resolve(Response.json(setReceipt(3)));
  await active;
  assert.equal(shared.size, 0);
});

test('a failed durable draft journal write refuses the POST without leaving a phantom submission', async () => {
  const tab = new Map(), shared = new Map();
  let sent = false;
  shared.set = function(key,value) {
    if (key.startsWith('ipl.generation.draft.')) throw Error('storage quota');
    return Map.prototype.set.call(this,key,value);
  };
  const client = submissionClient(async () => { sent = true; },shared,tab);
  await assert.rejects(client.createGenerationJob(recipe.galleryPayload(persistedLibraryDraft(),4), 'gallery', crypto.randomUUID()),
    e => e.rejectedSubmission === true);
  assert.equal(sent, false);
  assert.equal(shared.size + tab.size, 0);
});

test('frozen recipe slots validate bytes and retain original indices through removal and draft restore', async () => {
  const sha256 = 'b5d4045c3f466fa91fe2cc6abe79232a1a57cdf104f7a26e716e0a1e2789df78'; // ABC
  const job = historicalJob({parameters:{...historicalJob().parameters, input_images:[0,1].map(index=>({
    id:'original-' + index, source:'library', image_id:'img-' + index,
    result_path:'generation-references/historical/ref-' + index + '.png', frozen_sha256:sha256,
  }))}});
  const originals = references.recipeInputs(job, path => '/media/' + path);
  const restored = await references.restoreRecipeInputs(originals, async input =>
    input.id === 'original-0' ? 'data:image/png;base64,REVG' : 'data:image/png;base64,QUJD');
  assert.deepEqual(restored.map(ref=>ref.missing), [true,false]);
  assert.throws(()=>recipe.galleryPayload(recipe.draftFromJob(job,restored),4), /参考图缺失/);
  const draft = drafts.validateGalleryDraft(recipe.draftFromJob(job,restored.slice(1)));
  const [payload] = recipe.galleryPayload(draft,4).parameters.input_images;
  assert.equal(payload.recipe_job_id, 'historical');
  assert.equal(payload.recipe_input_index, 1);
  assert.equal(payload.source,'uploaded');
  assert.equal(payload.data_url, 'data:image/png;base64,QUJD');
  assert.equal(payload.image_id, undefined);
  assert.equal(payload.result_path, undefined);
  const replaced = references.fillRecipeInputs(restored,[input('QUJD')],2);
  assert.equal(recipe.galleryPayload(recipe.draftFromJob(job,replaced),4).parameters.input_images[0].recipe_job_id, undefined);
});

for (const [role,status,allowed] of [['reference_image',404,true],['result_image',404,false],['reference_image',503,false]]) {
  test(`Library ${role} with provider provenance and for-image ${status} preserves the correct attachment boundary`, async t => {
    const item = {...localImageItem(1), title:'parent', prompts:[{text:originalPrompt,is_original:true}]};
    const image = item.images[0];
    Object.assign(image,{role,generation_provider:'openai_compatible'});
    const lookup = t.mock.method(globalThis,'fetch', async()=>Response.json({detail:'recipe unavailable'},{status}));
    const client = submissionClient(undefined,new Map());
    const h = inputHarness(t,{command:{id:111,item,imageId:image.id}},{generationJobForImage:client.generationJobForImage});
    await h.flush(); await h.flush();
    assert.equal(lookup.mock.calls[0].arguments[0],'/api/generation-jobs/for-image/'+image.id);
    assert.equal(h.find('button','生成图片').disabled, !allowed);
    h.find('button','生成图片').onClick(); await h.flush();
    assert.equal(h.state.posts.length,Number(allowed));
    if (allowed) {
      const [selected] = h.state.posts[0].parameters.input_images;
      assert.equal(selected.image_id,image.id);
      assert.equal(selected.role,role);
      assert.equal(selected.source,'library');
      assert.equal(selected.recipe_job_id, undefined);
    }
  });
}

test('an idle tab finishing draft verification cannot undo a newer saved prompt and reference removal', async t => {
  const { stored } = await seedLegacyDraft(t);
  const old = await drafts.readGalleryDraft(), gate = deferred(), writes = [];
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const h = inputHarness(t, { preferences: { persistInputOnRestart: true } }, {}, {
    readGalleryDraft: async () => old, decode: () => gate.promise,
    saveGalleryDraft: value => { const write = drafts.saveGalleryDraft(value); writes.push(write); return write; },
  });
  await h.flush();
  assert.equal(h.find('button', '生成图片').disabled, true);
  await drafts.saveGalleryDraft({ ...old, prompt: 'newer draft', inputs: old.inputs.slice(0, 1) });
  const newer = await stored();
  gate.resolve(); await h.flush();
  assert.equal(h.find('textarea', '画廊提示词').value, originalPrompt);
  t.mock.timers.tick(400); await h.flush(); await Promise.all(writes);
  assert.deepEqual(await stored(), newer);
  assert.equal(writes.length, 0);
});

test('two Gallery writers use the same draft ID but only the first commit from a shared version wins', async t => {
  const { stored } = await seedLegacyDraft(t);
  const owners = [{}, {}];
  const [first, second] = await Promise.all(owners.map(owner => drafts.readGalleryDraft(owner)));
  assert.equal(first.draftId, second.draftId);
  const updates = [first, second].map((draft, index) => ({
    ...draft, prompt: 'tab ' + index, inputs: [draft.inputs[index]],
  }));
  const results = await Promise.allSettled(updates.map((value, i) => drafts.saveGalleryDraft(value, owners[i])));
  const winner = results.findIndex(r => r.status === 'fulfilled'), loser = 1 - winner;
  assert.notEqual(winner, -1);
  assert.equal(results[loser].status, 'rejected');
  assert.equal(results[loser].reason.code, 'draft_conflict');
  const committed = await stored();
  assert.equal(committed.prompt, updates[winner].prompt);
  assert.equal(committed.draftId, first.draftId);
  assert.deepEqual(committed.inputs, updates[winner].inputs);
  await assert.rejects(drafts.saveGalleryDraft({ ...first, prompt: '', inputs: [] }, owners[loser]), { code: 'draft_conflict' });
  assert.deepEqual(await stored(), committed);
  await drafts.saveGalleryDraft({ ...updates[winner], prompt: 'next' }, owners[winner]);
  const refreshed = {}, open = await drafts.readGalleryDraft(refreshed);
  assert.equal(open.prompt, 'next');
  await drafts.saveGalleryDraft({ ...open, prompt: 'after reload' }, refreshed);
  assert.equal((await stored()).prompt, 'after reload');
  await drafts.saveGalleryDraft(undefined, refreshed);
  await assert.rejects(drafts.saveGalleryDraft(first, owners[winner]), { code: 'draft_conflict' });
  assert.equal(await stored(), undefined);
});

for (const phase of ['providers', 'decode', 'enable']) test('an early edit keeps saving against its initial version during ' + phase, async t => {
  const {stored} = await seedLegacyDraft(t);
  const original = await drafts.readGalleryDraft();
  const gate = deferred(), reads = [], writes = [], receipts = [];
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const enabled = phase !== 'enable';
  const h = inputHarness(t, { preferences: { persistInputOnRestart: enabled } }, {
    ...(phase === 'providers' ? { openAICompatibleProfiles: () => gate.promise } : {}),
    pendingGeneration: (_, id) => { if (id) receipts.push(id); },
  }, {
    readGalleryDraft: owner => { const read = drafts.readGalleryDraft(owner); reads.push(read); return read; },
    decode: () => phase === 'decode' ? gate.promise : undefined,
    saveGalleryDraft: (...args) => { const write = drafts.saveGalleryDraft(...args); writes.push(write); return write; },
  });
  await h.flush(); await Promise.all(reads); await h.flush();
  if (!enabled) { h.update({ preferences: { persistInputOnRestart: true } }); await h.flush(); }
  for (const value of ['typed while opening', 'keep editing']) {
    h.find('textarea', '画廊提示词').onChange({ target: { value } }); await h.flush();
    gate.resolve({profiles:[]}); await h.flush(); await Promise.all(reads); await h.flush();
    t.mock.timers.tick(400); await h.flush(); await Promise.all(writes); await h.flush();
    assert.equal(h.find('textarea','画廊提示词').value, value);
    assert.equal((await stored()).prompt, value);
    assert.ok(!children(h.tree).some(node => node.props?.className === 'pg-error'));
  }
  assert.equal(writes.length, 2);
  assert.equal(h.state.posts.length, 0);
  if (enabled) {
    assert.equal((await stored()).draftId, original.draftId);
    assert.deepEqual(receipts,[original.draftId]);
  }
});

for (const action of ['count', 'invalid upload']) test('early '+action+' cannot overwrite a saved draft on configuration failure', async t => {
  const {stored} = await seedLegacyDraft(t);
  const original = await drafts.readGalleryDraft();
  const gate = deferred(), writes = [];
  let read;
  t.mock.timers.enable({apis:['setTimeout']});
  const h = inputHarness(t, {preferences:{persistInputOnRestart:true}}, {
    generationProviders: () => gate.promise,
  }, {
    readGalleryDraft: owner => read = drafts.readGalleryDraft(owner),
    saveGalleryDraft: (...args) => { const write = drafts.saveGalleryDraft(...args); writes.push(write); return write; },
  });
  await read; await h.flush();
  if (action === 'count') await chooseCount(h, 3);
  else h.find('textarea', '画廊提示词').onDrop({preventDefault(){}, dataTransfer:{files:[new File(['bad'],'file.txt',{type:'text/plain'})]}});
  await h.flush();
  gate.reject(Error('configuration offline')); await h.flush();
  t.mock.timers.tick(400); await h.flush(); await Promise.all(writes);
  assert.equal(writes.length, 0);
  assert.equal((await stored()).prompt, original.prompt);
  assert.equal(h.find('textarea','画廊提示词').value, original.prompt);
  assert.deepEqual(children(h.tree).filter(node=>node.type==='img').map(node=>node.props.src), original.inputs.map(i=>i.dataUrl));
  assert.equal(h.state.posts.length, 0);
});

for (const valid of [false,true]) test('a file batch still decoding when configuration arrives owns the draft only on success: '+valid, async t => {
  await seedLegacyDraft(t);
  const gate=deferred(), files=deferred();
  let read;
  const h=inputHarness(t, {preferences:{persistInputOnRestart:true}}, {
    generationProviders:()=>gate.promise,
  }, {
    readGalleryDraft: owner=>read=drafts.readGalleryDraft(owner),
    readFile: file=>files.promise.then(()=> 'data:image/png;base64,'+file.name),
  });
  await read; await h.flush();
  const chosen=['one','two','three'].map(name=>new File(['synthetic'],name,{type:'image/png'}));
  h.find('textarea','画廊提示词').onPaste({preventDefault(){},clipboardData:{files:chosen}});
  await h.flush();
  gate.resolve([]); await h.flush();
  if(valid) files.resolve(); else files.reject(Error('file unavailable'));
  await h.flush();
  const images=children(h.tree).filter(node=>node.type==='img');
  assert.equal(h.find('textarea','画廊提示词').value, valid?'':originalPrompt);
  if(valid) assert.deepEqual(images.map(node=>node.props.alt),chosen.map(file=>file.name));
  else assert.equal(images.length,2);
  assert.equal(h.state.posts.length,0);
});

for (const failure of ['generationProviders', 'openAICompatibleProfiles']) test(`a failed initial ${failure} still restores the receipt and saves local edits`, async t => {
  const {stored} = await seedLegacyDraft(t);
  const original = await drafts.readGalleryDraft();
  const gate = deferred(), writes = [], receipts = [];
  t.mock.timers.enable({ apis: ['setTimeout'] });
  let read;
  const h = inputHarness(t, { preferences: { persistInputOnRestart: true } }, {
    [failure]: () => gate.promise,
    pendingGeneration: (_, id) => { if (id) { receipts.push(id); return {id: 'pending', setCount: 3}; } },
  }, {
    readGalleryDraft: owner => read = drafts.readGalleryDraft(owner),
    saveGalleryDraft: (...args) => { const write = drafts.saveGalleryDraft(...args); writes.push(write); return write; },
  });
  await read; await h.flush();
  const prompt = () => h.find('textarea', '画廊提示词');
  const earlyEdit = failure === 'generationProviders';
  if (earlyEdit) { prompt().onChange({target: {value: 'typed before failure'}}); await h.flush(); }
  gate.reject(Error('configuration offline')); await h.flush();
  assert.match(JSON.stringify(h.tree), /configuration offline/);
  assert.doesNotMatch(JSON.stringify(h.tree), /请选择已完成配置的接口/);
  assert.equal(prompt().value, earlyEdit ? 'typed before failure' : original.prompt);
  assert.deepEqual(receipts, [original.draftId]);
  assert.match(JSON.stringify(h.tree), /张图片尚未确认/);
  assert.equal(h.find('button', '生成图片').disabled, true);
  for (const value of ['first local edit', 'another local edit']) {
    prompt().onChange({target: {value}}); await h.flush();
    t.mock.timers.tick(400); await h.flush(); await Promise.all(writes); await h.flush();
    const saved = await stored();
    assert.equal(saved.prompt, value);
    assert.equal(saved.draftId, original.draftId);
    if (!earlyEdit) assert.deepEqual(saved.inputs.map(i => i.dataUrl), original.inputs.map(i => i.dataUrl));
  }
  assert.equal(writes.length, 2);
  assert.equal(h.state.posts.length, 0);
});

test('an empty composer can still select provider defaults after an initial configuration failure', async t => {
  let offline = true;
  const h = inputHarness(t, {}, {
    openAICompatibleProfiles: async () => {
      if (offline) throw Error('configuration offline');
      return {profiles: [{id: 'configured', configured: true, model: 'recovered-model'}], default_profile_id: 'configured'};
    },
  });
  await h.flush();
  assert.match(JSON.stringify(h.tree), /configuration offline/);
  offline = false;
  h.update({configurationRevision: 1}); await h.flush();
  h.find('button', '请求模型 recovered-model');
  assert.doesNotMatch(JSON.stringify(h.tree), /configuration offline/);
  assert.equal(h.state.posts.length, 0);
});

for (const phase of ['providers', 'decode', 'pending read']) test(`settings refresh during ${phase} cannot rebase an early edit on another tab's draft`, async t => {
  const {stored} = await seedLegacyDraft(t);
  const other = {}, original = await drafts.readGalleryDraft(other);
  const gate = deferred(), reads = [], writes = [], receipts = [];
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const h = inputHarness(t, { preferences: { persistInputOnRestart: true } }, {
    ...(phase === 'providers' ? { openAICompatibleProfiles: () => gate.promise } : {}),
    pendingGeneration: (_, id) => { if (id) receipts.push(id); if (id === original.draftId) return {id: 'pending', setCount: 3}; },
  }, {
    readGalleryDraft: owner => {
      const read = drafts.readGalleryDraft(owner);
      reads.push(read);
      return phase === 'pending read' ? read.then(async draft => { await gate.promise; return draft; }) : read;
    },
    decode: () => phase === 'decode' ? gate.promise : undefined,
    saveGalleryDraft: (...args) => { const write = drafts.saveGalleryDraft(...args); writes.push(write); return write; },
  });
  await Promise.all(reads); await h.flush();
  h.find('textarea', '画廊提示词').onChange({target: {value: 'local edit'}}); await h.flush();
  if (phase === 'pending read') {
    await drafts.saveGalleryDraft(undefined, other);
    await drafts.readGalleryDraft(other);
    assert.notEqual(other.draftId, original.draftId);
  }
  await drafts.saveGalleryDraft({...original, draftId: other.draftId, prompt: 'other tab', inputs: []}, other);
  const committed = await stored();
  h.update({configurationRevision: 1}); await h.flush(); await Promise.all(reads);
  gate.resolve({profiles: []}); await h.flush();
  t.mock.timers.tick(400); await h.flush(); await Promise.allSettled(writes); await h.flush();
  assert.deepEqual(await stored(), committed);
  assert.equal(h.find('textarea', '画廊提示词').value, 'local edit');
  assert.deepEqual(receipts, [original.draftId]);
  assert.match(JSON.stringify(h.tree), /张图片尚未确认/);
  assert.equal(writes.length, 1);
  await assert.rejects(writes[0], {code: 'draft_conflict'});
  assert.match(JSON.stringify(h.tree), /其他页面已修改画廊草稿/);
  assert.equal(h.state.posts.length, 0);
});

test('early input during a slow profile read cannot bypass the stored submission receipt', async t => {
  const gate = deferred(), pending = {id: 'unconfirmed', setCount: 3}, found = [];
  const saved = { ...persistedLibraryDraft([]), draftId: crypto.randomUUID() };
  const h = inputHarness(t, { preferences: { persistInputOnRestart: true } }, {
    openAICompatibleProfiles: () => gate.promise,
    pendingGeneration: (_, id) => { if (id) { found.push(id); return pending; } },
  }, { readGalleryDraft: async () => saved });
  await h.flush();
  h.find('textarea','画廊提示词').onChange({ target: {value: 'my next draft'} }); await h.flush();
  gate.resolve({profiles:[]}); await h.flush();
  assert.deepEqual(found,[saved.draftId]);
  assert.equal(h.find('textarea','画廊提示词').value,'my next draft');
  assert.match(JSON.stringify(children(h.tree).filter(node => node.props?.role === 'status')), /张图片尚未确认/);
  assert.equal(h.find('button', '生成图片').disabled, true);
  h.find('button','生成图片').onClick(); await h.flush();
  assert.equal(h.state.posts.length,0);
});

test('a delayed automatic clear cannot replace a newer Gallery draft from a second tab', async t => {
  const {stored} = await seedLegacyDraft(t);
  const other = {}, newer = await drafts.readGalleryDraft(other);
  const ack = deferred(), reads = [], writes = [], posts = [];
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const h = inputHarness(t, { preferences: { persistInputOnRestart: true, clearInputAfterSubmit: true } }, {
    createGenerationJob: (payload, origin, id) => { posts.push([origin, id]); return ack.promise; },
  }, {
    readGalleryDraft: owner => { const read = drafts.readGalleryDraft(owner); reads.push(read); return read; },
    saveGalleryDraft: (...args) => {
      const write = drafts.saveGalleryDraft(...args);
      writes.push(write); return write;
    },
  });
  await h.flush(); await Promise.all(reads); await h.flush();
  h.find('button', '生成图片').onClick(); await h.flush();
  assert.deepEqual(posts, [['gallery', newer.draftId]]);
  await drafts.saveGalleryDraft({ ...newer, prompt: 'next', inputs: newer.inputs.slice(1) }, other);
  const committed = await stored();
  ack.resolve(historicalJob()); await h.flush(); t.mock.timers.tick(400); await h.flush();
  await Promise.allSettled(writes); await h.flush();
  assert.equal(writes.length, 1);
  assert.deepEqual(await stored(), committed);
  assert.equal(h.find('textarea', '画廊提示词').value, '');
  assert.equal(h.state.created, 1);
  assert.match(JSON.stringify(children(h.tree).filter(node => node.props?.role === 'status')), /其他页面/);
  assert.equal(posts.length, 1);
});

test('unreadable or changed preferences block stale Gallery writes and clears while keeping the live draft', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  for (const enabled of [false, true]) {
    for (const fails of [false, true]) {
      const h = inputHarness(t, { preferences: { persistInputOnRestart: enabled } }, {}, {
        readLocalPreferences: () => {
          if (fails) throw Error('preferences unreadable');
          return { persistInputOnRestart: !enabled };
        },
      });
      await h.flush();
      h.find('textarea', '画廊提示词').onChange({ target: { value: 'local only' } }); await h.flush();
      t.mock.timers.tick(400); await h.flush();
      assert.deepEqual(h.state.persisted, []);
      assert.equal(h.find('textarea', '画廊提示词').value, 'local only');
      assert.match(JSON.stringify(children(h.tree).filter(node => node.props?.role === 'status')), /未能写入|未能清除/);
      assert.equal(h.state.posts.length, 0);
    }
  }
});

test('disabling draft persistence still clears storage and re-enabling it saves the current input', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const saved = persistedLibraryDraft([input('first')]);
  const h = inputHarness(t, { preferences: { persistInputOnRestart: true } }, {}, { readGalleryDraft: async () => saved });
  await h.flush();
  for (const enabled of [false, true]) {
    h.update({ preferences: { persistInputOnRestart: enabled } }); await h.flush();
    t.mock.timers.tick(400); await h.flush();
  }
  assert.equal(h.state.persisted.length, 2);
  assert.equal(h.state.persisted[0], undefined);
  assert.equal(h.state.persisted[1].prompt, originalPrompt);
  assert.equal(h.state.persisted[1].inputs[0].dataUrl, saved.inputs[0].dataUrl);
  h.update({ preferences: { persistInputOnRestart: false } }); await h.flush();
  t.mock.timers.tick(400); await h.flush();
  h.find('textarea', '画廊提示词').onChange({ target: { value: 'input with persistence off' } }); await h.flush();
  t.mock.timers.tick(400); await h.flush();
  assert.equal(h.state.persisted.length, 3, 'clear once, not on later keystrokes');
});

for (const other of ['empty', 'pending', 'edited']) test('re-enabling drafts after clearing respects another tab: '+other, async t => {
  const {stored} = await seedLegacyDraft(t);
  const reads = [], writes = [], sent = [];
  const reservation = {};
  t.mock.timers.enable({apis:['setTimeout']});
  const h = inputHarness(t, {preferences:{persistInputOnRestart:true}}, {
    pendingGeneration: (_, id) => id && other === 'pending' && id === reservation.draftId
      ? {id:'waiting', setCount:3} : undefined,
    createGenerationJob: async (_, composer, id) => { sent.push(id); return historicalJob(); },
  }, {
    readGalleryDraft: owner => { const read=drafts.readGalleryDraft(owner); reads.push(read); return read; },
    saveGalleryDraft: (...args) => { const write=drafts.saveGalleryDraft(...args); writes.push(write); return write; },
  });
  await Promise.all(reads); await h.flush();
  h.update({preferences:{persistInputOnRestart:false}}); await h.flush();
  t.mock.timers.tick(400); await h.flush(); await Promise.all(writes); await h.flush();
  assert.equal(await stored(), undefined);
  assert.equal(await drafts.readGalleryDraft(reservation), undefined);
  if (other==='edited') await drafts.saveGalleryDraft({...persistedLibraryDraft([]), draftId:reservation.draftId, prompt:'other tab'}, reservation);
  h.update({preferences:{persistInputOnRestart:true}}); await h.flush();
  await Promise.all(reads); await h.flush();
  for (const value of ['mine', 'still mine']) {
    h.find('textarea','画廊提示词').onChange({target:{value}}); await h.flush();
    t.mock.timers.tick(400); await h.flush(); await Promise.allSettled(writes); await h.flush();
    assert.equal(h.find('textarea','画廊提示词').value, value);
    assert.equal((await stored())?.prompt, other==='edited'?'other tab':value);
    assert.equal((await stored()).draftId, reservation.draftId);
  }
  assert.equal(sent.length, 0);
  if (other==='edited') assert.match(JSON.stringify(h.tree), /其他页面已修改画廊草稿/);
  else {
    assert.doesNotMatch(JSON.stringify(h.tree), /其他页面已修改画廊草稿/);
    h.find('button','生成图片').onClick(); await h.flush();
    if (other==='pending') assert.match(JSON.stringify(h.tree), /张图片尚未确认/);
    assert.deepEqual(sent, other==='pending'?[]:[reservation.draftId]);
  }
});

test('a confirmed submit can clear a restored draft even without typing first', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const h = inputHarness(t, { preferences: { persistInputOnRestart: true, clearInputAfterSubmit: true } }, {}, {
    readGalleryDraft: async () => persistedLibraryDraft([input('first')]),
  });
  await h.flush();
  h.find('button', '生成图片').onClick(); await h.flush();
  t.mock.timers.tick(400); await h.flush();
  assert.equal(h.state.posts.length, 1);
  assert.equal(h.state.persisted.length, 1);
  assert.equal(h.state.persisted[0].prompt, '');
  assert.deepEqual(h.state.persisted[0].inputs, []);
});

test('editing after temporary Library failure saves the original identity for rechecking, never a different image', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const prior = persistedLibraryDraft();
  prior.inputs[0].missing = true;
  const lookedUp = [];
  const h = inputHarness(t, { preferences: { persistInputOnRestart: true } }, {
    item: async id => { lookedUp.push(id); throw Error('503'); },
  }, { readGalleryDraft: async () => prior });
  await h.flush();
  h.find('textarea', '画廊提示词').onChange({ target: { value: 'edited while offline' } }); await h.flush();
  t.mock.timers.tick(400); await h.flush();
  assert.deepEqual(lookedUp, ['local-item-2']);
  assert.equal(h.find('button', '生成图片').disabled, true);
  assert.equal(h.state.posts.length, 0);
  assert.equal(h.state.persisted.length, 1);
  const saved = drafts.validateGalleryDraft(h.state.persisted[0]);
  assert.equal(saved.prompt, 'edited while offline');
  assert.deepEqual(saved.inputs, prior.inputs);
  const retried = [];
  const checked = await references.restoreRecipeInputs(saved.inputs, async ref => {
    retried.push([ref.sourceItemId, ref.imageId]);
    return 'data:image/png;base64,QUJD';
  });
  assert.deepEqual(retried, [['local-item-2', 'local-image-2']]);
  assert.deepEqual(checked.map(ref => ref.missing), [true, false]);
  assert.equal(checked[1].dataUrl, undefined);
});

test('persisted Library references hydrate verified original previews in order before submission', async t => {
  const first = deferred(), second = deferred(), requests = [], lookups = [];
  t.mock.method(globalThis, 'fetch', async url => { requests.push(url); return { ok: true, blob: async () => ({ dataUrl: `data:image/png;base64,original-${url.endsWith('1.png') ? 'one' : 'two'}` }) }; });
  const stored = persistedLibraryDraft();
  assert.deepEqual(stored.inputs.map(value => value.previewUrl), ['', ''], 'stored arbitrary preview URLs must not be trusted');
  const h = inputHarness(t, { preferences: { persistInputOnRestart: true } }, {
    item: id => { lookups.push(id); return id === 'local-item-1' ? first.promise : second.promise; },
  }, { readGalleryDraft: async () => stored, readFile: blob => blob.dataUrl });
  await h.flush();
  assert.deepEqual(lookups, ['local-item-1', 'local-item-2']);
  assert.equal(h.find('button', '生成图片').disabled, true);
  second.resolve(localImageItem(2)); await h.flush();
  assert.equal(h.find('button', '生成图片').disabled, true, 'wait for all ordered references');
  first.resolve(localImageItem(1)); await h.flush();
  assert.deepEqual(children(h.tree).filter(node => node.type === 'img').map(node => node.props.src), ['data:image/png;base64,original-one', 'data:image/png;base64,original-two']);
  assert.deepEqual(requests.sort(), ['/media/originals/synthetic-1.png', '/media/originals/synthetic-2.png']);
  assert.equal(h.find('textarea', '画廊提示词').value, originalPrompt);
  assert.equal(h.find('button', '生成图片').disabled, false);
  h.find('button', '解除关联');
  assert.equal(h.state.posts.length, 0, 'draft recovery does not generate anything');
  h.find('button', '生成图片').onClick(); await h.flush();
  const payload = h.state.posts[0];
  assert.equal(payload.prompt_text, originalPrompt);
  assert.equal(payload.model, stored.recipe.model);
  assert.equal(payload.parameters.quality, stored.recipe.quality);
  // The exact decoded bytes above belong to the previews. Keep Library identity
  // at the API boundary so reloading the same draft leaves its paid action intact.
  assert.deepEqual(payload.parameters.input_images.map(value => [value.id, value.source, value.image_id, value.source_item_id, value.data_url, value.result_path]), [
    ['library-slot-1', 'library', 'local-image-1', 'local-item-1', undefined, undefined],
    ['library-slot-2', 'library', 'local-image-2', 'local-item-2', undefined, undefined],
  ]);
  assert.deepEqual(Object.fromEntries(['stream', 'partial_images', 'response_format', 'base_url_mode'].map(key => [key, payload.parameters[key]])), { stream: false, partial_images: 0, response_format: 'auto', base_url_mode: 'custom' });
});

for (const failure of ['metadata-rejected', 'image-missing', 'media-rejected', 'file-read', 'decode']) test(`persisted Library reference ${failure} keeps an explicit missing slot and blocks generation`, async t => {
  const requests = [];
  t.mock.method(globalThis, 'fetch', async url => { requests.push(url); return { ok: failure !== 'media-rejected', blob: async () => ({ dataUrl: 'data:image/png;base64,unreadable' }) }; });
  const stored = persistedLibraryDraft([input('keep-original'), { id: 'missing-library', name: 'Library original', source: 'library', sourceItemId: 'local-item-2', imageId: 'local-image-2', previewUrl: 'https://untrusted.invalid/fallback.png' }]);
  const h = inputHarness(t, { preferences: { persistInputOnRestart: true } }, {
    item: async () => { if (failure === 'metadata-rejected') throw Error('local item unavailable'); return failure === 'image-missing' ? { images: [{ id: 'different-image', original_path: 'originals/wrong.png' }] } : localImageItem(2); },
  }, { readGalleryDraft: async () => stored, readFile: blob => { if (failure === 'file-read') throw Error('read failed'); return blob.dataUrl; }, decode: async src => { if (failure === 'decode' && src.endsWith(',unreadable')) throw Error('invalid image'); } });
  await h.flush();
  assert.deepEqual(children(h.tree).filter(node => node.type === 'img').map(node => node.props.src), ['data:image/png;base64,keep-original']);
  assert.ok(children(h.tree).some(node => node.props?.className === 'missing'), 'failed reference stays in its original slot');
  h.find('button', '移除参考图 2');
  assert.equal(h.find('textarea', '画廊提示词').value, originalPrompt);
  assert.equal(h.find('button', '生成图片').disabled, true);
  h.find('button', '生成图片').onClick(); await h.flush(); assert.equal(h.state.posts.length, 0);
  assert.ok(requests.every(url => url === '/media/originals/synthetic-2.png'));
  h.find('button', '移除参考图 2').onClick(); await h.flush();
  h.find('button', '生成图片').onClick(); await h.flush();
  assert.equal(h.state.posts.length, 1);
  assert.equal(h.state.posts[0].parameters.input_images[0].data_url, 'data:image/png;base64,keep-original');
});

for (const edit of ['prompt', 'model', 'attachment']) test(`late persisted Library hydration preserves a newer ${edit} edit`, async t => {
  const pending = deferred();
  t.mock.method(globalThis, 'fetch', async () => ({ ok: true, blob: async () => ({ dataUrl: 'data:image/png;base64,old-original' }) }));
  const h = inputHarness(t, { preferences: { persistInputOnRestart: true } }, { item: () => pending.promise }, { readGalleryDraft: async () => persistedLibraryDraft([persistedLibraryDraft().inputs[0]]), readFile: blob => blob.dataUrl });
  await h.flush();
  if (edit === 'prompt') h.find('textarea', '画廊提示词').onChange({ target: { value: 'accepted new prompt' } });
  else if (edit === 'model') { children(h.tree).find(node => node.type === 'button' && node.props.className?.includes('pg-param-model')).props.onClick(); await h.flush(); h.find('input', '请求模型完整 ID').onChange({ target: { value: 'accepted-new-model' } }); }
  else { h.find('button', '添加参考图').onClick(); await h.flush(); h.find('button', '从 Library 或画廊选择参考图').onClick(); await h.flush(); children(h.tree).find(node => node.type === 'ReferencePicker').props.onSelect(input('new-reference')); }
  await h.flush(); pending.resolve(localImageItem(1)); await h.flush();
  assert.equal(h.find('textarea', '画廊提示词').value, edit === 'prompt' ? 'accepted new prompt' : '');
  assert.deepEqual(children(h.tree).filter(node => node.type === 'img').map(node => node.props.src), edit === 'attachment' ? ['data:image/png;base64,new-reference'] : []);
  if (edit === 'model') assert.equal(h.find('input', '请求模型完整 ID').value, 'accepted-new-model');
  assert.equal(h.state.posts.length, 0);
});

test('a newer settings initialization owns restored Library references when old metadata arrives late', async t => {
  const pending = deferred(); let reads = 0;
  t.mock.method(globalThis, 'fetch', async () => ({ ok: true, blob: async () => ({ dataUrl: 'data:image/png;base64,old-original' }) }));
  const h = inputHarness(t, { preferences: { persistInputOnRestart: true } }, { item: () => pending.promise }, {
    readGalleryDraft: async () => ++reads === 1 ? persistedLibraryDraft([persistedLibraryDraft().inputs[0]]) : { ...persistedLibraryDraft([input('latest-original')]), prompt: 'latest disk prompt' }, readFile: blob => blob.dataUrl,
  });
  await h.flush(); h.update({ configurationRevision: 1 }); await h.flush();
  pending.resolve(localImageItem(1)); await h.flush();
  assert.equal(reads, 2);
  assert.equal(h.find('textarea', '画廊提示词').value, 'latest disk prompt');
  assert.deepEqual(children(h.tree).filter(node => node.type === 'img').map(node => node.props.src), ['data:image/png;base64,latest-original']);
  assert.equal(h.find('button', '生成图片').disabled, false);
});

test('a new recipe command wins over pending persisted Library hydration without submitting', async t => {
  const pending = deferred();
  t.mock.method(globalThis, 'fetch', async () => ({ ok: true, blob: async () => ({ dataUrl: 'data:image/png;base64,old-original' }) }));
  const h = inputHarness(t, { preferences: { persistInputOnRestart: true } }, { item: () => pending.promise }, { readGalleryDraft: async () => persistedLibraryDraft([persistedLibraryDraft().inputs[0]]), readFile: blob => blob.dataUrl });
  await h.flush();
  h.update({ command: { id: 2900, job: historicalJob({ prompt_text: 'new command prompt', parameters: { ...historicalJob().parameters, input_images: [{ id: 'new-command-input', data_url: 'data:image/png;base64,new-command-original' }] } }) } }); await h.flush();
  pending.resolve(localImageItem(1)); await h.flush();
  await h.flush(); // The newly accepted command verifies its own reference after initialization.
  assert.equal(h.find('textarea', '画廊提示词').value, 'new command prompt');
  assert.deepEqual(children(h.tree).filter(node => node.type === 'img').map(node => node.props.src), ['data:image/png;base64,new-command-original']);
  assert.equal(h.find('button', '生成图片').disabled, false);
  assert.equal(h.state.posts.length, 0);
});

test('switching workspaces during first Library draft hydration finishes without permanent loading', async t => {
  const pending = deferred();
  t.mock.method(globalThis, 'fetch', async () => ({ ok: true, blob: async () => ({ dataUrl: 'data:image/png;base64,restored-original' }) }));
  const h = inputHarness(t, { preferences: { persistInputOnRestart: true } }, { item: () => pending.promise }, { readGalleryDraft: async () => persistedLibraryDraft([persistedLibraryDraft().inputs[0]]), readFile: blob => blob.dataUrl });
  await h.flush(); h.update({ active: false }); await h.flush();
  pending.resolve(localImageItem(1)); await h.flush(); h.update({ active: true }); await h.flush();
  assert.equal(h.find('textarea', '画廊提示词').value, originalPrompt);
  assert.deepEqual(children(h.tree).filter(node => node.type === 'img').map(node => node.props.src), ['data:image/png;base64,restored-original']);
  assert.equal(h.find('button', '生成图片').disabled, false);
  assert.equal(h.state.posts.length, 0);
});

const composerChip = (h, name) => children(h.tree).find(node => node.type === 'button' && node.props.className?.includes(`pg-param-${name}`)).props;
const pendingEdits = {
  'dropped prompt': async h => { h.find('textarea', '画廊提示词').onDrop({ preventDefault() {}, dataTransfer: { files: [], getData: type => type === 'text/plain' ? '\nnew text' : '' } }); return payload => assert.equal(payload.prompt_text, 'current {{subject}}\nnew text'); },
  model: async h => { composerChip(h, 'model').onClick(); await h.flush(); h.find('input', '请求模型完整 ID').onChange({ target: { value: 'edited-model' } }); return payload => assert.equal(payload.model, 'edited-model'); },
  profile: async h => { h.find('button', 'Original API').onClick(); await h.flush(); children(h.tree).find(node => node.type === 'button' && node.props.children?.[0] === 'Other API').props.onClick(); return payload => assert.equal(payload.parameters.compatible_profile_id, 'other-api'); },
  size: async h => { composerChip(h, 'size').onClick(); await h.flush(); children(h.tree).find(node => node.type === 'SizeDialog').props.onApply({ size: '2048x3072' }); return payload => assert.equal(payload.parameters.size, '2048x3072'); },
  quality: async h => { composerChip(h, 'quality').onClick(); await h.flush(); children(h.tree).find(node => node.type === 'button' && node.props.children?.at?.(-1) === 'high').props.onClick(); return payload => assert.equal(payload.parameters.quality, 'high'); },
  format: async h => { composerChip(h, 'more').onClick(); await h.flush(); h.find('select', '输出格式').onChange({ target: { value: 'png' } }); return payload => assert.equal(payload.parameters.output_format, 'png'); },
  count: async h => { await chooseCount(h, 3); return (_payload, posted) => assert.equal(posted.count, 3); },
  template: async h => { const label = children(h.tree).find(node => node.type === 'label' && node.props.children?.[0] === 'subject'); children(label).find(node => node.type === 'input').props.onChange({ target: { value: 'new subject' } }); return payload => assert.equal(payload.parameters.prompt_template_values.subject, 'new subject'); },
  'selected attachment': async h => { h.find('button', '添加参考图').onClick(); await h.flush(); h.find('button', '从 Library 或画廊选择参考图').onClick(); await h.flush(); children(h.tree).find(node => node.type === 'ReferencePicker').props.onSelect(input('new-reference')); return payload => assert.deepEqual(payload.parameters.input_images.map(value => value.id), ['keep', 'new-reference']); },
  'removed attachment': async h => { h.find('button', '移除参考图 1').onClick(); return payload => assert.equal(payload.parameters.input_images.length, 0); },
};
for (const phase of ['metadata', 'reference']) for (const [label, edit] of Object.entries(pendingEdits)) test(`${phase} restore cannot replace newer ${label}`, async t => {
  const pending = deferred();
  const base = historicalJob({ prompt_text: 'current cat', parameters: { ...historicalJob().parameters, prompt_template: 'current {{subject}}', prompt_template_values: { subject: 'cat' }, input_images: [{ id: 'keep', data_url: 'data:image/png;base64,keep' }] } });
  const stale = historicalJob({ prompt_text: 'stale recipe', parameters: { ...historicalJob().parameters, input_images: [{ id: 'stale', data_url: 'data:image/png;base64,pending' }] } });
  const h = inputHarness(t, { command: { id: 1200, job: base }, promptVariablesEnabled: true }, {
    generationJobForImage: () => pending.promise,
    openAICompatibleProfiles: async () => ({ profiles: [{ id: 'original-api', display_name: 'Original API', model: 'gateway-original-alias', configured: true }, { id: 'other-api', display_name: 'Other API', model: 'other-model', configured: true }], default_profile_id: 'original-api' }),
  }, { decode: src => src.endsWith(',pending') && phase === 'reference' ? pending.promise : undefined });
  await h.flush();
  const item = { id: 'stale-item', title: 'Old', prompts: [], images: [{ id: 'stale-image', role: 'reference_image', generation_provider: 'openai_compatible' }] };
  h.update({ command: phase === 'metadata' ? { id: 1201, item } : { id: 1201, job: stale } }); await h.flush();
  const verify = await edit(h); await h.flush();
  pending.resolve(phase === 'metadata' ? stale : undefined); await h.flush();
  assert.equal(h.state.posts.length, 0);
  h.find('button', '生成图片').onClick(); await h.flush();
  assert.equal(h.state.posts.length, 1, 'new user draft remains usable after the stale request finishes');
  const posted = h.state.posts[0], payload = posted.job || posted;
  assert.ok(payload.prompt_text.startsWith('current {{subject}}'));
  verify(payload, posted);
});

test('hiding the composer invalidates a pending restore without replaying it when shown again', async t => {
  const decode = deferred();
  const h = inputHarness(t, { command: { id: 1300, job: historicalJob({ prompt_text: 'current prompt' }) } }, {}, { decode: () => decode.promise }); await h.flush();
  h.update({ command: { id: 1301, job: historicalJob({ prompt_text: 'stale prompt', parameters: { ...historicalJob().parameters, input_images: [{ data_url: 'data:image/png;base64,pending' }] } }) } }); await h.flush();
  h.update({ active: false }); await h.flush(); decode.resolve(); await h.flush();
  h.update({ active: true }); await h.flush();
  assert.equal(h.find('textarea', '画廊提示词').value, 'current prompt');
  assert.equal(h.find('button', '生成图片').disabled, false);
});

test('returning to an initialized composer restores a new command through deferred lookup and reference decoding', async t => {
  const providerRefresh = deferred(), profileRefresh = deferred(), lookup = deferred(), decode = deferred();
  const available = [{ provider: 'openai_compatible', display_name: 'Compatible', max_input_images: 4, can_generate: true }];
  const profileStore = { profiles: [{ id: 'original-api', display_name: 'Original API', model: 'gateway-original-alias', configured: true }], default_profile_id: 'original-api' };
  let providerCalls = 0, profileCalls = 0, lookups = 0;
  const h = inputHarness(t, {}, {
    generationProviders: () => ++providerCalls === 3 ? providerRefresh.promise : Promise.resolve(available),
    openAICompatibleProfiles: () => ++profileCalls === 3 ? profileRefresh.promise : Promise.resolve(profileStore),
    generationJobForImage: () => { lookups++; return lookup.promise; },
  }, { decode: () => decode.promise });
  await h.flush(); h.find('textarea', '画廊提示词').onChange({ target: { value: 'existing draft' } }); await h.flush();
  h.update({ active: false }); await h.flush();
  const item = { id: 'library-item', title: 'Library result', prompts: [], images: [{ id: 'library-image', role: 'reference_image', generation_provider: 'openai_compatible' }] };
  h.update({ active: true, command: { id: 1350, item } }); await h.flush();
  assert.equal(lookups, 1, 'the new Library command starts after returning to the gallery');
  providerRefresh.resolve(available); profileRefresh.resolve(profileStore); await h.flush();
  assert.equal(h.find('button', '生成图片').disabled, true, 'the pending history lookup must still own the restore');
  h.find('button', '生成图片').onClick(); await h.flush(); assert.equal(h.state.posts.length, 0);
  lookup.resolve(historicalJob({ prompt_text: 'restored library prompt', parameters: { ...historicalJob().parameters, input_images: [{ data_url: 'data:image/png;base64,restored-original' }] } })); await h.flush();
  assert.equal(h.find('button', '生成图片').disabled, true, 'the original reference must finish decoding before submission');
  decode.resolve(); await h.flush();
  assert.equal(h.find('textarea', '画廊提示词').value, 'restored library prompt');
  assert.equal(children(h.tree).find(node => node.type === 'img').props.src, 'data:image/png;base64,restored-original');
  assert.equal(h.find('button', '生成图片').disabled, false);
  assert.equal(providerCalls, 1, 'view activation alone does not reload providers');
  assert.equal(profileCalls, 1, 'view activation alone does not reload profiles');
});

test('settings close refresh preserves pending historical lookup until it completes', async t => {
  const lookup = deferred();
  const h = inputHarness(t, { command: { id: 1400, job: historicalJob({ prompt_text: 'current prompt' }) } }, { generationJobForImage: () => lookup.promise }); await h.flush();
  h.update({ command: { id: 1401, item: { id: 'old', title: 'Old', prompts: [], images: [{ id: 'old-image', role: 'reference_image', generation_provider: 'openai_compatible' }] } } }); await h.flush();
  h.update({ configurationRevision: 1 }); await h.flush();
  assert.equal(h.find('textarea', '画廊提示词').value, 'current prompt');
  assert.equal(h.find('button', '生成图片').disabled, true);
  lookup.resolve(historicalJob()); await h.flush();
  assert.equal(h.find('textarea', '画廊提示词').value, originalPrompt);
  assert.equal(h.find('button', '生成图片').disabled, false);
});

for (const edited of [false,true]) test(`settings refresh preserves deferred original decoding and user edit ownership (${edited})`, async t=>{
  const decode=deferred(), config=deferred();let calls=0;
  const store={profiles:[{id:'original-api',display_name:'Original API',model:'gateway-original-alias',configured:true}],default_profile_id:'original-api'};
  const h=inputHarness(t,{command:{id:2400,job:historicalJob({prompt_text:'existing draft'})}}, {openAICompatibleProfiles:()=>++calls===1?Promise.resolve(store):config.promise},{decode:()=>decode.promise});await h.flush();
  h.update({command:{id:2401,job:historicalJob({parameters:{...historicalJob().parameters,input_images:[{id:'original',data_url:'data:image/png;base64,original'}],stream:false,partial_images:0,response_format:'auto'}})}});await h.flush();
  if(edited){h.find('textarea','画廊提示词').onChange({target:{value:'accepted new draft'}});await h.flush();}
  h.update({configurationRevision:1});await h.flush();
  assert.equal(h.find('textarea','画廊提示词').value,edited?'accepted new draft':'existing draft');
  assert.equal(h.find('button','生成图片').disabled,true,'configuration refresh blocks submission, not restoration');
  decode.resolve();await h.flush();
  assert.equal(h.find('textarea','画廊提示词').value,edited?'accepted new draft':originalPrompt);
  assert.equal(h.find('button','生成图片').disabled,true,'still waiting for current provider availability');
  h.find('button','生成图片').onClick();await h.flush();assert.equal(h.state.posts.length,0);
  config.resolve(store);await h.flush();
  assert.equal(h.find('button','生成图片').disabled,false);
  assert.equal(children(h.tree).filter(n=>n.type==='img').length,edited?0:1);
  assert.equal(h.state.posts.length,0);
});

for(const failed of [false,true]) test(`settings close preserves ordered pending attachments even when config refresh fails (${failed})`,async t=>{
  const first=deferred(),second=deferred(),config=deferred();let calls=0;
  const h=inputHarness(t,{promptVariablesEnabled:true},{openAICompatibleProfiles:()=>++calls===1?Promise.resolve({profiles:[{id:'original-api',display_name:'Original API',model:'gateway-original-alias',configured:true}],default_profile_id:'original-api'}):config.promise},{readFile:file=>file.name==='one.png'?first.promise:second.promise});await h.flush();
  h.find('textarea','画廊提示词').onChange({target:{value:'  retain prompt\n{{subject}}  '}});await h.flush();
  const variable=children(h.tree).find(n=>n.type==='input'&&n.props.onChange&&!n.props['aria-label']&&!n.props.type);variable.props.onChange({target:{value:'synthetic subject'}});await h.flush();
  h.find('textarea','画廊提示词').onPaste({preventDefault(){},clipboardData:{files:['one.png','two.png'].map(name=>new File(['synthetic'],name,{type:'image/png'}))}});await h.flush();
  h.update({configurationRevision:1});await h.flush();
  if(failed)config.reject(new Error('local configuration temporarily unavailable'));else config.resolve({profiles:[{id:'original-api',display_name:'Original API updated',model:'new-default',configured:true}],default_profile_id:'original-api'});await h.flush();
  assert.equal(h.find('button','生成图片').disabled,true,'pending attachments must retain their loading state');
  second.resolve('data:image/png;base64,two');await h.flush();first.resolve('data:image/png;base64,one');await h.flush();
  assert.deepEqual(children(h.tree).filter(n=>n.type==='img').map(n=>n.props.src),['data:image/png;base64,one','data:image/png;base64,two']);
  assert.equal(h.find('textarea','画廊提示词').value,'  retain prompt\n{{subject}}  ');
  assert.ok(children(h.tree).some(n=>n.type==='input'&&n.props.value==='synthetic subject'));
  h.find('button','请求模型 gateway-original-alias');assert.equal(h.find('button','生成图片').disabled,false);assert.equal(h.state.posts.length,0);
});

test('interrupted first draft initialization can finish on the next settings revision', async t => {
  const first = deferred(), second = deferred(); let reads = 0;
  const h = inputHarness(t, { preferences: { persistInputOnRestart: true } }, {}, { readGalleryDraft: () => ++reads === 1 ? first.promise : second.promise }); await h.flush();
  h.update({ configurationRevision: 1 }); await h.flush();
  second.resolve({ ...recipe.emptyGalleryDraft(), profileId: 'original-api', prompt: 'latest disk draft' }); await h.flush();
  first.resolve({ ...recipe.emptyGalleryDraft(), prompt: 'old disk draft' }); await h.flush();
  assert.equal(reads, 2); assert.equal(h.find('textarea', '画廊提示词').value, 'latest disk draft');
});

test('missing restored references still block submission until the user explicitly removes them', async t => {
  const h = inputHarness(t, { command: { id: 1500, job: historicalJob({ mode: 'image_edit', parameters: { ...historicalJob().parameters, input_images: [{ id: 'missing', data_url: 'data:image/png;base64,missing' }] } }) } }, {}, { decode: async () => { throw Error('missing'); } }); await h.flush();
  assert.equal(h.find('button', '生成图片').disabled, true); h.find('button', '生成图片').onClick(); await h.flush(); assert.equal(h.state.posts.length, 0);
  h.find('button', '移除参考图 1').onClick(); await h.flush(); h.find('button', '生成图片').onClick(); await h.flush();
  assert.equal(h.state.posts.length, 1); assert.equal(h.state.posts[0].mode, 'text_to_image');
});

async function selectGalleryReference(h, picked) {
  h.find('button', '添加参考图').onClick(); await h.flush();
  h.find('button', '从 Library 或画廊选择参考图').onClick(); await h.flush();
  const picker = children(h.tree).find(node => node.type === 'ReferencePicker');
  picker.props.onSelect(picked); picker.props.onClose(); await h.flush();
}

for (const count of [3, 4]) test(`a picker repair fills the original missing slot among ${count} references without inheriting recipe provenance`, async t => {
  const inputs = Array.from({ length: count }, (_, i) => ({ id: 'slot-' + i, data_url: i === 1 ? undefined : 'data:image/png;base64,QUJD' }));
  const job = historicalJob({ mode: 'image_edit', parameters: { ...historicalJob().parameters, input_images: inputs } });
  const h = inputHarness(t, { command: { id: 54, job } }); await h.flush();
  assert.equal(h.find('button', '生成图片').disabled, true);
  const picked = count === 4
    ? { id: 'new', source: 'library', imageId: 'chosen', sourceItemId: 'chosen-item', name: 'new', previewUrl: '/media/new.png' }
    : { id: 'new', source: 'generated_result', resultPath: 'generation-results/new.png', name: 'new', previewUrl: '/media/new.png' };
  await selectGalleryReference(h, picked);
  assert.equal(h.find('button', '生成图片').disabled, false);
  assert.ok(!children(h.tree).some(node => node.props?.className === 'pg-error'));
  assert.equal(h.state.posts.length, 0);
  h.find('button', '生成图片').onClick(); await h.flush();
  const sent = h.state.posts[0].parameters.input_images;
  assert.deepEqual(sent.map(ref => ref.id), inputs.map((ref, i) => i === 1 ? 'new' : ref.id));
  assert.deepEqual(sent.map(ref => ref.recipe_input_index), inputs.map((_, i) => i === 1 ? undefined : i));
  assert.equal(sent[1].recipe_job_id, undefined);
  assert.equal(sent[1].source, picked.source);
  assert.equal(sent[1].image_id, picked.imageId);
  assert.equal(sent[1].result_path, picked.resultPath);
});

test('repairing an over-limit recipe keeps every later slot until the user explicitly removes one', async t => {
  const inputs = [input('first'), input('missing1', { missing: true }), input('middle'), input('missing2', { missing: true }), input('last')];
  const h = inputHarness(t, { preferences: { persistInputOnRestart: true } }, {}, {
    readGalleryDraft: async () => persistedLibraryDraft(inputs),
  });
  await h.flush();
  await selectGalleryReference(h, input('replacement'));
  assert.equal(h.find('button', '生成图片').disabled, true);
  assert.deepEqual(children(h.tree).filter(node => node.type === 'img').map(node => node.props.alt), ['first', 'replacement', 'middle', 'last']);
  h.find('button', '移除参考图 4').onClick(); await h.flush();
  h.find('button', '生成图片').onClick(); await h.flush();
  assert.deepEqual(h.state.posts[0].parameters.input_images.map(ref => ref.id), ['first', 'replacement', 'middle', 'last']);
});

test('the reference picker cannot take a slot from files already being read', async t => {
  const file = deferred();
  const h = inputHarness(t, {}, { generationProviders: async () => [{ provider: 'openai_compatible', max_input_images: 1 }] }, { readFile: () => file.promise });
  await h.flush();
  h.find('textarea', '画廊提示词').onChange({ target: { value: 'keep first' } }); await h.flush();
  h.find('textarea', '画廊提示词').onPaste({ preventDefault() {}, clipboardData: { files: [new File(['test'], 'first.png', { type: 'image/png' })] } }); await h.flush();
  await selectGalleryReference(h, input('second'));
  assert.equal(h.find('button', '生成图片').disabled, true);
  file.resolve('data:image/png;base64,QUJD'); await h.flush();
  assert.deepEqual(children(h.tree).filter(node => node.type === 'img').map(node => node.props.alt), ['first.png']);
  await selectGalleryReference(h, input('third'));
  h.find('button', '生成图片').onClick(); await h.flush();
  assert.deepEqual(h.state.posts[0].parameters.input_images.map(ref => ref.name), ['first.png']);
});

test('typing while a selected file is read preserves both inputs and blocks premature submission', async t => {
  const file = deferred();
  const h = inputHarness(t, {}, {}, { readFile: () => file.promise }); await h.flush();
  h.find('textarea', '画廊提示词').onPaste({ preventDefault() {}, clipboardData: { files: [new File(['synthetic'], 'chosen.png', { type: 'image/png' })] } }); await h.flush();
  h.find('textarea', '画廊提示词').onChange({ target: { value: 'typed while reading image' } }); await h.flush();
  assert.equal(h.find('button', '生成图片').disabled, true); h.find('button', '生成图片').onClick(); await h.flush(); assert.equal(h.state.posts.length, 0);
  file.resolve('data:image/png;base64,chosen-original'); await h.flush();
  assert.equal(h.find('textarea', '画廊提示词').value, 'typed while reading image');
  h.find('button', '生成图片').onClick(); await h.flush();
  assert.equal(h.state.posts.length, 1); assert.equal(h.state.posts[0].parameters.input_images[0].data_url, 'data:image/png;base64,chosen-original');
});

for (const entry of ['file-picker', 'paste']) test(`a second ${entry} cannot discard the first pending file batch`, async t => {
  const first = deferred(), second = deferred(), reads = [];
  const h = inputHarness(t, {}, {}, { readFile: file => { reads.push(file.name); return file.name === 'first.png' ? first.promise : second.promise; } }); await h.flush();
  h.find('textarea', '画廊提示词').onChange({ target: { value: 'keep the first image' } }); await h.flush();
  const choose = name => children(h.tree).find(node => node.type === 'input' && node.props.type === 'file').props.onChange({ target: { files: [new File(['synthetic'], name, { type: 'image/png' })], value: name } });
  choose('first.png'); await h.flush();
  if (entry === 'file-picker') choose('second.png');
  else h.find('textarea', '画廊提示词').onPaste({ preventDefault() {}, clipboardData: { files: [new File(['synthetic'], 'second.png', { type: 'image/png' })] } });
  await h.flush();
  assert.deepEqual(reads, ['first.png'], 'reject the overlapping batch before starting another FileReader');
  assert.ok(children(h.tree).some(node => node.props?.children === '上一批图片尚未读完，本次添加未处理；请稍后重新添加。'));
  assert.equal(h.find('button', '生成图片').disabled, true); h.find('button', '生成图片').onClick(); await h.flush(); assert.equal(h.state.posts.length, 0);
  first.resolve('data:image/png;base64,first-original'); await h.flush();
  assert.equal(children(h.tree).find(node => node.type === 'img').props.src, 'data:image/png;base64,first-original');
  h.find('button', '生成图片').onClick(); await h.flush();
  assert.equal(h.state.posts.length, 1);
  assert.equal(h.state.posts[0].parameters.input_images.length, 1);
  assert.equal(h.state.posts[0].parameters.input_images[0].data_url, 'data:image/png;base64,first-original');
});

for (const interruption of ['new-command', 'inactive']) test(`late selected file is ignored after ${interruption}`, async t => {
  const file = deferred(); const h = inputHarness(t, {}, {}, { readFile: () => file.promise }); await h.flush();
  const field = children(h.tree).find(node => node.type === 'input' && node.props.type === 'file');
  field.props.onChange({ target: { files: [new File(['synthetic'], 'old.png', { type: 'image/png' })], value: 'old.png' } }); await h.flush();
  h.update(interruption === 'new-command' ? { command: { id: 1600, job: historicalJob({ prompt_text: 'new draft' }) } } : { active: false }); await h.flush();
  file.resolve('data:image/png;base64,old-original'); await h.flush();
  assert.equal(children(h.tree).filter(node => node.type === 'img').length, 0);
  assert.equal(h.find('textarea', '画廊提示词').value, interruption === 'new-command' ? 'new draft' : '');
});

test('pasting a selected image cancels old recipe recovery without losing the new file', async t => {
  const lookup = deferred();
  const h = inputHarness(t, { command: { id: 1700, item: { id: 'old', title: 'Old', prompts: [], images: [{ id: 'old-image', role: 'reference_image', generation_provider: 'openai_compatible' }] } } }, { generationJobForImage: () => lookup.promise }, { readFile: () => 'data:image/png;base64,new-original' }); await h.flush();
  h.find('textarea', '画廊提示词').onPaste({ preventDefault() {}, clipboardData: { files: [new File(['synthetic'], 'new.png', { type: 'image/png' })] } }); await h.flush();
  lookup.resolve(historicalJob()); await h.flush();
  assert.equal(children(h.tree).find(node => node.type === 'img').props.src, 'data:image/png;base64,new-original');
  assert.equal(h.find('textarea', '画廊提示词').value, ''); assert.equal(h.state.posts.length, 0);
});

const historicalTransport = { base_url_mode: 'custom', stream: true, partial_images: 2, response_format: 'b64_json' };
test('actual restored submission keeps frozen transport through ordinary edits and settings refresh', async t => {
  const h = inputHarness(t, { command: { id: 1800, job: historicalJob({ parameters: { ...historicalJob().parameters, ...historicalTransport }, metadata: { requested: { stream: false, partial_images: 0 } } }) } }); await h.flush();
  h.find('textarea', '画廊提示词').onChange({ target: { value: 'edited history' } }); await h.flush();
  h.update({ configurationRevision: 1 }); await h.flush(); h.find('button', '生成图片').onClick(); await h.flush();
  assert.deepEqual(Object.fromEntries(Object.keys(historicalTransport).map(key => [key, h.state.posts[0].parameters[key]])), { ...historicalTransport, stream: false, partial_images: 0 });
});

for (const action of ['choose-profile', 'reset-profile', 'oauth']) test(`${action} clears frozen transport before a new API submission`, async t => {
  const h = inputHarness(t, { command: { id: 1801, job: historicalJob({ parameters: { ...historicalJob().parameters, ...historicalTransport } }) } }, {
    generationProviders: async () => [{ provider: 'openai_compatible', display_name: 'Compatible', max_input_images: 4, can_generate: true }, { provider: 'xai_grok_oauth', display_name: 'Grok OAuth', authenticated: true, can_generate: true, default_image_model: 'grok-model' }],
  }); await h.flush();
  if (action === 'reset-profile') h.emitPreferenceReset('original-api');
  else { h.find('button', 'Original API').onClick(); await h.flush(); children(h.tree).find(node => node.type === 'button' && node.props.children?.[0] === (action === 'oauth' ? 'Grok OAuth' : 'Original API')).props.onClick(); }
  await h.flush(); h.find('button', '生成图片').onClick(); await h.flush();
  assert.equal(h.state.posts.length, 1);
  for (const key of Object.keys(historicalTransport)) assert.equal(h.state.posts[0].parameters[key], undefined, `${key} must use the explicitly chosen connection defaults`);
});

test('legacy history displays its transport fallback until the user explicitly chooses a profile', async t => {
  const h = inputHarness(t, { command: { id: 1802, job: historicalJob() } }); await h.flush();
  const message = () => children(h.tree).find(node => node.type === 'p' && node.props.children === '旧记录未保存传输选项，按旧版默认值恢复');
  assert.ok(message()); h.find('button', 'Original API').onClick(); await h.flush();
  children(h.tree).find(node => node.type === 'button' && node.props.children?.[0] === 'Original API').props.onClick(); await h.flush();
  assert.equal(message(), undefined);
});

const workerSource = await readFile(new URL('../frontend/src/components/gallery/originalZip.worker.ts', import.meta.url), 'utf8');
const workerJs = ts.transpileModule(workerSource, {compilerOptions: {module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022}}).outputText;
class OriginalZipWorker {
  postMessage(files, transfer) {
    const scope = {postMessage: data => this.onmessage({data})};
    new Function('require', 'exports', 'self', workerJs)(() => ({zipSync}), {}, scope);
    scope.onmessage({data: structuredClone(files, {transfer})});
  }
  terminate() {}
}

const workspaceSource = await readFile(new URL('../frontend/src/components/gallery/GalleryWorkspace.tsx', import.meta.url), 'utf8');
const workspaceJs = ts.transpileModule(workspaceSource, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX } }).outputText;
function workspaceHarness(t, api, overrides = {}, environment = {}) {
  const slots = [], effects = []; let cursor = 0, dirty = false, tree;
  const memo = (get, deps) => { const i = cursor++, old = slots[i]; if (!old || deps.some((value, index) => !Object.is(value, old.deps[index]))) slots[i] = { deps, value: get() }; return slots[i].value; };
  const hooks = {
    useState(initial) { const i = cursor++; if (!(i in slots)) slots[i] = typeof initial === 'function' ? initial() : initial; return [slots[i], value => { slots[i] = typeof value === 'function' ? value(slots[i]) : value; dirty = true; }]; },
    useRef(initial) { const i = cursor++; if (!(i in slots)) slots[i] = { current: initial }; return slots[i]; },
    useEffect(effect, deps) { const i = cursor++, old = slots[i]; if (!old || !deps || deps.some((value, index) => !Object.is(value, old.deps[index]))) { effects.push(() => { old?.cleanup?.(); slots[i].cleanup = effect(); }); slots[i] = { deps, cleanup: undefined }; } },
    useCallback: (callback, deps) => memo(() => callback, deps), useMemo: memo,
  };
  const jsx = (type, props) => ({ type, props });
  const deps = { react: hooks, 'react/jsx-runtime': { jsx, jsxs: jsx, Fragment: 'fragment' }, 'lucide-react': new Proxy({}, { get: (_, key) => key }),
    './originalZip.worker?worker': {__esModule:true, default:environment.worker || OriginalZipWorker}, '../../api/client': { api, mediaUrl: path => `/media/${path}` },
    '../../utils/galleryRecipe': recipe, './InputBar': { __esModule: true, default: 'InputBar' }, './TaskGrid': { __esModule: true, default: 'TaskGrid' }, './DetailModal': { __esModule: true, default: 'DetailModal' }, './Lightbox': { __esModule: true, default: 'Lightbox' }, './GalleryWorkspace.css': {},
    '../../utils/agentGalleryBridge': agentGalleryBridge,
    '../ToolbarSelect': { __esModule: true, default: 'ToolbarSelect' },
    '../../utils/generationSiblings': generationSiblings,
    '../../utils/galleryHistory': history,
    '../../utils/localResultRecovery': localRecovery,
    '../../utils/generationQueueHistory': queueHistory,
    // Grouping/retry collapsing has separate real-component coverage in explore-view.test.mjs.
    '../GenerationQueueDrawer': { __esModule: true, default: 'GenerationQueueDrawer', groupGenerationQueueJobs: jobs => [...new Set(jobs.map(job => job.generation_group_id))].map(id => ({ generationGroupId: id, jobs: jobs.filter(job => job.generation_group_id === id) })) },
  };
  const module = { exports: {} };
  new Function('require', 'module', 'exports', 'fetch', 'document', 'window', 'URL', 'setTimeout', 'clearTimeout', workspaceJs)(name => { assert.ok(name in deps, `unmocked workspace dependency: ${name}`); return deps[name]; }, module, module.exports, environment.fetch || globalThis.fetch, environment.document || globalThis.document, environment.window || globalThis.window, environment.URL || globalThis.URL, environment.setTimeout || globalThis.setTimeout, environment.clearTimeout || globalThis.clearTimeout);
  const props = { active: true, queueOpen: false, onQueueOpenChange() {}, t: key => key, preferences: {}, refreshKey: 0, configurationRevision: 0, onOpenSettings() {}, onAccepted() {}, onQueueChanged() {}, ...overrides };
  const render = () => { dirty = false; cursor = 0; tree = module.exports.default(props); effects.splice(0).forEach(effect => effect()); };
  const flush = async () => { for (let i = 0; i < 20; i++) { if (dirty) render(); await Promise.resolve(); } if (dirty) render(); };
  render(); t.after(() => slots.forEach(slot => slot?.cleanup?.()));
  return { flush, update(value) { Object.assign(props, value); render(); }, get tree() { return tree; }, node: (type, predicate = () => true) => children(tree).find(node => node.type === type && predicate(node.props))?.props };
}

for (const known of [true, false]) test('automatic Gallery history waits for the initial library decision, known=' + known, async t => {
  const calls = [];
  const h = workspaceHarness(t, { generationJobs: async params => {
    calls.push(params);
    return {jobs:[historicalJob({ id: 'job-' + calls.length })], total:1};
  } }, { awaitingLibrary: true });
  await h.flush();
  assert.equal(h.node('InputBar').active, true);
  assert.equal(h.node('GenerationQueueDrawer').awaitingLibrary, true);
  assert.equal(calls.length, 0);
  h.update({ awaitingLibrary: false, libraryScope: known ? 'A' : undefined }); await h.flush();
  assert.equal(h.node('GenerationQueueDrawer').awaitingLibrary, false);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].limit, 48);
  assert.equal(h.node('TaskGrid').jobs[0].id,'job-1');
  h.update({ libraryScope: 'B' });
  assert.equal(h.node('TaskGrid'),undefined, 'an old page must not flash under the new library');
  await h.flush();
  assert.equal(calls.length, 2);
  assert.equal(h.node('TaskGrid').jobs[0].id,'job-2');
});

test('manual Gallery refresh bypasses startup deferral without adopting a late unscoped page', async t => {
  const pending = deferred();
  let count = 0;
  const h = workspaceHarness(t, { generationJobs: async () => ++count === 1
    ? pending.promise : { jobs:[historicalJob({ id:'current' })], total:1 } }, { awaitingLibrary:true });
  await h.flush();
  assert.equal(count,0);
  h.node('button', props => props['aria-label']==='刷新生成历史').onClick(); await h.flush();
  assert.equal(count,1);
  h.update({awaitingLibrary:false,libraryScope:'A'}); await h.flush();
  assert.equal(count,2);
  pending.resolve({ jobs:[historicalJob({ id:'stale' })],total:1 }); await h.flush();
  assert.equal(h.node('TaskGrid').jobs[0].id,'current');
});

test('box selection retains equal ordered sets and honors the last queued edge crossing', async t => {
  const jobs = ['first', 'second'].map(id => historicalJob({ id }));
  const h = workspaceHarness(t, { generationJobs: async () => ({ jobs, total: jobs.length }) });
  await h.flush();
  const grid = () => h.node('TaskGrid');
  const list = grid().jobs;
  const choose = (...ids) => grid().onSelection(new Set(ids));
  choose('first');
  await h.flush();
  const first = grid().selected;
  choose('first');
  await h.flush();
  assert.equal(grid().selected, first);
  assert.equal(grid().jobs, list);
  choose('second');
  choose('first');
  await h.flush();
  assert.deepEqual([...grid().selected], ['first']);
  choose('first', 'second');
  await h.flush();
  choose('second', 'first');
  await h.flush();
  assert.deepEqual([...grid().selected], ['second', 'first']);
  choose();
  await h.flush();
  assert.equal(grid().selected.size, 0);
});

test('gallery selection replaces the header controls without inserting a row and cancellation restores focus', async t => {
  const job = historicalJob({ id: 'selected-job' });
  const harness = workspaceHarness(t, { generationJobs: async () => ({ jobs: [job], total: 1 }) });
  await harness.flush();
  const header = () => harness.node('header', props => props.className === 'pg-gallery-header');
  const toolbar = () => harness.node('div', props => props['aria-label'] === '批量操作');
  const filters = () => harness.node('div', props => props.className?.split(' ').includes('pg-gallery-filters'));
  const results = () => harness.node('div', props => props.className === 'pg-gallery-results');
  const primaryChildren = () => harness.tree.props.children.filter(node => node && typeof node === 'object').slice(0, 2).map(node => node.props.className);
  const focus = [];
  results().ref.current = { focus: options => focus.push(options) };
  assert.deepEqual(primaryChildren(), ['pg-gallery-header', 'pg-gallery-results']);
  assert.equal(header().children.length, 2);
  assert.equal(toolbar().inert, true);
  assert.equal(toolbar()['aria-hidden'], true);
  assert.equal(filters().inert, false);
  harness.node('input', props => props['aria-label'] === '搜索生成历史').onChange({ target: { value: '原文' } }); await harness.flush();
  harness.node('TaskGrid').onSelection(new Set([job.id])); await harness.flush();
  assert.deepEqual(primaryChildren(), ['pg-gallery-header', 'pg-gallery-results']);
  assert.equal(header().children.length, 2, 'both header modes stay mounted');
  assert.equal(toolbar().inert, false);
  assert.equal(filters().inert, true);
  assert.equal(filters()['aria-hidden'], true);
  assert.equal(harness.node('b').children, 1);
  harness.node('button', props => props.children === '取消选择').onClick(); await harness.flush();
  assert.equal(harness.node('TaskGrid').selected.size, 0);
  assert.deepEqual(focus, [{ preventScroll: true }]);
  assert.equal(toolbar().inert, true);
  assert.equal(filters().inert, false);
  assert.equal(harness.node('input', props => props['aria-label'] === '搜索生成历史').value, '原文');
  assert.deepEqual(primaryChildren(), ['pg-gallery-header', 'pg-gallery-results']);
});

test('completion feedback dismisses itself without adding content before the gallery results', async t => {
  const timers = new Map(); let nextTimer = 0;
  let job = historicalJob({ status: 'running' });
  const harness = workspaceHarness(t, { generationJobs: async () => ({ jobs: [job], total: 1 }) }, { preferences: { notifyOnCompletion: true } }, {
    setTimeout(callback, delay) { const id = ++nextTimer; timers.set(id, { callback, delay }); return id; },
    clearTimeout(id) { timers.delete(id); },
  });
  await harness.flush();
  job = { ...job, status: 'succeeded' };
  harness.node('button', props => props['aria-label'] === '刷新生成历史').onClick(); await harness.flush();
  const feedback = harness.node('div', props => props.className?.split(' ').includes('pg-gallery-feedback'));
  assert.equal(feedback.role, 'status');
  assert.equal(feedback.children[0].props.children, '生成任务已有新结果');
  assert.deepEqual(harness.tree.props.children.filter(node => node && typeof node === 'object').slice(0, 2).map(node => node.props.className), ['pg-gallery-header', 'pg-gallery-results']);
  const timer = [...timers.values()].find(value => value.delay === 3500);
  assert.ok(timer, 'a completion notification has a bounded lifetime');
  timer.callback(); await harness.flush();
  assert.equal(harness.node('div', props => props.className?.split(' ').includes('pg-gallery-feedback')), undefined);
});

test('copy failure feedback survives history refresh until explicitly dismissed', async t => {
  const job = historicalJob(); let refreshes = 0;
  const harness = workspaceHarness(t, { generationJobs: async () => { refreshes++; return { jobs: [job], total: 1 }; } });
  await harness.flush();
  harness.node('TaskGrid').onMessage('复制失败，请打开详情手动复制'); await harness.flush();
  const feedback = () => harness.node('div', props => props.className?.split(' ').includes('pg-gallery-feedback'));
  assert.equal(feedback().role, 'alert');
  harness.node('button', props => props['aria-label'] === '刷新生成历史').onClick(); await harness.flush();
  assert.equal(refreshes, 2);
  assert.equal(feedback().children[0].props.children, '复制失败，请打开详情手动复制');
  harness.node('button', props => props['aria-label'] === '关闭画廊提示').onClick(); await harness.flush();
  assert.equal(feedback(), undefined);
  assert.equal(harness.node('TaskGrid').jobs[0].prompt_text, originalPrompt);
});

function historyStorage(t) {
  for (const name of ['localStorage', 'sessionStorage']) {
    const previous = Object.getOwnPropertyDescriptor(globalThis, name), values = new Map();
    Object.defineProperty(globalThis, name, { configurable: true, value: { getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, value), removeItem: key => values.delete(key) } });
    t.after(() => { if (previous) Object.defineProperty(globalThis, name, previous); else delete globalThis[name]; });
  }
}

test('gallery starts with all states and persists explicit grouped filtering before paging', async t => {
  historyStorage(t);
  const all = ['succeeded', 'accepted', 'failed', 'running', 'queued'].map(status => historicalJob({ id: status, status }));
  const calls = [];
  const api = { generationJobs: async params => {
    calls.push(params); const jobs = all.filter(job => !params.statuses || params.statuses.split(',').includes(job.status));
    return { jobs, total: jobs.length };
  } };
  const harness = workspaceHarness(t, api); await harness.flush();
  assert.deepEqual(harness.node('TaskGrid').jobs.map(job => job.id), all.map(job => job.id));
  assert.equal(calls[0].prepare_references, false);
  harness.node('ToolbarSelect', props => props.label === '任务状态筛选').onChange('successful'); await harness.flush();
  assert.deepEqual(harness.node('TaskGrid').jobs.map(job => job.id), ['succeeded', 'accepted']);
  assert.equal(calls.at(-1).statuses, 'succeeded,accepted');
  harness.node('ToolbarSelect', props => props.label === '任务状态筛选').onChange('accepted'); await harness.flush();
  assert.deepEqual(harness.node('TaskGrid').jobs.map(job => job.id), ['accepted']);
  assert.equal(calls.at(-1).statuses, 'accepted');
  harness.node('ToolbarSelect', props => props.label === '任务状态筛选').onChange('active'); await harness.flush();
  assert.deepEqual(harness.node('TaskGrid').jobs.map(job => job.id), ['running', 'queued']);
  assert.equal(calls.at(-1).statuses, 'queued,running');
  assert.equal(history.readGalleryFilter(), 'active');
  const reopened = workspaceHarness(t, api); await reopened.flush();
  assert.equal(reopened.node('ToolbarSelect', props => props.label === '任务状态筛选').value, 'active');
});

test('successful-only gallery returns to all states to show newly submitted jobs immediately', async t => {
  historyStorage(t); history.saveGalleryFilter('successful');
  const calls = [], pending = deferred(); let queueChanged = 0;
  const harness = workspaceHarness(t, { generationJobs: (params, options) => {
    calls.push({ params, options }); return calls.length === 1 ? Promise.resolve({ jobs: [], total: 0 }) : pending.promise;
  } }, { onQueueChanged: () => queueChanged++ });
  await harness.flush();
  harness.node('input', props => props['aria-label'] === '搜索生成历史').onChange({ target: { value: 'other prompt' } }); await harness.flush();
  const created = historicalJob({ status: 'queued' });
  harness.node('InputBar').onCreated([created]); await harness.flush();
  assert.equal(harness.node('ToolbarSelect', props => props.label === '任务状态筛选').value, '');
  assert.equal(history.readGalleryFilter(), '');
  assert.equal(harness.node('input', props => props['aria-label'] === '搜索生成历史').value, '');
  assert.deepEqual(harness.node('TaskGrid').jobs.map(job => job.id), [created.id]);
  assert.equal(children(harness.tree).some(node => node.props?.className?.includes('pg-gallery-feedback')), false, 'confirmed cards provide feedback without another toast');
  assert.equal(calls.at(-1).options.fresh, true);
  assert.equal(calls.at(-1).params.statuses, allGalleryStatuses);
  assert.equal(queueChanged, 1);
  pending.resolve({ jobs: [created], total: 1 }); await harness.flush();
  assert.equal(harness.node('TaskGrid').jobs.length, 1);
});

test('filter changes retain matching cards during delayed reads and expose only five status choices', async t => {
  historyStorage(t);
  const pending = deferred(), failed = historicalJob({ id: 'failed-visible', status: 'failed' });
  let calls = 0;
  const h = workspaceHarness(t, { generationJobs: () => ++calls === 1 ? Promise.resolve({ jobs: [historicalJob(), failed], total: 2 }) : pending.promise });
  await h.flush();
  const filter = () => h.node('ToolbarSelect', props => props.label === '任务状态筛选');
  assert.equal(filter().value, '');
  assert.deepEqual(filter().options.map(option => option.value), ['', 'active', 'successful', 'accepted', 'failed']);
  filter().onChange('failed'); await h.flush();
  assert.deepEqual(h.node('TaskGrid')?.jobs.map(job => job.id), ['failed-visible']);
  assert.equal(children(h.tree).some(node => node.props?.children === '加载生成历史…'), false);
  pending.resolve({ jobs: [failed], total: 1 }); await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs.map(job => job.id), ['failed-visible']);
});

test('returning from failed to all restores the loaded page immediately while fresh history is pending', async t => {
  historyStorage(t);
  const pending = deferred(), calls = [];
  const all = Array.from({ length: 120 }, (_, index) => historicalJob({ id: `cached-${index}`, status: index === 0 ? 'failed' : 'succeeded' }));
  let delayed = false;
  const h = workspaceHarness(t, { generationJobs: params => {
    calls.push(params);
    if (delayed && isAllGallery(params)) return pending.promise;
    const jobs = all.filter(job => params.statuses.split(',').includes(job.status));
    return Promise.resolve({ jobs: jobs.slice(0, params.limit), total: jobs.length });
  } }, { libraryScope: 'library' });
  await h.flush();
  h.node('button', props => props.className === 'pg-load-more').onClick(); await h.flush();
  assert.equal(h.node('TaskGrid').jobs.length, 96);
  const command = h.node('InputBar').command;
  h.node('ToolbarSelect').onChange('failed'); await h.flush();
  assert.equal(h.node('TaskGrid').jobs.length, 1);
  delayed = true;
  h.node('ToolbarSelect').onChange(''); await h.flush();
  assert.equal(h.node('TaskGrid').jobs.length, 96, 'all previously loaded cards return before the API resolves');
  assert.equal(calls.at(-1).limit, 96, 'background refresh must not collapse an expanded page to 48');
  assert.deepEqual(h.node('button', props => props.className === 'pg-load-more').children, ['已加载 ', 96, ' / ', 120, ' · 加载更多']);
  assert.equal(h.node('InputBar').command, command, 'filter changes do not replace the composer or its recipe');
  pending.resolve({ jobs: all.slice(0, 96), total: 120 }); await h.flush();
  assert.equal(h.node('TaskGrid').jobs.length, 96);
});

test('empty filtered results can return instantly to all and late filter reads cannot replace it', async t => {
  historyStorage(t);
  const pendingAll = deferred(), lateFailed = deferred(), success = historicalJob();
  let allReads = 0, failedReads = 0;
  const h = workspaceHarness(t, { generationJobs: params => {
    if (isAllGallery(params)) return ++allReads === 1 ? Promise.resolve({ jobs: [success], total: 1 }) : pendingAll.promise;
    return ++failedReads === 1 ? Promise.resolve({ jobs: [], total: 0 }) : lateFailed.promise;
  } });
  await h.flush();
  h.node('ToolbarSelect').onChange('failed'); await h.flush();
  assert.equal(h.node('TaskGrid'), undefined);
  h.node('button', props => props['aria-label'] === '刷新生成历史').onClick(); await h.flush();
  h.node('ToolbarSelect').onChange(''); await h.flush();
  assert.deepEqual(h.node('TaskGrid')?.jobs.map(job => job.id), [success.id]);
  lateFailed.resolve({ jobs: [historicalJob({ id: 'late-failure', status: 'failed' })], total: 1 }); await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs.map(job => job.id), [success.id]);
  pendingAll.resolve({ jobs: [success], total: 1 }); await h.flush();
});

for(const change of ['library', 'mutation']) test(`filter page cache is invalidated after ${change} changes`, async t => {
  historyStorage(t);
  const old = historicalJob({ id: 'old-success' }), failed = historicalJob({ id: 'old-failed', status: 'failed' });
  const pending = deferred(); let changed = false;
  const h = workspaceHarness(t, { generationJobs: params => {
    if(changed)return !isAllGallery(params) ? Promise.resolve({ jobs: [], total: 0 }) : pending.promise;
    return Promise.resolve({ jobs: !isAllGallery(params) ? [failed] : [old, failed], total: !isAllGallery(params) ? 1 : 2 });
  } }, { libraryScope: 'library-a' });
  await h.flush();
  h.node('ToolbarSelect').onChange('failed'); await h.flush();
  changed = true;
  h.update(change === 'library' ? { libraryScope: 'library-b' } : { refreshKey: 1 }); await h.flush();
  h.node('ToolbarSelect').onChange(''); await h.flush();
  assert.equal(h.node('TaskGrid'), undefined, 'an invalidated All snapshot must not resurrect old records');
  assert.equal(h.node('button', props => props.className === 'pg-load-more'), undefined, 'old totals are not reused');
  assert.equal(h.node('h2').children, '正在更新生成历史', 'uncached pending reads do not claim the library is empty');
  pending.resolve({ jobs: [], total: 0 }); await h.flush();
  assert.equal(h.node('h2').children, '从一个想法开始');
});

test('a confirmed submission invalidates old filter snapshots and survives return to all', async t => {
  historyStorage(t);
  const old = historicalJob(), failed = historicalJob({ id: 'failed', status: 'failed' });
  const created = historicalJob({ id: 'just-created', status: 'queued' }), pending = deferred();
  let submitted = false;
  const h = workspaceHarness(t, { generationJobs: params => submitted ? pending.promise
    : Promise.resolve({ jobs: !isAllGallery(params) ? [failed] : [old, failed], total: !isAllGallery(params) ? 1 : 2 }) });
  await h.flush();
  h.node('ToolbarSelect').onChange('failed'); await h.flush();
  submitted = true;
  h.node('InputBar').onCreated([created]); await h.flush();
  assert.equal(h.node('TaskGrid').jobs[0].id, created.id, 'a cached All page cannot replace the new server record');
  pending.resolve({ jobs: [created, old, failed], total: 3 }); await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs.map(job => job.id), [created.id, old.id, failed.id]);
});

test('queue mutations invalidate every gallery filter and pending reads without duplicating refresh', async t => {
  historyStorage(t);
  const success = historicalJob({ id: 'discarded-from-queue' }), failed = historicalJob({ id: 'failed', status: 'failed' });
  const stale = deferred(), freshFailed = deferred(), freshAll = deferred();
  let reads = 0, changes = 0;
  const h = workspaceHarness(t, { generationJobs: () => {
    reads++;
    if(reads === 1)return Promise.resolve({ jobs: [success, failed], total: 2 });
    if(reads === 2)return Promise.resolve({ jobs: [failed], total: 1 });
    return reads === 3 ? stale.promise : reads === 4 ? freshFailed.promise : freshAll.promise;
  } }, { libraryScope: 'library', onQueueChanged: () => changes++ });
  await h.flush();
  h.node('ToolbarSelect').onChange('failed'); await h.flush();
  h.node('button', props => props['aria-label'] === '刷新生成历史').onClick(); await h.flush();
  h.node('GenerationQueueDrawer').onChanged(); await h.flush();
  assert.equal(changes, 0, 'the queue refreshes itself; do not bounce its mutation back through the global refresh key');
  assert.equal(reads, 4, 'the local revision starts one gallery refresh');
  assert.equal(h.node('GenerationQueueDrawer').refreshKey, 0, 'the queue does not receive a redundant refresh notification');
  stale.resolve({ jobs: [historicalJob({ id: 'stale-failed', status: 'failed' })], total: 1 }); await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs.map(job => job.id), [failed.id], 'the pre-mutation read is invalidated');
  h.node('ToolbarSelect').onChange(''); await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs.map(job => job.id), [failed.id], 'the cached All page cannot resurrect the discarded success');
  assert.equal(h.node('button', props => props.className === 'pg-load-more'), undefined);
  freshFailed.resolve({ jobs: [], total: 0 }); await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs.map(job => job.id), [failed.id], 'the previous filter cannot overwrite All');
  freshAll.resolve({ jobs: [failed], total: 1 }); await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs.map(job => job.id), [failed.id]);
});

test('library changes discard old cards and ignore late old-library responses', async t => {
  historyStorage(t);
  const stale = deferred(), current = deferred(); let calls = 0;
  const h = workspaceHarness(t, { generationJobs: () => ++calls === 1 ? Promise.resolve({ jobs: [historicalJob()], total: 1 }) : calls === 2 ? stale.promise : current.promise }, { libraryScope: 'first-library' });
  await h.flush();
  h.node('button', props => props['aria-label'] === '刷新生成历史').onClick(); await h.flush();
  h.update({ libraryScope: 'second-library' }); await h.flush();
  assert.equal(h.node('TaskGrid'), undefined);
  current.resolve({ jobs: [historicalJob({ id: 'second-library-job' })], total: 1 }); await h.flush();
  stale.resolve({ jobs: [historicalJob({ id: 'stale-first-library-job' })], total: 1 }); await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs.map(job => job.id), ['second-library-job']);
  assert.deepEqual(history.readGalleryHistory('second-library', '').jobs.map(job => job.id), ['second-library-job']);
});

test('created server jobs appear before delayed history and survive stale or failed refreshes', async t => {
  historyStorage(t);
  const stale = deferred(), fresh = deferred(); let calls = 0;
  const old = historicalJob(), created = historicalJob({ id: 'new-server-job', status: 'queued' });
  const h = workspaceHarness(t, { generationJobs: () => ++calls === 1 ? Promise.resolve({ jobs: [old], total: 1 }) : calls === 2 ? stale.promise : fresh.promise }, { libraryScope: 'library' });
  await h.flush();
  h.node('button', props => props['aria-label'] === '刷新生成历史').onClick(); await h.flush();
  h.node('InputBar').onCreated([created]); await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs.map(job => job.id), [created.id, old.id]);
  stale.resolve({ jobs: [old], total: 1 }); await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs.map(job => job.id), [created.id, old.id]);
  fresh.reject(Error('offline')); await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs.map(job => job.id), [created.id, old.id]);
});

test('authoritative post-creation results remove completed tasks from a newly selected active filter', async t => {
  historyStorage(t); const pending = deferred(), filtered = deferred(); let calls = 0;
  const queued = historicalJob({ id: 'new-job', status: 'queued' });
  const h = workspaceHarness(t, { generationJobs: () => ++calls === 1 ? Promise.resolve({ jobs: [], total: 0 }) : calls === 2 ? pending.promise : filtered.promise });
  await h.flush(); h.node('InputBar').onCreated([queued]); await h.flush();
  h.node('ToolbarSelect', props => props.label === '任务状态筛选').onChange('active'); await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs.map(job => job.id), ['new-job']);
  filtered.resolve({ jobs: [], total: 0 }); await h.flush();
  assert.equal(h.node('TaskGrid'), undefined, 'a task completed before this authoritative read is no longer pinned as queued');
  pending.resolve({ jobs: [queued], total: 1 }); await h.flush();
  assert.equal(h.node('TaskGrid'), undefined, 'the prior all-states refresh cannot resurrect a queued card');
});

test('confirmed batch records appear in server order once and reconcile with authoritative progress', async t => {
  historyStorage(t); const pending = deferred(); let calls = 0;
  const created = ['batch-1', 'batch-2'].map(id => historicalJob({ id, status: 'queued' }));
  const h = workspaceHarness(t, { generationJobs: () => ++calls === 1 ? Promise.resolve({ jobs: [], total: 0 }) : pending.promise });
  await h.flush(); h.node('InputBar').onCreated(created); await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs.map(job => job.id), ['batch-1', 'batch-2']);
  pending.resolve({ jobs: created.map(job => ({ ...job, status: 'running' })), total: 2 }); await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs.map(job => [job.id, job.status]), [['batch-1', 'running'], ['batch-2', 'running']]);
});

test('returning to a pending filter starts a fresh read instead of sharing its obsolete request', async t => {
  historyStorage(t); const old = deferred(), latest = deferred(); const calls = [];
  const pendingReads = new Map(); let allReads = 0;
  const h = workspaceHarness(t, { generationJobs: (params, options) => {
    const key = isAllGallery(params) ? 'all' : params.statuses; calls.push({ key, fresh: options.fresh });
    if (pendingReads.has(key) && !options.fresh) return pendingReads.get(key);
    const pending = key === 'all' ? (++allReads === 1 ? old.promise : latest.promise) : Promise.resolve({ jobs: [], total: 0 });
    pendingReads.set(key, pending); return pending;
  } });
  await h.flush();
  h.node('ToolbarSelect', props => props.label === '任务状态筛选').onChange('failed'); await h.flush();
  h.node('ToolbarSelect', props => props.label === '任务状态筛选').onChange(''); await h.flush();
  assert.equal(calls.at(-1).fresh, true);
  latest.resolve({ jobs: [historicalJob({ id: 'latest' })], total: 1 }); await h.flush();
  old.resolve({ jobs: [historicalJob({ id: 'obsolete' })], total: 1 }); await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs.map(job => job.id), ['latest']);
});

test('cached cards appear while a request is pending but reuse waits for the authoritative full recipe', async t => {
  historyStorage(t); history.saveGalleryFilter('successful');
  const job = historicalJob({ result_path: 'generation-results/result.png' });
  history.saveGalleryHistory('library-a', 'successful', { jobs: [job], total: 1 });
  const list = deferred(), detail = deferred();
  const harness = workspaceHarness(t, { generationJobs: () => list.promise, generationJob: () => detail.promise }, { libraryScope: 'library-a' });
  await harness.flush();
  const cached = harness.node('TaskGrid').jobs[0];
  assert.equal(cached.prompt_text, originalPrompt); assert.equal(cached.parameters?.compatible_profile_id, undefined);
  harness.node('TaskGrid').onReuse(cached); await harness.flush();
  assert.equal(harness.node('InputBar').command, undefined);
  detail.resolve(job); await harness.flush();
  assert.equal(harness.node('InputBar').command.job.parameters.compatible_profile_id, 'original-api');
  list.resolve({ jobs: [], total: 0 }); await harness.flush();
  assert.equal(harness.node('TaskGrid'), undefined);
  assert.deepEqual(history.readGalleryHistory('library-a', 'successful').jobs, []);
});

test('late history for an old filter cannot replace the new filter or its cache', async t => {
  historyStorage(t); history.saveGalleryFilter('successful'); const old = deferred();
  const failed = historicalJob({ id: 'failed', status: 'failed' });
  const harness = workspaceHarness(t, { generationJobs: params => params.statuses === 'succeeded,accepted' ? old.promise : Promise.resolve({ jobs: [failed], total: 1 }) }, { libraryScope: 'library-a' });
  await harness.flush();
  harness.node('ToolbarSelect', props => props.label === '任务状态筛选').onChange('failed'); await harness.flush();
  old.resolve({ jobs: [historicalJob()], total: 1 }); await harness.flush();
  assert.deepEqual(harness.node('TaskGrid').jobs.map(job => job.id), ['failed']);
  assert.deepEqual(history.readGalleryHistory('library-a', 'failed').jobs.map(job => job.id), ['failed']);
});

test('cached history stays visible on outage and is identified as stale, never mistaken for a successful refresh', async t => {
  historyStorage(t); history.saveGalleryFilter('successful'); const job = historicalJob();
  history.saveGalleryHistory('library-a', 'successful', { jobs: [job], total: 1 });
  const harness = workspaceHarness(t, { generationJobs: async () => { throw Error('offline'); } }, { libraryScope: 'library-a' });
  await harness.flush();
  assert.equal(harness.node('TaskGrid').jobs[0].id, job.id);
  const feedback = harness.node('div', props => props.className?.includes('pg-gallery-feedback'));
  assert.equal(feedback.role, 'alert'); assert.match(feedback.children[0].props.children, /上次列表.*offline/);
});

test('completion notice works when successful-only filtering hides running and failed rows', async t => {
  const job = historicalJob(); let failed = 0;
  const harness = workspaceHarness(t, { generationJobs: async () => ({ jobs: [job], total: 1, status_counts: { succeeded: 1, accepted: 0, failed } }) }, { preferences: { notifyOnCompletion: true } });
  await harness.flush(); failed = 1;
  harness.node('button', props => props['aria-label'] === '刷新生成历史').onClick(); await harness.flush();
  assert.equal(harness.node('div', props => props.className?.includes('pg-gallery-feedback')).role, 'status');
});

test('resetting browser parameters only resets the matching recipe, preserving prompt and reference inputs', async t => {
  const harness = inputHarness(t, { command: { id: 99, job: historicalJob() } }); await harness.flush();
  harness.find('button', '添加参考图').onClick(); await harness.flush();
  harness.find('button', '从 Library 或画廊选择参考图').onClick(); await harness.flush();
  children(harness.tree).find(node => node.type === 'ReferencePicker').props.onSelect(input('retained')); await harness.flush();
  harness.emitPreferenceReset('different-api'); await harness.flush();
  assert.equal(harness.find('button', '生成图片').disabled, false);
  preferences.resetGenerationPreference(localStorage, 'original-api');
  harness.emitPreferenceReset('original-api'); await harness.flush();
  harness.find('button', '生成图片').onClick(); await harness.flush();
  const payload = harness.state.posts[0];
  assert.equal(payload.prompt_text, originalPrompt); assert.equal(payload.parameters.quality, 'auto');
  assert.equal(payload.parameters.size, 'auto'); assert.equal(payload.parameters.compatible_profile_id, 'original-api');
  assert.equal(payload.parameters.input_images[0].id, 'retained');
});

test('actual history load-more callbacks can reach entries beyond 1000 through bounded API pages', async t => {
  const all = Array.from({ length: 1201 }, (_, index) => historicalJob({ id: `job-${index}` }));
  const calls = [];
  const harness = workspaceHarness(t, { generationJobs: async ({ limit, offset = 0 }) => { calls.push({ limit, offset }); return { jobs: all.slice(offset, offset + limit), total: all.length }; } });
  await harness.flush();
  assert.equal(harness.node('TaskGrid').jobs.length, 48, 'first paint uses a small page');
  for (let i = 0; i < 25; i++) { const more = harness.node('button', props => props.className === 'pg-load-more'); assert.ok(more); assert.notEqual(more.disabled, true); more.onClick(); await harness.flush(); }
  const jobs = harness.node('TaskGrid').jobs;
  assert.equal(jobs.length, 1201); assert.equal(jobs.at(-1).id, 'job-1200');
  assert.ok(calls.every(call => call.limit <= 1000)); assert.ok(calls.some(call => call.offset > 0));
});

test('a delayed double click and a failed page do not advance the gallery limit before retry', async t => {
  const rows = Array.from({ length: 240 }, (_, index) => historicalJob({ id: `job-${index}` }));
  const pending = deferred(), calls = [];
  const h = workspaceHarness(t, { generationJobs: async ({ limit, offset = 0 }) => {
    calls.push({ limit, offset });
    if (calls.length === 2) return pending.promise;
    return { jobs: rows.slice(offset, offset + limit), total: rows.length };
  } });
  await h.flush();
  const more = () => h.node('button', props => props.className === 'pg-load-more');
  const firstClick = more().onClick;
  firstClick(); firstClick(); await h.flush();
  assert.equal(more().disabled, true);
  assert.equal(calls.length, 2, 'only one next-page request is allowed at a time');
  pending.reject(Error('page unavailable')); await h.flush();
  assert.equal(more().disabled, false);
  assert.deepEqual(h.node('TaskGrid').jobs, rows.slice(0, 48));
  assert.match(h.node('div', props => props.role === 'alert').children[0].props.children, /page unavailable/);
  more().onClick(); await h.flush();
  assert.deepEqual(calls[2], calls[1], 'retry reads the same page');
  assert.deepEqual(h.node('TaskGrid').jobs, rows.slice(0, 96));
  assert.equal(h.node('div', props => props.role === 'alert'), undefined);
});

async function galleryReadClient() {
  const metadata = await loadTs('../frontend/src/api/readJson.ts'), client = {};
  new Function('exports', 'require', 'testEnv', clientCode)(client,
    name => name === './readJson' ? metadata : {}, { VITE_DEMO_MODE: 'false', BASE_URL: '/' });
  return client.api;
}

for (const action of ['load more', 'refresh', 'return to Gallery']) test(`${action} supersedes a slow history poll without sharing its pending GET`, async t => {
  historyStorage(t);
  t.mock.timers.enable({ apis: ['setInterval'] });
  const api = await galleryReadClient();
  const rows = Array.from({ length: 120 }, (_, i) => historicalJob({ id: String(i), status: i ? 'succeeded' : 'running' }));
  const poll = deferred(), user = deferred(), calls = [];
  t.after(() => { poll.resolve(); user.resolve(); });
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    assert.equal(options.method ?? 'GET', 'GET');
    const params = new URL(url, 'http://localhost').searchParams;
    const limit = Number(params.get('limit')), revision = params.get('gallery_revision');
    const request = calls.push({ limit, revision });
    if (request === 2) await poll.promise;
    if (request === 3) await user.promise;
    const page = rows.slice(0, limit);
    page[0] = { ...page[0], metadata: { preview: { revision: request } } };
    return Response.json({
      jobs: revision ? [page[0], ...page.slice(48)] : page, total: rows.length,
      gallery_revision: action === 'refresh' ? undefined : 'page-' + limit,
      gallery_order: revision ? page.map(job => job.id) : [],
    });
  });
  const document = { visibilityState: 'hidden' };
  const h = workspaceHarness(t, api, { libraryScope: 'library' }, { document });
  const more = () => h.node('button', p => p.className === 'pg-load-more');
  const tick = async () => { t.mock.timers.tick(4000); await h.flush(); };
  await h.flush(); await tick();
  assert.equal(calls.length, 1, 'a hidden tab does not poll');
  document.visibilityState = 'visible';
  await tick(); await tick();
  assert.equal(calls.length, 2, 'polls do not overlap');
  const draft = h.node('InputBar').draftRevision, initialRevision = draft.current;
  if (action === 'return to Gallery') {
    h.update({ active: false }); await tick();
    h.update({ active: true });
  } else {
    const button = action === 'load more' ? more() : h.node('button', p => p['aria-label'] === '刷新生成历史');
    assert.notEqual(button.disabled, true, 'a background poll must not disable paging');
    button.onClick(); button.onClick();
  }
  await h.flush();
  const limit = action === 'load more' ? 96 : 48;
  assert.deepEqual(calls.slice(2), [{ limit, revision: action === 'load more' ? 'page-48' : null }]);
  if (action === 'load more') {
    poll.reject(Error('obsolete poll failed')); await h.flush();
    assert.equal(h.node('div', p => p.role === 'alert'), undefined);
  }
  assert.equal(more().disabled, true);
  await tick();
  assert.equal(calls.length, 3, 'no additional poll while the foreground request is pending');
  user.resolve(); await h.flush();
  const grid = () => h.node('TaskGrid').jobs;
  assert.equal(grid().length, limit);
  assert.equal(grid()[0].metadata.preview.revision, 3);
  assert.equal(more().disabled, false);
  await tick();
  assert.equal(calls.length, 4, 'returning to the same delta URL must not revive a superseded GET');
  poll.resolve(); await h.flush();
  assert.equal(grid()[0].metadata.preview.revision, 4);
  assert.equal(history.readGalleryHistory('library', '').jobs.length, limit);
  assert.equal(h.node('InputBar').draftRevision, draft);
  assert.equal(draft.current, initialRevision);
  assert.equal(h.node('div', p => p.role === 'alert'), undefined);
});

test('large gallery pages reuse only server-confirmed history across offsets and refresh all ten running jobs', async t => {
  t.mock.timers.enable({ apis: ['setInterval'] });
  historyStorage(t);
  const rows = Array.from({ length: 1201 }, (_, index) => historicalJob({
    id: `job-${index}`, status: index < 10 ? 'running' : 'succeeded',
  }));
  const calls = [];
  const h = workspaceHarness(t, { generationJobs: async ({ limit, offset = 0, gallery, gallery_revision, prepare_references }) => {
    const page = rows.slice(offset, offset + limit);
    const prefix = gallery_revision ? Number(gallery_revision.split(':')[1]) : 0;
    const jobs = page.filter((job, i) => i >= prefix || job.status === 'running');
    calls.push({ offset, gallery, gallery_revision, prepare_references, sent: jobs.length });
    return {
      total: rows.length, offset, limit, jobs: structuredClone(jobs), gallery_revision: `${offset}:${page.length}`,
      gallery_next_id: rows[offset + page.length]?.id ?? null,
      gallery_order: prefix ? page.map(job => job.id) : [],
    };
  } }, { libraryScope: 'test-library' }, { document: { visibilityState: 'visible' } });
  await h.flush();
  for (let i = 0; i < 25; i++) {
    h.node('button', p => p.className === 'pg-load-more').onClick();
    await h.flush();
  }
  assert.deepEqual(h.node('TaskGrid').jobs, rows);
  assert.ok(calls.every(call => call.gallery === true && call.prepare_references === false));
  assert.equal(calls.reduce((n, call) => n + call.sent, 0), 1201 + 25 * 10);
  assert.deepEqual(calls.slice(-2).map(call => call.gallery_revision), ['0:1000', '1000:200']);
  const oldCard = h.node('TaskGrid').jobs[1100];
  for (let i = 0; i < 10; i++) rows[i].metadata = { stream_preview: {
    path: `generation-results/${rows[i].id}/stream-preview/image.png`, version: String(i).repeat(64),
  } };
  t.mock.timers.tick(4000); await h.flush();
  assert.deepEqual(calls.slice(-2).map(call => call.sent), [10, 0]);
  assert.deepEqual(calls.slice(-2).map(call => call.gallery_revision), ['0:1000', '1000:201']);
  assert.deepEqual(h.node('TaskGrid').jobs, rows, 'preview metadata can change without updated_at');
  assert.equal(h.node('TaskGrid').jobs[1100], oldCard);
  assert.equal(sessionStorage.getItem('image-prompt-library:gallery-history:v1').includes('gallery_revision'), false);
});

test('gallery deltas reconcile order, completion, cancellation and recovery, and mutations bypass revisions', async t => {
  t.mock.timers.enable({ apis: ['setInterval'] });
  const jobs = ['running', 'queued', 'failed', 'succeeded', 'accepted'].map(status => historicalJob({ id: status, status }));
  const changed = [
    { ...jobs[0], status: 'succeeded', result_path: 'generation-results/running/result.png' },
    { ...jobs[1], status: 'cancelled' },
    { ...jobs[2], metadata: { local_result_recovery: { state: 'pending', can_recover: true } } },
  ];
  const calls = [], delayed = deferred();
  const h = workspaceHarness(t, { generationJobs: async ({ gallery_revision }, options) => {
    calls.push({ revision: gallery_revision, fresh: options.fresh });
    if (calls.length === 1) return { total: 5, jobs, gallery_revision: 'page-1' };
    if (calls.length === 2) return {
      total: 5, jobs: changed, gallery_revision: 'page-2', gallery_order: ['accepted', 'succeeded', 'queued', 'running', 'failed'],
    };
    if (calls.length === 3) return delayed.promise;
    return { total: 1, jobs: [changed[0]], gallery_revision: 'post-mutation' };
  } }, { preferences: { notifyOnCompletion: true } }, { document: { visibilityState: 'visible' } });
  await h.flush();
  t.mock.timers.tick(4000); await h.flush();
  assert.equal(calls[1].revision, 'page-1');
  assert.deepEqual(h.node('TaskGrid').jobs, [jobs[4], jobs[3], changed[1], changed[0], changed[2]]);
  assert.equal(h.node('div', p => p.className?.includes('pg-gallery-feedback')).role, 'status');
  t.mock.timers.tick(4000); await h.flush();
  assert.equal(calls[2].revision, 'page-2');
  h.node('GenerationQueueDrawer').onChanged(); await h.flush();
  assert.deepEqual(calls[3], { revision: undefined, fresh: true });
  delayed.resolve({ jobs: [], total: 1, gallery_revision: 'stale', gallery_order: ['missing'] }); await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs, [changed[0]]);
  assert.equal(calls.length, 4, 'an obsolete delta cannot start a repair read or replace the new page');
});

for (const invalid of ['missing', 'dynamic', 'duplicate', 'extra']) test(`gallery delta with ${invalid} rows triggers one fresh full read before updating cards`, async t => {
  t.mock.timers.enable({ apis: ['setInterval'] });
  const running = historicalJob({ id: 'running', status: 'running' }), stable = historicalJob({ id: 'stable' });
  const calls = [], replacement = deferred();
  const h = workspaceHarness(t, { generationJobs: async ({ gallery_revision }, { fresh }) => {
    calls.push({ revision: gallery_revision, fresh });
    if (calls.length === 1) return { jobs: [running, stable], total: 2, gallery_revision: 'initial' };
    if (calls.length === 2) return {
      jobs: invalid === 'extra' ? [running, historicalJob()] : invalid === 'missing' ? [running] : [],
      total: 2, gallery_revision: 'invalid',
      gallery_order: ['stable', invalid === 'missing' ? 'gone' : invalid === 'duplicate' ? 'stable' : 'running'],
    };
    return replacement.promise;
  } }, {}, { document: { visibilityState: 'visible' } });
  await h.flush();
  t.mock.timers.tick(4000); await h.flush();
  assert.deepEqual(calls.slice(1), [{ revision: 'initial', fresh: false }, { revision: undefined, fresh: true }]);
  assert.deepEqual(h.node('TaskGrid').jobs, [running, stable]);
  replacement.resolve({ jobs: [stable], total: 1, gallery_revision: 'valid' }); await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs, [stable]);
});

test('gallery revisions cannot cross a manual refresh, filter, library or browser snapshot', async t => {
  historyStorage(t);
  t.mock.timers.enable({ apis: ['setInterval'] });
  const job = historicalJob({ status: 'accepted' }), calls = [];
  history.saveGalleryHistory('first', '', { jobs: [job], total: 1 });
  const key = 'image-prompt-library:gallery-history:v1';
  sessionStorage.setItem(key, JSON.stringify({ ...JSON.parse(sessionStorage.getItem(key)), gallery_revision: 'from-storage' }));
  const h = workspaceHarness(t, { generationJobs: async ({ gallery_revision }) => {
    calls.push(gallery_revision);
    return { jobs: [job], total: 1, gallery_revision: `read-${calls.length}` };
  } }, { libraryScope: 'first' }, { document: { visibilityState: 'visible' } });
  await h.flush();
  const poll = async () => { t.mock.timers.tick(4000); await h.flush(); };
  await poll();
  h.node('button', p => p['aria-label'] === '刷新生成历史').onClick(); await h.flush();
  await poll();
  h.node('ToolbarSelect').onChange('accepted'); await h.flush();
  await poll();
  h.node('ToolbarSelect').onChange(''); await h.flush();
  await poll();
  h.update({ libraryScope: 'second' }); await h.flush();
  await poll();
  assert.deepEqual(calls, [undefined, 'read-1', undefined, 'read-3', undefined, 'read-5', undefined, 'read-7', undefined, 'read-9']);
});

test('an unchanged poll keeps the grid inputs stable but a replacement Agent action is immediately used', async t => {
  t.mock.timers.enable({ apis: ['setInterval'] });
  const job = historicalJob(), targets = [];
  const h = workspaceHarness(t, { generationJobs: async ({ gallery_revision }) => ({
    jobs: gallery_revision ? [] : [job], total: 1, gallery_revision: 'unchanged', gallery_order: gallery_revision ? [job.id] : [],
  }) }, { onSendToAgent: () => targets.push('old') }, { document: { visibilityState: 'visible' } });
  await h.flush();
  const before = h.node('TaskGrid');
  t.mock.timers.tick(4000); await h.flush();
  const after = h.node('TaskGrid');
  for (const key of ['jobs', 'selected', 'onOpen', 'onReuse', 'onSendToAgent', 'onRecovered']) assert.equal(after[key], before[key], key);
  h.update({ onSendToAgent: () => targets.push('new') }); await h.flush();
  h.node('TaskGrid').onSendToAgent(job, 'reference');
  assert.deepEqual(targets, ['new']);
});

test('a card recovery started under Failed refreshes the current All page without its old revision', async t => {
  historyStorage(t); history.saveGalleryFilter('failed');
  const pending = historicalJob({ id: 'recoverable', status: 'failed', metadata: { local_result_recovery: { state: 'pending', can_recover: true } } });
  const recovered = historicalJob({ id: pending.id, result_path: 'generation-results/recoverable/result.png' });
  const other = historicalJob({ id: 'unrelated' }), calls = [];
  let rows = [pending, other];
  const h = workspaceHarness(t, { generationJobs: async ({ statuses, gallery_revision }, { fresh }) => {
    calls.push({ statuses, gallery_revision, fresh });
    const jobs = rows.filter(job => statuses.split(',').includes(job.status));
    return { jobs, total: jobs.length, gallery_revision: 'before-recovery' };
  } });
  await h.flush();
  const complete = h.node('TaskGrid').onRecovered;
  h.node('ToolbarSelect').onChange(''); await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs, [pending, other]);
  rows = [recovered, other];
  complete(recovered); await h.flush();
  assert.deepEqual(calls.at(-1), { statuses: allGalleryStatuses, gallery_revision: undefined, fresh: true });
  assert.deepEqual(h.node('TaskGrid').jobs, rows);
});

test('a shifted gallery offset cannot publish duplicated cards or a partial second attempt', async t => {
  const jobs = ['a', 'b', 'c', 'd'].map(id => historicalJob({ id }));
  const reads = [];
  let moving = false;
  const h = workspaceHarness(t, { generationJobs: async ({ offset = 0 }, { fresh }) => {
    reads.push({ offset, fresh });
    if (!moving) return { jobs, total: jobs.length };
    if (offset === 0) return { jobs: jobs.slice(0, 2), total: jobs.length };
    return { jobs: jobs.slice(1, 3), total: jobs.length };
  } });
  await h.flush();
  moving = true;
  h.node('button', p => p['aria-label'] === '刷新生成历史').onClick(); await h.flush();
  assert.deepEqual(reads.slice(1), [
    { offset: 0, fresh: false }, { offset: 2, fresh: false },
    { offset: 0, fresh: true }, { offset: 2, fresh: true },
  ]);
  assert.deepEqual(h.node('TaskGrid').jobs, jobs);
  assert.match(h.node('div', p => p.role === 'alert').children[0].props.children, /生成历史已变化/);
});

test('a same-count filter change between 1000-row pages repairs missing rows without reusing obsolete revisions', async t => {
  historyStorage(t); history.saveGalleryFilter('accepted');
  const rows = Array.from({ length: 1003 }, (_, i) => historicalJob({ id: `r${i}`, status: i === 1002 ? 'succeeded' : 'accepted' }));
  const reads = [];
  let changed = false;
  const h = workspaceHarness(t, { generationJobs: async ({ limit, offset = 0, statuses, gallery_revision }, { fresh }) => {
    const filtered = rows.filter(job => statuses.split(',').includes(job.status));
    const jobs = structuredClone(filtered.slice(offset, offset + limit));
    const next = filtered[offset + limit]?.id ?? null;
    reads.push({ offset, limit, fresh, revision: gallery_revision });
    if (!changed && limit === 1000) {
      changed = true;
      rows[0].status = 'succeeded'; rows[1002].status = 'accepted';
    }
    return { jobs, offset, limit, total: filtered.length, gallery_next_id: next, gallery_revision: `r-${offset}-${limit}` };
  } });
  await h.flush();
  for (let n = 0; n < 20; n++) {
    h.node('button', p => p.className === 'pg-load-more').onClick();
    await h.flush();
  }
  assert.deepEqual(reads.slice(-4), [
    { offset: 0, limit: 1000, fresh: false, revision: 'r-0-960' },
    { offset: 1000, limit: 8, fresh: false, revision: undefined },
    { offset: 0, limit: 1000, fresh: true, revision: undefined },
    { offset: 1000, limit: 8, fresh: true, revision: undefined },
  ]);
  assert.deepEqual(h.node('TaskGrid').jobs.map(job => job.id), rows.slice(1).map(job => job.id));
});

for (const key of ['offset', 'limit', 'gallery_next_id']) test(`inconsistent ${key} retains the prior gallery page when repair also fails`, async t => {
  const rows = ['a', 'b', 'c'].map(id => historicalJob({ id }));
  let moving = false;
  const h = workspaceHarness(t, { generationJobs: async ({ offset = 0 }) => {
    if (!moving) return { jobs: rows, total: rows.length };
    if (!offset) return { jobs: rows.slice(1), total: 3, gallery_next_id: 'a',
      [key]: key === 'gallery_next_id' ? 'other' : key === 'offset' ? 1 : 0 };
    return { jobs: [rows[0]], total: 3 };
  } });
  await h.flush(); moving = true;
  h.node('button', p => p['aria-label'] === '刷新生成历史').onClick(); await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs, rows);
  assert.match(h.node('div', p => p.role === 'alert').children[0].props.children, /生成历史已变化/);
});

test('a newer composer edit wins while the Gallery card is still fetching its full recipe', async t => {
  const original = historicalJob(), lookup = deferred();
  const workspace = workspaceHarness(t, {
    generationJobs: async () => ({ jobs: [original], total: 1 }), generationJob: () => lookup.promise,
  });
  await workspace.flush();
  const bar = inputHarness(t, workspace.node('InputBar')); await bar.flush();
  const restoring = workspace.node('TaskGrid').onReuse(original);
  bar.find('textarea', '画廊提示词').onChange({target: {value: 'typed after restore click'}});
  await bar.flush();
  lookup.resolve(original); await restoring; await workspace.flush();
  bar.update(workspace.node('InputBar')); await bar.flush();
  assert.equal(bar.find('textarea', '画廊提示词').value, 'typed after restore click');
  assert.deepEqual(bar.state.posts, []);
});

test('leaving Gallery cancels a late Native restore even after returning to Gallery', async t => {
  const native = historicalJob({provider: 'agent_native', metadata:{agent:{conversationId:'target'}}});
  const lookup = deferred(), handoffs = [];
  const h = workspaceHarness(t, {
    generationJobs: async () => ({ jobs: [native], total: 1 }), generationJob: () => lookup.promise,
  }, {onSendToAgent: (...args) => handoffs.push(args)});
  await h.flush();
  const restoring = h.node('TaskGrid').onReuse(native);
  h.update({active:false}); await h.flush();
  h.update({active:true}); await h.flush();
  lookup.resolve(native); await restoring; await h.flush();
  assert.deepEqual(handoffs, []);
  assert.equal(h.node('InputBar').command, undefined);
});

test('a locally recovered off-page version refreshes in place and never replaces a newer selection', async t => {
  const root = historicalJob({id:'root'});
  const pending = historicalJob({id:'retained',status:'failed',result_path:null,
    metadata:{local_result_recovery:{state:'pending',can_recover:true}}});
  const done = {...pending,metadata:{},status:'succeeded',result_path:'generation-results/retained/file.png'};
  const h = workspaceHarness(t, {
    generationJobs: async () => ({jobs:[root],total:1}),
    generationJob: async id => id === root.id ? root : pending,
  });
  await h.flush();
  h.node('TaskGrid').onOpen(root); await h.flush();
  h.node('DetailModal').onVersion(pending.id); await h.flush();
  const apply = h.node('DetailModal').onChange;
  apply(done); await h.flush();
  assert.deepEqual(h.node('DetailModal').job,done);
  h.node('DetailModal').onVersion(root.id); await h.flush();
  apply(done); await h.flush();
  assert.equal(h.node('DetailModal').job.id, root.id);
});

test('returning to an off-page version before local recovery finishes can reconcile without its unmounted button', async t => {
  t.mock.timers.enable({apis:['setInterval']});
  const b = historicalJob({id:'B'}), reads = [];
  const a = historicalJob({id:'A',status:'failed',result_path:null,
    metadata:{local_result_recovery:{state:'pending',can_recover:true}}});
  const done = {...a,metadata:{},status:'succeeded',result_path:'generation-results/A/file.png'};
  let version = a;
  const h = workspaceHarness(t, {
    generationJobs: async () => ({jobs:[b],total:1}),
    generationJob: async id => { reads.push(id); return id === b.id ? b : version; },
  },{}, {document:{visibilityState:'visible'}});
  await h.flush();
  h.node('TaskGrid').onOpen(a); await h.flush();
  const invalidate = h.node('DetailModal').onChange;
  h.node('DetailModal').onVersion(b.id); await h.flush();
  h.node('DetailModal').onVersion(a.id); await h.flush();
  for(let i=0;i<3;i++) { t.mock.timers.tick(4000); await h.flush(); }
  assert.deepEqual(reads,['A','B','A'], 'pending local evidence alone must not create indefinite polling');
  // The first recovery control is gone. Only the authoritative record changed.
  version = done;
  invalidate(); await h.flush();
  assert.deepEqual(h.node('DetailModal').job,done);
  for(let i=0;i<3;i++) {
    h.node('button',p=>p['aria-label']==='刷新生成历史').onClick(); await h.flush();
  }
  assert.deepEqual(h.node('DetailModal').job,done);
  assert.deepEqual(reads,['A','B','A','A']);
});

for (const when of ['reopening','refreshing']) test(`a slow off-page recovery read while ${when} cannot leave an obsolete failed version`, async t => {
  t.mock.timers.enable({apis:['setInterval']});
  const b = historicalJob({id:'B'}), reads = [], delayed=deferred();
  const a = historicalJob({id:'A',status:'failed',result_path:null,
    metadata:{local_result_recovery:{state:'pending',can_recover:true}}});
  const done = {...a,metadata:{},status:'succeeded',result_path:'generation-results/A/file.png'};
  const h = workspaceHarness(t, {
    generationJobs: async () => ({jobs:[b],total:1}),
    generationJob: async (id,opts) => {
      reads.push([id,!!opts?.fresh]);
      if(id==='B')return b;
      if(reads.length===3&&when==='reopening'||reads.length===4&&when==='refreshing')return delayed.promise;
      return reads.length===4?done:a;
    },
  },{}, {document:{visibilityState:'visible'}});
  await h.flush();
  h.node('TaskGrid').onOpen(a); await h.flush();
  const invalidate = h.node('DetailModal').onChange;
  h.node('DetailModal').onVersion(b.id); await h.flush();
  h.node('DetailModal').onVersion(a.id); await h.flush();
  invalidate(); await h.flush();
  t.mock.timers.tick(4000); await h.flush();
  delayed.resolve(when==='reopening'?a:done); await h.flush();
  assert.deepEqual(h.node('DetailModal').job,done);
  assert.deepEqual(reads,[['A',false],['B',false],['A',false],['A',true]]);
});

test('reopening an off-page version after recovery shares only reads started after the change', async t => {
  const { readJson } = await loadTs('../frontend/src/api/readJson.ts');
  const a = historicalJob({id:'A', status:'failed', result_path:null,
    metadata:{local_result_recovery:{state:'pending',can_recover:true}}});
  const b = historicalJob({id:'B'});
  const done = {...a, metadata:{}, status:'succeeded', result_path:'generation-results/A/file.png'};
  const delayed = deferred(), reads = [];
  let current = a;
  t.mock.method(globalThis, 'fetch', async (id, options) => {
    assert.equal(options.method ?? 'GET', 'GET');
    const snapshot = id === b.id ? b : current;
    reads.push(id);
    if (reads.length === 3) await delayed.promise;
    return Response.json(snapshot);
  });
  const h = workspaceHarness(t, {
    generationJobs: async () => ({jobs:[b], total:1}),
    generationJob: (id, options) => readJson(id, undefined, options),
  });
  await h.flush();
  h.node('TaskGrid').onOpen(a); await h.flush();
  const invalidate = h.node('DetailModal').onChange;
  h.node('DetailModal').onVersion(b.id); await h.flush();
  const selectA = () => h.node('DetailModal').onVersion(a.id);
  selectA(); selectA(); await h.flush();
  current = done;
  invalidate(); await h.flush();
  assert.equal(h.node('DetailModal').job.id, b.id);
  selectA(); selectA(); await h.flush();
  delayed.resolve(); await h.flush();
  assert.deepEqual(h.node('DetailModal').job, done);
  assert.deepEqual(reads, ['A','B','A','A'], 'one shared GET per mutation revision');
});

test('selected running versions outside the page refresh until terminal without overwriting another selection', async t => {
  const root = historicalJob({ id: 'root' }), reads = [], late = deferred();
  const pending = historicalJob({id: 'off-page', status: 'running', result_path: null});
  const done = {...pending, status: 'succeeded', result_path: 'generation-results/off-page/result.png'};
  let version = pending;
  const h = workspaceHarness(t, {
    generationJobs: async () => ({ jobs: [root], total: 1 }),
    generationJob: async id => { reads.push(id); return id === root.id ? root : version; },
  });
  await h.flush();
  h.node('TaskGrid').onOpen(root); await h.flush();
  h.node('DetailModal').onVersion(pending.id); await h.flush();
  assert.equal(h.node('DetailModal').job.status, 'running');
  version = done;
  h.update({refreshKey:1}); await h.flush();
  assert.deepEqual(h.node('DetailModal').job, done);
  h.update({refreshKey:2}); await h.flush();
  assert.deepEqual(reads, ['root', 'off-page', 'off-page']);
  h.node('DetailModal').onVersion(root.id); await h.flush();
  version = pending;
  h.node('DetailModal').onVersion(pending.id); await h.flush();
  version = late.promise;
  h.update({refreshKey:3}); await h.flush();
  assert.equal(reads.length, 6);
  h.node('DetailModal').onVersion(root.id); await h.flush();
  late.resolve(done); await h.flush();
  assert.equal(h.node('DetailModal').job.id, root.id);
});

for (const fromBatch of [false, true]) test(`pending detail reconciles a completed ${fromBatch ? 'batch' : 'page'} job before opening its full recipe`, async t => {
  t.mock.timers.enable({ apis: ['setInterval'] });
  const pending = deferred(), job = historicalJob({ id: 'A', status: 'running', generation_group_id: 'group' });
  const done = { ...job, status: 'succeeded', result_path: 'generation-results/A/result.png' };
  let server = job, reads = 0;
  const page = () => ({ jobs: [{ ...server, parameters: {} }], total: 1 });
  const h = workspaceHarness(t, {
    generationJobs: async () => fromBatch ? { jobs: [], total: 0 } : page(),
    generationSet: async () => page(),
    generationJob: async (id, options) => {
      assert.equal(id, job.id);
      if (++reads === 1) return pending.promise;
      assert.equal(options.fresh, true);
      return server;
    },
  }, {}, { document: { visibilityState: 'visible' } });
  await h.flush();
  if (fromBatch) { h.node('GenerationQueueDrawer').onOpenBatch([job], 1, 'group'); await h.flush(); }
  const opened = h.node('TaskGrid').onOpen(job);
  server = done;
  h.node('button', p => p['aria-label'] === '刷新生成历史').onClick(); await h.flush();
  assert.equal(h.node('TaskGrid').jobs[0].status, 'succeeded');
  pending.resolve(job); await opened; await h.flush();
  assert.deepEqual(h.node('DetailModal').job, done);
  for (let i = 0; i < 3; i++) { t.mock.timers.tick(4000); await h.flush(); }
  assert.deepEqual(h.node('DetailModal').job, done);
  assert.equal(reads, 2, 'only one full recheck, never periodic recipe reads');
});

for (const interrupt of ['close', 'switch']) test(`a late full recipe recheck cannot reopen a selection after ${interrupt}`, async t => {
  const root = historicalJob({ id: 'root' }), other = historicalJob({ id: 'other' });
  const running = historicalJob({ id: 'A', status: 'running' }), done = { ...running, status: 'succeeded' };
  const initial = deferred(), recheck = deferred();
  let job = running, reads = 0;
  const h = workspaceHarness(t, {
    generationJobs: async () => ({ jobs: [root, job], total: 2 }),
    generationJob: async id => id === root.id ? root : id === other.id ? other : ++reads === 1 ? initial.promise : recheck.promise,
  });
  await h.flush();
  await h.node('TaskGrid').onOpen(root); await h.flush();
  h.node('DetailModal').onVersion(job.id);
  job = done;
  h.node('button', p => p['aria-label'] === '刷新生成历史').onClick(); await h.flush();
  initial.resolve(running); await h.flush();
  assert.equal(reads, 2);
  if (interrupt === 'close') h.node('DetailModal').onClose();
  else h.node('DetailModal').onVersion(other.id);
  await h.flush();
  recheck.resolve(done); await h.flush();
  assert.deepEqual(h.node('DetailModal')?.job, interrupt === 'close' ? undefined : other);
});

for (const via of ['bulk', 'queue', 'reopen', 'unrelated', 'reuse']) test(`pending detail respects a confirmed image discard via ${via}`, async t => {
  historyStorage(t);
  const job = historicalJob({ id: 'A', result_path: 'generation-results/A/result.png' });
  const discarded = { ...job, status: 'discarded', result_path: null };
  const other = historicalJob({ id: 'outside-page' });
  const delay = deferred(), api = await galleryReadClient(), reads = [];
  t.after(() => delay.resolve());
  let removed = false;
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    assert.equal(options.method ?? 'GET', 'GET');
    if (url.startsWith('/api/generation-jobs?')) return Response.json({ jobs: removed ? [] : [job], total: removed ? 0 : 1 });
    const snapshot = url.endsWith(other.id) ? other : removed ? discarded : job;
    if (reads.push(snapshot.id) === 1) await delay.promise;
    return Response.json(snapshot);
  });
  api.discardGenerationJob = async () => { removed = true; return discarded; };
  const h = workspaceHarness(t, api, { libraryScope: 'test' }, { window: { confirm: () => true } });
  await h.flush();
  const grid = h.node('TaskGrid');
  const opened = via === 'reuse' ? grid.onReuse(job, true) : grid.onOpen(via === 'unrelated' ? other : job);
  if (via === 'bulk') {
    h.node('TaskGrid').onSelection(new Set([job.id])); await h.flush();
    h.node('button', p => p.className === 'pg-cleanup-action').onClick();
  } else {
    h.node('GenerationQueueDrawer').onChanged(await api.discardGenerationJob(job.id));
  }
  await h.flush();
  assert.equal(h.node('TaskGrid'), undefined);
  if (via === 'reopen') {
    h.node('GenerationQueueDrawer').onOpenJob(discarded); await h.flush();
    assert.equal(h.node('DetailModal')?.job.status, 'discarded');
  }
  delay.resolve(); await opened; await h.flush();
  assert.deepEqual(h.node('DetailModal')?.job, via === 'unrelated' ? other : via === 'reopen' ? discarded : undefined);
  assert.equal(reads.length, via === 'reopen' ? 2 : 1);
  assert.equal(h.node('InputBar').command, undefined);
});

test('actual late detail responses cannot replace a newer selection or reopen a closed detail', async t => {
  const a = historicalJob({ id: 'a' }), b = historicalJob({ id: 'b' });
  const first = deferred(), second = deferred(), third = deferred(); let count = 0;
  const harness = workspaceHarness(t, { generationJobs: async () => ({ jobs: [a, b], total: 2 }), generationJob: () => [first, second, third][count++].promise });
  await harness.flush(); harness.node('TaskGrid').onOpen(a); harness.node('TaskGrid').onOpen(b); await harness.flush();
  second.resolve(b); await harness.flush(); first.resolve(a); await harness.flush();
  assert.equal(harness.node('DetailModal').job.id, 'b');
  harness.node('TaskGrid').onOpen(a); await harness.flush(); harness.node('DetailModal').onClose(); await harness.flush();
  third.resolve(a); await harness.flush(); assert.equal(harness.node('DetailModal'), undefined);
});

test('actual externally focused historical result opens its original image even before its list page is loaded', async t => {
  const job = historicalJob({ id: 'outside-current-page', result_path: 'generation-results/original.webp' });
  const harness = workspaceHarness(t, { generationJobs: async () => ({ jobs: [], total: 0 }), generationJob: async () => job }, { focusJobId: job.id });
  await harness.flush(); harness.node('DetailModal').onLightbox(); await harness.flush();
  assert.equal(harness.node('Lightbox')?.src, '/media/generation-results/original.webp');
});

test('queue callbacks close the queue, scope batch results and restore the complete loaded history', async t => {
  const a = historicalJob({ id: 'a' }), b = historicalJob({ id: 'b' }), outsidePage = historicalJob({ id: 'older-batch-job' });
  const queueStates = [], reads = [];
  const harness = workspaceHarness(t, {
    generationJobs: async () => ({ jobs: [a, b], total: 2 }),
    generationJob: async id => { reads.push(id); return { ...outsidePage, id }; },
    generationSet: async id => { assert.equal(id, 'old-batch'); return { jobs: [b, outsidePage], total: 2 }; },
  }, { queueOpen: true, onQueueOpenChange: open => queueStates.push(open) });
  await harness.flush();
  harness.node('GenerationQueueDrawer').onOpenBatch([b, outsidePage], 2, 'old-batch'); await harness.flush();
  assert.deepEqual(queueStates, [false]);
  assert.deepEqual(harness.node('TaskGrid').jobs.map(job => job.id), ['b', 'older-batch-job']);
  harness.node('button', props => props.children === '返回全部历史').onClick(); await harness.flush();
  assert.deepEqual(harness.node('TaskGrid').jobs.map(job => job.id), ['a', 'b']);
  harness.node('GenerationQueueDrawer').onOpenJob(outsidePage); await harness.flush();
  assert.deepEqual(queueStates, [false, false]); assert.deepEqual(reads, ['older-batch-job']);
  assert.equal(harness.node('DetailModal').job.id, 'older-batch-job');
});

test('already cleaned records never become gallery cards even in stale API or batch data', async t => {
  const job = historicalJob({ status: 'discarded', result_path: undefined, generation_group_id: 'cleared-batch' });
  let discarded = 0, confirmed = 0;
  const h = workspaceHarness(t, {
    generationJobs: async () => ({ jobs: [job], total: 0 }),
    generationSet: async () => ({ jobs: [job], total: 1 }),
    discardGenerationJob: async () => { discarded++; },
  }, {}, { window: { confirm: () => { confirmed++; return true; } } });
  await h.flush();
  assert.equal(h.node('TaskGrid'), undefined);
  h.node('GenerationQueueDrawer').onOpenBatch([job], 1, 'cleared-batch'); await h.flush();
  assert.equal(h.node('TaskGrid'), undefined);
  assert.match(h.node('h2').children, /此批次暂无/);
  const button = h.node('button', p => p.className === 'pg-cleanup-action');
  assert.equal(button.disabled, true);
  button.onClick(); await h.flush();
  assert.equal(confirmed, 0); assert.equal(discarded, 0);
  assert.equal(job.status, 'discarded', 'the underlying history record is retained unchanged');
});

test('mixed bulk cleanup only sends uncollected successful results and explains skipped records', async t => {
  const jobs = [
    historicalJob({ id: 'ready', result_path: 'generation-results/ready/result.png' }),
    historicalJob({ id: 'accepted', status: 'accepted', result_path: 'images/kept.png', accepted_image_id: 'image' }),
    historicalJob({ id: 'cleaned', status: 'discarded' }),
    historicalJob({ id: 'failed', status: 'failed' }),
    historicalJob({ id: 'running', status: 'running' }),
    historicalJob({ id: 'missing', status: 'succeeded' }),
    historicalJob({ id: 'linked', result_path: 'images/kept.png', accepted_image_id: 'image' }),
  ];
  const calls = [], confirmations = [];
  const h = workspaceHarness(t, {
    generationJobs: async () => ({ jobs, total: jobs.length }),
    discardGenerationJob: async id => { calls.push(id); const job=jobs.find(row=>row.id===id); job.status='discarded'; job.result_path=undefined; },
  }, {}, { window: { confirm: message => { confirmations.push(message); return true; } } });
  await h.flush();
  h.node('TaskGrid').onSelection(new Set(h.node('TaskGrid').jobs.map(job => job.id))); await h.flush();
  const button = h.node('button', p => p.className === 'pg-cleanup-action');
  assert.equal(button.disabled, false);
  button.onClick(); await h.flush();
  assert.deepEqual(calls, ['ready']);
  assert.match(confirmations[0], /清理 1 项/);
  assert.match(confirmations[0], /其余 5 项不适用/);
  assert.match(confirmations[0], /任务记录和原始请求仍保留/);
  assert.deepEqual(h.node('TaskGrid').jobs.map(job=>job.id), ['accepted','failed','running','missing','linked']);
  assert.equal(jobs.find(job=>job.id==='ready').status, 'discarded', 'cleanup retains the historical task');
});

for (const action of ['cleanup', 'download']) for (const change of ['switch', 'roundtrip', 'cancel', 'unmount']) {
  test(`pending gallery ${action} cannot continue after ${change} or disturb a newer selection`, async t => {
    historyStorage(t);
    let scope = 'A', unmount, signals = [], queueChanged = 0, archives = 0;
    const pending = deferred(), actions = [], reads = [];
    const rows = () => ['first', 'second', 'keep'].map(id => historicalJob({
      id, prompt_text: scope, result_path: `generation-results/${scope}/${id}.png`,
    }));
    const h = workspaceHarness({ after: fn => { unmount = fn; } }, {
      generationJobs: async () => { reads.push(scope); return { jobs: rows(), total: 3 }; },
      discardGenerationJob: async id => { actions.push([scope, id]); if (actions.length === 1) await pending.promise; },
    }, { libraryScope: scope, onQueueChanged: () => queueChanged++ }, {
      window: { confirm: () => true },
      fetch: async (url, opts) => {
        actions.push([scope, url]); signals.push(opts?.signal);
        return { ok: true, arrayBuffer: async () => { if (actions.length === 1) await pending.promise; return new Uint8Array([1]).buffer; } };
      },
      URL: { createObjectURL() { archives++; throw Error('obsolete zip'); } },
    });
    if (change !== 'unmount') t.after(() => unmount());
    await h.flush();
    const grid = () => h.node('TaskGrid');
    const button = () => h.node('button', p => action === 'cleanup' ? p.className === 'pg-cleanup-action' : Array.isArray(p.children) && p.children.includes('打包原图'));
    grid().onSelection(new Set(['first', 'second'])); await h.flush();
    button().onClick(); await h.flush();
    assert.equal(button().disabled, true);
    if (change === 'unmount') unmount();
    else if (change === 'cancel') { h.node('button', p => p.children === '取消选择').onClick(); await h.flush(); }
    else {
      scope = 'B'; h.update({ libraryScope: scope }); await h.flush();
      if (change === 'roundtrip') { scope = 'A'; h.update({ libraryScope: scope }); await h.flush(); }
    }
    if (change !== 'unmount') {
      grid().onSelection(new Set(['keep'])); await h.flush();
    }
    const priorReads = reads.slice(), cache = sessionStorage.getItem('image-prompt-library:gallery-history:v1');
    if (change === 'cancel') pending.reject(Error('old failure'));
    else pending.resolve();
    await h.flush();
    assert.deepEqual(actions, [['A', action === 'cleanup' ? 'first' : '/media/generation-results/A/first.png']]);
    if (action === 'download') assert.equal(signals[0]?.aborted, true);
    assert.equal(archives, 0);
    assert.equal(queueChanged, 0);
    assert.deepEqual(reads, priorReads);
    assert.equal(sessionStorage.getItem('image-prompt-library:gallery-history:v1'), cache);
    if (change !== 'unmount') {
      assert.deepEqual([...grid().selected], ['keep']);
      assert.equal(button().disabled, false);
      assert.equal(h.node('div', p => p.role === 'alert'), undefined);
    }
  });
}

for (const roundtrip of [false, true]) test(`old gallery callbacks cannot replace another library, even after returning (${roundtrip})`, async t => {
  historyStorage(t);
  let scope = 'A', outage = false, queueChanges = 0, detailReads = 0;
  const row = id => historicalJob({ id, prompt_text: scope });
  const h = workspaceHarness(t, {
    generationJobs: async () => {
      if (outage) throw Error('simulated outage');
      return { jobs: [row('shared')], total: 1 };
    },
    generationJob: async id => { detailReads++; return row(id); },
  }, { libraryScope: scope, onQueueChanged: () => queueChanges++ });
  await h.flush();
  const bar = h.node('InputBar'), drawer = h.node('GenerationQueueDrawer'), grid = h.node('TaskGrid');
  const revision = bar.draftRevision.current;
  scope = 'B'; h.update({ libraryScope: scope }); await h.flush();
  if (roundtrip) { scope = 'A'; h.update({ libraryScope: scope }); await h.flush(); }
  const current = () => h.node('TaskGrid');
  current().onSelection(new Set(['shared'])); await h.flush();
  const cache = sessionStorage.getItem('image-prompt-library:gallery-history:v1');
  outage = true;
  bar.onCreated([historicalJob({ id: 'old-created', status: 'queued' })]); await h.flush();
  assert.deepEqual(current()?.jobs.map(job => job.id), ['shared']);
  grid.onRecovered({ ...row('shared'), prompt_text: 'old recovered' });
  drawer.onOpenJob(row('old-detail'));
  drawer.onOpenBatch([row('old-batch')], 1, 'old');
  drawer.onChanged({ ...row('shared'), status: 'discarded' });
  await h.flush();
  assert.deepEqual(current()?.jobs, [row('shared')]);
  assert.deepEqual([...current().selected], ['shared']);
  assert.equal(queueChanges, 0);
  assert.equal(detailReads, 0);
  assert.equal(sessionStorage.getItem('image-prompt-library:gallery-history:v1'), cache);
  assert.equal(h.node('div', p => p.role === 'alert'), undefined);
  assert.ok(h.node('InputBar').draftRevision.current > revision);
});

for (const stage of ['providers', 'draft', 'no connection']) test(`first library resolution preserves the saved Gallery draft during ${stage}`, async t => {
  const { stored } = await seedLegacyDraft(t);
  const saved = await drafts.readGalleryDraft();
  const gate = deferred(), receiptReads = [], writes = [];
  const profiles = stage === 'no connection' ? { profiles: [] } : {
    profiles: [{ id: 'original-api', configured: true, model: 'default-model' }], default_profile_id: 'original-api',
  };
  let settings;
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const workspace = workspaceHarness(t, {}, {
    active: false, preferences: { persistInputOnRestart: true }, onImageSettingsChange: value => { settings = value; },
  });
  await workspace.flush();
  const bar = inputHarness(t, workspace.node('InputBar'), {
    openAICompatibleProfiles: async () => stage === 'draft' ? profiles : gate.promise,
    pendingGeneration: (origin, id) => { if (id) receiptReads.push([origin, id]); },
  }, {
    readGalleryDraft: async () => { if (stage === 'draft') await gate.promise; return saved; },
    saveGalleryDraft: value => { const write = drafts.saveGalleryDraft(value); writes.push(write); return write; },
  });
  await bar.flush();
  workspace.update({ libraryScope: 'known-A' }); await workspace.flush();
  bar.update(workspace.node('InputBar')); await bar.flush();
  gate.resolve(profiles); await bar.flush(); await bar.flush();
  t.mock.timers.tick(400); await bar.flush(); await Promise.all(writes);
  assert.equal(writes.length, 0, 'identifying the library is not a draft edit');
  const disk = await stored();
  assert.equal(disk.prompt, originalPrompt);
  assert.deepEqual(disk.inputs.map(i => i.dataUrl), saved.inputs.map(i => i.dataUrl));
  assert.equal(disk.draftId, saved.draftId);
  assert.equal(bar.find('textarea', '画廊提示词').value, originalPrompt);
  assert.deepEqual(receiptReads, [['gallery', saved.draftId]]);
  assert.equal(settings.profileId, 'original-api');
  assert.equal(settings.model, saved.recipe.model);
  assert.equal(!!settings.unavailable, stage === 'no connection');
  bar.update({ active: true }); await bar.flush();
  bar.find('textarea', '画廊提示词').onChange({ target: { value: 'edited after opening' } }); await bar.flush();
  t.mock.timers.tick(400); await bar.flush(); await Promise.all(writes);
  assert.equal(writes.length, 1);
  const edited = await stored();
  assert.equal(edited.prompt, 'edited after opening');
  assert.deepEqual(edited.inputs.map(i => i.dataUrl), saved.inputs.map(i => i.dataUrl));
  assert.equal(edited.draftId, saved.draftId);
  assert.deepEqual(bar.state.posts, []);
});

for (const oauth of [false, true]) test(`first library resolution selects the available provider without persistence (OAuth ${oauth})`, async t => {
  const gate = deferred();
  let settings;
  const workspace = workspaceHarness(t, {}, { active: false, onImageSettingsChange: value => { settings = value; } });
  await workspace.flush();
  const bar = inputHarness(t, workspace.node('InputBar'), {
    openAICompatibleProfiles: () => gate.promise,
    ...(oauth && { generationProviders: async () => [{ provider: 'xai_grok_oauth', can_generate: true, default_image_model: 'oauth-model' }] }),
  });
  await bar.flush();
  workspace.update({ libraryScope: 'known-A' }); await workspace.flush();
  bar.update(workspace.node('InputBar'));
  gate.resolve(oauth ? { profiles: [] } : {
    profiles: [{ id: 'original-api', configured: true, model: 'default-model' }], default_profile_id: 'original-api',
  });
  await bar.flush();
  assert.equal(settings.provider, oauth ? 'xai_grok_oauth' : 'openai_compatible');
  assert.equal(settings.model, oauth ? 'oauth-model' : 'default-model');
  if (!oauth) {
    assert.equal(settings.profileId, 'original-api');
    assert.equal(settings.unavailable, undefined);
  }
  assert.deepEqual(bar.state.posts, []);
});

test('initial library resolution reopens a focused job with fresh metadata and ignores the earlier response', async t => {
  const old = deferred(), current = deferred(), reads = [];
  const h = workspaceHarness(t, {
    generationJobs: async () => ({ jobs: [], total: 0 }),
    generationJob: async (id, options) => { reads.push({ id, options }); return reads.length === 1 ? old.promise : current.promise; },
  }, { focusJobId: 'shared' });
  await h.flush();
  h.update({ libraryScope: 'known-A' }); await h.flush();
  assert.equal(reads.length, 2);
  assert.notEqual(reads[0].options.revision, reads[1].options.revision);
  const expected = historicalJob({ id: 'shared', prompt_text: 'current library' });
  current.resolve(expected); await h.flush();
  old.resolve({ ...expected, prompt_text: 'obsolete' }); await h.flush();
  assert.deepEqual(h.node('DetailModal').job, expected);
  h.update({ libraryScope: 'B' });
  assert.equal(h.node('DetailModal'), undefined, 'do not paint old-library details before the scope effect has reset state');
  await h.flush();
  assert.equal(h.node('DetailModal'), undefined);
  assert.equal(reads.length, 2, 'a previous library focus must not be replayed in another library');
});

test('gallery hides the old batch, cards and lightbox on the first render of another library', async t => {
  const row = historicalJob({ id: 'old', generation_group_id: 'group-a', result_path: 'generation-results/old/result.png' });
  const h = workspaceHarness(t, {
    generationJobs: async () => ({ jobs: [], total: 0 }),
    generationSet: async () => ({ jobs: [row], total: 1 }),
    generationJob: async () => row,
  }, { libraryScope: 'A' });
  await h.flush();
  h.node('GenerationQueueDrawer').onOpenBatch([row], 1, 'group-a'); await h.flush();
  const card = h.node('TaskGrid');
  card.onOpen(row); await h.flush();
  h.node('DetailModal').onLightbox(); await h.flush();
  assert.ok(h.node('Lightbox'));
  h.update({ libraryScope: 'B' });
  assert.equal(h.node('TaskGrid'), undefined);
  assert.equal(h.node('Lightbox'), undefined);
  assert.equal(h.node('div', p => p.className === 'pg-batch-scope'), undefined);
  card.onMessage('old copy failure'); await h.flush();
  assert.equal(h.node('div', p => p.role === 'alert'), undefined);
});

test('switching libraries keeps the live InputBar draft when an old confirmed receipt would clear it', async t => {
  const pending = deferred(), posts = [];
  const h = workspaceHarness(t, { generationJobs: async () => ({ jobs: [], total: 0 }) },
    { libraryScope: 'A', preferences: { clearInputAfterSubmit: true } });
  await h.flush();
  const bar = inputHarness(t, h.node('InputBar'), {
    createGenerationJob: payload => { posts.push(payload); return pending.promise; },
  });
  await bar.flush();
  bar.find('textarea', '画廊提示词').onChange({ target: { value: originalPrompt } }); await bar.flush();
  bar.find('button', '生成图片').onClick(); await bar.flush();
  assert.equal(posts.length, 1);
  h.update({ libraryScope: 'B' }); await h.flush();
  bar.update(h.node('InputBar')); await bar.flush();
  pending.resolve(historicalJob({ id: 'from-A', status: 'queued' })); await bar.flush(); await h.flush();
  assert.equal(bar.find('textarea', '画廊提示词').value, originalPrompt);
  assert.equal(h.node('TaskGrid'), undefined);
  assert.equal(posts.length, 1);
});

test('an old cleanup receipt cannot unlock another library’s batch and allow duplicate dispatch', async t => {
  const old = deferred(), latest = deferred(), calls = [];
  let scope = 'A';
  const job = historicalJob({ id: 'same-id', result_path: 'generation-results/sample.png' });
  const h = workspaceHarness(t, {
    generationJobs: async () => ({ jobs: [job], total: 1 }),
    discardGenerationJob: async id => { calls.push([scope, id]); return scope === 'A' ? old.promise : latest.promise; },
  }, { libraryScope: scope }, { window: { confirm: () => true } });
  const button = () => h.node('button', p => p.className === 'pg-cleanup-action');
  for (const libraryScope of ['A', 'B']) {
    scope = libraryScope; h.update({ libraryScope }); await h.flush();
    h.node('TaskGrid').onSelection(new Set([job.id])); await h.flush();
    const click = button().onClick;
    click(); click(); await h.flush();
    assert.equal(button().disabled, true);
  }
  old.resolve(); await h.flush();
  assert.equal(button().disabled, true);
  assert.deepEqual([...h.node('TaskGrid').selected], [job.id]);
  latest.reject(Error('B still referenced')); await h.flush();
  assert.match(h.node('div', p => p.role === 'alert').children[0].props.children, /B still referenced/);
  assert.deepEqual(calls, [['A', job.id], ['B', job.id]]);
});

test('an old queue batch refreshes outside the global page and uses its current original for download and cleanup', async t => {
  const newer = historicalJob({ id: 'newer-global-job' });
  let old = historicalJob({ id: 'old-slot', status: 'running', generation_group_id: 'old-batch', generation_group_index: 1, generation_group_size: 3 });
  const calls = { sets: [], fetches: [], discarded: [], archives: [], clicks: 0, changed: 0, revoked: [] };
  const bytes = Uint8Array.from([0, 12, 255, 24]);
  const anchor = { click() { calls.clicks++; } };
  const harness = workspaceHarness(t, {
    generationJobs: async () => ({ jobs: [newer], total: 1 }),
    generationSet: async id => { calls.sets.push(id); return { jobs: [{ ...old }], total: 3 }; },
    discardGenerationJob: async id => { calls.discarded.push(id); old = { ...old, status: 'discarded', result_path: undefined }; },
  }, { onQueueChanged: () => calls.changed++ }, {
    fetch: async url => { calls.fetches.push(url); return new Response(bytes); },
    document: { createElement: tag => { assert.equal(tag, 'a'); return anchor; } },
    window: { confirm: () => true },
    URL: { createObjectURL: blob => { assert.equal(blob.type, 'application/zip'); calls.archives.push(blob); return 'blob:isolated-download'; }, revokeObjectURL: url => calls.revoked.push(url) },
    setTimeout: (callback, delay) => { assert.equal(delay, 60000); callback(); return 0; },
  });
  await harness.flush();
  harness.node('GenerationQueueDrawer').onOpenBatch([old], 3, 'old-batch'); await harness.flush();
  assert.deepEqual(harness.node('TaskGrid').jobs.map(job => [job.id, job.status]), [['old-slot', 'running']]);
  assert.deepEqual(calls.sets, ['old-batch']);

  old = { ...old, status: 'succeeded', result_path: 'generation-results/old-original.webp' };
  harness.node('button', props => props['aria-label'] === '刷新生成历史').onClick(); await harness.flush();
  assert.deepEqual(harness.node('TaskGrid').jobs.map(job => [job.id, job.status]), [['old-slot', 'succeeded']]);
  harness.node('TaskGrid').onSelection(new Set(['old-slot'])); await harness.flush();
  harness.node('button', props => Array.isArray(props.children) && props.children.includes('打包原图')).onClick(); await harness.flush();
  assert.deepEqual(calls.fetches, ['/media/generation-results/old-original.webp']);
  assert.equal(calls.archives.length, 1);
  const archive = new Uint8Array(await calls.archives[0].arrayBuffer());
  assert.equal(new DataView(archive.buffer).getUint16(8, true), 0, 'store without compression');
  assert.equal(new DataView(archive.buffer).getUint16(6, true) & 8, 0, 'stream readers require the stored size up front');
  assert.deepEqual(unzipSync(archive), { 'old-slot.webp': bytes });
  assert.equal(calls.clicks, 1); assert.equal(anchor.download, 'generation-results.zip');
  assert.deepEqual(calls.revoked, ['blob:isolated-download']);

  harness.node('button', props => Array.isArray(props.children) && props.children.includes('清理图片')).onClick(); await harness.flush();
  assert.deepEqual(calls.discarded, ['old-slot']);
  assert.equal(harness.node('TaskGrid'), undefined);
  assert.equal(harness.node('div', props => props['aria-label'] === '批量操作')['aria-hidden'], true); assert.equal(calls.changed, 1);
  assert.equal(harness.node('p', props => props.role === 'alert'), undefined);
  assert.deepEqual(calls.sets, ['old-batch', 'old-batch', 'old-batch']);
  harness.node('button', props => props.children === '返回全部历史').onClick(); await harness.flush();
  assert.deepEqual(harness.node('TaskGrid').jobs.map(job => job.id), ['newer-global-job']);
});

for (const cancel of [false, true]) test('packaging original files in order, cancel during ZIP: ' + cancel, async t => {
  const files = {'one.png':new Uint8Array([1,0,2]), 'two.webp':new Uint8Array([7,8])};
  const jobs = Object.keys(files).map(name => historicalJob({id:name.split('.')[0], result_path:name}));
  let worker, archive, terminated = 0, clicks = 0;
  const h = workspaceHarness(t, {
    generationJobs: async () => ({jobs, total:jobs.length}),
  }, {}, {
    fetch: async url => new Response(files[url.slice('/media/'.length)]),
    worker: class extends OriginalZipWorker {
      postMessage(...args) { worker = this; this.finish = () => super.postMessage(...args); }
      terminate() { terminated++; }
    },
    URL: {createObjectURL(blob) { archive = blob; return 'blob:test'; }, revokeObjectURL() {}},
    document: {createElement: () => ({click() { clicks++; }})},
    setTimeout: fn => fn(),
  });
  await h.flush();
  h.node('TaskGrid').onSelection(new Set(['one','two'])); await h.flush();
  h.node('button', p => p.children?.includes?.('打包原图')).onClick(); await h.flush();
  assert.ok(worker);
  if (cancel) h.node('button', p => p.children === '取消选择').onClick();
  worker.finish(); await h.flush();
  assert.equal(terminated, 1);
  assert.equal(clicks, cancel ? 0 : 1);
  if (cancel) return assert.equal(archive, undefined);
  const packed = new Uint8Array(await archive.arrayBuffer());
  assert.deepEqual(Object.keys(unzipSync(packed)), Object.keys(files));
  assert.deepEqual(unzipSync(packed), files);
});

test('reopening the same batch focuses its results each time, while refresh does not steal focus', async t => {
  const job = historicalJob({ id: 'old-job', generation_group_id: 'old-batch' });
  let focusCount = 0;
  const harness = workspaceHarness(t, {
    generationJobs: async () => ({ jobs: [], total: 0 }),
    generationSet: async () => ({ jobs: [job], total: 1 }),
  });
  await harness.flush();
  harness.node('div', props => props.className === 'pg-gallery-results').ref.current = {
    scrollTo() {}, focus() { focusCount++; },
  };
  harness.node('GenerationQueueDrawer').onOpenBatch([job], 1, 'old-batch'); await harness.flush();
  assert.equal(focusCount, 1);
  harness.node('button', props => props['aria-label'] === '刷新生成历史').onClick(); await harness.flush();
  assert.equal(focusCount, 1);
  harness.node('GenerationQueueDrawer').onOpenBatch([job], 1, 'old-batch'); await harness.flush();
  assert.equal(focusCount, 2);
});

test('creating a task from an old batch returns to all history so the new task is visible', async t => {
  const old = historicalJob({ id: 'old-job', generation_group_id: 'old-batch' });
  const created = historicalJob({ id: 'new-job', status: 'queued' });
  let rows = [old];
  const harness = workspaceHarness(t, {
    generationJobs: async () => ({ jobs: rows, total: rows.length }),
    generationSet: async () => ({ jobs: [old], total: 1 }),
  });
  await harness.flush();
  harness.node('GenerationQueueDrawer').onOpenBatch([old], 1, 'old-batch'); await harness.flush();
  harness.node('TaskGrid').onSelection(new Set([old.id])); await harness.flush();
  rows = [created, old];
  harness.node('InputBar').onCreated(); await harness.flush();
  assert.deepEqual(harness.node('TaskGrid').jobs.map(job => job.id), ['new-job', 'old-job']);
  assert.equal(harness.node('TaskGrid').selected.size, 0);
  assert.equal(harness.node('button', props => props.children === '返回全部历史'), undefined);
});

for (const provider of ['openai_codex_oauth_native', 'xai_grok_oauth']) test(`actual switch from compatible auto4k to ${provider} shows and sends its own ratio controls`, async t => {
  const original = historicalJob({ parameters: { ...historicalJob().parameters, size_mode: 'auto4k', requested_aspect_ratio: '9:16' } });
  const harness = inputHarness(t, { command: { id: 51, job: original } }, {
    generationProviders: async () => [
      { provider: 'openai_compatible', display_name: 'Compatible', max_input_images: 4, can_generate: true },
      { provider, display_name: 'Other provider', authenticated: true, max_input_images: 4, can_generate: true, default_image_model: 'other-image-model' },
    ],
  });
  await harness.flush();
  assert.ok(children(harness.tree).some(node => node.props?.['aria-label'] === '4K 自动比例'));
  harness.find('button', 'Original API').onClick(); await harness.flush();
  const other = children(harness.tree).find(node => node.type === 'button' && Array.isArray(node.props.children) && node.props.children[0] === 'Other provider');
  assert.ok(other); other.props.onClick(); await harness.flush();
  assert.equal(children(harness.tree).some(node => node.props?.['aria-label'] === '4K 自动比例'), false);
  assert.equal(children(harness.tree).some(node => node.props?.className === 'pg-note' && String(node.props.children).includes('请求 ')), false);
  harness.find('button', '9:16').onClick(); await harness.flush();
  harness.find('select', '宽高比').onChange({ target: { value: '3:4' } });
  if (provider === 'xai_grok_oauth') harness.find('select', 'Grok 分辨率').onChange({ target: { value: '2k' } });
  await harness.flush(); harness.find('button', '生成图片').onClick(); await harness.flush();
  assert.equal(harness.state.posts.length, 1);
  const payload = harness.state.posts[0];
  assert.equal(payload.provider, provider);
  assert.equal(payload.model, 'other-image-model');
  assert.equal(payload.parameters.requested_aspect_ratio, '3:4');
  assert.equal(payload.parameters.size, undefined);
  assert.equal(payload.parameters.size_mode, undefined);
  if (provider === 'xai_grok_oauth') assert.equal(payload.parameters.resolution, '2k');
});

const pickerSource = await readFile(new URL('../frontend/src/components/gallery/ReferencePicker.tsx', import.meta.url), 'utf8');
const pickerJs = ts.transpileModule(pickerSource, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX } }).outputText;
const pickerHookJs = ts.transpileModule(await readFile(new URL('../frontend/src/hooks/useReferencePicker.ts', import.meta.url), 'utf8'), {compilerOptions: {module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022}}).outputText;
const libraryCard = id => ({id, label: id, image_id: id + '-image', preview_path: 'thumbs/' + id + '.png', result_path: null});
function pickerHarness(t, api) {
  const slots = [], effects = [], timers = new Map(); let cursor = 0, dirty = false, tree, timerId = 0;
  const selected = []; let closed = 0;
  const hooks = {
    useState(initial) { const i = cursor++; if (!(i in slots)) slots[i] = typeof initial === 'function' ? initial() : initial; return [slots[i], value => { slots[i] = typeof value === 'function' ? value(slots[i]) : value; dirty = true; }]; },
    useRef(initial) { const i = cursor++; if (!(i in slots)) slots[i] = { current: initial }; return slots[i]; },
    useEffect(effect, deps) { const i = cursor++, old = slots[i]; if (!old || !deps || deps.some((value, index) => !Object.is(value, old.deps[index]))) { effects.push(() => { old?.cleanup?.(); slots[i].cleanup = effect(); }); slots[i] = { deps, cleanup: undefined }; } },
  };
  const jsx = (type, props) => ({ type, props });
  const deps = { react: hooks, 'react/jsx-runtime': { jsx, jsxs: jsx, Fragment: 'fragment' }, '../../api/client': { api, mediaUrl: path => `/media/${path}` }, '../../hooks/useModalFocus': { useModalFocus: () => ({ containerRef: {}, handleModalKeyDown() {} }) } };
  deps['../../hooks/useReferencePicker'] = {};
  new Function('exports', 'require', 'setTimeout', 'clearTimeout', pickerHookJs)(deps['../../hooks/useReferencePicker'],
    name => name === '../api/client' ? {api} : deps[name],
    callback => { timers.set(++timerId, callback); return timerId; }, id => timers.delete(id));
  const module = { exports: {} };
  new Function('require', 'module', 'exports', pickerJs)(name => { assert.ok(name in deps, `unmocked picker dependency: ${name}`); return deps[name]; }, module, module.exports);
  const render = () => { dirty = false; cursor = 0; tree = module.exports.default({ onSelect: value => selected.push(value), onClose: () => closed++ }); effects.splice(0).forEach(effect => effect()); };
  const flush = async () => { for (let i = 0; i < 20; i++) {
    if (dirty) render();
    const callbacks = [...timers.values()]; timers.clear(); callbacks.forEach(callback => callback());
    await Promise.resolve();
  } if (dirty) render(); };
  render(); t.after(() => slots.forEach(slot => slot?.cleanup?.()));
  const button = label => { const node = children(tree).find(node => node.type === 'button' && (node.props.children === label || children(node).some(child => child.type === 'span' && child.props.children === label))); assert.ok(node, `picker button ${label}`); return node.props; };
  return { flush, button, selected, get tree() { return tree; }, get closed() { return closed; } };
}

test('actual reference picker ignores out-of-order details and responses after tab switch or close', async t => {
  const first = deferred(), second = deferred(), switched = deferred(), closing = deferred(); let count = 0;
  const item = id => ({ id, title: id, images: [{ id: `${id}-image`, original_path: `originals/${id}.png`, role: 'reference_image' }] });
  const harness = pickerHarness(t, {
    referenceImages: async ({source}) => source === 'library' ? {items: [libraryCard('A'), libraryCard('B')], total: 2} : {items: [], total: 0},
    item: () => [first, second, switched, closing][count++].promise,
  });
  await harness.flush(); harness.button('A').onClick(); harness.button('B').onClick();
  second.resolve(item('B')); await harness.flush(); first.resolve(item('A')); await harness.flush();
  assert.deepEqual(children(harness.tree).filter(node => node.type === 'img').map(node => node.props.alt), ['B']);
  harness.button('返回参考列表').onClick(); await harness.flush(); harness.button('A').onClick();
  harness.button('画廊').onClick(); await harness.flush(); switched.resolve(item('A')); await harness.flush();
  harness.button('Library').onClick(); await harness.flush();
  assert.equal(children(harness.tree).some(node => node.type === 'button' && node.props.children === '返回参考列表'), false);
  harness.button('A').onClick(); harness.button('关闭').onClick(); closing.reject(Error('late closed lookup')); await harness.flush();
  assert.equal(harness.closed, 1);
  assert.equal(children(harness.tree).some(node => node.props?.role === 'alert'), false);
  assert.equal(harness.selected.length, 0);
});

test('actual reference picker serializes repeated load-more clicks and appends one page', async t => {
  const page = deferred(), calls = [];
  const harness = pickerHarness(t, { referenceImages: async options => { calls.push(options); return options.offset ? page.promise : {items: [libraryCard('A')], total: 2}; } });
  await harness.flush(); const more = harness.button('加载更多参考').onClick; more(); more(); await harness.flush();
  assert.equal(calls.length, 2); assert.equal(calls[1].offset, 1);
  assert.equal(harness.button('加载更多参考').disabled, true);
  page.resolve({items: [libraryCard('B')], total: 2}); await harness.flush();
  assert.equal(children(harness.tree).filter(node => node.type === 'span' && node.props.children === 'B').length, 1);
  assert.equal(children(harness.tree).some(node => node.type === 'button' && node.props.children === '加载更多参考'), false);
});


test('reference picker requests only the active source and uses the original result even when the search match is outside the label', async t => {
  const calls = [], stalePage = deferred(), staleSearch = deferred();
  const card = {id: 'job-71', image_id: null, label: '摘要', preview_path: 'small.webp', result_path: 'generated/full.png'};
  const h = pickerHarness(t, {referenceImages: async options => {
    calls.push(options);
    if (options.offset) return stalePage.promise;
    if (options.source === 'library') return {items: Array.from({length: 60}, (_, i) => libraryCard('lib-' + i)), total: 100};
    if (!options.q) return staleSearch.promise;
    return {items: [card], total: 1};
  }});
  await h.flush();
  assert.deepEqual(calls, [{source: 'library', q: '', offset: 0, limit: 60}]);
  h.button('加载更多参考').onClick(); await h.flush();
  h.button('画廊').onClick(); await h.flush();
  const search = children(h.tree).find(node => node.props?.['aria-label'] === '搜索参考图').props;
  search.onChange({target: {value: '全文 & 搜索'}}); await h.flush();
  assert.deepEqual(calls.slice(1), [
    {source: 'library', q: '', offset: 60, limit: 60},
    {source: 'gallery', q: '', offset: 0, limit: 60},
    {source: 'gallery', q: '全文 & 搜索', offset: 0, limit: 60},
  ]);
  stalePage.resolve({items: [libraryCard('obsolete')], total: 100});
  staleSearch.reject(Error('old search failed')); await h.flush();
  assert.deepEqual(children(h.tree).filter(node => node.type === 'img').map(node => node.props.src), ['/media/small.webp']);
  assert.equal(children(h.tree).some(node => node.props?.role === 'alert'), false);
  h.button('摘要').onClick();
  assert.deepEqual(h.selected, [{id: 'result-job-71', name: 'job-71', source: 'generated_result',
    resultPath: 'generated/full.png', previewUrl: '/media/generated/full.png'}]);
  assert.equal(h.closed, 1);
});

test('reference picker keeps loaded cards after a page failure, retries the same offset and opens the exact Library image', async t => {
  const offsets = [], opened = [];
  const h = pickerHarness(t, {
    referenceImages: async ({offset}) => {
      offsets.push(offset);
      if (offsets.length === 2) throw Error('page unavailable');
      return offset ? {items: [libraryCard('A'), libraryCard('B')], total: 3} : {items: [libraryCard('A')], total: 3};
    },
    item: async id => {
      opened.push(id);
      return {id, title: 'title B', images: [
        {id: 'B-image', role: 'result_image', original_path: 'first.png'},
        {id: 'second', role: 'reference_image', original_path: 'second.png', preview_path: 'second.webp'},
      ]};
    },
  });
  await h.flush(); h.button('加载更多参考').onClick(); await h.flush();
  assert.ok(h.button('A'));
  assert.match(children(h.tree).find(node => node.props?.role === 'alert').props.children, /page unavailable/);
  h.button('加载更多参考').onClick(); await h.flush();
  assert.deepEqual(offsets, [0, 1, 1]);
  assert.equal(children(h.tree).some(node => node.props?.role === 'alert'), false);
  assert.deepEqual(children(h.tree).filter(node => node.type === 'span').map(node => node.props.children), ['A', 'B']);
  assert.equal(children(h.tree).some(node => node.props?.children === '加载更多参考'), false);
  h.button('B').onClick(); await h.flush();
  assert.deepEqual(opened, ['B']);
  h.button('参考图').onClick();
  assert.deepEqual(h.selected, [{id: 'library-second', name: 'title B', source: 'library', imageId: 'second',
    sourceItemId: 'B', previewUrl: '/media/second.webp', role: 'reference_image'}]);
});

test('reference picker client encodes search and pagination and never uses the live API in demo mode', async () => {
  const calls = [];
  const client = demo => {
    const exports = {};
    const demoFetch = async url => {
      calls.push(url);
      return Response.json([{id: 'none', title: '无图', tags: [], prompts: []},
        {id: 'one', title: '示例', tags: [], prompts: [{text: 'needle'}], first_image: {id: 'img', thumb_path: 'thumb.webp', original_path: 'full.png'}}]);
    };
    new Function('exports', 'require', 'fetch', 'testEnv', clientCode)(exports,
      name => name === './readJson' ? {readJson: async url => {calls.push(url); return {items: []}; }} : {},
      demoFetch, {VITE_DEMO_MODE: String(demo), BASE_URL: '/sandbox/'});
    return exports.api;
  };
  const query = {source: 'gallery', q: 'A&B + 风景', limit: 60, offset: 120};
  await client(false).referenceImages(query);
  const url = new URL(calls.shift(), 'http://localhost');
  assert.equal(url.pathname, '/api/reference-images');
  assert.deepEqual(Object.fromEntries(url.searchParams), {...query, limit: '60', offset: '120'});
  const demo = client(true);
  assert.deepEqual(await demo.referenceImages(query), {items: [], total: 0, limit: 60, offset: 120});
  assert.deepEqual(await demo.referenceImages({source: 'library', q: 'needle', offset: 0, limit: 60}), {
    items: [{id: 'one', label: '示例', image_id: 'img', preview_path: 'thumb.webp', result_path: null}],
    total: 1, offset: 0, limit: 60,
  });
  assert.deepEqual(calls, ['/sandbox/demo-data/items.json']);
});

const syncedCatalog = (id = 'gpt-image-catalog-new') => ({models: [{id, image_generation: null}], fetched_at: '2026-10-20T10:00:00Z', checked_at: '2026-10-20T10:00:00Z', error: null});
const catalogChoices = h => children(h.tree).filter(node => node.type === 'button' && node.props['data-model-id']).map(node => node.props['data-model-id']);

test('catalog invalidation updates actual gallery choices without resetting pending selected files or draft', async t => {
  const first = deferred(), second = deferred(), cache = deferred(), reads = [];
  const h = inputHarness(t, {}, {openAICompatibleModels: id => {reads.push(id); return cache.promise;}}, {readFile: file => file.name === 'first.png' ? first.promise : second.promise});
  await h.flush();
  h.find('textarea', '画廊提示词').onChange({target: {value: '  keep original\n prompt  '}}); await h.flush();
  h.find('textarea', '画廊提示词').onPaste({preventDefault() {}, clipboardData: {files: ['first.png', 'second.png'].map(name => new File(['synthetic'], name, {type:'image/png'}))}}); await h.flush();
  h.emitCatalogChanged('original-api'); await h.flush(); cache.resolve(syncedCatalog()); await h.flush();
  h.find('button', '请求模型 gateway-original-alias').onClick(); await h.flush();
  assert.ok(catalogChoices(h).includes('gpt-image-catalog-new'));
  assert.deepEqual(reads, ['original-api']);
  assert.equal(h.find('button', '生成图片').disabled, true);
  second.resolve('data:image/png;base64,second'); await h.flush(); first.resolve('data:image/png;base64,first'); await h.flush();
  assert.equal(h.find('textarea', '画廊提示词').value, '  keep original\n prompt  ');
  assert.deepEqual(children(h.tree).filter(node => node.type === 'img').map(node => node.props.src), ['data:image/png;base64,first','data:image/png;base64,second']);
  assert.equal(h.find('button', '生成图片').disabled, false);
  assert.equal(h.state.posts.length, 0);
  h.find('button', '生成图片').onClick(); await h.flush();
  assert.equal(h.state.posts[0].model, 'gateway-original-alias');
  assert.equal(h.state.posts[0].parameters.input_images.length, 2);
});

for (const edited of [false, true]) test(`catalog update preserves historical restoration and accepted edits (${edited})`, async t => {
  const lookup = deferred();
  const item = {id:'source', prompts:[], images:[{id:'source-image',role:'reference_image',generation_provider:'openai_compatible'}]};
  const h = inputHarness(t, {command:{id:2300,item,imageId:'source-image'}}, {generationJobForImage:()=>lookup.promise, openAICompatibleModels: async()=>syncedCatalog()}); await h.flush();
  if(edited){h.find('textarea','画廊提示词').onChange({target:{value:'accepted user edit'}}); await h.flush();}
  h.emitCatalogChanged('original-api'); await h.flush();
  h.find('button','请求模型 gateway-original-alias').onClick(); await h.flush();
  assert.ok(catalogChoices(h).includes('gpt-image-catalog-new'));
  lookup.resolve(historicalJob({parameters:{...historicalJob().parameters,stream:false,partial_images:0,response_format:'auto',base_url_mode:'custom'}})); await h.flush();
  assert.equal(h.find('textarea','画廊提示词').value,edited?'accepted user edit':originalPrompt);
  assert.equal(h.find('button','生成图片').disabled,false);
  assert.equal(h.state.posts.length,0);
  if(!edited){h.find('button','生成图片').onClick();await h.flush();assert.equal(h.state.posts[0].parameters.stream,false);assert.equal(h.state.posts[0].parameters.base_url_mode,'custom');}
});

test('catalog cache reads reject older requests and responses from an earlier configuration epoch', async t => {
  const old = deferred(), newer = deferred(), connectionOld = deferred(); let calls = 0;
  const h = inputHarness(t, {}, {openAICompatibleModels:()=>[old,newer,connectionOld][calls++].promise}); await h.flush();
  h.find('button','请求模型 gateway-original-alias').onClick(); await h.flush();
  h.emitCatalogChanged('original-api'); h.emitCatalogChanged('original-api'); await h.flush();
  newer.resolve(syncedCatalog('gpt-image-newest')); await h.flush(); old.resolve(syncedCatalog('gpt-image-obsolete')); await h.flush();
  assert.ok(catalogChoices(h).includes('gpt-image-newest')); assert.ok(!catalogChoices(h).includes('gpt-image-obsolete'));
  h.emitCatalogChanged('original-api'); await h.flush(); h.update({configurationRevision:1}); await h.flush();
  connectionOld.resolve(syncedCatalog('gpt-image-old-connection')); await h.flush();
  assert.ok(!catalogChoices(h).includes('gpt-image-old-connection'));
  assert.equal(h.state.posts.length,0);
});

test('catalog failure retains successful candidates, manual model and prompt; reopening makes no catalog requests', async t => {
  let calls = 0;
  const retained = {...syncedCatalog(), error:'Models request timed out.'};
  const h = inputHarness(t, {}, {openAICompatibleModels: async()=>{calls++;return retained;}});await h.flush();
  h.find('textarea','画廊提示词').onChange({target:{value:'my draft'}});await h.flush();
  h.find('button','请求模型 gateway-original-alias').onClick();await h.flush();
  h.find('input','请求模型完整 ID').onChange({target:{value:'manual-unknown-model'}});await h.flush();
  h.emitCatalogChanged('original-api');await h.flush();
  assert.deepEqual(catalogChoices(h),['manual-unknown-model','gateway-original-alias','gpt-image-catalog-new']);
  assert.equal(h.find('textarea','画廊提示词').value,'my draft');
  h.update({active:false});await h.flush();h.update({active:true});await h.flush();
  assert.equal(calls,1);assert.equal(h.state.posts.length,0);
});


test('a catalog arriving during initial profile loading is retained when that older snapshot resolves', async t => {
  const store=deferred();
  const h=inputHarness(t,{}, {openAICompatibleProfiles:()=>store.promise,openAICompatibleModels:async()=>syncedCatalog()});await h.flush();
  h.emitCatalogChanged('original-api');await h.flush();
  store.resolve({profiles:[{id:'original-api',display_name:'Original API',configured:true,model:'gateway-original-alias'}],default_profile_id:'original-api'});await h.flush();
  h.find('button','请求模型 gateway-original-alias').onClick();await h.flush();
  assert.ok(catalogChoices(h).includes('gpt-image-catalog-new'));
  assert.equal(h.state.posts.length,0);
});

test('catalog update for another profile does not change the active candidates or unsaved input', async t => {
  const h=inputHarness(t,{}, {openAICompatibleProfiles:async()=>({profiles:[{id:'original-api',display_name:'Original API',configured:true,model:'gateway-original-alias'},{id:'other-api',display_name:'Other API',configured:true,model:'other-default'}],default_profile_id:'original-api'}),openAICompatibleModels:async()=>syncedCatalog('gpt-image-other')});await h.flush();
  h.find('textarea','画廊提示词').onChange({target:{value:'preserve me'}});await h.flush();
  h.emitCatalogChanged('other-api');await h.flush();
  h.find('button','请求模型 gateway-original-alias').onClick();await h.flush();
  assert.ok(!catalogChoices(h).includes('gpt-image-other'));
  h.find('button','Original API').onClick();await h.flush();
  children(h.tree).find(n=>n.type==='button'&&n.props.children?.[0]==='Other API').props.onClick();await h.flush();
  h.find('button','请求模型 other-default').onClick();await h.flush();
  assert.ok(catalogChoices(h).includes('gpt-image-other'));
  assert.equal(h.find('textarea','画廊提示词').value,'preserve me');assert.equal(h.state.posts.length,0);
});


for (const outcome of ['success', 'failure']) test(`submission feedback stays in the button until ${outcome} without clearing the draft early`, async t => {
  const pending = deferred(), confirmed = []; let calls = 0;
  const h = inputHarness(t, { onCreated: value => confirmed.push(value), preferences: { clearInputAfterSubmit: true } }, {
    createGenerationJob: () => { calls++; return pending.promise; },
  });
  await h.flush(); h.find('textarea', '画廊提示词').onChange({ target: { value: originalPrompt } }); await h.flush();
  const click = h.find('button', '生成图片').onClick; click(); click(); await h.flush();
  assert.equal(calls, 1);
  assert.equal(h.find('button', '生成图片')['aria-busy'], true);
  assert.equal(h.find('button', '生成图片').title, '提交中');
  assert.equal(confirmed.length, 0);
  assert.equal(h.find('textarea', '画廊提示词').value, originalPrompt);
  if (outcome === 'success') pending.resolve(historicalJob()); else pending.reject(Error('request not confirmed'));
  await h.flush(); assert.equal(h.find('button', '生成图片')['aria-busy'], false);
  assert.equal(confirmed.length, outcome === 'success' ? 1 : 0);
  assert.equal(h.find('textarea', '画廊提示词').value, outcome === 'success' ? '' : originalPrompt);
  if (outcome === 'failure') assert.equal(h.find('button', '生成图片').disabled, true);
});

test('confirmed submissions add real cards without a success toast or temporary submission row', async t => {
  historyStorage(t); const old = historicalJob({ status: 'failed' }), pending = deferred(); let reads=0;
  const h = workspaceHarness(t, { generationJobs: () => ++reads===1?Promise.resolve({ jobs: [old], total: 1 }):pending.promise }); await h.flush();
  const noTransient=()=>{
    assert.equal(children(h.tree).some(node=>node.props?.['aria-label']==='正在提交生成请求'),false);
    assert.equal(children(h.tree).some(node=>node.props?.className?.includes('pg-gallery-feedback')),false);
  };
  noTransient(); assert.equal(h.node('InputBar').onSubmissionChange,undefined);
  const created=historicalJob({id:'confirmed',status:'queued'});
  h.node('InputBar').onCreated([created]); await h.flush(); noTransient();
  assert.deepEqual(h.node('TaskGrid').jobs.map(job=>job.id),[created.id,old.id]);
  pending.resolve({jobs:[created,old],total:2}); await h.flush(); noTransient();
});

for (const authenticated of [false,true]) test(`provider chooser only offers authenticated OAuth accounts (${authenticated})`,async t=>{
  const h=inputHarness(t,{}, {generationProviders:async()=>[
    {provider:'openai_compatible',display_name:'Compatible',can_generate:true},
    {provider:'openai_codex_oauth_native',display_name:'ChatGPT account',authenticated,can_generate:authenticated},
    {provider:'xai_grok_oauth',display_name:'Grok account',authenticated,can_generate:authenticated},
  ]});
  await h.flush(); h.find('textarea','画廊提示词').onChange({target:{value:originalPrompt}}); await h.flush();
  h.find('button','Original API').onClick();await h.flush();
  const labels=children(h.tree).filter(node=>node.type==='button').map(node=>node.props.children?.[0]);
  assert.equal(labels.includes('ChatGPT account'),authenticated);
  assert.equal(labels.includes('Grok account'),authenticated);
  assert.ok(labels.includes('Original API'));
  h.find('button','管理 API 配置');
  assert.equal(h.find('textarea','画廊提示词').value,originalPrompt);
  assert.equal(h.state.posts.length,0);
});


test('All pages apply the gallery exclusion before totals and pagination while retaining other statuses', async t => {
  historyStorage(t);
  const rows = Array.from({ length: 120 }, (_, index) => historicalJob({ id: `page-${index}`, status: index % 3 === 0 ? 'discarded' : ['succeeded','accepted','failed','running','queued','cancelled'][index % 6] }));
  const requests = [];
  const h = workspaceHarness(t, { generationJobs: async params => {
    requests.push(params);
    const matching = rows.filter(job => params.statuses.split(',').includes(job.status));
    return { jobs: matching.slice(params.offset || 0, (params.offset || 0) + params.limit), total: matching.length };
  } }); await h.flush();
  assert.equal(requests[0].statuses, allGalleryStatuses);
  assert.equal(h.node('TaskGrid').jobs.length, 48);
  assert.deepEqual(h.node('button', p => p.className === 'pg-load-more').children, ['已加载 ',48,' / ',80,' · 加载更多']);
  h.node('button', p => p.className === 'pg-load-more').onClick(); await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs.map(job=>job.id), rows.filter(job=>job.status!=='discarded').map(job=>job.id));
  assert.equal(h.node('button', p => p.className === 'pg-load-more'), undefined);
  assert.equal(rows.length, 120, 'gallery filtering does not remove execution history');
});

test('confirmed image cleanup hides the card immediately and rejects pending pre-cleanup history', async t => {
  historyStorage(t);
  const ready = historicalJob({ id: 'ready-to-clear', result_path: 'generation-results/ready.png' });
  const kept = historicalJob({ id: 'library-kept', status: 'accepted', result_path: 'images/kept.png', accepted_image_id: 'kept' });
  const oldRead = deferred(), freshRead = deferred(); let reads = 0; const confirmations = [], actions = [];
  const h = workspaceHarness(t, {
    generationJobs: () => ++reads === 1 ? Promise.resolve({ jobs: [ready,kept], total: 2 }) : reads === 2 ? oldRead.promise : freshRead.promise,
    discardGenerationJob: async id => { actions.push(id); },
  }, { libraryScope: 'cleanup-library' }, { window: { confirm: message => { confirmations.push(message); return true; } } });
  await h.flush();
  h.node('button', p=>p['aria-label']==='刷新生成历史').onClick(); await h.flush();
  h.node('TaskGrid').onSelection(new Set([ready.id])); await h.flush();
  h.node('button', p=>p.className==='pg-cleanup-action').onClick(); await h.flush();
  assert.deepEqual(actions, [ready.id]);
  assert.deepEqual(h.node('TaskGrid').jobs.map(job=>job.id), [kept.id]);
  assert.match(confirmations[0], /历史中.*不会删除记录/);
  assert.equal(history.readGalleryHistory('cleanup-library',''), undefined, 'old cache cannot resurrect the cleaned image');
  oldRead.resolve({ jobs: [ready,kept], total: 2 }); await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs.map(job=>job.id), [kept.id]);
  freshRead.resolve({ jobs: [kept], total: 1 }); await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs.map(job=>job.id), [kept.id]);
  assert.equal(h.node('TaskGrid').selected.size, 0);
  assert.deepEqual(history.readGalleryHistory('cleanup-library','').jobs.map(job=>job.id), [kept.id]);
});

test('opening a mixed historical batch hides cleared cards without renumbering original slots', async t => {
  const batch = [0,1,2].map(index=>historicalJob({ id:`slot-${index}`,status:index===1?'discarded':'failed',generation_group_id:'mixed',generation_group_index:index,generation_group_size:3 }));
  const h = workspaceHarness(t, { generationJobs: async()=>({jobs:[],total:0}),generationSet: async()=>({jobs:batch,total:3}) }); await h.flush();
  h.node('GenerationQueueDrawer').onOpenBatch(batch,3,'mixed'); await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs.map(job=>[job.id,job.generation_group_index]), [['slot-0',0],['slot-2',2]]);
  assert.deepEqual(h.node('div',p=>p.className==='pg-batch-scope').children[0].props.children,['生成批次 · 显示 ',2,' 项 / 原批次 ',3,' 项']);
  assert.equal(batch[1].status,'discarded');
});


test('confirmed cleanup from execution history hides its gallery card even when the following read fails', async t => {
  historyStorage(t);
  const ready = historicalJob({id:'queue-cleanup',result_path:'generation-results/queue.png'}), kept=historicalJob({id:'retained'});
  let reads=0;
  const pending=deferred();
  const h=workspaceHarness(t,{generationJobs:()=>++reads===1?Promise.resolve({jobs:[ready,kept],total:2}):pending.promise});await h.flush();
  h.node('TaskGrid').onSelection(new Set([ready.id,kept.id]));await h.flush();
  h.node('GenerationQueueDrawer').onChanged({...ready,status:'discarded',result_path:null});await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs.map(job=>job.id),[kept.id]);
  assert.deepEqual([...h.node('TaskGrid').selected],[kept.id]);
  pending.reject(Error('history temporarily unavailable'));await h.flush();
  assert.deepEqual(h.node('TaskGrid').jobs.map(job=>job.id),[kept.id]);
  assert.equal(h.node('button',p=>p.className==='pg-load-more'),undefined);
  assert.match(h.node('div',p=>p.role==='alert').children[0].props.children,/temporarily unavailable/);
});

const appSourceForLibraryChanges = await readFile(new URL('../frontend/src/App.tsx', import.meta.url), 'utf8');
const appAstForLibraryChanges = ts.createSourceFile('App.tsx', appSourceForLibraryChanges, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
const libraryMutationCallbacks = new Map();
function findLibraryMutationCallbacks(node) {
  if (ts.isVariableDeclaration(node) && ts.isIdentifier(node.name) && ['savedLibraryAssets', 'deleted', 'refreshAfterBatch'].includes(node.name.text) && node.initializer) {
    libraryMutationCallbacks.set(node.name.text, node.initializer.getText(appAstForLibraryChanges));
  }
  ts.forEachChild(node, findLibraryMutationCallbacks);
}
findLibraryMutationCallbacks(appAstForLibraryChanges);
for (const mutation of ['savedLibraryAssets', 'deleted', 'refreshAfterBatch']) test(`Library ${mutation} production callback invalidates accepted gallery snapshots and permits recollection`, async t => {
  historyStorage(t);
  let removed = false, revision = 0;
  const row = historicalJob({ status: 'accepted', accepted_image_id: 'library-image', result_path: 'generation-results/result.png' });
  const reads = [];
  const h = workspaceHarness(t, { generationJobs: async (params, options) => {
    reads.push(options);
    return { jobs: [{ ...row, ...(removed ? { status: 'succeeded', accepted_image_id: null } : {}) }], total: 1 };
  } }, { libraryScope: 'synthetic-library' });
  await h.flush();
  assert.equal(h.node('TaskGrid').jobs[0].accepted_image_id, 'library-image');
  const dependencies = {
    saved() {}, refreshClusters() {}, refreshLibraryTotal() {}, refreshTags() {}, setItemsReloadKey() {},
    setDetailId() {}, setEditing() {}, setFocusedGenerationJobId() {}, exitSelectionMode() {},
    setGenerationQueueRefreshKey: update => { revision = update(revision); },
  };
  const callback = new Function(...Object.keys(dependencies), `return (${libraryMutationCallbacks.get(mutation)});`)(...Object.values(dependencies));
  removed = true; callback(); h.update({ refreshKey: revision }); await h.flush();
  assert.equal(revision, 1);
  assert.equal(reads.at(-1).fresh, true);
  assert.equal(h.node('TaskGrid').jobs[0].status, 'succeeded');
  assert.equal(h.node('TaskGrid').jobs[0].accepted_image_id, null);
  assert.equal(h.node('TaskGrid').jobs[0].result_path, row.result_path);
});

test('gallery passes opt-in naming through collection to the application and closes the result detail', async t => {
  historyStorage(t);
  const row = historicalJob({ result_path: 'generation-results/result.png' }), accepted = [];
  const h = workspaceHarness(t, { generationJobs: async () => ({ jobs: [row], total: 1 }), generationJob: async () => row }, { onAccepted: (...args) => accepted.push(args) });
  await h.flush(); h.node('TaskGrid').onOpen(row); await h.flush();
  h.node('DetailModal').onAccepted('new-library-item', true); await h.flush();
  assert.deepEqual(accepted, [['new-library-item', true]]);
  assert.equal(h.node('DetailModal'), undefined);
});

for (const delayed of [false, true]) test('off-page version reopened during collection, pending read: ' + delayed, async t => {
  const a = historicalJob({ id: 'a' }), b = historicalJob({ id: 'b' });
  const saved = {...a, status:'accepted', accepted_image_id:'saved'};
  const pending = deferred();
  let reads = 0;
  const h = workspaceHarness(t, {
    generationJobs: async () => ({jobs:[b], total:1}),
    generationJob: async (id, options) => {
      if (id === b.id) return b;
      reads++;
      if (options.fresh) return saved;
      if (reads === 1) return a;
      return delayed ? pending.promise : a;
    },
  });
  async function openA() {
    h.node('TaskGrid').onOpen(b); await h.flush();
    h.node('DetailModal').onVersion(a.id); await h.flush();
  }
  await h.flush(); await openA();
  const old = h.node('DetailModal');
  old.onClose(); await h.flush(); await openA();
  old.onChange({...saved, parameters:{}});
  old.onAccepted('saved-item', false);
  await h.flush();
  pending.resolve(a); await h.flush();
  assert.deepEqual(h.node('DetailModal').job, saved);
  assert.equal(reads, delayed ? 3 : 2, 'only a stale GET needs a fresh read');
});

for (const action of ['pending', 'other', 'reopen', 'leave', 'switch library']) {
  test('late collection does not take over a newer Gallery visit: ' + action, async t => {
    historyStorage(t);
    const a = historicalJob({ id: 'a' }), b = historicalJob({ id: 'b' });
    const accepted = [], pending = deferred();
    let reads = 0;
    const h = workspaceHarness(t, {
      generationJobs: async () => { reads++; return { jobs: [a, b], total: 2 }; },
      generationJob: async id => id === 'a' ? a : action === 'pending' ? pending.promise : b,
    }, { libraryScope: 'one', onAccepted: (...args) => accepted.push(args) });
    await h.flush();
    h.node('TaskGrid').onOpen(a); await h.flush();
    const old = h.node('DetailModal');
    old.onClose(); await h.flush();
    if (action === 'leave') h.update({active: false});
    else if (action === 'switch library') h.update({libraryScope: 'two'});
    else h.node('TaskGrid').onOpen(action === 'reopen' ? a : b);
    await h.flush();
    const before = reads;
    old.onChange();
    old.onAccepted('saved-a', true);
    pending.resolve(b); await h.flush();
    assert.deepEqual(accepted, action === 'switch library' ? [] : [['saved-a', true, 'background']]);
    if (action !== 'leave' && action !== 'switch library') {
      assert.ok(reads > before, 'the current page still refreshes after a save');
      assert.equal(h.node('DetailModal')?.job.id, action === 'reopen' ? 'a' : 'b');
    }
  });
}
