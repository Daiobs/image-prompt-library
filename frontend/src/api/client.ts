import type { ConnectionDiscoveryDraft, ConnectionModelDiscovery } from '../types';
import type { TitleSuggestionProvider, OpenAICompatibleConfig, OpenAICompatibleProfiles, AppConfig, AppUpdateRequest, AppUpdateResult, AppUpdateStatus, CleanupApplyRequest, CleanupApplyResult, CleanupPreview, ClusterRecord, CodexNativeAuthPollRequest, CodexNativeAuthPollResponse, CodexNativeAuthStart, GenerationJobAcceptAsNewItemPayload, GenerationJobAcceptResult, GenerationJobCreate, GenerationJobList, GenerationJobRecord, GenerationJobSetCreate, GenerationJobSetRecord, GenerationProviderStatus, GrokOAuthPollRequest, ItemBatchRequest, ItemBatchResult, ItemCreate, ItemDetail, ItemImageEdit, ItemList, ItemSortMode, ItemSummary, ProviderDeviceAuthStart, TagRecord, TitleSuggestionRequest, TitleSuggestionResponse, UploadImageRole } from '../types';
import type { ImageRecord, ItemUpdate, ModelCatalog, OpenAICompatibleProfileSave } from '../types';
import { readJson } from './readJson';
import type { MetadataReadOptions } from './readJson';
import { submitGenerationAction, readSubmission, releasePending, pendingGeneration, type GenerationComposer, type PendingSubmission } from './generationSubmission';
import { DEFAULT_ITEM_SORT } from '../utils/searchSort';
import { captureFormData, type CaptureLanguageResult, type CaptureRequest } from '../utils/quickCapture';

const API = '';
export type GalleryVersion = {id: string; parent_id: string | null; status: string};
export type ReferenceSource = 'library' | 'gallery';
export type ReferenceImage = {
  id: string; label: string; image_id: string | null; preview_path: string; result_path: string | null;
};
type ReferenceQuery = { source: ReferenceSource; q: string; limit: number; offset: number };
type ReferencePage = { items: ReferenceImage[]; total: number; limit: number; offset: number };
const isDemoMode = import.meta.env.VITE_DEMO_MODE === 'true';
const DEMO_DATA_BASE = `${import.meta.env.BASE_URL || '/'}demo-data`.replace(/\/+/g, '/');

async function responseError(response: Response) {
  const body = await response.text();
  try {
    const payload = JSON.parse(body) as { detail?: unknown };
    if (typeof payload.detail === 'string' && payload.detail.trim()) return payload.detail;
    if (payload.detail && typeof payload.detail === 'object' && 'message' in payload.detail
      && typeof payload.detail.message === 'string' && payload.detail.message.trim()) return payload.detail.message;
  } catch {
    // Keep plain-text provider and server errors unchanged.
  }
  return body || `${response.status} ${response.statusText}`;
}

function demoUrl(path: string) {
  const base = import.meta.env.BASE_URL || '/';
  return `${base}${path.replace(/^\/+/, '')}`;
}

async function json<T>(url: string, init?: RequestInit): Promise<T> {
  const r = await fetch(API + url, { headers: init?.body instanceof FormData ? undefined : { 'Content-Type': 'application/json' }, ...init });
  if (!r.ok) throw Object.assign(new Error(await responseError(r)), {status:r.status});
  return r.json();
}

async function demoJson<T>(path: string): Promise<T> {
  const r = await fetch(demoUrl(path));
  if (!r.ok) throw new Error(await responseError(r));
  return r.json();
}

let demoItemsCache: Promise<ItemSummary[]> | undefined;
const demoItems = () => demoItemsCache ||= demoJson<ItemSummary[]>('demo-data/items.json');

function normalizeSearchText(item: ItemSummary) {
  return [
    item.title,
    item.cluster?.name,
    item.source_name,
    item.model,
    ...item.tags.map(tag => tag.name),
    ...item.prompts.map(prompt => prompt.text),
  ].filter(Boolean).join('\n').toLowerCase();
}

