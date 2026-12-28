import type { AgentPromptExecutionInput, AgentRoundCreate } from '../../api/agentClient';
import type { ReferenceChoice } from './agentImageReferences';

export interface AgentDraft {
  text: string;
  refs: ReferenceChoice[];
  params: AgentRoundCreate['params'];
  imageConfig?: AgentRoundCreate['imageConfig'];
  sizeMode?: 'auto4k';
  editId: string | null;
  origin: AgentRoundCreate['origin'];
  contextScope?: NonNullable<AgentRoundCreate['contextScope']>;
  historyRoundIds?: string[];
  contextOverrideFor?: { taskId: string | null; branchRoundId: string | null } | null;
}
export const AGENT_DRAFT_KEY = 'ipl.agent.drafts.v1';
export const AGENT_IMAGE_MODE_PREFIX = 'ipl.agent.image-mode.v1.';

// Store explicit conversation preferences separately from drafts and frozen
// request permissions. An unsent new conversation must never inherit a mode.
export function readAgentImageMode(storage: Pick<Storage, 'getItem'>, conversationId: string): boolean {
  try { return Boolean(conversationId && conversationId !== 'new' && storage.getItem(AGENT_IMAGE_MODE_PREFIX + conversationId) === 'true'); }
  catch { return false; }
}

export function saveAgentImageMode(storage: Pick<Storage, 'setItem' | 'removeItem'>, conversationId: string, enabled: boolean): void {
  if (!conversationId || conversationId === 'new') return;
  // Independent keys prevent another tab updating a different conversation
  // from restoring a choice this tab has just switched off.
  const key = AGENT_IMAGE_MODE_PREFIX + conversationId;
  if (enabled) storage.setItem(key, 'true');
  else storage.removeItem(key);
}

export function acknowledgeAgentDraft(draft: AgentDraft, clearInput: boolean): AgentDraft {
  return { ...draft, ...(clearInput ? { text: '', refs: [] } : {}), origin: 'send', editId: null, ...(draft.contextScope ? { contextScope: 'task', historyRoundIds: [], contextOverrideFor: null } : {}) };
}

// The first edit compares against the entry we actually read. Normalizing
// old context fields for display must not look like another tab's edit.
const originalDrafts = new WeakMap<AgentDraft, object>();

export function readAgentDrafts(storage: Pick<Storage, 'getItem'>, enabled: boolean): Record<string, AgentDraft> {
  if (!enabled) return {};
  try {
    const value = JSON.parse(storage.getItem(AGENT_DRAFT_KEY) || '{}') as unknown;
    if (!value || typeof value !== 'object' || Array.isArray(value)) return {};
    const output: Record<string, AgentDraft> = {};
    for (const [id, draft] of Object.entries(value)) {
      if (!draft || typeof draft !== 'object' || typeof draft.text !== 'string' || !Array.isArray(draft.refs) || !draft.params || typeof draft.params !== 'object' || typeof draft.params.size !== 'string' || typeof draft.params.quality !== 'string') continue;
      if (!draft.refs.every((ref: ReferenceChoice) => ref && typeof ref === 'object' && typeof ref.label === 'string' && typeof ref.url === 'string' && ref.reference && (ref.reference.kind === 'library' && typeof ref.reference.imageId === 'string' || ref.reference.kind === 'job' && typeof ref.reference.jobId === 'string' || ref.reference.kind === 'upload' && typeof ref.reference.uploadId === 'string'))) continue;
      if (!['send', 'edit', 'regenerate'].includes(draft.origin) || (draft.editId !== null && typeof draft.editId !== 'string')) continue;
      // Older drafts have no context choice. Invalid stored scopes must never
      // silently widen a new request to the complete branch.
      output[id] = { ...draft,
        ...('contextScope' in draft ? { contextScope: ['task', 'selected', 'branch'].includes(draft.contextScope) ? draft.contextScope : 'task' } : {}),
        ...('historyRoundIds' in draft ? { historyRoundIds: Array.isArray(draft.historyRoundIds) ? draft.historyRoundIds.filter((roundId: unknown) => typeof roundId === 'string') : [] } : {}),
        ...('contextOverrideFor' in draft ? { contextOverrideFor: draft.contextOverrideFor && typeof draft.contextOverrideFor === 'object' && (draft.contextOverrideFor.taskId === null || typeof draft.contextOverrideFor.taskId === 'string') && (draft.contextOverrideFor.branchRoundId === null || typeof draft.contextOverrideFor.branchRoundId === 'string') ? draft.contextOverrideFor : null } : {}),
      };
      originalDrafts.set(output[id], draft);
    }
    return output;
  } catch { return {}; }
}

