import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import ts from 'typescript';

const transpile = async name => ts.transpileModule(await readFile(new URL(`../frontend/src/components/settings/${name}.tsx`, import.meta.url), 'utf8'), { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX } }).outputText;
const [pickerCode, settingsCode] = await Promise.all(['AgentModelPicker', 'AgentSettings'].map(transpile));
const profileSettingsCode = ts.transpileModule(await readFile(new URL('../frontend/src/utils/profileSettings.ts', import.meta.url), 'utf8'), { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } }).outputText;
const profileSettingsModule = { exports: {} };
new Function('module', 'exports', profileSettingsCode)(profileSettingsModule, profileSettingsModule.exports);
const imageOptionsCode = ts.transpileModule(await readFile(new URL('../frontend/src/components/agent/AgentImageOptions.tsx', import.meta.url), 'utf8'), { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX } }).outputText;
const compatibleCode = ts.transpileModule(await readFile(new URL('../frontend/src/utils/compatibleRecipe.ts', import.meta.url), 'utf8'), { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } }).outputText;
const compatibleModule = { exports: {} };
new Function('module', 'exports', compatibleCode)(compatibleModule, compatibleModule.exports);
const deferred = () => { let resolve, reject; const promise = new Promise((yes, no) => { resolve = yes; reject = no; }); return { promise, resolve, reject }; };
const nodes = node => !node || typeof node !== 'object' ? [] : [node, ...[node.props?.children].flat(Infinity).flatMap(nodes)];
const text = node => node == null || typeof node === 'boolean' ? '' : typeof node !== 'object' ? String(node) : [node.props?.children].flat(Infinity).map(text).join('');
const catalog = (...ids) => ({ models: ids.map(id => ({ id, image_generation: null })), fetched_at: '2026-01-01', checked_at: '2026-01-01', error: null });
const profile = (id, models = catalog(`${id}-text`, `${id}-image`)) => ({ id, display_name: `Profile ${id}`, base_url: `https://${id}.invalid/v1`, base_url_mode: 'versioned', model: `${id}-image`, configured: true, api_key_present: true, model_catalog: models });

// Execute production render/event callbacks, with controlled local responses and
// React hooks. This is behavior coverage, not a real browser or paid API test.
function harness(t, code, dependencies, initialProps, eventTarget = new EventTarget()) {
  const slots = [], effects = [], events = [];
  let cursor = 0, dirty = false, tree, props = initialProps, unmounted = false, lateUpdates = 0;
  const hooks = {
    useState(initial) { const i = cursor++; if (!(i in slots)) slots[i] = typeof initial === 'function' ? initial() : initial; return [slots[i], value => { if (unmounted) lateUpdates++; slots[i] = typeof value === 'function' ? value(slots[i]) : value; dirty = true; }]; },
    useRef(initial) { const i = cursor++; if (!(i in slots)) slots[i] = { current: initial }; return slots[i]; },
    useId() { const i = cursor++; if (!(i in slots)) slots[i] = `id-${i}`; return slots[i]; },
    useEffect(effect, deps) { const i = cursor++, old = slots[i]; if (!old || deps.some((value, index) => !Object.is(value, old.deps[index]))) { slots[i] = { deps }; effects.push(() => { old?.cleanup?.(); slots[i].cleanup = effect(); }); } },
  };
  const jsx = (type, props) => ({ type, props });
  const window = { addEventListener: (...args) => eventTarget.addEventListener(...args), removeEventListener: (...args) => eventTarget.removeEventListener(...args), dispatchEvent(event) { events.push(event); return eventTarget.dispatchEvent(event); } };
  const deps = { react: hooks, 'react/jsx-runtime': { jsx, jsxs: jsx }, 'lucide-react': new Proxy({}, { get: (_, key) => key }), './AgentModelPicker.css': {}, '../../utils/profileSettings': profileSettingsModule.exports, '../../utils/compatibleRecipe': compatibleModule.exports, '../NativeImageParameters': { __esModule: true, default: 'NativeImageParameters' }, ...dependencies };
  const module = { exports: {} };
  const document = { activeElement: null };
  new Function('require', 'module', 'exports', 'window', 'document', code)(name => { assert.ok(name in deps, `Unmocked dependency: ${name}`); return deps[name]; }, module, module.exports, window, document);
  const render = () => { cursor = 0; dirty = false; tree = module.exports.default(props); effects.splice(0).forEach(effect => effect()); };
  const flush = async () => { for (let i = 0; i < 30; i++) { if (dirty && !unmounted) render(); await Promise.resolve(); } };
  const unmount = () => { if (!unmounted) { unmounted = true; slots.forEach(slot => slot?.cleanup?.()); } };
  const update = next => { props = { ...props, ...next }; render(); };
  render(); t.after(unmount);
  return { flush, unmount, update, events, document, get lateUpdates() { return lateUpdates; }, all: () => nodes(tree), find: (type, predicate = () => true) => nodes(tree).filter(node => node.type === type && predicate(node.props)).map(node => node.props), text: () => text(tree), notify(id) { window.dispatchEvent(new CustomEvent('ipl:model-catalog-changed', { detail: { profileId: id } })); } };
}

function picker(t, options = {}) {
  const cache = new Map([['a', catalog('reasoning-a', 'gpt-image-a', 'custom-long-model/a')], ['b', catalog('reasoning-b')]]);
  const calls = [], reads = [], refreshes = [], values = [];
  let h;
  const api = {
    openAICompatibleModels(id) { calls.push(['read', id]); return reads.length ? reads.shift().promise : Promise.resolve(cache.get(id) || catalog()); },
    refreshOpenAICompatibleModels(id) { calls.push(['refresh', id]); return refreshes.length ? refreshes.shift().promise : Promise.resolve(cache.get(id) || catalog()); },
  };
  h = harness(t, pickerCode, { '../../api/client': { api } }, { label: '文本模型', active: true, en: false, profile: profile('a'), value: 'historical-manual-model', onChange(value) { values.push(value); h.update({ value }); }, ...options });
  return { ...h, get lateUpdates() { return h.lateUpdates; }, cache, calls, values, queueRead() { const pending = deferred(); reads.push(pending); return pending; }, queueRefresh() { const pending = deferred(); refreshes.push(pending); return pending; }, open() { const trigger = h.find('button', props => props['aria-controls'])[0]; if (!trigger['aria-expanded']) trigger.onClick(); }, refresh() { h.find('button', props => text({ props }).includes('刷新模型'))[0].onClick(); } };
}

