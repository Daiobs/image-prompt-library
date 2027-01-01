import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import ts from 'typescript';
import { localRecoveryDependencies } from './helpers/local-result-recovery.mjs';

async function compile(path) {
  return ts.transpileModule(await readFile(new URL(path, import.meta.url), 'utf8'), { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX } }).outputText;
}
function evaluate(js, dependencies, globals = {}) {
  const module = { exports: {} };
  new Function('require', 'module', 'exports', ...Object.keys(globals), js)(name => {
    if (name in localRecoveryDependencies) return localRecoveryDependencies[name]; assert.ok(name in dependencies, `unmocked dependency: ${name}`); return dependencies[name];
  }, module, module.exports, ...Object.values(globals));
  return module.exports;
}
const utilityCache = new Map();
async function utility(path) {
  const url = new URL(path, import.meta.url), key = url.href;
  if (utilityCache.has(key)) return utilityCache.get(key);
  const js = await compile(key), dependencies = {};
  for (const [, name] of js.matchAll(/require\("([^"]+)"\)/g)) dependencies[name] = await utility(new URL(`${name}.ts`, url).href);
  const result = evaluate(js, dependencies); utilityCache.set(key, result); return result;
}
const bridge = await utility('../frontend/src/utils/agentGalleryBridge.ts');
const recipe = await utility('../frontend/src/utils/galleryRecipe.ts');
const compatible = await utility('../frontend/src/utils/compatibleRecipe.ts');
const references = await utility('../frontend/src/utils/recipeInputs.ts');
const preferences = await utility('../frontend/src/utils/generationPreferences.ts');
const profileSettings = await utility('../frontend/src/utils/profileSettings.ts');
const templates = await utility('../frontend/src/utils/promptTemplateVariables.ts');
const components = Object.fromEntries(await Promise.all(['InputBar', 'GalleryWorkspace', 'TaskGrid', 'DetailModal'].map(async name => [name, await compile(`../frontend/src/components/gallery/${name}.tsx`)])));
const descendants = node => !node || typeof node !== 'object' ? [] : [node, ...[node.props?.children].flat(Infinity).flatMap(descendants)];
const text = node => typeof node === 'string' ? node : Array.isArray(node) ? node.map(text).join('') : node && typeof node === 'object' ? text(node.props?.children) : '';
const job = extra => ({ id: 'result-1', provider: 'openai_compatible', status: 'succeeded', model: 'image-model', prompt_text: 'original prompt', result_path: 'generation-results/result-1/image.png', created_at: '2026-01-01T00:00:00Z', parameters: { compatible_profile_id: 'images', size: '1536x1024', quality: 'high', background: 'auto', output_format: 'png' }, ...extra });

function harness(t, name, props = {}, options = {}) {
  const slots = [], effects = [], reports = [], calls = [], timers = new Map(), storage = new Map();
  let cursor = 0, dirty = false, tree, timer = 0;
  const memo = (fn, deps) => { const i = cursor++, old = slots[i]; if (!old || deps.some((value, index) => !Object.is(value, old.deps[index]))) slots[i] = { deps, value: fn() }; return slots[i].value; };
  const hooks = {
    useState(initial) { const i = cursor++; if (!(i in slots)) slots[i] = typeof initial === 'function' ? initial() : initial; return [slots[i], value => { slots[i] = typeof value === 'function' ? value(slots[i]) : value; dirty = true; }]; },
    useRef(initial) { const i = cursor++; if (!(i in slots)) slots[i] = { current: initial }; return slots[i]; },
    useEffect(effect, deps) { const i = cursor++, old = slots[i]; if (!old || !deps || deps.some((value, index) => !Object.is(value, old.deps[index]))) { effects.push(() => { old?.cleanup?.(); slots[i].cleanup = effect(); }); slots[i] = { deps }; } },
    useMemo: memo, useCallback: (fn, deps) => memo(() => fn, deps),
  };
  const jsx = (type, props) => ({ type, props });
  const globals = {
    localStorage: { getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value), removeItem: key => storage.delete(key) },
    window: new EventTarget(), document: { visibilityState: 'visible' },
    setTimeout: fn => { timers.set(++timer, fn); return timer; }, clearTimeout: id => timers.delete(id), setInterval: () => 0, clearInterval() {},
    Image: class { naturalWidth = 1200; naturalHeight = 800; async decode() { await options.decode?.(); } },
  };
  globals.window.localStorage = globals.localStorage;
  globals.window.setTimeout = globals.setTimeout; globals.window.clearTimeout = globals.clearTimeout;
  const api = {
    pendingGeneration: () => undefined,
    generationProviders: async () => [{ provider: 'openai_compatible', can_generate: true, max_input_images: 4 }],
    openAICompatibleProfiles: async () => ({ profiles: [{ id: 'images', model: 'image-model', configured: true, display_name: 'Images' }], default_profile_id: 'images' }),
    generationJobs: async () => ({ jobs: options.jobs || [], total: options.jobs?.length || 0 }),
    generationJob: async id => { calls.push(['read', id]); return options.jobs?.find(row => row.id === id) || job({ id }); },
    ...options.api,
  };
  const dependencies = {
    react: hooks, 'react/jsx-runtime': { jsx, jsxs: jsx, Fragment: 'fragment' }, 'lucide-react': new Proxy({}, { get: (_, key) => key }),
    '../../api/client': { api, mediaUrl: path => `/media/${path}` }, '../../utils/agentGalleryBridge': bridge,
    '../../utils/galleryRecipe': recipe, '../../utils/compatibleRecipe': compatible,
    '../../utils/recipeInputs': references, '../../utils/generationPreferences': preferences,
    '../../utils/profileSettings': profileSettings, '../../utils/promptTemplateVariables': templates,
    '../../utils/localPreferences': { readLocalPreferences: () => currentProps.preferences },
    '../../utils/galleryDraft': { readGalleryDraft: async () => options.draft, saveGalleryDraft: async value => { options.onSavedDraft?.(structuredClone(value)); } },
    '../../utils/clipboard': { copyTextToClipboard: async () => true }, '../../utils/imageClipboard': { copyFinalImageToClipboard: async () => { throw Error('Unexpected image copy in this harness'); } },
    '../../utils/galleryCardMeta': { galleryImageDimensions: () => undefined, galleryTaskElapsed: () => undefined },
    '../../utils/playground/virtualGrid': { getIndexesInRect: () => [] },
    '../../utils/playground/useVirtualGrid': { useVirtualGrid: (_, count) => ({ startIndex: 0, endIndex: count, paddingTop: 0, paddingBottom: 0, metricsRef: {} }) },
    '../../hooks/useModalFocus': { useModalFocus: () => ({ containerRef: {}, handleModalKeyDown() {} }) },
    '../../utils/galleryHistory': { readGalleryFilter: () => '', saveGalleryFilter() {}, galleryFilterStatuses: () => '', readGalleryHistory: () => undefined, saveGalleryHistory() {}, clearGalleryHistory() {} },
    '../../utils/generationQueueHistory': { clearGenerationQueueHistory() {} }, '../../utils/generationSiblings': { mapGenerationRetryJob: value => value },
    '../NativeImageParameters': { __esModule: true, default: 'NativeImageParameters' },
    './originalZip.worker?worker': {}, '../GenerationResultSummary': { GenerationResultSummary: 'GenerationResultSummary' },
    './LocalEdit': {__esModule:true, default:'LocalEdit'}, './EditCanvas': {EditCompare:'EditCompare'},
    '../GenerationQueueDrawer': { __esModule: true, default: 'GenerationQueueDrawer', groupGenerationQueueJobs: () => [] },
    '../ToolbarSelect': { __esModule: true, default: 'ToolbarSelect' },
  };
  for (const child of ['InputBar', 'TaskGrid', 'DetailModal', 'Lightbox', 'ReferencePicker', 'SizeDialog']) dependencies[`./${child}`] = { __esModule: true, default: child };
  for (const child of ['InputBar', 'GalleryWorkspace', 'DetailModal']) dependencies[`./${child}.css`] = {};
  // Shared utility functions read storage on the calling global scope.
  const oldStorage = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: globals.localStorage });
  const Component = evaluate(components[name], dependencies, globals).default;
  let currentProps = { active: true, t: key => key, preferences: {}, configurationRevision: 0, refreshKey: 0, onOpenSettings() {}, onCreated() {}, onQueueChanged() {}, onAccepted() {}, onClose() {}, onChange() {}, onLightbox() {}, onReuse() {}, onOpen() {}, onMessage() {}, onSelection() {}, selected: new Set(), onImageSettingsChange: value => reports.push(value), ...props };
  const render = () => { dirty = false; cursor = 0; tree = Component(currentProps); effects.splice(0).forEach(fn => fn()); };
  const flush = async () => { for (let i = 0; i < 30; i++) { if (dirty) render(); await Promise.resolve(); } if (dirty) render(); };
  render();
  t.after(() => { slots.forEach(slot => slot?.cleanup?.()); if (oldStorage) Object.defineProperty(globalThis, 'localStorage', oldStorage); else delete globalThis.localStorage; });
  return { reports, calls, flush, async flushTimers() { const pending = [...timers.values()]; timers.clear(); pending.forEach(callback => callback()); await flush(); }, update(value) { currentProps = { ...currentProps, ...value }; render(); }, nodes: () => descendants(tree), node: (type, predicate = () => true) => descendants(tree).find(value => value.type === type && predicate(value.props))?.props };
}

