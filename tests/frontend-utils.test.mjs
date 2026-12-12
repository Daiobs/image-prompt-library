import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import ts from 'typescript';
import { setReceipt } from './frontend-generation-submission-fixture.mjs';

async function typescriptUrl(url) {
  const source = await readFile(url, 'utf8');
  let javascript = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
  }).outputText;
  for (const [, name] of javascript.matchAll(/from ['"](\.\/[^'"]+)['"]/g)) {
    javascript = javascript.replace(name, await typescriptUrl(new URL(`${name}.ts`, url)));
  }
  return `data:text/javascript;base64,${Buffer.from(javascript).toString('base64')}`;
}

async function importTypescript(relativePath) {
  return import(await typescriptUrl(new URL(relativePath, import.meta.url)));
}

const {
  parseSearchSortQuery,
  parseStructuredSearchChips,
  removeSearchSortOperator,
} = await importTypescript('../frontend/src/utils/searchSort.ts');
const { resolveOriginalPrompt, resolvePromptText } = await importTypescript('../frontend/src/utils/prompts.ts');
const { downloadFileName, imageCardSources, imageDisplayPath, imageThumbnailPath, selectPrimaryImage } = await importTypescript('../frontend/src/utils/images.ts');
const { canRetryFailedJob, generationFailure, generationModerationGuidance } = await importTypescript('../frontend/src/utils/generationFailures.ts');
const { generationSetProgressText, providerPauseSeconds } = await importTypescript('../frontend/src/utils/generationSets.ts');
const { generationAspectRatio } = await importTypescript('../frontend/src/utils/generationAspectRatio.ts');
const { generationResultActions } = await importTypescript('../frontend/src/utils/generationResultActions.ts');
const { APPEARANCE_STORAGE_KEY, DEFAULT_APPEARANCE, normalizeAppearance, loadAppearance, applyStoredAppearance } = await importTypescript('../frontend/src/utils/appearance.ts');
const { DEFAULT_AI_PROVIDER_STORAGE_KEY, resolveDefaultAiProvider } = await importTypescript('../frontend/src/utils/defaultAiProvider.ts');
const {
  createGenerationReviewSession,
  generationReviewNext,
  generationResultPosition,
  generationReviewSummary,
  generationReviewSlotNavigation,
  generationRetryGroupFields,
  generationSiblingNavigation,
  mapGenerationRetryJobs,
  mapGenerationRetryToReviewSlot,
  reconcileGenerationReviewSession,
  resolveGenerationReviewSlot,
  resolveGenerationRetryGroup,
  retainPendingRetryJobIds,
} = await importTypescript('../frontend/src/utils/generationSiblings.ts');
const { makeTranslator } = await importTypescript('../frontend/src/utils/i18n.ts');

test('only manual scalar labels are exempt from the Gallery Agent ownership guard', () => {
  for (const [provider, metadata, allowed] of [
    ['manual_upload', {agent:'Synthetic', agentRetry:'Label'}, true],
    ['manual_upload', {agent:{roundId:'round-1'}}, false],
    ['manual_upload', {agentRetry:[]}, false],
    ['openai_compatible', {agent:'Synthetic'}, false],
    ['openai_compatible', {retry_lineage_blocked:true}, false],
    ['openai_compatible', {retry_of_generation_job_id:'ordinary'}, true],
  ]) {
    assert.equal(canRetryFailedJob({provider, metadata, status:'failed'}), allowed);
    assert.equal(generationResultActions({provider, metadata, status:'succeeded', id:'job',
      result_path:'generation-results/job/result.png'}).discardAndRetry, allowed);
  }
});

test('saved history remains reusable without repeating acceptance or discarding library images', () => {
  const pending = { id: 'job-1', status: 'succeeded', result_path: 'generation-results/job-1/result.png' };
  assert.deepEqual(generationResultActions(pending), { reusable: true, save: true, discardAndRetry: true, discard: true, restoreDraft: false });
  for (const metadata of [{agent:{}}, {agentRetry:{}}, {latestRetryJobId:'retry-1'}]) {
    const actions = generationResultActions({...pending, provider:'openai_compatible', metadata});
    assert.equal(actions.discardAndRetry, false);
    assert.equal(actions.save, true);
  }
  for (const saved of [
    { ...pending, status: 'accepted', accepted_image_id: 'image-1' },
    { ...pending, status: 'accepted', result_path: 'items/item-1/image.png' },
    { ...pending, accepted_image_id: 'image-1' },
  ]) {
    assert.deepEqual(generationResultActions(saved), { reusable: true, save: false, discardAndRetry: false, discard: false, restoreDraft: true });
  }
  for (const status of ['discarded', 'failed', 'cancelled', 'running', 'queued']) {
    assert.equal(generationResultActions({ ...pending, status }).reusable, false);
    assert.equal(generationResultActions({ ...pending, status }).discard, false);
  }
  assert.equal(generationResultActions({ ...pending, result_path: null }).reusable, false);
  assert.equal(generationResultActions().reusable, false);
  assert.equal(generationResultActions({ ...pending, result_path: 'items/item-1/image.png' }).discard, false);
});

test('generation aspect restoration preserves intent without relabeling legacy dimensions', () => {
  for (const ratio of ['auto', '1:1', '3:4', '9:16', '4:3', '16:9']) {
    assert.equal(generationAspectRatio({ requested_aspect_ratio: ratio, size: '1024x1024' }, true), ratio);
  }
  assert.equal(generationAspectRatio({ size: '1024x1024' }, true), '1:1');
  assert.equal(generationAspectRatio({ size: '768x1024' }, true), '3:4');
  assert.equal(generationAspectRatio({ size: '576x1024' }, true), '9:16');
  assert.equal(generationAspectRatio({ size: '1024x768' }, true), '4:3');
  assert.equal(generationAspectRatio({ size: '1024x576' }, true), '16:9');
  assert.equal(generationAspectRatio({ size: '1024x1536' }, true), 'auto');
  assert.equal(generationAspectRatio({ size: '1536x1024' }, true), 'auto');
  assert.equal(generationAspectRatio({ size: '1024x1024' }), 'auto');
  for (const size of ['auto', '0x0', '-1x1024', 'invalid']) {
    assert.equal(generationAspectRatio({ size }, true), 'auto');
  }
});

test('search helpers parse sort operators and supported filter chips', () => {
  assert.deepEqual(parseSearchSortQuery('  cats sort:title  tag:poster '), {
    q: 'cats tag:poster',
    sort: 'title_asc',
    explicitSort: true,
  });
  assert.equal(removeSearchSortOperator('cats sort:oldest source:demo'), 'cats source:demo');
  assert.deepEqual(
    parseStructuredSearchChips('created:7d tag:poster favorite:true has:image created:forever'),
    ['created:7d', 'tag:poster', 'favorite:true', 'has:image'],
  );
});

