import { emptyGalleryDraft, type GalleryDraft } from './galleryRecipe';
import { readGenerationPreference } from './generationPreferences';
import { pickCompatibleTransportOverrides } from './compatibleRecipe';
// One optional composer buffer, never a task/image database. Opening it never submits.
const DATABASE = 'image-prompt-library-workspace-draft';
export function validateGalleryDraft(value: unknown): GalleryDraft | undefined {
  if(!value||typeof value!=='object')return;
  const draft=value as Partial<GalleryDraft>;
  if(typeof draft.prompt!=='string'||draft.prompt.length>200000||!Array.isArray(draft.inputs)||draft.inputs.length>16||!['openai_compatible','openai_codex_oauth_native','xai_grok_oauth'].includes(draft.provider||''))return;
  const fallback=emptyGalleryDraft();
  const draftId = typeof draft.draftId === 'string' && /^[a-f0-9-]{36}$/.test(draft.draftId) ? draft.draftId : undefined;
  // Historical transport overrides belong to this current card only. The normal
  // per-profile preference reader deliberately excludes them for future tasks.
  const recipe={...readGenerationPreference({getItem:()=>JSON.stringify(draft.recipe),setItem:()=>undefined},'',draft.recipe?.model||'',draft.recipe?.protocol,draft.recipe?.service_preset),...(draft.provider==='openai_compatible'?{...pickCompatibleTransportOverrides(draft.recipe),...(draft.recipe?.transportLegacyDerived===true?{transportLegacyDerived:true as const}:{})}:{})};
  const templateValues=draft.templateValues&&typeof draft.templateValues==='object'?Object.fromEntries(Object.entries(draft.templateValues).filter(([key,value])=>key.length<=200&&typeof value==='string'&&value.length<=200000)):undefined;
  const inputs:GalleryDraft['inputs']=[];
  for(const input of draft.inputs){
    if(!input||typeof input.id!=='string'||typeof input.name!=='string'||!['uploaded','generated_result','library'].includes(input.source))return;
    const origin = input.recipeSource;
    const recipeSource = origin && typeof origin.jobId === 'string' && origin.jobId.length > 0 &&
      Number.isSafeInteger(origin.inputIndex) && origin.inputIndex >= 0 &&
      (origin.sha256 === undefined || typeof origin.sha256 === 'string' && /^[a-f0-9]{64}$/i.test(origin.sha256))
      ? {jobId: origin.jobId, inputIndex: origin.inputIndex, sha256: origin.sha256} : undefined;
    // Picker previews are decoded again from their original identity on reload.
    const dataUrl=input.source==='uploaded'&&typeof input.dataUrl==='string'&&/^data:image\/(png|jpeg|webp|gif);base64,/i.test(input.dataUrl)&&input.dataUrl.length<42*1024*1024?input.dataUrl:undefined;
    const resultPath=typeof input.resultPath==='string'&&/^generation-(references|results)\/[\w./-]+$/.test(input.resultPath)&&!input.resultPath.includes('..')?input.resultPath:undefined;
    const previewUrl=dataUrl||(resultPath?`/media/${resultPath}`:'');
    inputs.push({id:input.id,name:input.name,source:input.source,dataUrl,resultPath,previewUrl,recipeSource,editParentId:typeof input.editParentId==='string'?input.editParentId:undefined,imageId:typeof input.imageId==='string'?input.imageId:undefined,sourceItemId:typeof input.sourceItemId==='string'?input.sourceItemId:undefined,role:typeof input.role==='string'?input.role:undefined,missing:Boolean(input.missing||!dataUrl&&!resultPath&&!input.imageId||origin!==undefined&&!recipeSource)});
  }
  return {...fallback,draftId,prompt:draft.prompt,provider:draft.provider!,profileId:typeof draft.profileId==='string'?draft.profileId:'',sourceItemId:typeof draft.sourceItemId==='string'?draft.sourceItemId:undefined,aspectRatio:typeof draft.aspectRatio==='string'&&/^(auto|[1-9]\d*:[1-9]\d*)$/.test(draft.aspectRatio)?draft.aspectRatio:'auto',aspectInjection:typeof draft.aspectInjection==='boolean'?draft.aspectInjection:undefined,resolution:draft.resolution==='2k'?'2k':'1k',promptLanguage:['en','zh_hans','zh_hant'].includes(draft.promptLanguage||'')?draft.promptLanguage:undefined,templateValues,recipe,inputs};
}
function openDraft(): Promise<IDBDatabase> {
  return new Promise((resolve,reject)=>{ const request=indexedDB.open(DATABASE,1); request.onupgradeneeded=()=>request.result.createObjectStore('draft'); request.onsuccess=()=>resolve(request.result);request.onerror=()=>reject(request.error); });
}
export async function readGalleryDraft(): Promise<GalleryDraft | undefined> {
  const db = await openDraft();
  try {
    return await new Promise<GalleryDraft | undefined>((resolve, reject) => {
      // Two tabs opening an older draft must share its ID even before the
      // composer autosaves. Serialize the first read and write in one store.
      const tx = db.transaction('draft', 'readwrite');
      const store = tx.objectStore('draft');
      let draft: GalleryDraft | undefined;
      tx.oncomplete = () => resolve(draft);
      tx.onabort = () => reject(tx.error ?? new Error('无法确认草稿标识'));
      const request = store.get('current');
      request.onsuccess = () => {
        try {
          draft = validateGalleryDraft(request.result);
          if (draft && !draft.draftId) {
            draft.draftId = crypto.randomUUID();
            store.put({...request.result, draftId: draft.draftId}, 'current');
          }
        } catch {
          tx.abort();
        }
      };
    });
  } finally {
    db.close();
  }
}
export async function saveGalleryDraft(value?: GalleryDraft): Promise<void> {
  const safe = validateGalleryDraft(value);
  // Only an explicit clear may delete the last committed draft. In particular,
  // an over-limit paste still needs the previous prompt and images on disk.
  if (value !== undefined && !safe) throw Error('当前草稿无法保存，已保留上一次保存的内容。');
  const db = await openDraft();
  try {
    await new Promise<void>((resolve, reject) => {
      const tx = db.transaction('draft', 'readwrite');
      const store = tx.objectStore('draft');
      tx.oncomplete = () => resolve();
      tx.onabort = () => reject(tx.error ?? Error('草稿写入已中止。'));
      if (safe) store.put(safe, 'current');
      else store.delete('current');
    });
  } finally {
    db.close();
  }
}
