import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import ts from 'typescript';
import { localRecoveryDependencies } from './helpers/local-result-recovery.mjs';

async function compile(path) { return ts.transpileModule(await readFile(new URL(path, import.meta.url), 'utf8'), { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX } }).outputText; }
function evaluate(js, dependencies, globals = {}) { const module = { exports: {} }; new Function('require', 'module', 'exports', ...Object.keys(globals), js)(name => { if (name in localRecoveryDependencies) return localRecoveryDependencies[name]; assert.ok(name in dependencies, name); return dependencies[name]; }, module, module.exports, ...Object.values(globals)); return module.exports; }
const code = await compile('../frontend/src/components/agent/AgentImageRetryButton.tsx');
const retryUtility = evaluate(await compile('../frontend/src/utils/playground/agentImageRetry.ts'), {});
const recipeUtility = evaluate(await compile('../frontend/src/utils/recipeInputs.ts'), {});
const compatibleUtility = evaluate(await compile('../frontend/src/utils/compatibleRecipe.ts'), {});
const clientCode = await compile('../frontend/src/api/agentClient.ts');
const progress = evaluate(await compile('../frontend/src/api/agentProgress.ts'), {});
const nodes = node => !node || typeof node !== 'object' ? [] : [node, ...[node.props?.children].flat(Infinity).flatMap(nodes)];
const text = node => typeof node === 'string' ? node : Array.isArray(node) ? node.map(text).join('') : node && typeof node === 'object' ? text(node.props?.children) : '';
const deferred = () => { let resolve, reject; const promise = new Promise((yes, no) => { resolve = yes; reject = no; }); return { promise, resolve, reject }; };
const config = () => ({ revision: 3, config: { apiConfigMode: 'hybrid', imageProfileId: 'a', imageModel: 'current-a' }, profiles: [{ id: 'a', display_name: 'Provider A', model: 'default-a', configured: true }, { id: 'b', display_name: 'Provider B', model: 'default-b', configured: true }] });
const job = () => ({ id: 'failed-job', provider: 'openai_compatible', status: 'failed', prompt_text: '  Actual execution prompt\n\nnot the original user question  ', parameters: { size: '1536x1024', quality: 'high', output_format: 'webp', output_compression: 0, background: 'opaque', moderation: 'low' } });
function harness(t, initialProps = {}, options = {}) {
  const slots = [], effects = [], posts = [], reads = [], receipts = [], jobReads = [], imageReads = [];
  const storage = options.storage || new Map();
  let cursor = 0, dirty = false, tree, unmounted = false, late = 0, id = 0;
  const hooks = {
    useState(value) { const i = cursor++; if (!(i in slots)) slots[i] = typeof value === 'function' ? value() : value; return [slots[i], next => { if (unmounted) late++; slots[i] = typeof next === 'function' ? next(slots[i]) : next; dirty = true; }]; },
    useRef(value) { const i = cursor++; return slots[i] ||= { current: value }; },
    useEffect(effect, deps) { const i = cursor++, old = slots[i]; if (!old || deps.some((value, n) => value !== old.deps[n])) { effects.push(() => { old?.cleanup?.(); slots[i].cleanup = effect(); }); slots[i] = { deps }; } },
  };
  class AgentApiError extends Error { constructor(status, message) { super(message); this.status = status; } }
  const api = {
    retryImage: (jobId, payload) => { posts.push({ jobId, payload }); return options.post?.(jobId, payload) ?? Promise.resolve({ retryId: payload.retryId, sourceJobId: jobId, job: { id: 'new-job', status: 'queued' } }); },
    imageRetryReceipt: (retryId, conversationId) => { reads.push({ retryId, conversationId }); return options.read?.(retryId, conversationId) ?? Promise.resolve({ retryId, sourceJobId: 'failed-job', job: { id: 'new-job', status: 'queued' } }); },
    submit: () => { throw new Error('Retry must not call text planning'); },
  };
  const jsx = (type, props) => ({ type, props });
  const dependencies = { react: hooks, 'react/jsx-runtime': { jsx, jsxs: jsx }, 'lucide-react': { LoaderCircle: 'loading-icon', RotateCcw: 'retry-icon' },
    '../../api/client': { api: { generationJob: id => { jobReads.push(id); return options.readJob?.(id) ?? Promise.resolve(job()); } }, mediaUrl: path => `/media/${path}` },
    '../../utils/recipeInputs': recipeUtility, '../../utils/compatibleRecipe': compatibleUtility,
    '../../api/agentClient': { AgentApiError, agentApi: api }, '../../utils/playground/agentImageRetry': retryUtility };
  class MockImage { src = ''; naturalWidth = options.width ?? 1024; naturalHeight = options.height ?? 768; decode() { imageReads.push(this.src); return options.decode?.(this) ?? Promise.resolve(); } }
  const Component = evaluate(code, dependencies, { Image: MockImage, crypto: { randomUUID: () => `retry-${++id}` }, localStorage: { getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value) } }).default;
  const props = { job: job(), config: config(), params: { size: '1024x1024', quality: 'low', output_format: 'png', background: 'auto' }, conversationId: 'conversation', onReceipt: value => receipts.push(value), ...initialProps };
  const render = () => { cursor = 0; dirty = false; tree = Component(props); effects.splice(0).forEach(effect => effect()); };
  const flush = async () => { for (let n = 0; n < 24; n++) { if (dirty && !unmounted) render(); await Promise.resolve(); } };
  const find = (type, label) => nodes(tree).find(node => node.type === type && (!label || node.props.label === label || node.props['aria-label'] === label || text(node) === label))?.props;
  const unmount = () => { unmounted = true; slots.forEach(slot => slot?.cleanup?.()); };
  render(); t.after(() => { if (!unmounted) unmount(); });
  return { posts, reads, receipts, storage, jobReads, imageReads, flush, find, unmount, AgentApiError, update(next) { Object.assign(props, next); render(); }, text: () => text(tree), get late() { return late; } };
}

