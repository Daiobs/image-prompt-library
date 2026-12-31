import type { GenerationSetCount } from '../types';

// localStorage coordinates identical requests and the current saved draft
// across tabs. A session pointer stays valid even if another tab checks it.
// No journal contains prompts, pixels, file paths or credentials.
const prefix = 'ipl.generation.pending.v1.';
const composerPrefix = 'ipl.generation.composer.v1.';
const draftPrefix = 'ipl.generation.draft.v1.';
const inflight = new Map<string, Promise<unknown>>();
const memory = new Map<string, string>();

function pending(key: string) {
  return typeof window === 'undefined' ? memory.get(key) : window.localStorage.getItem(key);
}

function remember(key: string, id: string) {
  if (typeof window === 'undefined') memory.set(key, id);
  else window.localStorage.setItem(key, id);
}

export type GenerationComposer = 'gallery' | 'panel' | `local-edit-${string}`;
type GenerationTarget = { composer: GenerationComposer | undefined; setCount?: GenerationSetCount; draftId?: string };
type AcceptanceTarget = { jobId: string; itemId?: string };
export type PendingSubmission = { key: string; id: string; acceptance?: AcceptanceTarget } & Partial<GenerationTarget>;

function parseGeneration(raw: string | null, composer: GenerationComposer): PendingSubmission | undefined {
  if (!raw) return;
  const action: PendingSubmission = JSON.parse(raw);
  if (action.composer !== composer || action.acceptance !== undefined || !action.key.startsWith(prefix)
    || !/^[0-9a-f]{64}$/.test(action.key.slice(prefix.length))
    || !/^[a-zA-Z0-9_-]{1,100}$/.test(action.id)
    || (action.draftId !== undefined && !/^[a-f0-9-]{36}$/.test(action.draftId))
    || (action.setCount !== undefined && ![1, 3, 5, 10].includes(action.setCount))) return;
  return action;
}

// A masked edit has no persisted draft. Its selected parent is the stable
// scope for outstanding receipts, even if the user closes the original tab.
function receiptScope(composer?: GenerationComposer, draftId?: string) {
  if (composer?.startsWith('local-edit-')) return composerPrefix + composer;
  return draftId ? draftPrefix + draftId : undefined;
}

function savedGeneration(composer: GenerationComposer, draftId?: string) {
  const scope = receiptScope(composer, draftId);
  if (!scope || typeof window === 'undefined') return;
  const raw = window.localStorage.getItem(scope);
  if (!raw) return;
  const action = parseGeneration(raw, composer);
  if (!action || action.draftId !== draftId) throw new Error('Invalid draft receipt');
  return action;
}

export function pendingGeneration(composer: GenerationComposer, draftId?: string): PendingSubmission | undefined {
  if (typeof window === 'undefined') return;
  try {
    return parseGeneration(window.sessionStorage.getItem(composerPrefix + composer), composer)
      ?? savedGeneration(composer, draftId);
  } catch { /* A disabled storage area must not prevent the composer from opening. */ }
}

export function releasePending({key, id, composer, draftId}: PendingSubmission) {
  if (!key.startsWith(prefix)) return;
  if (pending(key) === id) {
    if (typeof window === 'undefined') memory.delete(key);
    else window.localStorage.removeItem(key);
  }
  if (composer && typeof window !== 'undefined') {
    const current = pendingGeneration(composer);
    if (current?.key === key && current.id === id) window.sessionStorage.removeItem(composerPrefix + composer);
    const scope = receiptScope(composer, draftId);
    if (scope && savedGeneration(composer, draftId)?.id === id) window.localStorage.removeItem(scope);
  }
}

function validReceiptId(value: unknown) {
  return typeof value === 'string' && value.length > 0 && value.trim() === value;
}