test('prompt helpers prefer requested text and fall back predictably', () => {
  const prompts = [
    { language: 'zh_hant', text: '原始提示', is_original: true },
    { language: 'en', text: 'English prompt', is_original: false },
  ];

  assert.equal(resolveOriginalPrompt(prompts)?.text, '原始提示');
  assert.equal(resolvePromptText(prompts, 'en'), 'English prompt');
  assert.equal(resolvePromptText(prompts, 'zh_hans'), 'English prompt');
  assert.equal(resolvePromptText([], 'origin', 'Fallback title'), 'Fallback title');
});

test('image helpers select result images and produce safe download names', () => {
  const reference = { role: 'reference_image', original_path: 'reference.png' };
  const result = { role: 'result_image', preview_path: 'preview.webp', original_path: 'result.png' };

  assert.equal(selectPrimaryImage([reference, result]), result);
  assert.equal(imageDisplayPath(result), 'preview.webp');
  assert.equal(imageThumbnailPath({ ...result, thumb_path: 'thumb.webp' }), 'thumb.webp');
  assert.equal(imageThumbnailPath({ ...result, thumb_path: undefined }), 'preview.webp');
  assert.equal(downloadFileName('  Poster / Study  ', 'preview.webp?size=large'), 'poster-study.webp');
});

test('card image candidates match bounded portrait and landscape derivatives without upscaling', () => {
  const image = { original_path: 'original.png', thumb_path: 'thumb.webp', preview_path: 'preview.webp', width: 2000, height: 3000 };
  assert.deepEqual(imageCardSources(image), { src: 'thumb.webp', candidates: [{ path: 'thumb.webp', width: 280 }, { path: 'preview.webp', width: 933 }] });
  assert.deepEqual(imageCardSources({ ...image, width: 3000, height: 2000 }), { src: 'thumb.webp', candidates: [{ path: 'thumb.webp', width: 420 }, { path: 'preview.webp', width: 1400 }] });
  assert.deepEqual(imageCardSources({ ...image, width: 200, height: 300 }), { src: 'thumb.webp', candidates: [] });
  assert.deepEqual(imageCardSources({ ...image, preview_path: undefined }), { src: 'thumb.webp', candidates: [{ path: 'thumb.webp', width: 280 }, { path: 'original.png', width: 2000 }] });
  assert.deepEqual(imageCardSources({ ...image, preview_path: image.thumb_path }), { src: 'thumb.webp', candidates: [] });
});

test('legacy card images retain display fallback when metadata cannot describe responsive candidates', () => {
  const image = { original_path: 'original.png', thumb_path: 'thumb.webp', preview_path: 'preview.webp', width: 2000, height: 3000 };
  for (const change of [{ thumb_path: undefined }, { width: undefined }, { height: 0 }, { width: -1 }, { height: Infinity }, { width: NaN }]) {
    assert.deepEqual(imageCardSources({ ...image, ...change }), { src: 'preview.webp', candidates: [] });
  }
  assert.deepEqual(imageCardSources({ original_path: 'original.png' }), { src: 'original.png', candidates: [] });
  assert.deepEqual(imageCardSources({ thumb_path: 'thumb.webp' }), { src: 'thumb.webp', candidates: [] });
  assert.deepEqual(imageCardSources(), { src: '', candidates: [] });
});

test('batch review slots retain accepted target metadata and result image paths', () => {
  const job = {
    id: 'target-job', generation_group_id: 'target-batch', generation_group_index: 1, generation_group_size: 2,
    status: 'succeeded', result_path: 'generation-results/target-job/result.png',
    created_at: '2026-07-25T00:01:00Z', updated_at: '2026-07-25T00:01:00Z',
  };
  const sibling = { ...job, id: 'target-sibling', generation_group_index: 2, result_path: null, status: 'queued' };
  const session = createGenerationReviewSession([job, sibling], job);
  const resolved = resolveGenerationReviewSlot(session, { ...job, status: 'accepted', result_path: null }, 'saved', {
    targetItemId: 'item-target', targetItemTitle: 'Saved target', resultPath: job.result_path,
  });
  const slot = resolved.slots[0];
  assert.equal(slot.targetItemId, 'item-target');
  assert.equal(slot.targetItemTitle, 'Saved target');
  assert.equal(slot.resultPath, job.result_path);
  assert.equal(generationReviewSlotNavigation(resolved, 'target-job').next?.index, 2);

  const discarded = resolveGenerationReviewSlot(resolved, { ...job, status: 'discarded', result_path: null }, 'discarded');
  assert.equal(discarded.slots[0].resultPath, undefined, 'discarded slots must not retain deleted result paths');
});

test('review reconciliation clears deleted result paths for terminal jobs', () => {
  const job = {
    id: 'deleted-result', generation_group_id: 'deleted-batch', generation_group_index: 1, generation_group_size: 2,
    status: 'discarded', result_path: null,
    created_at: '2026-07-25T00:01:00Z', updated_at: '2026-07-25T00:01:00Z',
  };
  const sibling = { ...job, id: 'deleted-sibling', generation_group_index: 2, status: 'queued' };
  const session = createGenerationReviewSession([job, sibling], job);
  const withStalePath = { ...session, slots: session.slots.map(slot => slot.index === 1 ? { ...slot, resultPath: 'generation-results/deleted-result/result.png' } : slot) };
  const reconciled = reconcileGenerationReviewSession(withStalePath, [job, sibling]);
  assert.equal(reconciled.slots[0].resultPath, undefined);
  const failed = resolveGenerationReviewSlot(withStalePath, { ...job, status: 'failed' }, 'failed');
  assert.equal(failed.slots[0].resultPath, undefined);
});

test('pending retry ids clear after a loaded retry reaches a terminal state', () => {
  const base = { generation_group_id: 'retry-state', created_at: '2026-07-25T00:01:00Z', updated_at: '2026-07-25T00:01:00Z' };
  const jobs = [
    { ...base, id: 'queued-retry', status: 'queued' },
    { ...base, id: 'done-retry', status: 'succeeded' },
  ];
  assert.deepEqual(retainPendingRetryJobIds(['queued-retry', 'done-retry', 'not-loaded'], jobs), ['queued-retry', 'not-loaded']);
});