test('actual gallery cards use Agent metadata for source and only completed images can become references', async t => {
  const sent = [], rows = [job({ id: 'ordinary' }), job({ id: 'hybrid', metadata: { agent: { conversationId: 'chat', roundId: 'round' } } }), job({ id: 'failed', status: 'failed', result_path: null, metadata: { agent: { conversationId: 'chat' } } }), job({ id: 'cleaned', status: 'discarded', result_path: null, metadata: { agent: { conversationId: 'chat' } } })];
  const h = harness(t, 'TaskGrid', { jobs: rows, onSendToAgent: (...values) => sent.push(values) }); await h.flush();
  const references = h.nodes().filter(node => node.type === 'button' && node.props['aria-label'] === '带到 Agent 继续');
  assert.equal(references.length, 2);
  references.forEach(node => node.props.onClick());
  const sources = h.nodes().filter(node => node.type === 'button' && node.props['aria-label'] === '返回 Agent 会话');
  assert.equal(sources.length, 3); sources.forEach(node => node.props.onClick());
  assert.deepEqual(sent.map(([row, intent]) => [row.id, intent]), [['ordinary', 'reference'], ['hybrid', 'reference'], ['hybrid', 'conversation'], ['failed', 'conversation'], ['cleaned', 'conversation']]);
});