async function decodeReceipt<T>(response: Response, {acceptance, setCount, composer}: PendingSubmission): Promise<T> {
  const value = await response.json();
  if (acceptance) {
    const job = value?.job, item = value?.item, images = item?.images;
    if (job?.id !== acceptance.jobId || job.status !== 'accepted' || !validReceiptId(job.accepted_image_id)
      || !validReceiptId(item?.id) || (acceptance.itemId !== undefined && item.id !== acceptance.itemId)
      || !Array.isArray(images) || !images.some(image => image?.id === job.accepted_image_id)) {
      throw new Error('返回的收录结果与原任务或目标条目不符，请检查历史记录。');
    }
  } else if (setCount !== undefined) {
    const jobs = value?.jobs, group = value?.generation_group_id;
    if (!validReceiptId(group) || value.total !== setCount || !Array.isArray(jobs) || jobs.length !== setCount
      || jobs.some((job, index) => !validReceiptId(job?.id) || job.generation_group_id !== group
        || job.generation_group_size !== setCount || job.generation_group_index !== index + 1)
      || new Set(jobs.map(job => job.id)).size !== setCount) {
      throw new Error('返回的批次与原提交不符，请检查历史记录。');
    }
  } else if (!validReceiptId(value?.id) || value.jobs !== undefined) {
    throw new Error('返回的任务与原提交不符，请检查历史记录。');
  } else if (composer?.startsWith('local-edit-') && (value.mode !== 'image_edit' || !value.parameters?.local_edit
    || value.metadata?.gallery_edit?.parent_id !== composer.slice('local-edit-'.length))) {
    throw new Error('局部编辑回执与原版本不符，请检查历史记录。');
  }
  return value;
}

export async function readSubmission<T>(action: PendingSubmission): Promise<T> {
  const { id } = action;
  if (!/^[a-zA-Z0-9_-]{1,100}$/.test(id)) throw new Error('提交标识无效，请检查历史记录。');
  const result = await fetch('/api/generation-jobs/submissions/' + id, { method: 'GET', cache: 'no-store' });
  if (!result.ok) {
    if (result.status === 409 && !action.composer) releasePending(action);
    throw Object.assign(new Error(result.status === 409 ? '原记录已变更，请查看历史。' : '暂未查到提交回执，请先核对历史。'), { status: result.status });
  }
  const receipt = await decodeReceipt<T>(result, action);
  releasePending(action);
  return receipt;
}

async function send<T>(key: string, url: string, body: string | undefined, errorText: (r:Response)=>Promise<string>,
                       destination?: GenerationTarget | AcceptanceTarget): Promise<T> {
  const target = destination && 'composer' in destination ? destination : undefined;
  const acceptance = destination && 'jobId' in destination ? destination : undefined;
  const storageUnavailable = () => Object.assign(
    new Error('无法保存本次提交标识，请允许浏览器存储并确认空间充足。'), {rejectedSubmission:true},
  );
  let outstanding, previous;
  try {
    if (target?.composer && typeof window !== 'undefined') {
      outstanding = parseGeneration(window.sessionStorage.getItem(composerPrefix + target.composer), target.composer)
        ?? savedGeneration(target.composer, target.draftId);
    }
    previous = outstanding?.id ?? pending(key);
    if (previous && !outstanding && target?.composer?.startsWith('local-edit-') && typeof window !== 'undefined') {
      // A pre-upgrade tab did not write a parent pointer. Preserve it on
      // discovery even if the receipt GET fails and this tab closes too.
      outstanding = {key, id:previous, composer:target.composer};
      window.localStorage.setItem(composerPrefix + target.composer, JSON.stringify(outstanding));
    }
  }
  catch { throw storageUnavailable(); }
  if (outstanding && outstanding.key !== key) {
    throw Object.assign(new Error('上次提交的结果尚未确认，请先检查原回执。'), {pendingSubmission: outstanding});
  }
  const action = outstanding ?? {key, id: previous || crypto.randomUUID(), ...target, acceptance};
  const uncertain = () => Object.assign(new Error('提交结果暂未确认，请先检查原回执。'), {pendingSubmission: action});
  if (target?.composer && typeof window !== 'undefined') {
    try {
      window.sessionStorage.setItem(composerPrefix + target.composer, JSON.stringify(action));
    } catch {
      throw storageUnavailable();
    }
  }
  if (previous) {
    try { return await readSubmission<T>(action); }
    catch (error) {
      if (!target?.composer && (error as {status?:number}).status === 409) throw error;
      // Only a user-initiated save may resume an interrupted local acceptance.
      // A missing receipt never authorizes another generation.
      if (!acceptance || (error as {status?:number}).status !== 404) throw uncertain();
    }
  }
  try {
    remember(key, action.id);
    const scope = receiptScope(action.composer, action.draftId);
    if (scope && typeof window !== 'undefined') {
      window.localStorage.setItem(scope, JSON.stringify(action));
    }
  }
  catch {
    try { releasePending(action); }
    catch { /* Storage is unavailable. No request was sent. */ }
    throw storageUnavailable();
  }
  let failure: string | undefined;
  try {
    const response = await fetch(url, {method:'POST', headers: {
      'Content-Type':'application/json', 'Idempotency-Key':action.id,
    }, body});
    if (response.ok) {
      const value = await decodeReceipt<T>(response, action);
      releasePending(action);
      return value;
    }
    // The first save may still own the lease. A 409 from an explicit resume
    // says nothing about its outcome. Keep that ID until a receipt resolves it.
    const conflictingResume = previous && acceptance && response.status === 409;
    if (!conflictingResume && [400,401,403,404,409,422].includes(response.status)) failure = await errorText(response);
  } catch { /* transport or decoding error: look up only, never repeat the POST */ }
  if (failure !== undefined) {
    releasePending(action);
    throw Object.assign(new Error(failure), {rejectedSubmission:true});
  }
  try { return await readSubmission<T>(action); }
  catch (error) {
    if (acceptance && (error as {status?:number}).status === 409) throw error;
    throw uncertain();
  }
}