test('retry metadata preserves an absent-original batch only when identity and slot are explicit', () => {
  const base = { created_at: '2026-07-25T00:01:00Z', updated_at: '2026-07-25T00:01:00Z' };
  const retry = {
    ...base,
    id: 'metadata-retry',
    status: 'queued',
    metadata: {
      retry_of_generation_job_id: 'missing-original',
      generation_group_id: 'metadata-batch',
      generation_group_index: 2,
      generation_group_size: 3,
    },
  };
  const mapped = mapGenerationRetryJobs([retry])[0];
  assert.equal(generationRetryGroupFields(retry)?.generation_group_id, 'metadata-batch');
  assert.equal(mapped.generation_group_id, 'metadata-batch');
  assert.equal(mapped.generation_group_index, 2);
  assert.equal(mapped.generation_group_size, 3);

  const original = { ...base, id: 'chain-original', status: 'failed', generation_group_id: 'chain-batch', generation_group_index: 1, generation_group_size: 3 };
  const retryOne = { ...base, id: 'chain-retry-one', status: 'failed', metadata: { retry_of_generation_job_id: original.id } };
  const retryTwo = { ...base, id: 'chain-retry-two', status: 'queued', metadata: { retry_of_generation_job_id: retryOne.id } };
  const resolution = resolveGenerationRetryGroup(retryTwo, [retryTwo, retryOne, original]);
  assert.deepEqual(resolution?.ancestorIds, [retryOne.id, original.id]);
  assert.equal(resolution?.sourceJob?.id, original.id);
  assert.equal(mapGenerationRetryJobs([retryTwo, retryOne, original])[0].generation_group_id, original.generation_group_id);

  const unknown = { ...base, id: 'unknown-retry', status: 'queued', metadata: { retry_of_generation_job_id: 'missing-original' } };
  assert.equal(mapGenerationRetryJobs([unknown])[0].generation_group_id, undefined);

  const cycleA = { ...base, id: 'cycle-a', status: 'queued', metadata: { retry_of_generation_job_id: 'cycle-b', generation_group_id: 'cycle-batch', generation_group_index: 1, generation_group_size: 2 } };
  const cycleB = { ...base, id: 'cycle-b', status: 'queued', metadata: { retry_of_generation_job_id: 'cycle-a' } };
  assert.equal(resolveGenerationRetryGroup(cycleA, [cycleA, cycleB]), undefined);
});

test('generation failure guidance follows classified metadata exactly', () => {
  const cases = [
    ['policy_violation', 'Cannot generate this image', 'The provider refused this request because it may violate policy. Try changing the prompt.'],
    ['rate_limited', 'Generation is temporarily rate limited', 'Please wait a bit before trying again.'],
    ['provider_unavailable', 'Provider is temporarily unavailable', 'The provider is temporarily unavailable. Please try again shortly.'],
    ['auth_required', 'Provider connection needs attention', 'Reconnect in Config → Providers before retrying.'],
    ['unknown', 'Generation failed', 'You can retry the job or adjust the prompt.'],
  ];

  for (const [kind, title, guidance] of cases) {
    assert.deepEqual(generationFailure({ metadata: { error_kind: kind } }), { kind, title, guidance });
  }
});

test('generation failure guidance never reclassifies diagnostic text', () => {
  assert.equal(generationFailure({
    metadata: { error_kind: 'provider_unavailable' },
    error: 'Token refresh is temporarily unavailable',
  }).kind, 'provider_unavailable');
  assert.equal(generationFailure({ metadata: { error_kind: 'not-a-kind' }, error: '429 rate limit' }).kind, 'unknown');
  assert.equal(generationFailure({ error: 'authentication required' }).kind, 'unknown');
});

test('generation set progress reports exact terminal and active counts', () => {
  assert.equal(generationSetProgressText({
    completed: 2,
    total: 5,
    running: 1,
    queued: 2,
    succeeded: 1,
    failed: 1,
    cancelled: 0,
  }), '2 of 5 finished · 1 running · 2 queued · 1 ready · 1 failed');
});

test('provider pause countdown derives from the authoritative deadline', () => {
  const currentTime = Date.parse('2026-07-19T00:00:00Z');
  assert.equal(providerPauseSeconds({ paused: true, paused_until: '2026-07-19T00:01:05Z', retry_after_seconds: 65 }, currentTime), 65);
  assert.equal(providerPauseSeconds({ paused: true, paused_until: 'invalid', retry_after_seconds: 60 }, currentTime), 60);
  assert.equal(providerPauseSeconds({ paused: true, paused_until: '2026-07-18T23:59:59Z', retry_after_seconds: 60 }, currentTime), 0);
  assert.equal(providerPauseSeconds({ paused: false, paused_until: '2026-07-19T00:01:05Z', retry_after_seconds: 65 }, currentTime), 0);
});

test('appearance presets stay browser-local and reject unknown values', () => {
  assert.equal(APPEARANCE_STORAGE_KEY, 'image-prompt-library.appearance.v1');
  assert.equal(DEFAULT_APPEARANCE, 'pure_white');
  assert.equal(normalizeAppearance('pure_white'), 'pure_white');
  assert.equal(normalizeAppearance('gallery_vermilion'), 'gallery_vermilion');
  assert.equal(normalizeAppearance('pine_archive'), 'pine_archive');
  assert.equal(normalizeAppearance('aubergine_ink'), 'aubergine_ink');
  assert.equal(normalizeAppearance('dark'), 'pure_white');
  assert.equal(normalizeAppearance(null), 'pure_white');
  assert.equal(normalizeAppearance(undefined), 'pure_white');
});

test('starting the app applies the saved appearance without overwriting an existing choice', t => {
  const oldWindow = Object.getOwnPropertyDescriptor(globalThis, 'window');
  const oldDocument = Object.getOwnPropertyDescriptor(globalThis, 'document');
  let stored = null;
  const writes = [];
  const document = { documentElement: { dataset: {} } };
  Object.defineProperty(globalThis, 'window', { configurable: true, value: { localStorage: {
    getItem(key) { assert.equal(key, APPEARANCE_STORAGE_KEY); return stored; },
    setItem(...args) { writes.push(args); },
  } } });
  Object.defineProperty(globalThis, 'document', { configurable: true, value: document });
  t.after(() => {
    if (oldWindow) Object.defineProperty(globalThis, 'window', oldWindow); else delete globalThis.window;
    if (oldDocument) Object.defineProperty(globalThis, 'document', oldDocument); else delete globalThis.document;
  });
  for (const saved of [null, 'pure_white', 'gallery_vermilion', 'pine_archive', 'aubergine_ink']) {
    stored = saved;
    assert.equal(loadAppearance(), saved || 'pure_white');
    applyStoredAppearance();
    assert.equal(document.documentElement.dataset.appearance, saved || 'pure_white');
  }
  assert.deepEqual(writes, []);
});