test('actual detail exposes a source return after cleanup while ordinary successful results can enter Agent', async t => {
  const sent = [], h = harness(t, 'DetailModal', { job: job({ status: 'discarded', result_path: null, metadata: { agent: { conversationId: 'chat' } } }), onSendToAgent: (...values) => sent.push(values) });
  await h.flush(); h.node('button', props => props['aria-label'] === '返回 Agent 会话').onClick();
  assert.equal(h.node('button', props => text(props.children).includes('带到 Agent 继续')), undefined);
  h.update({ job: job() }); await h.flush();
  h.node('button', props => text(props.children).includes('带到 Agent 继续')).onClick();
  assert.deepEqual(sent.map(([, intent]) => intent), ['conversation', 'reference']);
});

test('actual workspace native reuse keeps its transport and intent; ordinary reuse retains the gallery recipe', async t => {
  const events = [], native = job({ id: 'native', provider: 'agent_native_batch', metadata: { agent: { conversationId: 'chat', roundId: 'round' } } }), ordinary = job({ id: 'ordinary' });
  const report = () => {};
  const h = harness(t, 'GalleryWorkspace', { onCloseDetail: () => events.push('closed'), onSendToAgent: (row, intent) => events.push([row, intent]), onImageSettingsChange: report }, { jobs: [native, ordinary] }); await h.flush();
  assert.equal(h.node('InputBar').onImageSettingsChange, report);
  await h.node('TaskGrid').onReuse(native, true); await h.flush();
  assert.deepEqual(events, ['closed', [native, 'reference']]); assert.equal(h.node('InputBar').command, undefined);
  events.length = 0; await h.node('TaskGrid').onReuse(native); await h.flush();
  assert.deepEqual(events, ['closed', [native, 'conversation']]);
  events.length = 0; await h.node('TaskGrid').onReuse(ordinary); await h.flush();
  assert.equal(h.node('InputBar').command.job, ordinary); assert.deepEqual(events, ['closed']);
  h.node('TaskGrid').onSendToAgent(ordinary, 'reference'); await h.flush();
  assert.deepEqual(events.slice(-2), ['closed', [ordinary, 'reference']]);
});