test('a failed image with an unknown outcome cannot submit another paid retry', async t => {
  const h = harness(t, { job: { ...job(), metadata: { failure: { outcomeUnknown: true } } } });
  await h.flush();
  assert.equal(h.find('button', '重试图片'), undefined);
  assert.equal(h.posts.length, 0);
});

test('actual Agent retry button delegates retained-result evidence to local recovery without creating a paid identity', async t => {
  const original={...job(),metadata:{local_result_recovery:{state:'pending',message:'图片已取得，本地保存记录待恢复。',can_recover:true}}};
  const recovered=[];const h=harness(t,{job:original,onRecovered:value=>recovered.push(value)});await h.flush();
  assert.equal(h.find('button','重试图片'),undefined);
  const local=h.find('local-result-recovery');assert.ok(local);const result={...original,status:'succeeded',metadata:{}};
  local.onRecovered(result);assert.deepEqual(recovered,[result]);assert.deepEqual(h.posts,[]);assert.deepEqual(h.reads,[]);assert.equal(h.storage.size,0);
});

test('production API uses retry-current, receipt GET and branch PATCH without automatic paid retries', async () => {
  const calls = [];
  const client = evaluate(clientCode, { './agentProgress': progress }, { fetch: async (url, init) => { calls.push([url, init]); if (url.endsWith('/retry-current')) throw new TypeError('unknown outcome'); return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } }); } });
  await assert.rejects(client.agentApi.retryImage('job/1', { retryId: 'retry', confirmed: true }));
  await client.agentApi.imageRetryReceipt('retry/1', 'conversation/1');
  const context = { expectedRevision: 4, branchRoundId: 'branch', taskRevision: 2, operations: [
    { op: 'set_target', ref: { kind: 'job', jobId: 'original' } },
    { op: 'set_auxiliaries', auxiliaries: [{ ref: { kind: 'upload', uploadId: 'light' }, role: 'lighting' }] },
    { op: 'set_prompt', text: job().prompt_text, kind: 'selected' },
  ] };
  await client.agentApi.updateTaskContext('conversation/1', context);
  assert.equal(calls.length, 3); assert.equal(calls[0][0], '/api/generation-jobs/job%2F1/retry-current');
  assert.equal(calls[1][0], '/api/generation-jobs/retry-submissions/retry%2F1?conversation_id=conversation%2F1'); assert.equal(calls[1][1].body, undefined);
  assert.equal(calls[2][0], '/api/agent/conversations/conversation%2F1/task-context');
  assert.equal(calls[2][1].method, 'PATCH'); assert.deepEqual(JSON.parse(calls[2][1].body), context);
});