test('Agent model field reads full provider catalog locally, preserves custom IDs and only refreshes upstream on explicit action', async t => {
  const h = picker(t); await h.flush(); h.open(); await h.flush();
  assert.deepEqual(h.calls, [['read', 'a']]);
  assert.deepEqual(h.find('button', props => props.role === 'option').map(props => text({ props }).replace('能力未声明', '')), ['reasoning-a', 'gpt-image-a', 'custom-long-model/a']);
  assert.equal(h.find('input', props => props.maxLength)[0].value, 'historical-manual-model');
  h.find('input', props => props.maxLength)[0].onChange({ target: { value: 'my-unsaved-text-model' } });
  const pending = h.queueRefresh(); h.refresh(); await h.flush();
  h.cache.set('a', catalog('new-reasoning-model')); pending.resolve(catalog('DO-NOT-TRUST-RESPONSE'));
  await h.flush(); h.open(); await h.flush();
  assert.ok(h.text().includes('new-reasoning-model'));
  assert.ok(!h.text().includes('DO-NOT-TRUST-RESPONSE'));
  assert.equal(h.find('input', props => props.maxLength)[0].value, 'my-unsaved-text-model');
  assert.deepEqual(h.calls.filter(([kind]) => kind === 'refresh'), [['refresh', 'a']]);
  assert.ok(h.events.every(event => event.type === 'ipl:model-catalog-changed'));
});

test('switching A to B and back during discovery keeps draft models and updates canonical A cache without a stuck loading state', async t => {
  const h = picker(t); await h.flush(); const pending = h.queueRefresh(); h.refresh(); await h.flush();
  h.update({ profile: profile('b'), value: 'unsaved-B' }); await h.flush(); h.open(); await h.flush();
  assert.ok(h.text().includes('reasoning-b')); assert.equal(h.find('input', props => props.maxLength)[0].value, 'unsaved-B');
  h.update({ profile: profile('a'), value: 'unsaved-A' }); await h.flush();
  assert.ok(h.text().includes('刷新中')); h.cache.set('a', catalog('updated-A')); pending.resolve(catalog('old-connection-A'));
  await h.flush(); h.open(); await h.flush();
  assert.ok(h.text().includes('updated-A')); assert.ok(!h.text().includes('old-connection-A')); assert.ok(!h.text().includes('刷新中'));
  assert.equal(h.find('input', props => props.maxLength)[0].value, 'unsaved-A');
  assert.equal(h.calls.filter(([kind]) => kind === 'refresh').length, 1);
});

test('late cache reads cannot overwrite a newer profile, newer same-profile connection or newer catalog notification', async t => {
  const h = picker(t); await h.flush(); const old = h.queueRead(); h.notify('a');
  h.update({ profile: profile('b'), value: 'manual-B' }); await h.flush(); old.resolve(catalog('obsolete-A')); await h.flush();
  h.open(); await h.flush(); assert.ok(h.text().includes('reasoning-b')); assert.ok(!h.text().includes('obsolete-A'));
  const oldConnection = h.queueRead(); h.notify('b');
  h.cache.set('b', catalog('new-connection')); h.update({ profile: { ...profile('b'), base_url: 'https://changed.invalid' } }); await h.flush();
  oldConnection.resolve(catalog('obsolete-connection')); await h.flush(); h.open(); await h.flush();
  assert.ok(h.text().includes('new-connection')); assert.ok(!h.text().includes('obsolete-connection'));
  const first = h.queueRead(); h.notify('b'); h.cache.set('b', catalog('latest-event')); h.notify('b'); await h.flush();
  first.resolve(catalog('obsolete-event')); await h.flush();
  assert.ok(h.text().includes('latest-event')); assert.ok(!h.text().includes('obsolete-event'));
});

test('refresh completion after close notifies saved cache consumers but never updates unmounted local UI', async t => {
  const h = picker(t); await h.flush(); const pending = h.queueRefresh(); h.refresh(); await h.flush(); h.unmount();
  pending.resolve(catalog('done')); await h.flush();
  assert.equal(h.lateUpdates, 0);
  assert.equal(h.events.length, 1); assert.equal(h.events[0].detail.profileId, 'a');
});

test('refresh failure retains catalog and editable manual model without exposing raw errors', async t => {
  const h = picker(t); await h.flush(); const pending = h.queueRefresh(); h.refresh(); await h.flush();
  pending.reject(Error('secret-key upstream credentials')); await h.flush(); h.open(); await h.flush();
  assert.ok(h.text().includes('reasoning-a')); assert.ok(h.text().includes('保留已有清单')); assert.ok(!h.text().includes('secret-key'));
  h.find('input', props => props.maxLength)[0].onChange({ target: { value: 'manual-after-failure' } }); await h.flush();
  assert.equal(h.find('input', props => props.maxLength)[0].value, 'manual-after-failure');
});

test('model search lets composition keys pass and arrows navigate options only after composition ends', async t => {
  const h = picker(t); await h.flush(); h.open(); await h.flush();
  let prevented = 0, focused = 0;
  const listNode = h.find('div', props => props.role === 'listbox')[0];
  listNode.ref.current = { querySelectorAll: () => [{ focus() { focused++; } }] };
  const keydown = h.find('div', props => props.className === 'agent-model-catalog')[0].onKeyDown;
  keydown({ key: 'ArrowDown', keyCode: 40, nativeEvent: { isComposing: true }, preventDefault() { prevented++; } });
  keydown({ key: 'ArrowDown', keyCode: 229, nativeEvent: {}, preventDefault() { prevented++; } });
  assert.equal(focused, 0); assert.equal(prevented, 0);
  keydown({ key: 'ArrowDown', keyCode: 40, nativeEvent: {}, preventDefault() { prevented++; } });
  assert.equal(focused, 1); assert.equal(prevented, 1);
  keydown({ key: 'Enter', keyCode: 13, nativeEvent: {}, target: { tagName: 'INPUT' }, preventDefault() { prevented++; } });
  assert.equal(prevented, 2, 'catalog search must not submit the enclosing settings form');
});

test('image picker uses declared capabilities across model brands and keeps unknown/manual choices', async t => {
  const models = {
    ...catalog(),
    models: [
      { id: 'text-only', image_generation: null, text_generation: true },
      { id: 'gpt-image-disabled', image_generation: false },
      { id: 'vendor-image-output', image_generation: true, text_generation: false },
      { id: 'vendor-multimodal-output', image_generation: true, text_generation: true },
      { id: 'endpoint-alias', image_generation: null, text_generation: null },
      { id: 'gpt-image-unknown', image_generation: null },
    ],
  };
  const initialProfile = { ...profile('a', models), model: 'vendor-image-output', models: ['manual-endpoint'] };
  const h = picker(t, { imageRecommendations: true, profile: initialProfile });
  h.cache.set('a', models);
  h.notify('a');
  await h.flush(); h.open(); await h.flush();
  const ids = () => h.find('button', props => props.role === 'option').map(props => props.children[0].props.children[0]);
  assert.deepEqual(new Set(ids()), new Set(['historical-manual-model', 'vendor-image-output', 'vendor-multimodal-output', 'manual-endpoint', 'endpoint-alias', 'gpt-image-unknown']));
  assert.equal(ids()[0], 'historical-manual-model', 'historical/custom selection remains editable');
  assert.ok(ids().indexOf('vendor-image-output') < ids().indexOf('endpoint-alias'));
  assert.ok(ids().indexOf('vendor-multimodal-output') < ids().indexOf('endpoint-alias'));
  assert.ok(h.text().includes('图片能力待确认'));
  assert.equal(h.find('input', props => props.maxLength)[0].value, 'historical-manual-model', 'catalog loading never chooses the first candidate');
  assert.equal(h.calls.filter(([kind]) => kind === 'refresh').length, 0);
  assert.deepEqual(h.values, []);

  h.update({ value: 'gpt-image-disabled' }); await h.flush();
  assert.equal(ids()[0], 'gpt-image-disabled', 'a selected non-image historical ID is retained');
  h.update({ value: 'new-custom-image-model' }); await h.flush();
  assert.equal(ids()[0], 'new-custom-image-model');
  assert.ok(!ids().includes('gpt-image-disabled'), 'unselected non-image models are not recommended');

  h.update({ imageRecommendations: false }); await h.flush();
  assert.deepEqual(ids(), models.models.map(model => model.id), 'native and text pickers retain the complete cached model catalog');
  assert.equal(h.find('input', props => props.maxLength)[0].value, 'new-custom-image-model');
  assert.equal(h.calls.filter(([kind]) => kind === 'refresh').length, 0);
});