test('actual InputBar shares the auto4k policy without sharing or resolving its own template', async t => {
  const historical = job({ parameters: { compatible_profile_id: 'images', quality: 'high', size: 'auto', size_mode: 'auto4k', background: 'opaque', output_format: 'webp', output_compression: 82, moderation: 'low', base_url_mode: 'custom', stream: true, partial_images: 3, response_format: 'b64_json', prompt_template: '海报 {{ratio}}', prompt_template_values: { ratio: '16:9' } } });
  const h = harness(t, 'InputBar', { promptVariablesEnabled: true, command: { id: 1, job: historical } }); await h.flush();
  const settings = h.reports.at(-1);
  assert.equal(settings.unavailable, undefined); assert.equal(settings.params.size, 'auto');
  assert.equal(settings.sizeMode, 'auto4k'); assert.equal(settings.count, 1);
  assert.deepEqual(settings.params, { size: 'auto', quality: 'high', background: 'opaque', output_format: 'webp', output_compression: 82, moderation: 'low' });
  assert.deepEqual(Object.keys(settings).sort(), ['count','model','params','profileId','provider','sizeMode']);
  assert.equal(settings.model, 'image-model'); assert.equal(settings.profileId, 'images');
  assert.equal(h.node('textarea', props => props['aria-label'] === '画廊提示词').value, '海报 {{ratio}}');
  h.node('textarea', props => props['aria-label'] === '画廊提示词').onChange({ target: { value: '海报 1:1 和 16:9' } }); await h.flush();
  assert.equal(h.reports.at(-1).unavailable, undefined, 'a Gallery prompt conflict cannot block the Agent own prompt');
  h.node('textarea', props => props['aria-label'] === '画廊提示词').onChange({ target: { value: '海报 {{missing}}' } }); await h.flush();
  assert.equal(h.reports.at(-1).unavailable, undefined, 'unfilled Gallery variables are not shared configuration');
});

test('actual InputBar marks incompatible providers and incomplete configuration unavailable', async t => {
  const h = harness(t, 'InputBar', { command: { id: 1, job: job({ provider: 'xai_grok_oauth' }) } }); await h.flush();
  assert.match(h.reports.at(-1).unavailable, /供应商不能直接用于 Agent/);
  h.update({ command: { id: 2, job: job({ parameters: { compatible_profile_id: 'missing', size: 'auto', quality: 'auto', background: 'auto', output_format: 'png' } }) } }); await h.flush();
  assert.match(h.reports.at(-1).unavailable, /完成画廊图片 API 配置/);
});

test('actual InputBar reports a cleared model as unavailable instead of copying the profile default', async t => {
  const h = harness(t, 'InputBar'); await h.flush();
  assert.equal(h.reports.at(-1).model, 'image-model');
  assert.equal(h.reports.at(-1).unavailable, undefined);
  h.node('button', props => props['aria-label'] === '请求模型 image-model').onClick(); await h.flush();
  h.node('input', props => props['aria-label'] === '请求模型完整 ID').onChange({ target: { value: '   ' } }); await h.flush();
  assert.equal(h.reports.at(-1).model, '');
  assert.match(h.reports.at(-1).unavailable, /选择生图模型/);
  assert.equal(h.node('input', props => props['aria-label'] === '请求模型完整 ID').value, '   ', 'reporting settings must preserve the user edit');
  h.node('input', props => props['aria-label'] === '请求模型完整 ID').onChange({ target: { value: 'manual-image-model' } }); await h.flush();
  assert.equal(h.reports.at(-1).model, 'manual-image-model');
  assert.equal(h.reports.at(-1).unavailable, undefined);
});