for (const status of ['succeeded', 'failed']) test(`retrying a ${status} image twice submits once with current controls and original identity`, async t => {
  const pending = deferred(), original = { ...job(), status, parameters: { ...job().parameters, input_images: [{ result_path: 'generation-references/original.png', name: 'original-ref' }] } };
  const before = structuredClone(original);
  const params = { size: '2048x2048', quality: 'max', output_format: 'jpeg', output_compression: status === 'failed' ? 0 : 67, background: 'opaque' };
  const h = harness(t, { job: original, params, selection: { profileId: 'b', model: 'chosen-model' } }, { post: () => pending.promise });
  await h.flush();
  assert.equal(h.posts.length, 0);
  const retry = h.find('button', '重试图片'); retry.onClick(); retry.onClick(); await h.flush();
  assert.equal(h.posts.length, 1);
  assert.deepEqual(h.posts[0], { jobId: original.id, payload: { retryId: 'retry-1', conversationId: 'conversation', configRevision: 3,
    imageConfig: { profileId: 'b', model: 'chosen-model' }, params, confirmed: true } });
  assert.deepEqual(original, before);
  assert.equal(Object.hasOwn(h.posts[0].payload, 'refs'), false);
  assert.equal(Object.hasOwn(h.posts[0].payload, 'prompt'), false);
  assert.equal(h.find('button', '检查图片重试状态').disabled, true);
  pending.resolve({ retryId: 'retry-1', sourceJobId: original.id, job: { id: 'retry-result', status: 'queued' } }); await h.flush();
  assert.equal(h.receipts.length, 1); assert.equal(h.reads.length, 0);
});

for (const provider of ['agent_native', 'agent_native_batch']) test(`${provider} retry keeps native routing and current shared parameters`, async t => {
  const current = config(); current.config = { ...current.config, apiConfigMode: 'native', textProfileId: 'text', textModel: 'responses', imageModel: 'old-image-model' };
  const h = harness(t, { job: { ...job(), provider }, config: current, selection: { profileId: 'unused-gallery-profile', model: '' } });
  h.find('button', '重试图片').onClick(); await h.flush();
  assert.equal(h.posts.length, 1);
  assert.deepEqual(h.posts[0].payload.imageConfig, { profileId: null, model: '' });
  assert.deepEqual(h.posts[0].payload.params, { size: '1024x1024', quality: 'low', output_format: 'png', background: 'auto' });
});

test('uncertain retry remains GET-only and readable after current settings become disabled', async t => {
  let checks = 0, h;
  h = harness(t, {}, { post: async () => { throw new TypeError('connection lost'); }, read: async retryId => {
    if (++checks === 1) throw new h.AgentApiError(404, 'Not yet confirmed');
    return { retryId, sourceJobId: 'failed-job', job: { id: 'original-receipt', status: 'queued' } };
  } });
  h.find('button', '重试图片').onClick(); await h.flush();
  assert.equal(h.posts.length, 1); assert.match(h.text(), /结果尚未确认/);
  h.update({ disabled: true, config: { ...config(), config: { ...config().config, apiConfigMode: 'off' } } }); await h.flush();
  assert.equal(h.find('button', '检查图片重试状态').disabled, false);
  h.find('button', '检查图片重试状态').onClick(); await h.flush();
  assert.equal(h.posts.length, 1); assert.equal(retryUtility.readImageRetries({ getItem: key => h.storage.get(key) }).length, 1);
  h.find('button', '检查图片重试状态').onClick(); await h.flush();
  assert.deepEqual(h.reads, [{ retryId: 'retry-1', conversationId: 'conversation' }, { retryId: 'retry-1', conversationId: 'conversation' }]);
  assert.equal(h.posts.length, 1); assert.equal(h.receipts[0].job.id, 'original-receipt');
  assert.equal(retryUtility.readImageRetries({ getItem: key => h.storage.get(key) }).length, 0);
  assert.equal(h.find('button', '重试图片').disabled, true);
});

test('disabled fresh retry icon cannot post or create a journal identity', async t => {
  const h = harness(t, { disabled: true });
  h.find('button', '重试图片').onClick(); await h.flush();
  assert.equal(h.posts.length, 0); assert.equal(h.reads.length, 0);
  assert.equal(retryUtility.readImageRetries({ getItem: key => h.storage.get(key) }).length, 0);
});