test('image picker searches and selects non-GPT image models without refresh, generation or config writes', async t => {
  const models = { ...catalog(), models: [{ id: 'vendor/portrait-v2', image_generation: true }, { id: 'endpoint-alias', image_generation: null }] };
  const savedProfile = { ...profile('a', models), model: 'vendor/portrait-v2' };
  const originalProfile = structuredClone(savedProfile);
  const h = picker(t, { imageRecommendations: true, profile: savedProfile });
  h.cache.set('a', models);
  h.notify('a');
  await h.flush(); h.open(); await h.flush();
  h.find('input', props => props['aria-label'] === '搜索模型清单')[0].onChange({ target: { value: 'portrait' } });
  await h.flush();
  const options = h.find('button', props => props.role === 'option');
  assert.equal(options.length, 1);
  assert.ok(text({ props: options[0] }).includes('vendor/portrait-v2'));
  const mainInput = h.find('input', props => props.maxLength)[0];
  mainInput.ref.current = { focus() {} };
  options[0].onClick(); await h.flush();
  assert.deepEqual(h.values, ['vendor/portrait-v2']);
  assert.equal(h.find('input', props => props.maxLength)[0].value, 'vendor/portrait-v2');
  assert.ok(h.calls.every(([kind, id]) => kind === 'read' && id === 'a'), 'mock rejects any API outside local catalog reads and explicit refresh');
  assert.equal(h.calls.length, 2, 'opening, searching and selecting add no API calls beyond the initial and notification cache reads');
  assert.deepEqual(savedProfile, originalProfile, 'capability metadata and saved profile stay unchanged');
  assert.equal(h.events.length, 1, 'selecting a draft model does not save or broadcast beyond the incoming cache notification');
});

function imageOptions(t, overrides = {}) {
  const select = () => null, model = () => null;
  const changes = [], sizes = [];
  const params = { size: '1024x1024', quality: 'high', background: 'auto', output_format: 'webp', output_compression: 87, moderation: 'low' };
  const config = { revision: 3, config: { apiConfigMode: 'hybrid', textProfileId: 'a', imageProfileId: 'b', textModel: 'text-model', imageModel: '' }, profiles: [profile('a'), profile('b')], capabilities: {}, ready: true, imageReady: true, issues: [], imageIssues: [] };
  let h;
  h = harness(t, imageOptionsCode, { '../ToolbarSelect': select, '../settings/AgentModelPicker': model, './AgentImageOptions.css': {} }, {
    config, activeProfileId: 'a', params, shared: true, onChange(change) { changes.push(change); h.update({ ...(change.params ? { params: change.params } : {}), ...(change.imageConfig ? { selection: change.imageConfig } : {}), ...(change.count !== undefined ? { count: change.count } : {}) }); },
    onChooseSize() { sizes.push(true); }, ...overrides,
  });
  return { ...h, changes, sizes, config, fields: () => h.find(select), models: () => h.find(model) };
}

test('image profile changes use its own default while text routing and parameters stay unchanged; manual overrides remain available', async t => {
  const h = imageOptions(t); await h.flush();
  assert.ok(h.text().includes('与画廊同步'));
  assert.ok(h.text().includes('b-image · 供应商默认模型'));
  assert.equal(h.models()[0].profile.id, 'b'); assert.equal(h.models()[0].imageRecommendations, true);
  h.models()[0].onChange('historical-image-model'); await h.flush();
  h.fields().find(field => field.label === '生图供应商').onChange('a'); await h.flush();
  assert.deepEqual(h.changes.at(-1), { imageConfig: { profileId: 'a', model: 'a-image' } });
  assert.equal(h.models()[0].value, 'a-image');
  h.models()[0].onChange('my-manual-model'); await h.flush();
  assert.deepEqual(h.changes.at(-1), { imageConfig: { profileId: 'a', model: 'my-manual-model' } });
  assert.match(h.text(), /手动覆盖模型/);
  h.fields().find(field => field.label === '图片质量').onChange('max'); await h.flush();
  assert.deepEqual(h.changes.at(-1), { params: { size: '1024x1024', quality: 'max', background: 'auto', output_format: 'webp', output_compression: 87, moderation: 'low' } });
  assert.equal(h.config.config.textProfileId, 'a'); assert.equal(h.config.config.textModel, 'text-model');
  assert.equal(h.find('select').length, 0, 'all visible choices use project controls');
});

for (const selection of [{ model: '' }, { profileId: null, model: '' }]) {
  test(`image options resolves ${'profileId' in selection ? 'null' : 'omitted'} image profile to the same configured supplier used by requests`, async t => {
    const h = imageOptions(t, { selection }); await h.flush();
    assert.equal(h.fields().find(field => field.label === '生图供应商').value, 'b');
    assert.equal(h.models()[0].profile.id, 'b');
    assert.ok(h.text().includes('b-image · 供应商默认模型'));
    assert.deepEqual(h.changes, [], 'rendering a fallback does not rewrite the draft');
    h.models()[0].onChange('manual-override'); await h.flush();
    assert.deepEqual(h.changes.at(-1), { imageConfig: { profileId: 'b', model: 'manual-override' } });
    assert.equal(h.config.config.textProfileId, 'a', 'text routing remains independent');
    assert.equal(h.config.config.textModel, 'text-model');
  });
}

test('shared image options opens the parent size dialog without obsolete copy or reset controls', async t => {
  const h = imageOptions(t, { selection: { profileId: 'b', model: 'my-image' }, sizeMode: 'auto4k' }); await h.flush();
  assert.deepEqual(h.changes, []); assert.ok(h.text().includes('4K · 自动比例'));
  h.find('button', props => props['aria-label'] === '设置图像尺寸')[0].onClick();
  assert.equal(h.sizes.length, 1); assert.deepEqual(h.changes, []);
  assert.equal(h.find('button', props => /使用画廊当前生图设置|恢复 Agent 默认模型/.test(text({ props }))).length, 0);
  assert.equal(h.fields().find(field => field.label === '图片质量').value, 'high');
  assert.equal(h.models()[0].value, 'my-image');
});