test('actual InputBar shares auto4k before its own reference measurement finishes', async t => {
  const decodes = [];
  const draft = { ...recipe.emptyGalleryDraft(), profileId: 'images', prompt: '沿用参考图比例', recipe: { model: 'image-model', size: 'auto', size_mode: 'auto4k', quality: 'auto', background: 'auto', output_format: 'png' }, inputs: [{ id: 'reference', name: 'reference', source: 'uploaded', dataUrl: 'data:image/png;base64,REF', previewUrl: 'data:image/png;base64,REF' }] };
  const h = harness(t, 'InputBar', { preferences: { persistInputOnRestart: true } }, { draft, decode: () => new Promise(resolve => decodes.push(resolve)) });
  await h.flush(); assert.match(h.reports.at(-1).unavailable, /正在读取/);
  decodes.shift()(); await h.flush();
  assert.equal(h.reports.at(-1).unavailable, undefined);
  assert.equal(h.reports.at(-1).sizeMode, 'auto4k');
  assert.equal(h.reports.at(-1).params.size, 'auto');
  decodes.shift()(); await h.flush();
  assert.equal(h.reports.at(-1).unavailable, undefined, 'pending Gallery dimensions do not block another workspace');
  decodes.shift()(); await h.flush();
  assert.equal(h.reports.at(-1).unavailable, undefined);
  assert.equal(h.reports.at(-1).params.size, 'auto', 'only the sender resolves its own dimensions');
  assert.equal(h.node('textarea', props => props['aria-label'] === '画廊提示词').value, draft.prompt);
});

test('shared settings update only image choices and retain legacy default count', () => {
  const draft = { ...recipe.emptyGalleryDraft(), prompt: '  own {{subject}}\r\n', templateValues: { subject: 'cat' }, sourceItemId: 'source', aspectRatio: '9:16', aspectInjection: true, inputs: [{ id: 'own', dataUrl: 'data:image/png;base64,OWN' }], recipe: { model: 'old', size: '1024x1024', size_mode: 'auto4k', quality: 'high', background: 'auto', output_format: 'webp', output_compression: 70, stream: true, base_url_mode: 'custom' } };
  const settings = { provider: 'openai_compatible', profileId: 'images', model: 'new', params: { size: '1536x1024', quality: 'low', background: 'opaque', output_format: 'png' }, prompt: 'must not copy', inputs: ['must not copy'] };
  const updated = bridge.applyGalleryImageSettings(draft, settings);
  assert.equal(updated.prompt, draft.prompt); assert.equal(updated.inputs, draft.inputs); assert.equal(updated.templateValues, draft.templateValues); assert.equal(updated.sourceItemId, draft.sourceItemId);
  assert.equal(updated.aspectRatio, 'auto'); assert.equal(updated.aspectInjection, undefined);
  assert.deepEqual(updated.recipe, { model: 'new', size: '1536x1024', quality: 'low', background: 'opaque', output_format: 'png' });
  assert.equal(draft.recipe.model, 'old'); assert.equal(bridge.sharedImageCount(undefined), 1);
  assert.equal(bridge.sharedImageCount(3), 3); assert.equal(bridge.sharedImageCount(2), 1);
  assert.equal(bridge.applyGalleryImageSettings(draft, { ...settings, provider: 'agent_native' }), draft);
});