function encodeBody(payload: unknown) {
  // Preserve array order, tolerate reordered properties after draft restore.
  return JSON.stringify(payload, (_field, value) => {
    return value && typeof value === 'object' && !Array.isArray(value)
      ? Object.fromEntries(Object.keys(value).sort().map(k => [k, value[k]])) : value;
  });
}

async function submissionKey(url: string, body?: string) {
  const bytes = new TextEncoder().encode(url + '\n' + (body ?? ''));
  const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', bytes));
  return prefix + Array.from(digest, b=>b.toString(16).padStart(2,'0')).join('');
}

// An already-open older tab only knows the inline request hash. Use that
// same lock and journal key in both directions, but POST the compact body.
// Keep only two digests so rechecking the same edit never re-encodes pixels.
let lastEdit: {compact: string; inline: string} | undefined;

export async function submitGenerationAction<T>(url: string, payload: unknown, errorText: (r:Response)=>Promise<string>,
                                                  target?: GenerationTarget | AcceptanceTarget, legacyEdit?: () => Promise<unknown>): Promise<T> {
  if (!globalThis.crypto?.subtle || !globalThis.crypto.randomUUID) {
    throw Object.assign(new Error('请使用 localhost 或 HTTPS 打开应用以安全记录提交。'), {rejectedSubmission:true});
  }
  const generation = target && 'composer' in target ? target : undefined;
  const body = encodeBody(payload);
  let key = await submissionKey(url, body);
  if (legacyEdit && generation?.composer?.startsWith('local-edit-')) {
    if (lastEdit?.compact !== key) {
      lastEdit = {compact:key, inline:await submissionKey(url, encodeBody(await legacyEdit()))};
    }
    key = lastEdit.inline;
  }
  const current = inflight.get(key);
  if (current) return current as Promise<T>;
  const run = () => send<T>(key, url, body, errorText, target);
  const locks = globalThis.navigator?.locks;
  const guarded = (name: string, submit: () => Promise<T>) => locks ? locks.request(name, {ifAvailable:true}, lock => {
    if (!lock) throw Object.assign(new Error('另一页面正在提交相同内容，请查看原任务。'), {rejectedSubmission:true});
    return submit();
  }) : submit();
  const scope = receiptScope(generation?.composer, generation?.draftId);
  const action = guarded(key, () => scope ? guarded(scope, run) : run());
  inflight.set(key, action);
  try { return await action; }
  finally { inflight.delete(key); }
}