test('image quantity selects real Gallery batch counts while retaining other pending choices', async t => {
  const h = imageOptions(t); await h.flush();
  const field = () => h.fields().find(field => field.label === '生成数量');
  assert.equal(field().value, '1', 'older callers without a count retain one-image behavior');
  assert.deepEqual(field().options.map(option => option.value), ['1', '3', '5', '10']);
  for (const count of [3, 5, 10, 1]) {
    field().onChange(String(count)); await h.flush();
    assert.deepEqual(h.changes.at(-1), { count }); assert.equal(field().value, String(count));
    assert.equal(h.fields().find(field => field.label === '图片质量').value, 'high');
    assert.equal(h.models()[0].profile.id, 'b');
  }
  const before = h.changes.length;
  field().onChange('2'); await h.flush();
  assert.equal(h.changes.length, before, 'unsupported batch sizes are not emitted');
});

test('shared Gallery updates render without echoing callbacks and unavailable settings remain repairable', async t => {
  const h = imageOptions(t, { sharedUnavailable: '请选择生图模型' }); await h.flush();
  assert.ok(h.text().includes('请选择生图模型'));
  assert.equal(h.models()[0].disabled, false);
  h.update({ selection: { profileId: 'a', model: 'from-gallery' }, count: 5, params: { size: 'auto', quality: 'low', background: 'auto', output_format: 'png' }, sizeMode: 'auto4k', sharedUnavailable: undefined }); await h.flush();
  assert.deepEqual(h.changes, []);
  assert.equal(h.models()[0].value, 'from-gallery');
  assert.equal(h.fields().find(field => field.label === '生成数量').value, '5');
  assert.equal(h.fields().find(field => field.label === '图片质量').value, 'low');
  assert.ok(h.text().includes('4K · 自动比例'));
  h.models()[0].onChange('repaired-model'); await h.flush();
  assert.deepEqual(h.changes.at(-1), { imageConfig: { profileId: 'a', model: 'repaired-model' } });
});

test('native and current API modes use Responses image tools without Gallery Images configuration or gpt-image catalog filtering', async t => {
  const h = imageOptions(t); await h.flush();
  h.update({ config: { ...h.config, config: { ...h.config.config, apiConfigMode: 'native' } } }); await h.flush();
  assert.equal(h.fields().some(field => field.label === '生图供应商'), false);
  assert.equal(h.models()[0].profile.id, 'a'); assert.equal(h.models()[0].imageRecommendations, false);
  assert.ok(h.text().includes('Responses 生图工具'));
  assert.equal(h.text().includes('与画廊同步'), false);
  assert.equal(h.find('button', props => text({ props }) === '使用画廊当前生图设置').length, 0);
  h.models()[0].onChange('native-tool-model'); await h.flush();
  assert.deepEqual(h.changes.at(-1), { imageConfig: { model: 'native-tool-model' } });
  h.update({ activeProfileId: 'b', config: { ...h.config, config: { ...h.config.config, apiConfigMode: 'off' } } }); await h.flush();
  assert.equal(h.models()[0].profile.id, 'b');
});

test('image options disables mutations during submission and preserves compression when PNG hides its field', async t => {
  const h = imageOptions(t); await h.flush();
  h.fields().find(field => field.label === '图片格式').onChange('png'); await h.flush();
  assert.equal(h.find('input', props => props.type === 'number').length, 0);
  assert.equal(h.changes.at(-1).params.output_compression, 87);
  h.update({ disabled: true }); await h.flush();
  const before = h.changes.length;
  h.fields().find(field => field.label === '图片质量').onChange('low');
  h.fields().find(field => field.label === '生成数量').onChange('5');
  h.models()[0].onChange('ignored-model');
  h.find('button', props => props['aria-label'] === '设置图像尺寸')[0].onClick();
  assert.equal(h.changes.length, before); assert.deepEqual(h.sizes, []);
  assert.ok(h.fields().every(field => field.disabled)); assert.equal(h.models()[0].disabled, true);
});

const agentConfig = { apiConfigMode: 'hybrid', textProfileId: 'a', imageProfileId: 'b', textModel: 'typed-text', imageModel: 'typed-image', reasoningEffort: 'high', stream: true, partialImages: 2, maxToolRounds: 4, maxImageJobs: 3, webSearch: false, mathFormattingPrompt: true, professionalPromptWorkflows: true };
const settings = (t, config = agentConfig, status = {}) => {
  const saves = [], marker = () => null;
  const value = { revision: 5, config, profiles: [profile('a'), profile('b')], capabilities: { modes: ['off', 'native', 'hybrid'], maxToolRounds: 50, maxImageJobs: 20, webSearch: true }, ready: true, issues: [], imageReady: true, imageIssues: [], ...status };
  const h = harness(t, settingsCode, { './AgentModelPicker': marker, '../../api/agentClient': { AgentApiError: Error, getAgentConfig: async () => value, saveAgentConfig: async (revision, saved) => { saves.push({ revision, config: saved }); return { ...value, revision: 6, config: saved }; } } }, { uiLanguage: 'zh_hans', active: true });
  return { ...h, saves, fields: () => h.find(marker) };
};

test('switching Terra to Astra preserves the draft and requires an explicit effort choice before saving', async t => {
  const h = settings(t, { ...agentConfig, textModel: 'gpt-6.1-terra', reasoningEffort: 'none' });
  await h.flush();
  const effort = () => h.find('select', props => nodes({ props }).some(node => node.type === 'option' && node.props.value === 'xhigh'))[0];
  const choices = () => nodes({ props: effort() }).filter(node => node.type === 'option' && !node.props.disabled).map(node => node.props.value);
  const submit = () => h.find('form')[0].onSubmit({ preventDefault() {} });
  const saveButton = () => h.find('button', props => props.type === 'submit')[0];
  assert.deepEqual(choices(), ['', 'none', 'low', 'medium', 'high', 'xhigh', 'max']);
  h.fields()[1].onChange('edited-image');
  h.fields()[0].onChange(' gpt-6.3-astra '); await h.flush();
  assert.deepEqual(choices(), ['', 'low', 'medium', 'high', 'xhigh', 'max']);
  assert.equal(effort().value, 'none');
  assert.ok(nodes({ props: effort() }).some(node => node.type === 'option' && node.props.value === 'none' && node.props.disabled));
  assert.equal(effort()['aria-invalid'], true);
  assert.match(h.text(), /不支持.*none/);
  assert.equal(saveButton().disabled, true);
  await submit(); await h.flush();
  assert.deepEqual(h.saves, []);
  assert.deepEqual(h.events, []);
  h.fields()[0].onChange('gpt-6.1-terra'); await h.flush();
  assert.equal(effort().value, 'none');
  assert.equal(saveButton().disabled, false);
  h.fields()[0].onChange('gpt-6.3-astra'); await h.flush();
  effort().onChange({ target: { value: '' } }); await h.flush();
  assert.equal(saveButton().disabled, false);
  assert.equal(h.find('p', props => props.role === 'alert').length, 0);
  await submit(); await h.flush();
  assert.deepEqual(h.saves, [{ revision: 5, config: { ...agentConfig, textModel: 'gpt-6.3-astra', imageModel: 'edited-image', reasoningEffort: null } }]);
});