test('late icon receipt clears its journal without updating an unmounted view', async t => {
  const pending = deferred(), h = harness(t, {}, { post: () => pending.promise });
  h.find('button', '重试图片').onClick(); await h.flush(); h.unmount();
  pending.resolve({ retryId: 'retry-1', sourceJobId: 'failed-job', job: { id: 'known', status: 'queued' } }); await h.flush();
  assert.equal(h.late, 0); assert.equal(h.receipts.length, 0);
  assert.equal(retryUtility.readImageRetries({ getItem: key => h.storage.get(key) }).length, 0);
});

test('unknown icon submission survives unmount and disabled reload with the same receipt identity', async t => {
  const pending = deferred(), storage = new Map(), first = harness(t, {}, { storage, post: () => pending.promise });
  first.find('button', '重试图片').onClick(); await first.flush(); first.unmount();
  pending.reject(new TypeError('connection lost')); await first.flush();
  assert.equal(first.late, 0); assert.equal(retryUtility.readImageRetries({ getItem: key => storage.get(key) }).length, 1);
  const next = harness(t, { disabled: true }, { storage }); await next.flush();
  assert.equal(next.posts.length, 0); assert.equal(next.reads.length, 0);
  next.find('button', '检查图片重试状态').onClick(); await next.flush();
  assert.deepEqual(next.reads, [{ retryId: 'retry-1', conversationId: 'conversation' }]);
  assert.equal(next.posts.length, 0); assert.equal(next.receipts.length, 1);
});

test('automatic 4K retry reads the original frozen image and freezes settings before the read', async t => {
  const pending = deferred(), params = { size: 'auto', quality: 'max', output_format: 'webp' };
  const h = harness(t, { sizeMode: 'auto4k', params, selection: { profileId: 'b', model: 'clicked-model' } }, { readJob: () => pending.promise });
  h.find('button', '重试图片').onClick(); await h.flush();
  assert.deepEqual(h.jobReads, ['failed-job']); assert.equal(h.posts.length, 0);
  h.update({ config: { ...config(), revision: 99 }, params: { ...params, quality: 'low' }, selection: { profileId: 'a', model: 'newer-model' } });
  const original = { ...job(), prompt_text: 'Original prompt without a ratio', mode: 'image_edit', parameters: { input_images: [{ name: 'original', result_path: 'generation-references/original.png' }] } };
  const before = structuredClone(original); pending.resolve(original); await h.flush();
  assert.deepEqual(h.imageReads, ['/media/generation-references/original.png']);
  assert.equal(h.posts.length, 1); assert.equal(h.posts[0].payload.configRevision, 3);
  assert.deepEqual(h.posts[0].payload.imageConfig, { profileId: 'b', model: 'clicked-model' });
  assert.deepEqual(h.posts[0].payload.params, { ...params, size: '3264x2448' });
  assert.deepEqual(original, before);
});

test('automatic 4K retry honors the original prompt ratio before reading any reference image', async t => {
  const h = harness(t, { sizeMode: 'auto4k' }, { readJob: async () => ({ ...job(), prompt_text: '原图比例 16:9', parameters: { input_images: [{ result_path: 'generation-references/original.png' }] } }) });
  h.find('button', '重试图片').onClick(); await h.flush();
  assert.deepEqual(h.imageReads, []); assert.equal(h.posts[0].payload.params.size, '3840x2160');
});

test('automatic 4K retry blocks a missing original reference without falling back to draft images', async t => {
  const h = harness(t, { sizeMode: 'auto4k' }, { readJob: async () => ({ ...job(), mode: 'image_edit', parameters: { input_images: [] } }) });
  h.find('button', '重试图片').onClick(); await h.flush();
  assert.equal(h.posts.length, 0); assert.match(h.text(), /原参考图缺失/);
  assert.equal(retryUtility.readImageRetries({ getItem: key => h.storage.get(key) }).length, 0);
});

test('unmount during automatic 4K preflight never creates a paid submission or journal', async t => {
  const pending = deferred(), h = harness(t, { sizeMode: 'auto4k' }, { readJob: () => pending.promise });
  h.find('button', '重试图片').onClick(); await h.flush(); h.unmount();
  pending.resolve({ ...job(), prompt_text: 'Original prompt ratio 16:9' }); await h.flush();
  assert.equal(h.posts.length, 0); assert.equal(h.late, 0);
  assert.equal(retryUtility.readImageRetries({ getItem: key => h.storage.get(key) }).length, 0);
});