test('Agent settings update the actual hidden Gallery, preserve its draft, and report local edits without replay', async t => {
  const ownInput = { id: 'own', name: 'Gallery reference', source: 'uploaded', dataUrl: 'data:image/png;base64,OWN', previewUrl: 'data:image/png;base64,OWN' };
  const draft = { ...recipe.emptyGalleryDraft(), profileId: 'images', prompt: 'Gallery {{subject}} 9:16', templateValues: { subject: 'cat' }, inputs: [ownInput], recipe: { model: 'image-model', size: 'auto', quality: 'auto', background: 'auto', output_format: 'png' } };
  const sent = [];
  const h = harness(t, 'InputBar', { active: false, promptVariablesEnabled: true, preferences: { persistInputOnRestart: true } }, { draft, api: { createGenerationSet: async payload => { sent.push(payload); return { jobs: [] }; } } });
  await h.flush();
  const command = { id: 1, settings: { provider: 'openai_compatible', profileId: 'images', model: 'new-model', params: { size: 'auto', quality: 'high', background: 'opaque', output_format: 'webp', output_compression: 82 }, sizeMode: 'auto4k', count: 3 } };
  h.update({ imageSettingsCommand: command }); await h.flush();
  assert.equal(h.node('textarea', props => props['aria-label'] === '画廊提示词').value, draft.prompt);
  assert.equal(h.node('input', props => props.value === 'cat').value, 'cat');
  assert.equal(h.node('img', props => props.alt === 'Gallery reference').src, ownInput.previewUrl);
  assert.equal(text(h.node('button', props => props['aria-label'] === '生成数量').children), '数量3 张');
  assert.equal(h.reports.at(-1).model, 'new-model'); assert.equal(h.reports.at(-1).count, 3);
  const reports = h.reports.length;
  h.update({ imageSettingsCommand: { ...command } }); await h.flush();
  assert.equal(h.reports.length, reports, 're-rendering the same command must not echo or replay it');
  h.node('button', props => props['aria-label'] === '质量 high').onClick(); await h.flush();
  h.node('button', props => text(props.children) === '低 · low').onClick(); await h.flush();
  assert.equal(h.reports.at(-1).params.quality, 'low'); assert.equal(h.reports.at(-1).count, 3);
  h.node('button', props => props['aria-label'] === '生成图片').onClick(); await h.flush();
  assert.equal(sent.length, 1); assert.equal(sent[0].count, 3);
  assert.equal(sent[0].job.prompt_text, draft.prompt); assert.equal(sent[0].job.edited_prompt_text, 'Gallery cat 9:16');
  assert.equal(sent[0].job.parameters.size, '2160x3840');
  assert.equal(sent[0].job.parameters.input_images[0].data_url, ownInput.dataUrl);
});

test('a shared edit waits for a Gallery submission and cannot mutate its frozen request', async t => {
  let finish;
  const sent = [];
  const h = harness(t, 'InputBar', {}, { api: { createGenerationJob: payload => { sent.push(payload); return new Promise(resolve => { finish = resolve; }); } } });
  await h.flush();
  h.node('textarea', props => props['aria-label'] === '画廊提示词').onChange({ target: { value: 'original Gallery prompt' } }); await h.flush();
  h.node('button', props => props['aria-label'] === '生成图片').onClick(); await h.flush();
  h.update({ imageSettingsCommand: { id: 8, settings: { provider: 'openai_compatible', profileId: 'images', model: 'next-model', params: { size: '1536x1024', quality: 'high', background: 'auto', output_format: 'png' }, count: 5 } } }); await h.flush();
  assert.equal(sent[0].model, 'image-model'); assert.equal(sent[0].parameters.quality, 'auto');
  assert.equal(h.reports.at(-1).model, 'image-model');
  finish(job()); await h.flush();
  assert.equal(h.reports.at(-1).model, 'next-model'); assert.equal(h.reports.at(-1).count, 5);
  assert.equal(sent[0].model, 'image-model'); assert.equal(sent[0].parameters.size, 'auto');
  assert.equal(h.node('textarea', props => props['aria-label'] === '画廊提示词').value, 'original Gallery prompt');
});

test('missing Gallery references do not make shared image configuration unavailable', async t => {
  const draft = { ...recipe.emptyGalleryDraft(), profileId: 'images', prompt: '{{unfilled}}', templateValues: {}, recipe: { model: 'image-model', size: 'auto', size_mode: 'auto4k', quality: 'auto', background: 'auto', output_format: 'png' }, inputs: [{ id: 'missing', name: 'missing', source: 'uploaded', missing: true, previewUrl: '' }] };
  const h = harness(t, 'InputBar', { promptVariablesEnabled: true, preferences: { persistInputOnRestart: true } }, { draft }); await h.flush();
  assert.equal(h.reports.at(-1).unavailable, undefined);
  assert.equal(h.reports.at(-1).sizeMode, 'auto4k');
  assert.equal(h.node('button', props => props['aria-label'] === '生成图片').disabled, true, 'Gallery still validates its own draft');
});