function normalizeDemoText(value?: string) {
  return (value || '').toLowerCase();
}

function demoItemSort(sort: ItemSortMode) {
  if (sort === 'created_desc') return (a: ItemSummary, b: ItemSummary) => b.created_at.localeCompare(a.created_at);
  if (sort === 'created_asc') return (a: ItemSummary, b: ItemSummary) => a.created_at.localeCompare(b.created_at);
  if (sort === 'title_asc') return (a: ItemSummary, b: ItemSummary) => a.title.localeCompare(b.title, undefined, { sensitivity: 'base' });
  if (sort === 'title_desc') return (a: ItemSummary, b: ItemSummary) => b.title.localeCompare(a.title, undefined, { sensitivity: 'base' });
  if (sort === 'source_asc') return (a: ItemSummary, b: ItemSummary) => (a.source_name || '').localeCompare(b.source_name || '', undefined, { sensitivity: 'base' });
  if (sort === 'model_asc') return (a: ItemSummary, b: ItemSummary) => a.model.localeCompare(b.model, undefined, { sensitivity: 'base' });
  return (a: ItemSummary, b: ItemSummary) => b.updated_at.localeCompare(a.updated_at);
}

function demoStructuredSearch(rawQuery: string) {
  const filters: Record<string, string[]> = {};
  const q = rawQuery.replace(/(?:^|\s)(tag|collection|model|source|fav|favorite|archived|has):([^\s]+)/gi, (_match, key: string, value: string) => {
    const normalizedKey = key.toLowerCase();
    (filters[normalizedKey] ||= []).push(value.toLowerCase());
    return ' ';
  }).replace(/\s+/g, ' ').trim().toLowerCase();
  return { q, filters };
}

function demoMatchesStructuredSearch(item: ItemSummary, filters: Record<string, string[]>) {
  if (filters.tag?.some(tag => !item.tags.some(itemTag => normalizeDemoText(itemTag.name).includes(tag) || normalizeDemoText(itemTag.id).includes(tag)))) return false;
  if (filters.collection?.some(collection => !normalizeDemoText(item.cluster?.name).includes(collection) && !normalizeDemoText(item.cluster?.id).includes(collection))) return false;
  if (filters.model?.some(model => !normalizeDemoText(item.model).includes(model))) return false;
  if (filters.source?.some(source => !normalizeDemoText(item.source_name).includes(source))) return false;
  if (filters.has?.includes('image') && !item.first_image) return false;
  if (filters.has?.includes('prompt') && !item.prompts.some(prompt => prompt.text.trim())) return false;
  if ((filters.fav?.includes('true') || filters.favorite?.includes('true')) && !item.favorite) return false;
  if ((filters.fav?.includes('false') || filters.favorite?.includes('false')) && item.favorite) return false;
  if (filters.archived?.includes('true') && !item.archived) return false;
  if (filters.archived?.includes('false') && item.archived) return false;
  return true;
}

async function demoItemList(params: Record<string, string | number | boolean | undefined>): Promise<ItemList> {
  const allItems = await demoItems();
  const structured = demoStructuredSearch(String(params.q || ''));
  const q = structured.q;
  const cluster = String(params.cluster || '').trim();
  const tag = String(params.tag || '').trim();
  const sort = (['updated_desc', 'created_desc', 'created_asc', 'title_asc', 'title_desc', 'source_asc', 'model_asc'].includes(String(params.sort))) ? params.sort as ItemSortMode : DEFAULT_ITEM_SORT;
  const limit = params.limit === 0 ? 0 : Math.max(0, Number(params.limit || 100));
  const offset = Math.max(0, Number(params.offset || 0));
  const filtered = allItems.filter(item => {
    if (cluster && item.cluster?.id !== cluster) return false;
    if (tag && !item.tags.some(itemTag => itemTag.name === tag || itemTag.id === tag)) return false;
    if (!demoMatchesStructuredSearch(item, structured.filters)) return false;
    if (q && !normalizeSearchText(item).includes(q)) return false;
    return true;
  });
  const items = limit === 0 ? [] : filtered.sort(demoItemSort(sort)).slice(offset, offset + limit);
  return { items, total: filtered.length, limit, offset };
}