// A request restored from the journal may still need its first draft write.
// Capture only the entries we read before any queued lock or write can fail.
export function loadedAgentDrafts(drafts: Record<string, AgentDraft>): Record<string, AgentDraft> {
  return Object.fromEntries(Object.entries(drafts).filter(([, draft]) => originalDrafts.has(draft)));
}

// Drafts are immutable per conversation. Merge only this tab's edits into
// the latest v1 container, including entries this client cannot interpret.
// This never writes the separate submission journal or resolves a request.
export function saveAgentDraftChanges(
  storage: Pick<Storage, 'getItem' | 'setItem'>,
  previous: Record<string, AgentDraft> | undefined,
  drafts: Record<string, AgentDraft>,
) {
  const raw = storage.getItem(AGENT_DRAFT_KEY);
  const stored = raw === null ? {} : JSON.parse(raw);
  if (!stored || typeof stored !== 'object' || Array.isArray(stored)) throw Error('Invalid draft storage');
  let saved = drafts;
  let changed = false;
  for (const id of new Set([...Object.keys(previous || {}), ...Object.keys(drafts)])) {
    const before = previous?.[id], after = drafts[id];
    // On mount only fill gaps restored from the submission journal. An
    // existing entry may have changed in another page since initialization.
    if (before === after || (!previous && Object.hasOwn(stored, id))) continue;
    const value = JSON.stringify(stored[id]);
    if (value === JSON.stringify(after)) continue;
    if (value !== JSON.stringify(before && (originalDrafts.get(before) ?? before))) {
      // Includes a delayed receipt trying to clear a newer draft. Keep the
      // last agreed version as the basis for subsequent local edits.
      if (saved === drafts) saved = { ...drafts };
      if (before) saved[id] = before;
      else delete saved[id];
      continue;
    }
    if (after) stored[id] = after;
    else delete stored[id];
    changed = true;
  }
  if (changed) storage.setItem(AGENT_DRAFT_KEY, JSON.stringify(stored));
  return { saved, conflict: saved !== drafts };
}

export interface PendingAgentSubmission { conversationId: string; payload: AgentRoundCreate; preserveDraft?: boolean }
const JOURNAL = 'ipl.agent.pending-submissions.v1';

// A safety journal is independent from the optional draft preference. A reload
// after an uncertain POST must still show the original text and selected IDs.
export function draftFromPendingAgentSubmission(entry: PendingAgentSubmission, previous?: AgentDraft): AgentDraft {
  const { payload } = entry;
  return {
    text: payload.prompt,
    refs: payload.refs.map(reference => {
      const prior = previous?.refs.find(choice => JSON.stringify(choice.reference) === JSON.stringify(reference));
      return prior ? structuredClone(prior) : { reference: structuredClone(reference), label: '已冻结的参考图', url: '' };
    }),
    params: structuredClone(payload.params),
    ...(payload.imageConfig ? { imageConfig: structuredClone(payload.imageConfig) } : {}),
    editId: payload.derivedFromRoundId || null,
    origin: payload.origin,
    ...(payload.contextScope ? { contextScope: payload.contextScope } : {}),
    ...(payload.historyRoundIds ? { historyRoundIds: [...payload.historyRoundIds] } : {}),
  };
}

// Only uncertain, user-submitted requests live here. Images, responses and all
// model credentials stay on the backend; reloading never dispatches this data.
export function readPendingAgentSubmissions(storage: Pick<Storage, 'getItem'>): PendingAgentSubmission[] {
  try {
    const value = JSON.parse(storage.getItem(JOURNAL) || '[]') as unknown;
    if (!Array.isArray(value)) return [];
    return value.filter((entry): entry is PendingAgentSubmission => Boolean(entry && typeof entry === 'object' && typeof entry.conversationId === 'string' && typeof entry.payload?.requestId === 'string' && typeof entry.payload?.prompt === 'string' && Array.isArray(entry.payload?.refs)));
  } catch { return []; }
}