test('actual InputBar native commands call the Agent bridge instead of restoring an Images recipe', async t => {
  const sent = [], native = job({ provider: 'agent_native', metadata: { agent: { conversationId: 'chat' } } });
  const h = harness(t, 'InputBar', { onSendToAgent: (...values) => sent.push(values), command: { id: 1, job: native, editResult: true } }); await h.flush();
  assert.deepEqual(sent, [[native, 'reference']]);
  h.update({ command: { id: 2, job: native } }); await h.flush();
  assert.deepEqual(sent[1], [native, 'conversation']);
  assert.equal(h.node('textarea', props => props['aria-label'] === '画廊提示词').value, '');
});

test('actual Muse Gallery composer shares ratio settings and submits the original prompt without GPT output controls',async t=>{
 const sent=[],exact='  Synthetic prompt\nkeep original spacing  ';
 const draft={...recipe.emptyGalleryDraft(),profileId:'muse',prompt:exact,recipe:{...compatible.museRecipeDefaults(),requested_aspect_ratio:'3:4'}};
 const api={openAICompatibleProfiles:async()=>({profiles:[{id:'muse',model:'muse-image',display_name:'Muse',configured:true,service_preset:'muse'}],default_profile_id:'muse'}),createGenerationJob:async payload=>{sent.push(payload);return job({model:'muse-image'});}};
 const h=harness(t,'InputBar',{preferences:{persistInputOnRestart:true}},{draft,api});await h.flush();
 assert.equal(h.node('button',p=>p.className?.includes('pg-param-quality')),undefined);
 assert.equal(h.reports.at(-1).service_preset,'muse');assert.equal(h.reports.at(-1).params.requested_aspect_ratio,'3:4');
 h.node('button',p=>p.className?.includes('pg-param-size')).onClick();await h.flush();
 assert.equal(h.node('div',p=>p['aria-label']==='Muse 画面比例').className,'pg-option-list');assert.equal(h.node('SizeDialog'),undefined);
 assert.equal(h.node('button',p=>p.className?.includes('pg-param-more')),undefined);
 h.node('button',p=>p.children==='9:16').onClick();await h.flush();
 assert.equal(h.reports.at(-1).params.requested_aspect_ratio,'9:16');
 assert.equal(h.node('textarea',p=>p['aria-label']==='画廊提示词').value,exact);
 await h.node('button',p=>p['aria-label']==='生成图片').onClick();await h.flush();
 assert.equal(sent.length,1);assert.equal(sent[0].prompt_text,exact);assert.equal(sent[0].edited_prompt_text,undefined);
 assert.equal(sent[0].parameters.service_preset,'muse');assert.equal(sent[0].parameters.requested_aspect_ratio,'9:16');
 assert.equal(sent[0].parameters.output_format,'auto');assert.equal(sent[0].parameters.quality,'auto');assert.equal(sent[0].parameters.size_mode,undefined);
});

test('changing a Muse connection back to generic preserves the restored draft and blocks its stale recipe before submission',async t=>{
 const sent=[],draft={...recipe.emptyGalleryDraft(),profileId:'images',prompt:'keep draft',recipe:compatible.museRecipeDefaults()};
 const h=harness(t,'InputBar',{preferences:{persistInputOnRestart:true}},{draft,api:{createGenerationJob:async payload=>{sent.push(payload);return job();}}});await h.flush();
 assert.match(h.reports.at(-1).unavailable,/服务适配已改变/);await h.node('button',p=>p['aria-label']==='生成图片').onClick();await h.flush();
 assert.equal(sent.length,0);assert.equal(h.node('textarea',p=>p['aria-label']==='画廊提示词').value,'keep draft');
 assert.ok(h.nodes().some(node=>text(node).includes('原草稿保留')));
});