test('default AI provider uses the sole available provider and preserves an explicit preference', () => {
  const ready = provider => ({
    provider,
    configured: true,
    authenticated: true,
    available: true,
    features: { title_suggestion: true },
  });
  const disconnected = provider => ({
    provider,
    configured: true,
    authenticated: false,
    available: false,
    features: { title_suggestion: false },
  });

  assert.equal(DEFAULT_AI_PROVIDER_STORAGE_KEY, 'image-prompt-library.default_ai_provider');
  assert.equal(resolveDefaultAiProvider(null, [ready('xai_grok_oauth')]), 'xai_grok_oauth');
  assert.equal(resolveDefaultAiProvider(null, [ready('openai_codex_oauth_native')]), 'openai_codex_oauth_native');
  assert.equal(resolveDefaultAiProvider(null, [ready('openai_codex_oauth_native'), ready('xai_grok_oauth')]), 'openai_codex_oauth_native');
  assert.equal(resolveDefaultAiProvider(null, [disconnected('openai_codex_oauth_native'), disconnected('xai_grok_oauth')]), 'openai_codex_oauth_native');
  assert.equal(resolveDefaultAiProvider('xai_grok_oauth', [ready('openai_codex_oauth_native'), disconnected('xai_grok_oauth')]), 'xai_grok_oauth');
});

test('appearance names are localized without changing preset identifiers', () => {
  const traditional = makeTranslator('zh_hant');
  const simplified = makeTranslator('zh_hans');
  const english = makeTranslator('en');

  assert.deepEqual(
    ['appearancePureWhite', 'appearanceGalleryVermilion', 'appearancePineArchive', 'appearanceAubergineInk'].map(key => traditional(key)),
    ['純白', '朱紅', '松綠', '茄紫'],
  );
  assert.deepEqual(
    ['appearancePureWhite', 'appearanceGalleryVermilion', 'appearancePineArchive', 'appearanceAubergineInk'].map(key => simplified(key)),
    ['纯白', '朱红', '松绿', '茄紫'],
  );
  assert.deepEqual(
    ['appearancePureWhite', 'appearanceGalleryVermilion', 'appearancePineArchive', 'appearanceAubergineInk'].map(key => english(key)),
    ['Pure white', 'Red', 'Green', 'Purple'],
  );
});

test('generation sibling navigation sorts a batch and does not wrap', () => {
  const jobs = [1, 3, 2].map(index => ({
    id: `job-${index}`,
    generation_group_id: 'batch-1',
    generation_group_index: index,
    generation_group_size: 3,
    status: 'succeeded',
    created_at: `2026-07-25T00:0${index}:00Z`,
    updated_at: `2026-07-25T00:0${index}:00Z`,
  }));
  const first = generationSiblingNavigation(jobs, jobs[0]);
  assert.deepEqual(first.siblings.map(job => job.id), ['job-1', 'job-2', 'job-3']);
  assert.equal(first.index, 0);
  assert.equal(first.previous, undefined);
  assert.equal(first.next?.id, 'job-2');
  const last = generationSiblingNavigation(jobs, jobs[1]);
  assert.equal(last.index, 2);
  assert.equal(last.next, undefined);
  assert.equal(generationSiblingNavigation(jobs, { ...jobs[0], generation_group_id: null }).total, 1);
});

test('generation review advances forward, wraps, and skips resolved jobs', () => {
  const jobs = [1, 2, 3].map(index => ({
    id: `review-${index}`,
    generation_group_id: 'review-batch',
    generation_group_index: index,
    generation_group_size: 3,
    status: index === 1 ? 'accepted' : 'succeeded',
    accepted_image_id: index === 1 ? `image-${index}` : null,
    result_path: `generation-results/review-${index}/result.png`,
    created_at: `2026-07-25T00:0${index}:00Z`,
    updated_at: `2026-07-25T00:0${index}:00Z`,
  }));
  const session = createGenerationReviewSession(jobs, jobs[1]);
  assert.equal(session.generationGroupSize, 3);
  assert.equal(generationReviewNext(jobs, session, jobs[1].id)?.id, jobs[2].id);
  assert.equal(generationReviewNext(jobs, session, jobs[2].id)?.id, jobs[1].id, 'wraps to the next actionable slot');
});

test('generation review resumes when a later batch result becomes ready', () => {
  const completed = {
    id: 'later-1', generation_group_id: 'later-batch', generation_group_index: 1, generation_group_size: 2,
    status: 'succeeded', result_path: 'generation-results/later-1/result.png', created_at: '2026-07-25T00:01:00Z', updated_at: '2026-07-25T00:01:00Z',
  };
  const waiting = {
    ...completed,
    id: 'later-2', generation_group_index: 2, status: 'queued', result_path: null,
    created_at: '2026-07-25T00:02:00Z', updated_at: '2026-07-25T00:02:00Z',
  };
  const session = resolveGenerationReviewSlot(createGenerationReviewSession([completed, waiting], completed), completed, 'saved');
  assert.equal(generationReviewNext([completed, waiting], session, completed.id), undefined);
  const ready = { ...waiting, status: 'succeeded', result_path: 'generation-results/later-2/result.png' };
  assert.equal(generationReviewNext([completed, ready], session, completed.id)?.id, ready.id);
});

test('generation review keeps stable positions when a retry replaces a slot', () => {
  const original = {
    id: 'retry-original', generation_group_id: 'retry-batch', generation_group_index: 2, generation_group_size: 4,
    status: 'failed', result_path: null, created_at: '2026-07-25T00:02:00Z', updated_at: '2026-07-25T00:02:00Z',
  };
  const sibling = { ...original, id: 'retry-sibling', generation_group_index: 1, status: 'succeeded', result_path: 'generation-results/retry-sibling/result.png' };
  const retry = { ...original, id: 'retry-replacement', status: 'queued' };
  const session = createGenerationReviewSession([original, sibling], original);
  const mapped = mapGenerationRetryToReviewSlot(session, original, retry);
  assert.deepEqual(generationResultPosition({ ...retry, generation_group_id: mapped.generationGroupId, generation_group_index: 2, generation_group_size: 4 }), { index: 2, total: 4 });
  assert.equal(mapped.slots.find(slot => slot.index === 2)?.currentJobId, retry.id);
  assert.equal(generationReviewSummary([sibling, retry], mapped, [retry.id]).pendingRetry, 1);
});

test('generation review waits for missing paginated slots and reconciles them later', () => {
  const first = {
    id: 'paged-1', generation_group_id: 'paged-batch', generation_group_index: 1, generation_group_size: 3,
    status: 'succeeded', result_path: 'generation-results/paged-1/result.png', created_at: '2026-07-25T00:01:00Z', updated_at: '2026-07-25T00:01:00Z',
  };
  const later = [2, 3].map(index => ({
    ...first,
    id: `paged-${index}`,
    generation_group_index: index,
    result_path: `generation-results/paged-${index}/result.png`,
    created_at: `2026-07-25T00:0${index}:00Z`,
    updated_at: `2026-07-25T00:0${index}:00Z`,
  }));
  const initial = createGenerationReviewSession([first], first);
  assert.equal(generationReviewSummary([first], initial).pendingGeneration, 2);
  assert.equal(generationReviewSummary([first], initial).complete, false);

  const reconciled = reconcileGenerationReviewSession(initial, [first, ...later]);
  assert.deepEqual(reconciled.slots.map(slot => slot.currentJobId), ['paged-1', 'paged-2', 'paged-3']);
  assert.equal(generationReviewNext([first, ...later], reconciled, first.id)?.id, 'paged-2');
});