test('legacy effort conflicts stay editable and custom model aliases retain the full effort list', async t => {
  for (const textModel of ['gpt-6.3-astra', 'gpt-6.1-terra']) {
    const config = { ...agentConfig, textModel, reasoningEffort: 'minimal' };
    const h = settings(t, config, { ready: false, issues: [{ field: 'reasoningEffort' }] });
    h.update({ uiLanguage: 'en' }); await h.flush();
    assert.equal(h.find('fieldset')[0].disabled, false);
    assert.match(h.text(), /does not support.*minimal/);
    const effort = () => h.find('select', props => props.value === 'minimal')[0];
    assert.equal(effort()['aria-invalid'], true);
    await h.find('form')[0].onSubmit({ preventDefault() {} }); await h.flush();
    assert.deepEqual(h.saves, []);
    const alias = textModel + '-custom';
    h.fields()[0].onChange(alias); await h.flush();
    assert.deepEqual(nodes({ props: effort() }).filter(node => node.type === 'option' && !node.props.disabled).map(node => node.props.value),
      ['', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max']);
    assert.equal(h.find('p', props => props.role === 'alert').length, 0);
    await h.find('form')[0].onSubmit({ preventDefault() {} }); await h.flush();
    assert.deepEqual(h.saves, [{ revision: 5, config: { ...config, textModel: alias } }]);
  }
});

test('actual Agent settings binds text and image candidates separately and changing profile never overwrites models or other unsaved settings', async t => {
  const h = settings(t); await h.flush(); assert.deepEqual(h.fields().map(field => field.profile.id), ['a', 'b']);
  assert.deepEqual(h.fields().map(field => Boolean(field.imageRecommendations)), [false,true]);
  h.fields()[0].onChange('unsaved-model'); await h.flush();
  const imageProfile = h.find('label').find(props => text({ props }).includes('图片模型 API 配置'));
  nodes({ props: imageProfile }).find(node => node.type === 'select').props.onChange({ target: { value: 'a' } }); await h.flush();
  assert.deepEqual(h.fields().map(field => field.profile.id), ['a', 'a']);
  assert.deepEqual(h.fields().map(field => field.value), ['unsaved-model', 'typed-image']);
  await h.find('form')[0].onSubmit({ preventDefault() {} }); await h.flush();
  assert.deepEqual(h.saves[0], { revision: 5, config: { ...agentConfig, textModel: 'unsaved-model', imageProfileId: 'a' } });
});

test('current workspace API mode never displays the unrelated fixed profile catalog or sends discovery requests', async t => {
  const h = settings(t, { ...agentConfig, apiConfigMode: 'off' }); await h.flush();
  assert.deepEqual(h.fields().map(field => field.profile), [undefined, undefined]);
  assert.ok(h.fields().every(field => !field.imageRecommendations));
  assert.ok(h.fields().every(field => field.unavailableHint.includes('工作区')));
  assert.deepEqual(h.saves, []);
});

test('Native Agent settings keep both Responses model catalogs unrestricted', async t => {
  const h = settings(t, { ...agentConfig, apiConfigMode: 'native' }); await h.flush();
  assert.ok(h.fields().every(field => !field.imageRecommendations));
  assert.deepEqual(h.saves, []);
});

test('incompatible or incomplete saved connections stay visible but never serve as Agent text catalogs', async t => {
  const profiles = [profile('a'), { ...profile('muse'), service_preset: 'muse' },
    { ...profile('gemini'), protocol: 'gemini_native' }, { ...profile('seedream'), protocol: 'seedream_native' },
    { ...profile('incomplete'), configured: false }];
  const h = settings(t, { ...agentConfig, textProfileId: 'muse', imageProfileId: 'muse' }, { profiles });
  await h.flush();
  const [textSelect, imageSelect] = h.find('select', p => p.value === 'muse');
  const disabled = props => nodes({ props }).filter(n => n.type === 'option' && n.props.disabled).map(n => n.props.value);
  assert.deepEqual(disabled(textSelect), ['muse', 'gemini', 'seedream', 'incomplete']);
  assert.deepEqual(disabled(imageSelect), []);
  assert.deepEqual(h.fields().map(field => field.profile?.id), [undefined, 'muse']);
  assert.ok(h.text().includes('文字配置待完善'));
  assert.equal(h.find('button', p => p.type === 'submit')[0].disabled, true);
  await h.find('form')[0].onSubmit({ preventDefault() {} }); await h.flush();
  assert.deepEqual(h.saves, []);
  textSelect.onChange({ target: { value: 'a' } }); await h.flush();
  assert.equal(h.find('button', p => p.type === 'submit')[0].disabled, false);
  assert.deepEqual(h.fields().map(field => field.profile?.id), ['a', 'muse']);
  assert.deepEqual(h.fields().map(field => field.value), ['typed-text', 'typed-image']);
  h.find('select', p => p.value === 'hybrid')[0].onChange({ target: { value: 'off' } });
  h.update({ workspaceProfileId: 'gemini', uiLanguage: 'en' }); await h.flush();
  assert.deepEqual(h.fields().map(field => field.profile?.id), [undefined, undefined]);
  assert.ok(h.text().includes('workspace'));
  assert.equal(h.saves.length, 0);
});

function liveSettings(t, config = agentConfig, profiles = [profile('a'), profile('b')]) {
  const target = new EventTarget(), reads = [], saves = [], pending = [], marker = () => null;
  let saveReply;
  const stored = { revision: 5, config, profiles, capabilities: { modes: ['off', 'native', 'hybrid'] },
    ready: true, issues: [], imageReady: true, imageIssues: [] };
  const api = {
    AgentApiError: Error,
    getAgentConfig(signal) {
      reads.push(signal);
      return pending.shift()?.promise ?? Promise.resolve(structuredClone(stored));
    },
    async saveAgentConfig(expectedRevision, draft) {
      saves.push({ expectedRevision, draft });
      if (saveReply) { const reply = saveReply; saveReply = undefined; return reply.promise; }
      if (expectedRevision !== stored.revision) throw Object.assign(Error('conflict'), { status: 409 });
      stored.config = draft; stored.revision++;
      return structuredClone(stored);
    },
  };
  const h = harness(t, settingsCode, { './AgentModelPicker': marker, '../../api/agentClient': api },
    { uiLanguage: 'zh_hans', active: true }, target);
  return { ...h, reads, saves, stored, fields: () => h.find(marker),
    notify: (name = 'ipl:agent-config-changed') => target.dispatchEvent(new Event(name)),
    deferRead() { const request = deferred(); pending.push(request); return request; },
    deferSave() { return saveReply = deferred(); },
    save: () => h.find('form')[0].onSubmit({ preventDefault() {} }),
    blocked: () => h.find('button', p => p.type === 'submit')[0].disabled };
}

for (const apiConfigMode of ['native', 'hybrid']) {
  test('dirty ' + apiConfigMode + ' settings reuse the repaired connection on return without discarding manual models', async t => {
    const config = { ...agentConfig, apiConfigMode };
    const h = liveSettings(t, config, [{ ...profile('a'), service_preset: 'muse' }, profile('b')]);
    await h.flush();
    assert.equal(h.blocked(), true);
    h.fields()[0].onChange('manual-text'); h.fields()[1].onChange('manual-image'); await h.flush();
    h.update({ active: false }); await h.flush();
    h.stored.profiles[0] = profile('a');
    h.update({ active: true }); await h.flush();
    assert.equal(h.reads.length, 2);
    assert.equal(h.blocked(), false);
    assert.deepEqual(h.fields().map(field => field.profile?.id), ['a', apiConfigMode === 'native' ? 'a' : 'b']);
    await h.save(); await h.flush();
    assert.deepEqual(h.saves, [{ expectedRevision: 5, draft: { ...config, textModel: 'manual-text', imageModel: 'manual-image' } }]);
    assert.equal(h.reads.length, 2, 'the save notification must not trigger a duplicate read');
  });
}

test('dirty settings react to changed, deleted and added connections while Hybrid image selection stays independent', async t => {
  const h = liveSettings(t); await h.flush();
  h.fields()[0].onChange('manual-text'); await h.flush();
  const muse = id => ({ ...profile(id), service_preset: 'muse' });
  for (const profiles of [[muse('a'), muse('b')], [muse('b'), profile('new')]]) {
    h.stored.profiles = profiles;
    h.notify(); await h.flush();
    assert.equal(h.fields()[0].profile, undefined);
    assert.equal(h.fields()[1].profile.service_preset, 'muse');
    assert.equal(h.fields()[1].profile.id, 'b');
    assert.equal(h.blocked(), true);
    await h.save(); await h.flush(); assert.deepEqual(h.saves, []);
  }
  const textSelect = h.find('select', p => p.value === 'a')[0];
  const options = nodes({ props: textSelect }).filter(node => node.type === 'option').map(node => node.props);
  assert.ok(options.find(option => option.value === 'a').disabled);
  assert.equal(options.find(option => option.value === 'new').disabled, false);
  textSelect.onChange({ target: { value: 'new' } }); await h.flush();
  await h.save(); await h.flush();
  assert.deepEqual(h.saves, [{ expectedRevision: 5, draft: { ...agentConfig, textModel: 'manual-text', textProfileId: 'new' } }]);
});

test('latest profile refresh wins across windows and the original revision still rejects conflicting saves', async t => {
  const h = liveSettings(t); await h.flush();
  h.fields()[0].onChange('manual-text'); await h.flush();
  const older = h.deferRead(), newer = h.deferRead();
  h.notify(); await h.flush();
  await h.save(); assert.deepEqual(h.saves, [], 'cannot save with a profile check pending');
  h.notify('focus'); await h.flush();
  assert.equal(h.reads.length, 3);
  h.stored.revision = 6; h.stored.config = { ...agentConfig, textModel: 'elsewhere' };
  h.stored.profiles = [profile('a'), { ...profile('b'), display_name: 'latest' }];
  newer.resolve(structuredClone(h.stored)); await h.flush();
  older.resolve({ ...h.stored, profiles: [{ ...profile('a'), service_preset: 'muse' }] }); await h.flush();
  assert.equal(h.fields()[1].profile.display_name, 'latest');
  await h.save(); await h.flush();
  assert.deepEqual(h.saves, [{ expectedRevision: 5, draft: { ...agentConfig, textModel: 'manual-text' } }]);
  assert.equal(h.stored.config.textModel, 'elsewhere'); assert.equal(h.fields()[0].value, 'manual-text');
  assert.match(h.text(), /其他窗口更新/);
  assert.deepEqual(h.events, []);
});

test('connection changes during a pending save refresh once after its receipt without another PUT', async t => {
  const h = liveSettings(t); await h.flush();
  h.fields()[0].onChange('saved-text'); await h.flush();
  const pending = h.deferSave();
  const saving = h.save(); await h.flush();
  h.stored.config = h.saves[0].draft; h.stored.revision++;
  const receipt = structuredClone(h.stored);
  h.stored.profiles[0].service_preset = 'muse';
  h.notify(); h.notify('focus'); await h.flush();
  assert.equal(h.reads.length, 1);
  pending.resolve(receipt); await saving; await h.flush();
  assert.equal(h.saves.length, 1); assert.equal(h.reads.length, 2);
  assert.equal(h.fields()[0].value, 'saved-text'); assert.equal(h.blocked(), true);
});

test('a delayed successful save followed by another window’s update adopts the latest form and revision', async t => {
  const h = liveSettings(t); await h.flush();
  h.fields()[0].onChange('local-v6'); await h.flush();
  const pending = h.deferSave();
  const saving = h.save(); await h.flush();
  const receipt = { ...structuredClone(h.stored), config: h.saves[0].draft, revision: 6 };
  h.stored.config = { ...agentConfig, textModel: 'remote-v7', imageModel: 'remote-image' };
  h.stored.revision = 7;
  h.notify('focus'); await h.flush();
  pending.resolve(receipt); await saving; await h.flush();
  assert.equal(h.reads.length, 2); assert.equal(h.saves.length, 1);
  assert.deepEqual(h.fields().map(f => f.value), ['remote-v7', 'remote-image']);
  assert.doesNotMatch(h.text(), /已保存本地配置|放弃修改/);
  h.fields()[0].onChange('local-v8'); await h.flush();
  await h.save(); await h.flush();
  assert.deepEqual(h.saves[1], { expectedRevision: 7, draft: { ...agentConfig, textModel: 'local-v8', imageModel: 'remote-image' } });
  assert.equal(h.stored.revision, 8);
});

test('a failed save preserves the unsaved form and original revision across a deferred profile refresh', async t => {
  const h = liveSettings(t); await h.flush();
  h.fields()[0].onChange('local-draft'); await h.flush();
  const pending = h.deferSave();
  const saving = h.save(); await h.flush();
  h.stored.config = { ...agentConfig, textModel: 'remote' }; h.stored.revision = 6;
  h.stored.profiles[1].display_name = 'Current profile';
  h.notify('focus'); await h.flush();
  pending.reject(Object.assign(Error('conflict'), { status: 409 })); await saving; await h.flush();
  assert.equal(h.reads.length, 2); assert.equal(h.saves.length, 1); assert.equal(h.events.length, 0);
  assert.equal(h.fields()[0].value, 'local-draft'); assert.equal(h.fields()[1].profile.display_name, 'Current profile');
  assert.match(h.text(), /其他窗口更新/);
  await h.save(); await h.flush();
  assert.equal(h.saves[1].expectedRevision, 5); assert.equal(h.stored.config.textModel, 'remote');
});

for (const when of ['before receipt', 'during refresh']) {
  test('edits ' + when + ' survive the save and later refresh without silent rebasing', async t => {
    const h = liveSettings(t); await h.flush();
    h.fields()[0].onChange('submitted'); await h.flush();
    const pending = h.deferSave(), read = h.deferRead();
    const saving = h.save(); await h.flush();
    h.notify('focus'); await h.flush();
    const edit = async () => { h.fields()[0].onChange('new draft'); await h.flush(); };
    if (when === 'before receipt') await edit();
    pending.resolve({ ...structuredClone(h.stored), config: h.saves[0].draft, revision: 6 });
    await saving; await h.flush();
    if (when === 'during refresh') await edit();
    h.stored.config = { ...agentConfig, textModel: 'remote' }; h.stored.revision = 7;
    read.resolve(structuredClone(h.stored)); await h.flush();
    assert.equal(h.fields()[0].value, 'new draft');
    assert.equal(h.saves.length, 1); assert.equal(h.reads.length, 2);
    await h.save(); await h.flush();
    assert.equal(h.saves[1].expectedRevision, 6);
    assert.equal(h.stored.config.textModel, 'remote'); assert.match(h.text(), /其他窗口更新/);
  });
}

test('a failed connections read blocks stale saves but allows a draft-preserving refresh', async t => {
  const h = liveSettings(t); await h.flush();
  h.fields()[0].onChange('manual-text'); await h.flush();
  const failure = h.deferRead(); h.notify(); await h.flush();
  assert.equal(h.reads.length, 2);
  failure.reject(Error('private server response')); await h.flush();
  assert.equal(h.blocked(), true); assert.doesNotMatch(h.text(), /private server response/);
  await h.save(); assert.deepEqual(h.saves, []);
  const refresh = h.find('button', p => text({ props: p }) === '刷新连接')[0];
  assert.equal(refresh.disabled, false); refresh.onClick(); await h.flush();
  assert.equal(h.fields()[0].value, 'manual-text'); assert.equal(h.blocked(), false);
});

test('current API mode follows the supplied workspace profile rather than the independently saved text profile', async t => {
  const h = settings(t, { ...agentConfig, apiConfigMode: 'off', textProfileId: 'a' }); await h.flush();
  h.update({ workspaceProfileId: 'b' }); await h.flush();
  assert.deepEqual(h.fields().map(field => field.profile?.id), ['b', 'b']);
  assert.deepEqual(h.fields().map(field => field.value), ['typed-text', 'typed-image']);
  h.fields()[0].onChange('manual-unsaved'); await h.flush();
  h.update({ workspaceProfileId: 'a' }); await h.flush();
  assert.deepEqual(h.fields().map(field => field.profile?.id), ['a', 'a']);
  assert.deepEqual(h.fields().map(field => field.value), ['manual-unsaved', 'typed-image']);
  h.update({ workspaceProfileId: undefined }); await h.flush();
  assert.deepEqual(h.fields().map(field => field.profile), [undefined, undefined]);
  assert.deepEqual(h.saves, []);
});

test('saved text and image readiness are displayed separately without exposing arbitrary errors or implying unsaved edits are applied', async t => {
  const h = settings(t, agentConfig, { imageReady: false, imageIssues: [{ field: 'imageProfileId', message: 'sensitive-upstream-detail' }] });
  await h.flush();
  const statusText = () => h.find('div', props => props.className === 'settings-status').map(props => text({ props })).join('');
  assert.ok(statusText().includes('已保存配置'));
  assert.ok(statusText().includes('文字配置可用'));
  assert.ok(statusText().includes('图片配置待完善'));
  assert.ok(statusText().includes('请选择已配置的图片 API 配置'));
  assert.ok(statusText().includes('仍可进行纯文字对话'));
  assert.ok(!statusText().includes('sensitive-upstream-detail'));
  const mode = h.find('select', props => props.value === 'hybrid')[0];
  mode.onChange({ target: { value: 'native' } }); await h.flush();
  assert.ok(statusText().includes('未保存的修改尚未应用'));
  assert.ok(statusText().includes('图片配置待完善'), 'saved hybrid status must not claim draft native settings have taken effect');
  assert.equal(h.find('fieldset')[0].disabled, false, 'image readiness must not disable the editable text configuration');
});

test('missing text readiness is not described as a ready text-only configuration', async t => {
  const h = settings(t, agentConfig, { ready: false, issues: [{ field: 'textModel' }], imageReady: false, imageIssues: [] }); await h.flush();
  const statusText = h.find('div', props => props.className === 'settings-status').map(props => text({ props })).join('');
  assert.ok(statusText.includes('文字配置待完善'));
  assert.ok(statusText.includes('先完善文字配置'));
  assert.ok(!statusText.includes('仍可进行纯文字对话'));
});

test('professional workflow switch uses the actual client to persist only the chosen setting without paid calls', async t => {
  const clientCode = ts.transpileModule(await readFile(new URL('../frontend/src/api/agentClient.ts', import.meta.url), 'utf8'), { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } }).outputText;
  const calls = [], marker = () => null;
  let stored = { revision: 5, config: { ...agentConfig }, profiles: [profile('a'), profile('b')], capabilities: { modes: ['off', 'native', 'hybrid'], maxToolRounds: 50, maxImageJobs: 20, webSearch: true }, ready: true, issues: [], imageReady: true, imageIssues: [] };
  const module = { exports: {} };
  const fetchLocal = async (url, init) => {
    assert.equal(url, '/api/agent/config', 'settings may never dispatch text, image, search, or discovery calls');
    calls.push(init.method || 'GET');
    if (init.method === 'PUT') {
      const payload = JSON.parse(init.body);
      assert.equal(payload.expectedRevision, stored.revision);
      stored = { ...stored, revision: stored.revision + 1, config: payload.config };
    }
    return { ok: true, json: async () => structuredClone(stored) };
  };
  const progressCode = ts.transpileModule(await readFile(new URL('../frontend/src/api/agentProgress.ts', import.meta.url), 'utf8'), { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } }).outputText;
  const progress = { exports: {} }; new Function('module', 'exports', progressCode)(progress, progress.exports);
  new Function('require', 'module', 'exports', 'fetch', clientCode)(name => { assert.equal(name, './agentProgress'); return progress.exports; }, module, module.exports, fetchLocal);
  const open = () => harness(t, settingsCode, { './AgentModelPicker': marker, '../../api/agentClient': module.exports }, { uiLanguage: 'zh_hans', active: true });
  let h = open(); await h.flush();
  const switchFor = current => current.all().find(node => node.type === 'label' && text(node).includes('启用图片提示词专业工作流')).props.children.find(node => node.type === 'input').props;
  assert.equal(switchFor(h).checked, true);
  assert.match(h.text(), /关闭后仍可正常聊天、分析图片/);
  switchFor(h).onChange({ target: { checked: false } }); await h.flush();
  assert.equal(stored.config.professionalPromptWorkflows, true, 'unsaved choices must not apply');
  assert.deepEqual(calls, ['GET']);
  await h.find('form')[0].onSubmit({ preventDefault() {} }); await h.flush();
  assert.deepEqual(stored.config, { ...agentConfig, professionalPromptWorkflows: false });
  assert.deepEqual(h.events.map(event => event.type), ['ipl:agent-config-changed']);
  assert.match(h.text(), /没有发送模型请求/);
  h.unmount();
  h = open(); await h.flush();
  assert.equal(switchFor(h).checked, false, 'reopening reads the persisted preference');
  switchFor(h).onChange({ target: { checked: true } }); await h.flush();
  await h.find('form')[0].onSubmit({ preventDefault() {} }); await h.flush();
  assert.deepEqual(stored.config, agentConfig);
  assert.deepEqual(calls, ['GET', 'PUT', 'GET', 'PUT']);
});