async function demoReferenceImages({source, q, limit, offset}: ReferenceQuery): Promise<ReferencePage> {
  if (source === 'gallery') return {items: [], total: 0, limit, offset};
  const page = await demoItemList({q: q + ' has:image', sort: 'updated_desc', limit, offset});
  const items = page.items.map(item => {
    const image = item.first_image!;
    return {id: item.id, label: item.title, image_id: image.id, result_path: null,
      preview_path: image.thumb_path || image.preview_path || image.original_path};
  });
  return {...page, items};
}

async function demoItem(id: string): Promise<ItemDetail> {
  const allItems = await demoItems();
  const item = allItems.find(candidate => candidate.id === id);
  if (!item) throw new Error('Demo item not found');
  return { ...item, images: item.first_image ? [item.first_image] : [], notes: 'Online Read Only Demo sample. Demo images are compressed; run the app locally for your own private full library.', author: (item as ItemDetail).author };
}

function demoReadOnly(): Promise<never> {
  return Promise.reject(new Error('The online sandbox is read-only. Run Image Prompt Library locally to create your own private library.'));
}

export class TitleSuggestionRequestError extends Error {
  constructor(public readonly status: number, message: string) {
    super(message);
    this.name = 'TitleSuggestionRequestError';
  }
}

export class CaptureRequestError extends Error {
  constructor(public readonly status: number, message: string) {
    super(message);
    this.name = 'CaptureRequestError';
  }
}

async function createCaptureRequest(payload: CaptureRequest): Promise<ItemDetail> {
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), 90_000);
  try {
    // A timeout does not establish that the write failed. The caller retains this
    // exact payload and request_id for explicit retry; never retry a POST here.
    const response = await fetch(`${API}/api/captures`, { method: 'POST', body: captureFormData(payload), signal: controller.signal });
    if (!response.ok) throw new CaptureRequestError(response.status, await responseError(response));
    const item = await response.json() as ItemDetail;
    if (!item?.id || !Array.isArray(item.images) || !item.images.length || !Array.isArray(item.prompts)) throw new Error('Invalid capture response');
    return item;
  } finally {
    window.clearTimeout(timeout);
  }
}

async function suggestTitleRequest(provider: TitleSuggestionProvider, payload: TitleSuggestionRequest): Promise<TitleSuggestionResponse> {
  const response = await fetch(`${API}/api/generation-providers/${encodeURIComponent(provider)}/suggest-title`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    let message = '';
    try {
      const body = await response.json() as { detail?: unknown };
      if (typeof body.detail === 'string') message = body.detail;
    } catch {
      message = '';
    }
    throw new TitleSuggestionRequestError(response.status, message || 'Title suggestion failed.');
  }
  return response.json();
}

export const mediaUrl = (path?: string) => {
  if (!path) return '';
  if (isDemoMode && path.startsWith('demo-data/')) return demoUrl(path);
  return `/media/${path}`;
};

const providersPath = '/api/generation-providers';
const profilesPath = providersPath + '/openai-compatible/profiles';
const profilePath = (id: string) => `${profilesPath}/${encodeURIComponent(id)}`;
const catalogPath = (id: string) => profilePath(id) + '/models';

// Refresh local readers only. This does not run provider model discovery.
export function confirmProfileList(value: OpenAICompatibleProfiles) {
  readJson.refreshPending(profilesPath);
  return value;
}

async function writeProfile(id: string, init: RequestInit, setDefault = false) {
  const value = await json<OpenAICompatibleProfiles>(profilePath(id) + (setDefault ? '/default' : ''), init);
  if (!setDefault) readJson.refreshPending(catalogPath(id));
  readJson.refreshPending(providersPath);
  return confirmProfileList(value);
}