for(const servicePreset of [undefined,'generic'])test(`generic recipe (${servicePreset||'legacy absent preset'}) cannot silently become Muse without reselecting the connection`,async t=>{
 const sent=[],savedDrafts=[],exact='  Synthetic original\r\nkeep whitespace\t ',dataUrl='data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=';
 const originalRecipe={...(servicePreset?{service_preset:servicePreset}:{}),model:'muse-image',size:'2048x1536',quality:'max',background:'opaque',output_format:'png',moderation:'low'};
 const draft={...recipe.emptyGalleryDraft(),profileId:'muse',prompt:exact,recipe:originalRecipe,inputs:[{id:'original-reference',name:'synthetic.png',source:'uploaded',previewUrl:dataUrl,dataUrl}]};
 const before=structuredClone(draft),profile={id:'muse',model:'muse-image',display_name:'Muse',configured:true,service_preset:'muse'};
 const h=harness(t,'InputBar',{preferences:{persistInputOnRestart:true}},{draft,onSavedDraft:value=>savedDrafts.push(value),api:{openAICompatibleProfiles:async()=>({profiles:[profile],default_profile_id:'muse'}),createGenerationJob:async payload=>{sent.push(payload);return job({model:'muse-image'});}}});await h.flush();
 assert.match(h.reports.at(-1).unavailable,/服务适配已改变/);
 await h.node('button',p=>p['aria-label']==='生成图片').onClick();await h.flush();
 assert.equal(sent.length,0,'a restored generic recipe must not submit using Muse transport');
 assert.equal(h.node('textarea',p=>p['aria-label']==='画廊提示词').value,exact);
 assert.equal(h.nodes().find(node=>node.type==='img')?.props.src,dataUrl);
 await h.flushTimers();
 assert.ok(savedDrafts.length,'the actual composer persistence effect ran');
 const saved=savedDrafts.at(-1);
 assert.deepEqual(saved.recipe,before.recipe,'the persisted recipe retains its original generic parameters');
 assert.equal(saved.prompt,before.prompt);
 assert.deepEqual(saved.inputs.map(({id,name,source,dataUrl,previewUrl})=>({id,name,source,dataUrl,previewUrl})),before.inputs);
 assert.ok(h.nodes().some(node=>text(node).includes('原草稿保留')));

 h.node('button',p=>p.className?.includes('pg-provider')).onClick();await h.flush();
 h.node('button',p=>p['aria-pressed']===true&&text({props:p}).includes('Muse')).onClick();await h.flush();
 assert.equal(h.reports.at(-1).unavailable,undefined);
 await h.node('button',p=>p['aria-label']==='生成图片').onClick();await h.flush();
 assert.equal(sent.length,1,'explicitly reselecting the connection creates a new Muse recipe');
 assert.equal(sent[0].prompt_text,exact);assert.equal(sent[0].parameters.service_preset,'muse');
 assert.equal(sent[0].parameters.requested_aspect_ratio,'auto');assert.equal(sent[0].parameters.quality,'auto');
 assert.equal(sent[0].parameters.size,'auto');assert.equal(sent[0].parameters.output_format,'auto');
 assert.equal(sent[0].parameters.moderation,undefined);
 assert.deepEqual(sent[0].parameters.input_images.map(input=>[input.id,input.data_url]),[['original-reference',dataUrl]]);
});

test('saved Muse model IDs use documentation roles in the actual Gallery without a discovered catalog',async t=>{
 const profile={id:'muse',model:'muse-image',models:['muse-image','muse-spark','muse-video'],display_name:'Muse',configured:true,service_preset:'muse'};
 const h=harness(t,'InputBar',{}, {api:{openAICompatibleProfiles:async()=>({profiles:[profile],default_profile_id:'muse'})}});await h.flush();
 h.node('button',p=>p.className?.includes('pg-param-model')).onClick();await h.flush();
 const choices=h.nodes().filter(node=>node.type==='button'&&node.props['data-model-id']);
 assert.deepEqual(choices.map(node=>node.props['data-model-id']),['muse-image']);assert.ok(text(choices[0]).includes('文档参考'));
 assert.equal(profile.model_catalog,undefined);assert.equal(h.calls.length,0);
});