test('unsaved workflow choice follows existing discard and inactive settings rules', async t => {
  const h = settings(t); await h.flush();
  const control = () => h.all().find(node => node.type === 'label' && text(node).includes('启用图片提示词专业工作流')).props.children.find(node => node.type === 'input').props;
  control().onChange({ target: { checked: false } }); await h.flush();
  h.fields()[0].onChange('unsaved-text-model'); await h.flush();
  h.update({ active: false }); await h.flush(); h.update({ active: true }); await h.flush();
  assert.equal(control().checked, false);
  assert.equal(h.fields()[0].value, 'unsaved-text-model');
  h.find('button', props => text({ props }) === '放弃修改')[0].onClick(); await h.flush();
  assert.equal(control().checked, true);
  assert.equal(h.fields()[0].value, agentConfig.textModel);
  assert.deepEqual(h.saves, []);
});

test('a successful delayed settings save survives close and notifies the application without updating either unmounted or reopened draft UI', async t => {
  const pending = deferred(), signals = [], marker = () => null;
  const value = { revision: 5, config: agentConfig, profiles: [profile('a'), profile('b')], capabilities: { modes: ['off', 'native', 'hybrid'], maxToolRounds: 50, maxImageJobs: 20 }, ready: true, issues: [], imageReady: true, imageIssues: [] };
  const api = { AgentApiError: Error, getAgentConfig: async () => value, saveAgentConfig(revision, config, signal) { signals.push(signal); return pending.promise; } };
  const open = () => harness(t, settingsCode, { './AgentModelPicker': marker, '../../api/agentClient': api }, { uiLanguage: 'zh_hans', active: true });
  const first = open(); await first.flush();
  first.find(marker)[0].onChange('saved-after-close'); await first.flush();
  const saving = first.find('form')[0].onSubmit({ preventDefault() {} }); await first.flush(); first.unmount();
  const reopened = open(); await reopened.flush();
  reopened.find(marker)[0].onChange('new-unsaved-draft'); await reopened.flush();
  pending.resolve({ ...value, revision: 6, config: { ...agentConfig, textModel: 'saved-after-close' } });
  await saving; await first.flush(); await reopened.flush();
  assert.equal(signals.length, 1, 'a save must never be automatically replayed');
  assert.equal(signals[0]?.aborted || false, false, 'unmount must not discard the saved configuration receipt');
  assert.deepEqual(first.events.map(event => event.type), ['ipl:agent-config-changed']);
  assert.equal(first.lateUpdates, 0);
  assert.equal(reopened.find(marker)[0].value, 'new-unsaved-draft');
  assert.deepEqual(reopened.events, []);
});