export function savePendingAgentSubmission(storage: Pick<Storage, 'getItem' | 'setItem'>, entry: PendingAgentSubmission): void {
  const existing = readPendingAgentSubmissions(storage);
  const previous = existing.find(item => item.payload.requestId === entry.payload.requestId);
  if (previous && JSON.stringify(previous) !== JSON.stringify(entry)) throw new Error('同一请求 ID 的冻结内容不能改变。');
  storage.setItem(JOURNAL, JSON.stringify([...existing.filter(item => item.payload.requestId !== entry.payload.requestId), structuredClone(entry)]));
}

export function clearPendingAgentSubmission(storage: Pick<Storage, 'getItem' | 'setItem'>, requestId: string) {
  storage.setItem(JOURNAL, JSON.stringify(readPendingAgentSubmissions(storage).filter(item => item.payload.requestId !== requestId)));
}

export interface PendingPromptExecution { conversationId: string; payload: AgentPromptExecutionInput }
export const AGENT_PROMPT_EXECUTIONS_KEY = 'ipl.agent.pending-prompt-executions.v1';
export function readPendingPromptExecutions(storage: Pick<Storage, 'getItem'>): PendingPromptExecution[] {
  try {
    const value: unknown = JSON.parse(storage.getItem(AGENT_PROMPT_EXECUTIONS_KEY) || '[]');
    return Array.isArray(value) ? value.filter((entry): entry is PendingPromptExecution => {
      if (!entry || typeof entry !== 'object') return false;
      const { conversationId, payload } = entry as PendingPromptExecution;
      return typeof conversationId === 'string' && Boolean(conversationId) && Boolean(payload && typeof payload === 'object'
        && ['requestId', 'taskId', 'promptVersionId'].every(key => typeof payload[key as keyof AgentPromptExecutionInput] === 'string' && payload[key as keyof AgentPromptExecutionInput])
        && Number.isSafeInteger(payload.expectedRevision) && Number.isSafeInteger(payload.taskRevision) && Number.isSafeInteger(payload.configRevision)
        && payload.params && typeof payload.params.size === 'string' && typeof payload.params.quality === 'string'
        && payload.imageConfig && typeof payload.imageConfig.model === 'string' && [1, 3, 5, 10].includes(payload.imageCount) && payload.confirmed === true);
    }) : [];
  } catch { return []; }
}
export function savePendingPromptExecution(storage: Pick<Storage, 'getItem' | 'setItem'>, entry: PendingPromptExecution) {
  const records = readPendingPromptExecutions(storage);
  const same = records.find(record => record.payload.requestId === entry.payload.requestId);
  if (same && JSON.stringify(same) !== JSON.stringify(entry)) throw new Error('同一直接生成请求的冻结配方不能改变。');
  if (records.some(record => record.conversationId === entry.conversationId && record.payload.requestId !== entry.payload.requestId)) throw new Error('此会话还有尚未确认的直接生成，请先检查原回执。');
  storage.setItem(AGENT_PROMPT_EXECUTIONS_KEY, JSON.stringify([...records.filter(record => record.payload.requestId !== entry.payload.requestId), structuredClone(entry)]));
}
export function clearPendingPromptExecution(storage: Pick<Storage, 'getItem' | 'setItem'>, requestId: string) {
  storage.setItem(AGENT_PROMPT_EXECUTIONS_KEY, JSON.stringify(readPendingPromptExecutions(storage).filter(record => record.payload.requestId !== requestId)));
}

export function getAgentResumeId(storage: Pick<Storage, 'getItem' | 'setItem'>, requestId: string, createId: () => string): string {
  const key = `ipl.agent.resume.${requestId}`;
  const existing = storage.getItem(key);
  if (existing) return existing;
  const id = createId(); storage.setItem(key, id); return id;
}

export function shouldSubmitAgentOnKey(event: { key: string; shiftKey: boolean; ctrlKey: boolean; metaKey: boolean; isComposing?: boolean; keyCode?: number }, enterSubmit: boolean) {
  if (event.isComposing || event.keyCode === 229 || event.key !== 'Enter') return false;
  return enterSubmit ? !event.shiftKey : event.ctrlKey || event.metaKey;
}