test('generation sibling navigation deduplicates a retry replacement at its stable slot', () => {
  const jobs = [1, 2, 3].map(index => ({
    id: `dedupe-${index}`,
    generation_group_id: 'dedupe-batch',
    generation_group_index: index,
    generation_group_size: 3,
    status: index === 2 ? 'failed' : 'succeeded',
    result_path: index === 2 ? null : `generation-results/dedupe-${index}/result.png`,
    created_at: `2026-07-25T00:0${index}:00Z`,
    updated_at: `2026-07-25T00:0${index}:00Z`,
  }));
  const replacement = {
    ...jobs[1],
    id: 'dedupe-2-retry',
    status: 'succeeded',
    result_path: 'generation-results/dedupe-2-retry/result.png',
    created_at: '2026-07-25T00:12:00Z',
    updated_at: '2026-07-25T00:12:00Z',
  };
  const navigation = generationSiblingNavigation([...jobs, replacement], replacement);
  assert.equal(navigation.total, 3);
  assert.deepEqual(navigation.siblings.map(job => job.id), ['dedupe-1', 'dedupe-2-retry', 'dedupe-3']);
  assert.equal(navigation.index, 1);
});

test('generation review records terminal actions and reports a complete batch summary', () => {
  const jobs = [1, 2, 3, 4, 5].map(index => ({
    id: `summary-${index}`,
    generation_group_id: 'summary-batch',
    generation_group_index: index,
    generation_group_size: 5,
    status: index === 5 ? 'cancelled' : 'succeeded',
    result_path: index === 5 ? null : `generation-results/summary-${index}/result.png`,
    created_at: `2026-07-25T00:0${index}:00Z`,
    updated_at: `2026-07-25T00:0${index}:00Z`,
  }));
  let session = createGenerationReviewSession(jobs, jobs[0]);
  session = resolveGenerationReviewSlot(session, jobs[0], 'saved');
  session = resolveGenerationReviewSlot(session, jobs[1], 'attached');
  session = resolveGenerationReviewSlot(session, jobs[2], 'discarded');
  session = resolveGenerationReviewSlot(session, jobs[3], 'saved');

  assert.equal(generationReviewNext(jobs, session, jobs[3].id), undefined);
  assert.deepEqual(generationReviewSummary(jobs, session), {
    total: 5,
    actionable: 0,
    pendingGeneration: 0,
    pendingRetry: 0,
    saved: 2,
    attached: 1,
    discarded: 1,
    failedOrCancelled: 1,
    resolved: 5,
    complete: true,
  });
  assert.deepEqual(session.slots.map(slot => slot.index), [1, 2, 3, 4, 5], 'original batch numbering remains stable');
});