test('failed settings saves after close do not announce success or replay and reads still abort on unmount', async t => {
  const saveReply = deferred(), readReply = deferred(), reads = [], saves = [];
  const value = { revision: 5, config: agentConfig, profiles: [profile('a'), profile('b')], capabilities: { modes: ['off', 'native', 'hybrid'] }, ready: true, issues: [] };
  const api = { AgentApiError: Error, getAgentConfig(signal) { reads.push(signal); return reads.length === 1 ? Promise.resolve(value) : readReply.promise; }, saveAgentConfig(...args) { saves.push(args); return saveReply.promise; } };
  const open = () => harness(t, settingsCode, { './AgentModelPicker': () => null, '../../api/agentClient': api }, { uiLanguage: 'zh_hans', active: true });
  const first = open(); await first.flush();
  const saving = first.find('form')[0].onSubmit({ preventDefault() {} }); first.unmount();
  saveReply.reject(Error('unconfirmed response')); await saving; await first.flush();
  assert.equal(saves.length, 1); assert.deepEqual(first.events, []); assert.equal(first.lateUpdates, 0);
  const loading = open(); loading.unmount();
  assert.equal(reads[1].aborted, true);
  readReply.resolve(value); await loading.flush();
  assert.deepEqual(loading.events, []); assert.equal(loading.lateUpdates, 0);
});