export const api = isDemoMode ? {
  health: () => Promise.resolve({ ok: true, version: 'demo' }),
  config: () => Promise.resolve<AppConfig>({ version: 'demo', library_path: 'GitHub Pages read-only sandbox', database_path: 'Static JSON bundle', preferred_prompt_language: 'en', features: { camelot: { percival: true } } }),
  updateStatus: (_refresh = false) => Promise.resolve<AppUpdateStatus>({ current_version: 'demo', latest_version: null, update_available: false, checked_at: new Date().toISOString(), error: null, update_capability: 'command_only', update_reason: 'demo_mode', service_mode: 'not_applicable', active_generation_jobs: { running: 0, queued: 0 }, can_restart: false, requires_manual_restart: true }),
  startAppUpdate: (_payload: AppUpdateRequest) => demoReadOnly(),
  cleanupPreview: () => Promise.resolve<CleanupPreview>({ broken_image_records: [], unreferenced_files: [], total_bytes: 0, preview_token: 'demo' }),
  applyCleanup: (_payload: CleanupApplyRequest) => demoReadOnly(),
  items: demoItemList,
  itemChoices: async ({offset}: {offset: number}) =>
    ({...await demoItemList({limit: 1000, offset}), previous: 'demo', through: 'demo'}),
  referenceImages: demoReferenceImages,
  item: demoItem,
  createItem: (_payload: ItemCreate) => demoReadOnly(),
  capture: (_payload: CaptureRequest) => demoReadOnly(),
  detectCaptureLanguage: (_text: string, _signal?: AbortSignal): Promise<CaptureLanguageResult> => demoReadOnly(),
  updateItem: (_id: string, _payload: ItemUpdate) => demoReadOnly(),
  deleteItem: (_id: string) => demoReadOnly(),
  restoreItem: (_id: string) => demoReadOnly(),
  permanentlyDeleteItem: (_id: string) => demoReadOnly(),
  batchItems: (_payload: ItemBatchRequest) => demoReadOnly(),
  favorite: (_id: string) => demoReadOnly(),
  uploadImage: (_id: string, _file: File, _role: UploadImageRole = 'result_image') => demoReadOnly(),
  updateImages: (_id: string, _edit: ItemImageEdit) => demoReadOnly(),
  generationProviders: () => Promise.resolve<GenerationProviderStatus[]>([
    {
      provider: 'manual_upload',
      display_name: 'Manual upload',
      optional: false,
      configured: true,
      authenticated: true,
      available: true,
      state: 'available',
      status: 'ready',
      message: null,
      can_generate: true,
      reason: null,
      features: { manual_result_upload: true, title_suggestion: false },
    },
    {
      provider: 'openai_codex_oauth_native',
      display_name: 'ChatGPT / Codex OAuth',
      auth_mode: 'codex_oauth_native',
      optional: true,
      configured: false,
      authenticated: false,
      available: false,
      state: 'demo_unavailable',
      status: 'unavailable',
      message: 'Generation requires a local install.',
      can_generate: false,
      reason: 'local_only',
      features: { text_to_image: false, text_reference_to_image: false, image_edit: false, title_suggestion: false },
      max_input_images: 4,
      token_present: false,
      account_id: null,
    },
    {
      provider: 'xai_grok_oauth',
      display_name: 'Grok OAuth · Experimental',
      auth_mode: 'grok_oauth_device',
      optional: true,
      configured: true,
      authenticated: false,
      available: false,
      state: 'demo_unavailable',
      status: 'unavailable',
      message: 'Generation requires a local install.',
      can_generate: false,
      reason: 'local_only',
      features: { text_to_image: false, text_reference_to_image: false, image_edit: false, title_suggestion: false },
      max_input_images: 3,
      token_present: false,
    },
  ]),
  openAICompatibleProfiles: async (): Promise<OpenAICompatibleProfiles> => ({ profiles: [], default_profile_id: null }),
  openAICompatibleModels: async (_id: string): Promise<ModelCatalog> => ({ models: [], fetched_at: null, checked_at: null, error: null }),
  refreshOpenAICompatibleModels: (_id: string) => demoReadOnly(),
  saveOpenAICompatibleProfile: (_id: string, _payload: OpenAICompatibleProfileSave) => demoReadOnly(),
  deleteOpenAICompatibleProfile: (_id: string) => demoReadOnly(),
  defaultOpenAICompatibleProfile: (_id: string) => demoReadOnly(),
  openAICompatibleConfig: async (): Promise<OpenAICompatibleConfig> => ({ display_name: 'OpenAI compatible', base_url: '', model: '', timeout: 300, api_key_present: false }),
  saveOpenAICompatibleConfig: (_payload: Omit<OpenAICompatibleConfig, 'api_key_present'> & { api_key?: string }) => demoReadOnly(),
  codexNativeAuthStart: () => demoReadOnly(),
  codexNativeAuthPoll: (_payload: CodexNativeAuthPollRequest) => demoReadOnly(),
  codexNativeAuthDisconnect: () => demoReadOnly(),
  grokOAuthAuthStart: () => demoReadOnly(),
  grokOAuthAuthPoll: (_payload: GrokOAuthPollRequest) => demoReadOnly(),
  grokOAuthAuthDisconnect: () => demoReadOnly(),
  suggestTitle: (_provider: TitleSuggestionProvider, _payload: TitleSuggestionRequest) => demoReadOnly(),
  generationJobs: () => Promise.resolve<GenerationJobList>({
    jobs: [],
    total: 0,
    limit: 100,
    offset: 0,
    status_counts: { queued: 0, running: 0, succeeded: 0, failed: 0, accepted: 0, discarded: 0, cancelled: 0 },
    generation_sets: [],
    provider_queue_states: [],
  }),
  generationJobForImage: (_id: string) => demoReadOnly(),
  generationJob: (_id: string) => demoReadOnly(),
  generationVersions: (_id: string) => demoReadOnly(),
  createGenerationJob: (_payload: GenerationJobCreate, _composer?: GenerationComposer, _draftId?: string, _legacyEdit?: () => Promise<GenerationJobCreate>) => demoReadOnly(),
  pendingGeneration: (_composer: GenerationComposer, _draftId?: string) => undefined,
  checkSubmission: (_action: PendingSubmission) => demoReadOnly(),
  releaseSubmission: (_action: PendingSubmission) => {},
  createGenerationSet: (_payload: GenerationJobSetCreate, _composer?: GenerationComposer, _draftId?: string) => demoReadOnly(),
  generationSet: (_id: string) => demoReadOnly(),
  cancelRemainingGenerationSet: (_id: string) => demoReadOnly(),
  runGenerationJob: (_id: string) => demoReadOnly(),
  uploadGenerationResult: (_id: string, _file: File) => demoReadOnly(),
  acceptGenerationJob: (_id: string) => demoReadOnly(),
  acceptGenerationJobIntoItem: (_id: string, _itemId: string) => demoReadOnly(),
  acceptGenerationJobAsNewItem: (_id: string, _payload?: GenerationJobAcceptAsNewItemPayload) => demoReadOnly(),
  galleryTitleStatus: (_itemId: string) => Promise.resolve({ status: 'disabled', category: 'demo' }),
  cancelGenerationJob: (_id: string) => demoReadOnly(),
  retryGenerationJob: (_id: string) => demoReadOnly(),
  recoverGenerationJob: (_id: string) => demoReadOnly(),
  markGenerationJobFailed: (_id: string) => demoReadOnly(),
  discardGenerationJob: (_id: string) => demoReadOnly(),
  clusters: () => demoJson<ClusterRecord[]>('demo-data/clusters.json'),
  tags: () => demoJson<TagRecord[]>('demo-data/tags.json'),
} : {
  health: () => json<{ok: boolean; version: string}>('/api/health'),
  config: () => json<AppConfig>('/api/config'),
  updateStatus: (refresh = false) => json<AppUpdateStatus>(refresh ? '/api/update-status?refresh=true' : '/api/update-status'),
  startAppUpdate: (payload: AppUpdateRequest) => json<AppUpdateResult>('/api/app-update/jobs', { method: 'POST', body: JSON.stringify(payload) }),
  cleanupPreview: () => json<CleanupPreview>('/api/cleanup/preview'),
  applyCleanup: (payload: CleanupApplyRequest) => json<CleanupApplyResult>('/api/cleanup/apply', { method: 'POST', body: JSON.stringify(payload) }),
  items: (params: Record<string, string | number | boolean | undefined>) => { const qs = new URLSearchParams(); Object.entries(params).forEach(([k,v]) => { if (v !== undefined && v !== '') qs.set(k, String(v)); }); return json<ItemList>(`/api/items?${qs}`); },
  itemChoices: ({offset}: {offset: number}) =>
    json<{items: Pick<ItemSummary, 'id' | 'title'>[]; total: number; previous: string; through: string}>(`/api/item-choices?offset=${offset}`),
  item: (id: string) => json<ItemDetail>(`/api/items/${id}`),
  referenceImages: ({source, q, limit, offset}: ReferenceQuery) => {
    const params = new URLSearchParams({source, q, limit: String(limit), offset: String(offset)});
    return readJson<ReferencePage>(`/api/reference-images?${params}`, undefined, {fresh: true});
  },
  createItem: (payload: ItemCreate) => json<ItemDetail>('/api/items', { method: 'POST', body: JSON.stringify(payload) }),
  capture: createCaptureRequest,
  detectCaptureLanguage: (text: string, signal?: AbortSignal) => json<CaptureLanguageResult>('/api/captures/detect-language', { method: 'POST', body: JSON.stringify({ text }), signal }),
  updateItem: (id: string, payload: ItemUpdate) => json<ItemDetail>(`/api/items/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  deleteItem: (id: string, signal?: AbortSignal) => json<ItemDetail>(`/api/items/${id}`, { method: 'DELETE', signal }),
  restoreItem: (id: string) => json<ItemDetail>(`/api/items/${id}/restore`, { method: 'POST' }),
  permanentlyDeleteItem: (id: string) => json<ItemDetail>(`/api/items/${id}/permanent?confirmed=true`, { method: 'DELETE' }),
  batchItems: (payload: ItemBatchRequest) => json<ItemBatchResult>('/api/items/batch', { method: 'POST', body: JSON.stringify(payload) }),
  favorite: (id: string) => json<ItemDetail>(`/api/items/${id}/favorite`, { method: 'POST' }),
  uploadImage: (id: string, file: File, role: UploadImageRole = 'result_image') => { const fd = new FormData(); fd.set('file', file); fd.set('role', role); return json<ImageRecord>(`/api/items/${id}/images`, { method: 'POST', body: fd }); },
  updateImages: async (id: string, edit: ItemImageEdit): Promise<ItemDetail> => {
    const response = await fetch(`${API}/api/items/${id}/images`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(edit),
    });
    if (response.status === 409) throw new Error('item_images_changed');
    if (!response.ok) throw new Error(await responseError(response));
    return response.json();
  },
  generationProviders: () => readJson<GenerationProviderStatus[]>(providersPath),
  openAICompatibleProfiles: () => readJson<OpenAICompatibleProfiles>(profilesPath),
  openAICompatibleModels: (id: string) => readJson<ModelCatalog>(catalogPath(id)),
  refreshOpenAICompatibleModels: async (id: string) => {
    const catalog = await json<ModelCatalog>(catalogPath(id) + '/refresh', { method: 'POST' });
    // A refresh can finish after the connection changed. Only the local cache
    // GET is authoritative for a reader of the current connection.
    readJson.refreshPending(catalogPath(id));
    readJson.refreshPending(profilesPath);
    return catalog;
  },
  saveOpenAICompatibleProfile: (id: string, payload: OpenAICompatibleProfileSave) => writeProfile(id, { method: 'PUT', body: JSON.stringify(payload) }),
  deleteOpenAICompatibleProfile: (id: string) => writeProfile(id, { method: 'DELETE' }),
  defaultOpenAICompatibleProfile: (id: string) => writeProfile(id, { method: 'PUT' }, true),
  openAICompatibleConfig: () => json<OpenAICompatibleConfig>('/api/generation-providers/openai-compatible/config'),
  saveOpenAICompatibleConfig: (payload: Omit<OpenAICompatibleConfig, 'api_key_present'> & { api_key?: string }) => json<OpenAICompatibleConfig>('/api/generation-providers/openai-compatible/config', { method: 'PUT', body: JSON.stringify(payload) }),
  codexNativeAuthStart: () => json<CodexNativeAuthStart>('/api/generation-providers/openai-codex-native/auth/start', { method: 'POST' }),
  codexNativeAuthPoll: (payload: CodexNativeAuthPollRequest) => json<CodexNativeAuthPollResponse>('/api/generation-providers/openai-codex-native/auth/poll', { method: 'POST', body: JSON.stringify(payload) }),
  codexNativeAuthDisconnect: () => json<GenerationProviderStatus>('/api/generation-providers/openai-codex-native/auth/disconnect', { method: 'POST' }),
  grokOAuthAuthStart: () => json<ProviderDeviceAuthStart>('/api/generation-providers/xai-grok-oauth/auth/start', { method: 'POST' }),
  grokOAuthAuthPoll: (payload: GrokOAuthPollRequest) => json<CodexNativeAuthPollResponse>('/api/generation-providers/xai-grok-oauth/auth/poll', { method: 'POST', body: JSON.stringify(payload) }),
  grokOAuthAuthDisconnect: () => json<GenerationProviderStatus>('/api/generation-providers/xai-grok-oauth/auth/disconnect', { method: 'POST' }),
  suggestTitle: suggestTitleRequest,
  generationJobs: (params: Record<string, string | number | boolean | undefined> = {}, options?: { fresh?: boolean }) => { const qs = new URLSearchParams(); Object.entries(params).forEach(([k,v]) => { if (v !== undefined && v !== '') qs.set(k, String(v)); }); return readJson<GenerationJobList>(`/api/generation-jobs?${qs}`, undefined, options); },
  generationJobForImage: (id: string) => json<GenerationJobRecord>(`/api/generation-jobs/for-image/${encodeURIComponent(id)}`),
  generationJob: (id: string, options?: MetadataReadOptions) => readJson<GenerationJobRecord>(`/api/generation-jobs/${id}`, undefined, options),
  generationVersions: (id: string) => readJson<GalleryVersion[]>(`/api/generation-jobs/${encodeURIComponent(id)}/versions`),
  createGenerationJob: (payload: GenerationJobCreate, composer?: GenerationComposer, draftId?: string, legacyEdit?: () => Promise<GenerationJobCreate>) =>
    submitGenerationAction<GenerationJobRecord>('/api/generation-jobs', payload, responseError, composer && { composer, draftId }, legacyEdit),
  createGenerationSet: (payload: GenerationJobSetCreate, composer?: GenerationComposer, draftId?: string) => submitGenerationAction<GenerationJobSetRecord>('/api/generation-jobs/sets', payload, responseError, { composer, draftId, setCount: payload.count }),
  pendingGeneration,
  checkSubmission: (action: PendingSubmission) => readSubmission<GenerationJobRecord | GenerationJobSetRecord>(action),
  releaseSubmission: (action: PendingSubmission) => releasePending(action),
  generationSet: (id: string, options?: { fresh?: boolean }) => readJson<GenerationJobSetRecord>(`/api/generation-jobs/sets/${id}`, undefined, options),
  cancelRemainingGenerationSet: (id: string) => json<GenerationJobSetRecord>(`/api/generation-jobs/sets/${id}/cancel-remaining`, { method: 'POST' }),
  runGenerationJob: (id: string) => json<GenerationJobRecord>(`/api/generation-jobs/${id}/run`, { method: 'POST' }),
  uploadGenerationResult: (id: string, file: File) => { const fd = new FormData(); fd.set('file', file); return json<GenerationJobRecord>(`/api/generation-jobs/${id}/result`, { method: 'POST', body: fd }); },
  acceptGenerationJob: (id: string) => submitGenerationAction<GenerationJobAcceptResult>(`/api/generation-jobs/${id}/accept`, undefined, responseError, {jobId:id}),
  acceptGenerationJobIntoItem: (id: string, itemId: string) => submitGenerationAction<GenerationJobAcceptResult>(`/api/generation-jobs/${id}/accept-into-item`, {item_id:itemId}, responseError, {jobId:id, itemId}),
  acceptGenerationJobAsNewItem: (id: string, payload: GenerationJobAcceptAsNewItemPayload = {}) => submitGenerationAction<GenerationJobAcceptResult>(`/api/generation-jobs/${id}/accept-as-new-item`, payload, responseError, {jobId:id}),
  galleryTitleStatus: (itemId: string) => json<{status: string; category: string}>(`/api/items/${encodeURIComponent(itemId)}/gallery-title-status`),
  cancelGenerationJob: (id: string) => json<GenerationJobRecord>(`/api/generation-jobs/${id}/cancel`, { method: 'POST' }),
  retryGenerationJob: (id: string) => json<GenerationJobRecord>(`/api/generation-jobs/${id}/retry`, { method: 'POST' }),
  recoverGenerationJob: (id: string) => json<GenerationJobRecord>(`/api/generation-jobs/${encodeURIComponent(id)}/recover-result`, { method: 'POST' }),
  markGenerationJobFailed: (id: string) => json<GenerationJobRecord>(`/api/generation-jobs/${id}/mark-failed`, { method: 'POST' }),
  discardGenerationJob: (id: string) => json<GenerationJobRecord>(`/api/generation-jobs/${id}/discard`, { method: 'POST' }),
  clusters: () => json<ClusterRecord[]>('/api/clusters'),
  tags: () => json<TagRecord[]>('/api/tags'),
};

export { DEMO_DATA_BASE, isDemoMode };

/** Neutral connection façade; old HTTP routes and callers remain supported. */
export class ConnectionDiscoveryError extends Error {
  constructor(public readonly code: string) { super(code); this.name = 'ConnectionDiscoveryError'; }
}
export const apiConnections = {
  list: api.openAICompatibleProfiles,
  catalog: api.openAICompatibleModels,
  save: api.saveOpenAICompatibleProfile,
  remove: api.deleteOpenAICompatibleProfile,
  setDefault: api.defaultOpenAICompatibleProfile,
  async discover(draft: ConnectionDiscoveryDraft, signal?: AbortSignal): Promise<ConnectionModelDiscovery> {
    if (isDemoMode) return demoReadOnly();
    const response = await fetch('/api/generation-providers/api-connections/models/preview', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      credentials: 'same-origin', redirect: 'error', cache: 'no-store',
      body: JSON.stringify(draft), signal,
    });
    if (!response.ok) {
      let code = 'invalid_draft';
      try {
        const body = await response.json();
        const known = ['key_required','key_reentry_required','profile_missing','busy','invalid_draft'];
        if (known.includes(body?.detail?.code)) code = body.detail.code;
      } catch { /* Do not display arbitrary responses containing credentials. */ }
      throw new ConnectionDiscoveryError(code);
    }
    return response.json();
  },
};