test('frontend shell declares a mobile viewport and root mount point', async () => {
  const html = await readFile(new URL('../frontend/index.html', import.meta.url), 'utf8');

  assert.match(html, /name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover"/);
  assert.match(html, /<div id="root"><\/div>/);
});

test('image-only compatible provider is selectable independently of title suggestions', () => {
  const compatible = {
    provider: 'openai_compatible', configured: true, authenticated: true, available: true,
    features: { text_to_image: true, image_edit: true, title_suggestion: false },
  };
  assert.equal(resolveDefaultAiProvider(null, [compatible]), 'openai_compatible');
  assert.equal(resolveDefaultAiProvider('openai_compatible', []), 'openai_compatible');
  assert.equal(resolveDefaultAiProvider(null, [{ ...compatible, configured: false }]), 'openai_codex_oauth_native');
});

const { IMAGE25_MODELS, IMAGE25_QUALITIES, COMPATIBLE_SIZE_OPTIONS, LEGACY_RATIO_SIZES, compatibleParameters, compatibleValidation, restoreCompatibleRecipe, imageSizeInfo, compatibleMismatches, imageQualities } = await importTypescript('../frontend/src/utils/compatibleRecipe.ts');

test('size presets and custom dimensions remain independent of every quality setting', () => {
  const recipe = { model: IMAGE25_MODELS[0], quality: 'auto', size: 'auto', background: 'auto', output_format: 'png' };
  assert.ok(COMPATIBLE_SIZE_OPTIONS.includes('1152x2048'));
  for (const size of [...COMPATIBLE_SIZE_OPTIONS, '800x832']) {
    for (const quality of IMAGE25_QUALITIES) {
      const parameters = compatibleParameters({ ...recipe, size, quality });
      assert.equal(parameters.size, size);
      assert.equal(parameters.quality, quality);
      assert.equal('requested_aspect_ratio' in parameters, false);
      const restored = restoreCompatibleRecipe({ parameters });
      assert.equal(restored.size, size);
      assert.equal(restored.quality, quality);
      assert.equal(restored.legacyDerived, false);
    }
  }
});

test('legacy ratio history keeps stored auto or explicit pixels and only derives absent sizes', () => {
  for (const [requested_aspect_ratio, legacySize] of Object.entries(LEGACY_RATIO_SIZES)) {
    const parameters = { model: IMAGE25_MODELS[0], quality: 'xhigh', requested_aspect_ratio };
    const legacy = restoreCompatibleRecipe({ parameters });
    assert.equal(legacy.size, legacySize);
    assert.equal(legacy.legacyDerived, true);
    for (const size of ['auto', '800x832', '2160x3840']) {
      const restored = restoreCompatibleRecipe({ parameters: { ...parameters, size } });
      assert.equal(restored.size, size);
      assert.equal(restored.quality, 'xhigh');
      assert.equal(restored.legacyDerived, false);
    }
    assert.equal(parameters.requested_aspect_ratio, requested_aspect_ratio);
  }
});

test('compatible recipes retain six qualities for snapshots and gateway model aliases', () => {
  for (const model of IMAGE25_MODELS) for (const quality of IMAGE25_QUALITIES) {
    const recipe = { model, quality, size: '2160x3840', background: 'opaque', output_format: 'png' };
    assert.equal(compatibleValidation(recipe), undefined);
    assert.deepEqual(compatibleParameters(recipe), { ...recipe, n: 1 });
    assert.deepEqual(restoreCompatibleRecipe({ model: 'old-default', parameters: { quality: 'low' }, metadata: { requested: recipe } }), { ...recipe, base_url_mode: 'versioned', stream: false, partial_images: 0, response_format: 'auto', transportLegacyDerived: true, legacyDerived: false });
  }
  assert.equal(compatibleValidation(restoreCompatibleRecipe({ parameters: {} })), 'imageModelRequired');
  for (const model of ['gpt-image-2', 'custom-mapping']) for (const quality of IMAGE25_QUALITIES) {
    assert.deepEqual(imageQualities(model), IMAGE25_QUALITIES);
    const recipe = { model, quality, size: '2160x3840', background: 'auto', output_format: 'png' };
    assert.equal(compatibleValidation(recipe), undefined);
    assert.equal(compatibleParameters(recipe).quality, quality);
    assert.equal(restoreCompatibleRecipe({ parameters: recipe }).quality, quality);
  }
});

test('explicit image dimensions are validated independently of legacy composition ratio', () => {
  const recipe = { model: IMAGE25_MODELS[0], quality: 'low', size: 'auto', background: 'auto', output_format: 'png' };
  for (const size of ['auto', '1024x1024', '1536x1024', '1024x1536', '2048x2048', '2048x1152', '3840x2160', '2160x3840', '800x832']) assert.equal(compatibleValidation({ ...recipe, size }), undefined, size);
  for (const size of ['2880x3840', '0x1024', '1025x1024', '4096x1024', '1024x128', '16x16', 'abc', '-1x1024', '01024x1024']) assert.equal(compatibleValidation({ ...recipe, size }), 'imageSizeInvalid', size);
  assert.equal(restoreCompatibleRecipe({ parameters: { requested_aspect_ratio: '9:16', size: '2160x3840' } }).size, '2160x3840');
  assert.equal(restoreCompatibleRecipe({ parameters: { requested_aspect_ratio: '9:16' } }).size, '720x1280');
  assert.equal(restoreCompatibleRecipe({ parameters: { requested_aspect_ratio: '9:16', size: '2160x3840' }, metadata: { requested: { size: '720x1280' } } }).size, '720x1280');
  assert.deepEqual(imageSizeInfo('2160x3840', '1:1'), { experimental: true, conflict: true });
});

test('transparency conflicts are blocked and compression zero survives JSON serialization', () => {
  const recipe = { model: IMAGE25_MODELS[1], quality: 'max', size: 'auto', background: 'transparent', output_format: 'webp' };
  for (const output_compression of [0, 100]) assert.equal(JSON.parse(JSON.stringify(compatibleParameters({ ...recipe, output_compression }))).output_compression, output_compression);
  assert.equal(compatibleValidation({ ...recipe, output_format: 'jpeg' }), 'imageTransparencyConflict');
  assert.equal(compatibleValidation({ ...recipe, output_compression: 101 }), 'imageCompressionInvalid');
  assert.equal('output_compression' in compatibleParameters({ ...recipe, output_format: 'png', output_compression: 0 }), false);
  assert.deepEqual(compatibleMismatches({ metadata: { requested: { size: '2160x3840', background: 'transparent', output_format: 'png' }, decoded_image: { width: 1024, height: 1536, format: 'JPEG', has_transparent_pixels: false } } }), ['imageSizeMismatch', 'imageFormatMismatch', 'imageAlphaMismatch']);
  assert.deepEqual(compatibleMismatches({ metadata: { requested: { size: 'auto' }, decoded_image: { width: 1024, height: 1536 } } }), []);
});

test('actual frontend API serializes frozen single/batch/edit recipes and preserves prompt bytes', async () => {
  let source = await readFile(new URL('../frontend/src/api/client.ts', import.meta.url), 'utf8');
  source = source.replace(/import \{[^\n]+\} from '\.\/generationSubmission';/, (await readFile(new URL('../frontend/src/api/generationSubmission.ts', import.meta.url), 'utf8')).replaceAll('export ', ''));
  const readSource = await readFile(new URL('../frontend/src/api/readJson.ts', import.meta.url), 'utf8');
  source = source.replace("import { readJson } from './readJson';", readSource.replaceAll('export ', ''));
  const captureSource = await readFile(new URL('../frontend/src/utils/quickCapture.ts', import.meta.url), 'utf8');
  source = source.replace("import { captureFormData, type CaptureLanguageResult, type CaptureRequest } from '../utils/quickCapture';", captureSource.replaceAll('export ', ''));
  source = source.replace("import { DEFAULT_ITEM_SORT } from '../utils/searchSort';", "const DEFAULT_ITEM_SORT = 'updated_desc';").replaceAll('import.meta.env', '({})');
  const javascript = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } }).outputText;
  const { api } = await import(`data:text/javascript;base64,${Buffer.from(javascript).toString('base64')}`);
  const originalFetch = globalThis.fetch;
  const requests = [];
  globalThis.fetch = async (url, init) => {
    const body = JSON.parse(init.body);
    requests.push({ url, body });
    return Response.json(url.endsWith('/sets') ? setReceipt(body.count) : {id: 'single'});
  };
  try {
    const recipe = { model: IMAGE25_MODELS[3], quality: 'xhigh', size: '2160x3840', background: 'transparent', output_format: 'webp', output_compression: 0 };
    const prompt = '  A simple object.\n\nKeep original text.  \n';
    const job = { provider: 'openai_compatible', model: recipe.model, mode: 'text_to_image', prompt_text: prompt, parameters: { requested_aspect_ratio: '9:16', ...compatibleParameters(recipe) } };
    await api.createGenerationJob(job);
    for (const count of [3, 5, 10]) await api.createGenerationSet({ job, count });
    await api.createGenerationJob({ ...job, mode: 'image_edit', parameters: { ...job.parameters, input_images: [{ image_id: 'fixture' }] } });
    for (const request of requests) {
      const payload = request.body.job || request.body;
      assert.equal(payload.prompt_text, prompt);
      assert.equal(payload.model, recipe.model);
      assert.equal(payload.parameters.size, '2160x3840');
      assert.equal(payload.parameters.quality, 'xhigh');
      assert.equal(payload.parameters.output_compression, 0);
      assert.equal(payload.parameters.n, 1);
    }
    assert.deepEqual(requests.slice(1, 4).map(r => r.body.count), [3, 5, 10]);
    assert.equal(requests.at(-1).body.mode, 'image_edit');
  } finally { globalThis.fetch = originalFetch; }
});