test('Muse Hybrid options show only Muse controls and switching from generic resets pending image parameters explicitly',async t=>{
 const h=imageOptions(t);await h.flush();const config=structuredClone(h.config);config.profiles.push({...profile('muse'),model:'muse-image',service_preset:'muse'});
 h.update({config});await h.flush();h.fields().find(field=>field.label==='生图供应商').onChange('muse');await h.flush();
 const changed=h.changes.at(-1);assert.equal(changed.imageConfig.profileId,'muse');assert.equal(changed.imageConfig.model,'muse-image');
 assert.equal(changed.params.service_preset,'muse');assert.equal(changed.params.requested_aspect_ratio,'auto');assert.equal(changed.params.output_format,'auto');assert.equal(changed.sizeMode,undefined);
 const control=h.find('NativeImageParameters')[0];assert.equal(control.servicePreset,'muse');
 assert.equal(h.fields().find(field=>field.label==='图片质量'),undefined);assert.equal(h.fields().find(field=>field.label==='图片背景'),undefined);
 control.onChange({requested_aspect_ratio:'4:3',size:'auto',quality:'auto',background:'auto',output_format:'auto'});await h.flush();
 assert.equal(h.changes.at(-1).params.requested_aspect_ratio,'4:3');assert.equal(h.changes.at(-1).params.service_preset,'muse');assert.equal(h.sizes.length,0);
 assert.equal(config.config.textProfileId,'a');assert.equal(config.config.textModel,'text-model');
});

test('saved Muse model IDs remain a complete text catalog but image recommendations use documented roles',async t=>{
 const saved={...profile('muse',{models:[],fetched_at:null,checked_at:null,error:null}),service_preset:'muse',model:'muse-image',models:['muse-image','muse-spark','muse-video']};
 const h=picker(t,{profile:saved,imageRecommendations:true,value:'muse-image'});h.cache.set('muse',{models:[],fetched_at:null,checked_at:null,error:null});await h.flush();h.open();await h.flush();
 let options=h.find('button',p=>p.role==='option');assert.equal(options.length,1);assert.ok(text({props:options[0]}).includes('muse-image'));assert.ok(text({props:options[0]}).includes('文档参考'));
 h.update({imageRecommendations:false});await h.flush();options=h.find('button',p=>p.role==='option');
 assert.equal(options.length,3);assert.ok(options.some(p=>text({props:p}).includes('muse-spark')));assert.ok(options.some(p=>text({props:p}).includes('视频')));
 assert.equal(saved.model_catalog.fetched_at,null);assert.equal(h.calls.some(([kind])=>kind==='refresh'),false);
});