async function loadResultSummaryRenderer() {
  const { createRequire } = await import('node:module');
  const { pathToFileURL } = await import('node:url');
  const require = createRequire(import.meta.url);
  const toModule = source => `data:text/javascript;base64,${Buffer.from(source).toString('base64')}`;
  const recipeSource = await readFile(new URL('../frontend/src/utils/compatibleRecipe.ts', import.meta.url), 'utf8');
  const recipeModule = toModule(ts.transpileModule(recipeSource, { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } }).outputText);
  const source = await readFile(new URL('../frontend/src/components/GenerationResultSummary.tsx', import.meta.url), 'utf8');
  const javascript = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX } }).outputText
    .replace(/(['"])react\/jsx-runtime\1/g, JSON.stringify(pathToFileURL(require.resolve('react/jsx-runtime')).href))
    .replace(/(['"])\.\.\/utils\/compatibleRecipe\1/g, JSON.stringify(recipeModule));
  const { GenerationResultSummary } = await import(toModule(javascript));
  const { renderToStaticMarkup } = await import('react-dom/server');
  const { createElement } = await import('react');
  return job => renderToStaticMarkup(createElement(GenerationResultSummary, { job, t: key => key }));
}

const renderResultSummary = await loadResultSummaryRenderer();
function summaryJob(overrides = {}) {
  return { id: 'test', provider: 'openai_compatible', status: 'succeeded', prompt_text: '', result_path: 'synthetic.png', created_at: '', updated_at: '', metadata: {
    requested: { size: '2160x3840', output_format: 'png', quality: 'low' },
    decoded_image: { width: 941, height: 1672, format: 'PNG', has_transparent_pixels: false },
  }, ...overrides };
}

test('result summary exposes dimension mismatch before diagnostics are expanded', () => {
  const html = renderResultSummary(summaryJob());
  const visibleSummary = html.slice(0, html.indexOf('<details'));
  assert.match(visibleSummary, /imageResultMismatch/);
  assert.match(visibleSummary, /2160 × 3840/);
  assert.match(visibleSummary, /941 × 1672/);
  assert.match(visibleSummary, /imageSizeMismatch/);
  assert.match(visibleSummary, /low/);
});

test('HTTP success and service labels alone cannot verify an image', () => {
  const html = renderResultSummary(summaryJob({ metadata: { response: { size: '2160x3840' }, request_diagnostics: { http_status: 200 } } }));
  assert.match(html, /imageResultUnverified/);
  assert.doesNotMatch(html, /imageResultDecoded|is-success/);
  const failed = renderResultSummary(summaryJob({ status: 'failed' }));
  assert.match(failed, /imageResultUnverified/);
  assert.doesNotMatch(failed, /imageResultDecoded|is-success/);
});

test('auto-sized decoded result is successful without a size mismatch', () => {
  const job = summaryJob();
  job.metadata.requested.size = 'auto';
  const html = renderResultSummary(job);
  assert.match(html, /imageResultDecoded/);
  assert.doesNotMatch(html, /imageSizeMismatch|imageResultMismatch/);
});

test('transparency requested but absent is visible without opening records', () => {
  const job = summaryJob();
  job.metadata.requested = { size: 'auto', output_format: 'png', background: 'transparent', quality: 'max' };
  const html = renderResultSummary(job);
  const visibleSummary = html.slice(0, html.indexOf('<details'));
  assert.match(visibleSummary, /imageAlphaMismatch/);
  assert.match(visibleSummary, /imageActualOpaque/);
  assert.match(visibleSummary, /max/);
  assert.equal(renderResultSummary(summaryJob({ provider: 'codex' })), '');
});

const { imageSizeLabel, imageSizeBadge, imageQualityLabel } = await importTypescript('../frontend/src/utils/compatibleRecipe.ts');
test('size labels retain exact pixels and reduce aspect ratios', () => {
  assert.equal(imageSizeLabel('1024x1024'), '1024x1024 (1:1)');
  assert.equal(imageSizeLabel('720x1280'), '720x1280 (9:16)');
  assert.equal(imageSizeLabel('2160x3840'), '2160x3840 (9:16)');
  assert.equal(imageSizeLabel('auto'), 'auto');
  assert.equal(imageSizeLabel('0x0'), '0x0');
});
test('compatible quality labels and historical max stay available', () => {
  for (const model of ['gpt-image-2.5-flare', 'gpt-image-2.5-sunburst']) assert.deepEqual(imageQualities(model), ['auto','low','medium','high','xhigh','max']);
  assert.equal(imageQualityLabel('high', makeTranslator('zh_hans')), '高 (high)');
  assert.equal(imageQualityLabel('xhigh', makeTranslator('zh_hans')), '超高 (xhigh)');
  assert.equal(imageQualityLabel('max', makeTranslator('zh_hans')), '最高 (max)');
  const restored = restoreCompatibleRecipe({parameters: {model:'gpt-image-2.5-sunburst', quality:'max', size:'2160x3840'}});
  assert.equal(compatibleParameters(restored).quality, 'max');
  assert.equal(compatibleParameters(restored).size, '2160x3840');
});
test('quality mismatch is detected from service labels even without decoded metadata', () => {
  assert.deepEqual(compatibleMismatches({metadata:{requested:{quality:'max'},response:{quality:'medium'}}}), ['imageQualityMismatch']);
  assert.deepEqual(compatibleMismatches({metadata:{requested:{quality:'auto'},response:{quality:'medium'}}}), []);
  assert.deepEqual(compatibleMismatches({metadata:{requested:{quality:'max'}}}), []);
});

test('size badge preserves exact custom pixels and does not infer a billing tier', () => {
  for (const [size, badge] of Object.entries({auto: 'auto', '1024x1024': '1K', '1536x1024': '1K', '1024x1536': '1K', '2048x2048': '2K', '2048x1152': '2K', '1152x2048': '2K', '3840x2160': '4K', '2160x3840': '4K'})) {
    assert.equal(imageSizeBadge(size), badge);
  }
  assert.equal(imageSizeBadge('1728x2304'), 'px');
  assert.equal(imageSizeLabel('1728x2304'), '1728x2304 (3:4)');
  assert.equal(imageSizeBadge('4096x4096'), 'px');
  assert.equal(imageSizeBadge('invalid'), 'px');
});


test('metadata GETs share in-flight work and time out even when fetch ignores abort', async () => {
  const { readJson } = await importTypescript('../frontend/src/api/readJson.ts');
  const originalFetch = globalThis.fetch;
  let requests = 0;
  let signal;
  globalThis.fetch = (_url, init) => { requests += 1; signal = init.signal; return new Promise(() => {}); };
  try {
    const first = readJson('/bounded-test', 15);
    const duplicate = readJson('/bounded-test', 15);
    assert.equal(first, duplicate);
    await assert.rejects(first, /timed out/);
    assert.equal(requests, 1);
    assert.equal(signal.aborted, true);
    globalThis.fetch = async () => ({ ok: true, json: async () => ({ recovered: true }) });
    assert.deepEqual(await readJson('/bounded-test', 100), { recovered: true });
    globalThis.fetch = async () => ({ ok: true, json: () => new Promise(() => {}) });
    await assert.rejects(readJson('/body-timeout', 15), /timed out/);
  } finally { globalThis.fetch = originalFetch; }
});

test('fresh metadata reads bypass an older in-flight response without losing newer sharing', async () => {
  const { readJson } = await importTypescript('../frontend/src/api/readJson.ts');
  const originalFetch = globalThis.fetch;
  const pending = [];
  globalThis.fetch = (url, init) => new Promise(resolve => pending.push({ url, init, resolve }));
  try {
    const beforeMutation = readJson('/fresh-history-test');
    assert.equal(readJson('/fresh-history-test'), beforeMutation);
    const afterMutation = readJson('/fresh-history-test', undefined, { fresh: true });
    assert.notEqual(afterMutation, beforeMutation);
    assert.equal(pending.length, 2);
    pending[0].resolve({ ok: true, json: async () => ({ status: 'succeeded' }) });
    assert.deepEqual(await beforeMutation, { status: 'succeeded' });
    assert.equal(readJson('/fresh-history-test'), afterMutation, 'settling an older request must not remove the fresh pending entry');
    assert.equal(pending.length, 2);
    pending[1].resolve({ ok: true, json: async () => ({ status: 'discarded' }) });
    assert.deepEqual(await afterMutation, { status: 'discarded' });
    const later = readJson('/fresh-history-test');
    assert.equal(pending.length, 3, 'the fresh request is removed after its own settlement');
    pending[2].resolve({ ok: true, json: async () => ({ status: 'accepted' }) });
    assert.deepEqual(await later, { status: 'accepted' });
    assert.ok(pending.every(request => request.init.method === undefined), 'fresh reads never submit a mutation');
  } finally { globalThis.fetch = originalFetch; }
});

test('a rejected older metadata read cannot remove a fresh in-flight request', async () => {
  const { readJson } = await importTypescript('../frontend/src/api/readJson.ts');
  const originalFetch = globalThis.fetch;
  const pending = [];
  globalThis.fetch = () => new Promise((resolve, reject) => pending.push({ resolve, reject }));
  try {
    const older = readJson('/fresh-rejection-test');
    const fresh = readJson('/fresh-rejection-test', undefined, { fresh: true });
    const rejection = assert.rejects(older, /old request failed/);
    pending[0].reject(Error('old request failed')); await rejection;
    assert.equal(readJson('/fresh-rejection-test'), fresh);
    pending[1].resolve({ ok: true, json: async () => ({ recovered: true }) });
    assert.deepEqual(await fresh, { recovered: true });
    assert.equal(pending.length, 2);
  } finally { globalThis.fetch = originalFetch; }
});

test('history and batch API fresh reads retain filter parameters and bypass the pre-mutation response', async () => {
  let source = await readFile(new URL('../frontend/src/api/client.ts', import.meta.url), 'utf8');
  source = source.replace(/import \{[^\n]+\} from '\.\/generationSubmission';/, (await readFile(new URL('../frontend/src/api/generationSubmission.ts', import.meta.url), 'utf8')).replaceAll('export ', ''));
  const readSource = await readFile(new URL('../frontend/src/api/readJson.ts', import.meta.url), 'utf8');
  source = source.replace("import { readJson } from './readJson';", readSource.replaceAll('export ', ''));
  const captureSource = await readFile(new URL('../frontend/src/utils/quickCapture.ts', import.meta.url), 'utf8');
  source = source.replace("import { captureFormData, type CaptureLanguageResult, type CaptureRequest } from '../utils/quickCapture';", captureSource.replaceAll('export ', ''));
  source = source.replace("import { DEFAULT_ITEM_SORT } from '../utils/searchSort';", "const DEFAULT_ITEM_SORT = 'updated_desc';").replaceAll('import.meta.env', '({})');
  const javascript = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } }).outputText;
  const { api } = await import(`data:text/javascript;base64,${Buffer.from(javascript).toString('base64')}`);
  const originalFetch = globalThis.fetch;
  const pending = [];
  globalThis.fetch = (url, init) => new Promise(resolve => pending.push({ url, init, resolve }));
  try {
    const params = { limit: 48, statuses: 'succeeded,accepted', prepare_references: false };
    for (const read of [options => api.generationJobs(params, options), options => api.generationSet('test-batch', options)]) {
      const start = pending.length;
      const old = read();
      assert.equal(read(), old);
      const fresh = read({ fresh: true });
      assert.equal(pending.length, start + 2);
      assert.equal(pending[start].url, pending[start + 1].url);
      pending[start].resolve({ ok: true, json: async () => ({ jobs: [{ id: 'old' }] }) });
      await old;
      assert.equal(read(), fresh);
      pending[start + 1].resolve({ ok: true, json: async () => ({ jobs: [{ id: 'new' }] }) });
      assert.deepEqual(await fresh, { jobs: [{ id: 'new' }] });
    }
    const query = new URL(pending[0].url, 'http://localhost').searchParams;
    assert.equal(query.get('statuses'), 'succeeded,accepted');
    assert.equal(query.get('prepare_references'), 'false');
    assert.equal(query.get('fresh'), null, 'fresh is a client option, not a server query flag');
    assert.ok(pending.every(request => request.init.method === undefined));
  } finally { globalThis.fetch = originalFetch; }
});


test('moderation guidance distinguishes structured input and output without guessing from text', () => {
  const t = key => key;
  const job = stage => ({ metadata: { error_kind: 'policy_violation', error_diagnostics: { error: {
    moderation_details: { moderation_stage: stage },
  } } } });
  assert.equal(generationModerationGuidance(job('input'), t), 'generationModerationInput');
  assert.equal(generationModerationGuidance(job('output'), t), 'generationModerationOutput');
  assert.equal(generationModerationGuidance(job('secret'), t), 'generationModerationUnknown');
  assert.equal(generationModerationGuidance({ metadata: { error_kind: 'policy_violation' }, error: 'input sexual' }, t), 'generationModerationUnknown');
  assert.equal(generationModerationGuidance({ metadata: { error_diagnostics: { error: { code: 'moderation_blocked' } } } }, t), 'generationModerationUnknown');
  assert.equal(generationModerationGuidance({ metadata: { error_kind: 'rate_limited' } }, t), undefined);
});


test('full editor preserves other languages, exact whitespace, source flags and provenance', async () => {
  const { mergeEditorPrompts } = await importTypescript('../frontend/src/utils/editorPrompts.ts');
  const existing = [
    { id: 'a', language: 'und', text: '  星  \n', is_original: true, is_primary: true, provenance: { kind: 'manual', capture: { format: 'PNG' } } },
    { id: 'b', language: 'en', text: '  Star\n\n', is_original: false, is_primary: false, provenance: { kind: 'translation' } },
    { id: 'c', language: 'fr', text: 'Étoile', is_original: false, is_primary: false, provenance: {} },
  ];
  const updated = mergeEditorPrompts(existing, { en: '  Star!\n\n', zh_hans: '', zh_hant: '' }, {}, 'und');
  assert.equal(updated.length, 3);
  assert.equal(updated[0].text, existing[0].text);
  assert.equal(updated[0].is_original, true);
  assert.deepEqual(updated[0].provenance, existing[0].provenance);
  assert.equal(updated[1].text, '  Star!\n\n');
  assert.equal(updated[2].text, 'Étoile');
  assert.equal(existing[1].text, '  Star\n\n');
  const corrected = mergeEditorPrompts(existing, { en: existing[1].text }, {}, 'en');
  assert.equal(corrected.filter(p => p.is_original).length, 1);
  assert.equal(corrected.find(p => p.is_original).language, 'en');
});
