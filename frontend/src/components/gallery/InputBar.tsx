// Playground InputBar layout adapted to the existing backend queue and recipe contract.
import { useEffect, useRef, useState } from 'react';
import { ArrowRight, Plus, ImagePlus, Settings2, X, Layers, ChevronDown, LoaderCircle, Check } from 'lucide-react';
import { api, mediaUrl } from '../../api/client';
import type { PendingSubmission } from '../../api/generationSubmission';
import type { GenerationJobRecord, GenerationProviderStatus, GenerationSetCount, ItemDetail, ModelCatalog, OpenAICompatibleProfile } from '../../types';
import type { Translator } from '../../utils/i18n';
import { readLocalPreferences, type LocalPreferences } from '../../utils/localPreferences';
import { resolveAuto4k, clearCompatibleTransportOverrides, compatibleValidation, nativeParameterIssue, IMAGE25_QUALITIES } from '../../utils/compatibleRecipe';
import { agentJobSource, applyGalleryImageSettings, sharedImageCount, type GalleryImageSettings, type GalleryImageSettingsCommand } from '../../utils/agentGalleryBridge';
import { readGenerationPreference, writeGenerationPreference, lastGenerationProfile } from '../../utils/generationPreferences';
import { imageModelCapability, profileModelChoices, profileModelInfo } from '../../utils/profileSettings';
import { fillRecipeInputs, recipeInputs, restoreRecipeInputs, type RecipeInput } from '../../utils/recipeInputs';
import { draftFromJob, emptyGalleryDraft, galleryPayload, libraryRecipeImage, type GalleryDraft } from '../../utils/galleryRecipe';
import { readGalleryDraft, saveGalleryDraft, type GalleryDraftVersion } from '../../utils/galleryDraft';
import NativeImageParameters from '../NativeImageParameters';
import { nativeRecipeDefaults, museAspectRatio, MUSE_ASPECT_RATIOS } from '../../utils/compatibleRecipe';
import ReferencePicker from './ReferencePicker';
import SizeDialog from './SizeDialog';
import { extractPromptTemplateVariableRecords, resolvePromptTemplate } from '../../utils/promptTemplateVariables';
import './InputBar.css';

export interface GalleryCommand {id:number;item?:ItemDetail;imageId?:string;job?:GenerationJobRecord;editResult?:boolean}
interface Props {draftRevision?:{current:number};command?:GalleryCommand;imageSettingsCommand?:GalleryImageSettingsCommand;preferences:LocalPreferences;t:Translator;active:boolean;onCreated:(jobs?:GenerationJobRecord[])=>void;onOpenSettings:()=>void;configurationRevision:number;promptVariablesEnabled?:boolean;promptLanguage?:string;preferredProvider?:string;onOpenAgent?:(id:string)=>void;onImageSettingsChange?:(settings:GalleryImageSettings)=>void;onSendToAgent?:(job:GenerationJobRecord,intent:'reference'|'conversation')=>void}
export function imageDataUrl(blob: Blob): Promise<string> {return new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(String(reader.result));reader.onerror=()=>reject(new Error('图片读取失败'));reader.readAsDataURL(blob);});}
async function verifiedInput(input:RecipeInput) {
  let data=input.dataUrl;
  if(!data){let url=input.resultPath?mediaUrl(input.resultPath):'';if(!url&&input.sourceItemId&&input.imageId){const image=(await api.item(input.sourceItemId)).images.find(candidate=>candidate.id===input.imageId);if(image)url=mediaUrl(image.original_path);}if(!url)throw new Error('参考图缺失');const result=await fetch(url,{cache:'no-store'});if(!result.ok)throw new Error('参考图无法读取');data=await imageDataUrl(await result.blob());}
  const image=new Image();image.src=data;await image.decode();return data;
}
export default function InputBar({draftRevision,command,imageSettingsCommand,preferences,t,active,onCreated,onOpenSettings,configurationRevision,promptVariablesEnabled=false,promptLanguage,preferredProvider,onOpenAgent,onImageSettingsChange,onSendToAgent}:Props) {
  const [draft,setDraft]=useState<GalleryDraft>(emptyGalleryDraft),[providers,setProviders]=useState<GenerationProviderStatus[]>([]),[profiles,setProfiles]=useState<OpenAICompatibleProfile[]>([]);
  const [pendingReceipt,setPendingReceipt]=useState<PendingSubmission | undefined>(()=>api.pendingGeneration('gallery'));
  const [draftId,setDraftId]=useState<string|undefined>(()=>globalThis.crypto?.randomUUID?.());
  const [draftReadFailed,setDraftReadFailed]=useState(false);
  const [draftCleared,setDraftCleared]=useState(false);
  const [draftWriteError,setDraftWriteError]=useState('');
  const [configurationError,setConfigurationError]=useState('');
  const [loading,setLoading]=useState(true),[refreshing,setRefreshing]=useState(false),[reading,setReading]=useState(false),[busy,setBusy]=useState(false),[error,setError]=useState(''),[uncertain,setUncertain]=useState(!!pendingReceipt),[count,setCount]=useState<GenerationSetCount>(pendingReceipt?.setCount??1);
  const [referenceSize,setReferenceSize]=useState<{width:number;height:number}>();
  const [referenceStatus,setReferenceStatus]=useState<'loading'|'ready'|'error'>('loading');
  const referenceSource=useRef<RecipeInput|undefined>(undefined);
  const measuredReferenceSize=draft.inputs[0]&&referenceSource.current===draft.inputs[0]?referenceSize:undefined;
  const [panel,setPanel]=useState(''),[picker,setPicker]=useState(false);
  const [modelQuery,setModelQuery]=useState('');
  useEffect(()=>{if(panel!=='model')setModelQuery('');},[panel]);
  const fileRef=useRef<HTMLInputElement>(null),textRef=useRef<HTMLTextAreaElement>(null),submitLock=useRef(false),readSequence=useRef(0),persistSequence=useRef(Promise.resolve());
  const consumedCommand=useRef<number|undefined>(undefined);
  const initialization=useRef<'opening'|'awaiting-defaults'|'ready'>('opening');
  const openingDraft=useRef<{version:GalleryDraftVersion; read:ReturnType<typeof readGalleryDraft>}|undefined>(undefined);
  const initialDraft=useRef<GalleryDraft|undefined>(draft);
  const draftVersion=useRef<GalleryDraftVersion>({});
  const unverifiedInputs=useRef(new WeakMap<RecipeInput,RecipeInput>());
  // A card starts its recipe lookup before this component receives the command.
  const localRevision=useRef(0);
  const editRevision=draftRevision??localRevision;
  const fileReadSequence=useRef(0),pendingFiles=useRef<Promise<void>|undefined>(undefined);
  const mounted=useRef(true);
  const catalogUpdates=useRef(new Map<string,ModelCatalog>());
  const reportedImageSettings=useRef('');
  const consumedImageSettings=useRef<number|undefined>(undefined);
  const [appliedImageSettings,setAppliedImageSettings]=useState<number>();
  // Every intentional edit owns the draft from this point onward. Pending history,
  // attachment, submission and first-load callbacks may only write to their original epoch.
  // Count changes and attempts to read files invalidate late history actions,
  // but do not replace any content in the opening draft.
  const unchangedRevision=useRef(0);
  const canRestore=()=>editRevision.current===unchangedRevision.current;
  const beginEdit=(changesDraft=true)=>{
    if(!changesDraft&&canRestore())unchangedRevision.current++;
    editRevision.current++;readSequence.current++;consumedCommand.current=command?.id;setReading(!!pendingFiles.current);
  };
  const editDraft=(update:GalleryDraft|((current:GalleryDraft)=>GalleryDraft))=>{beginEdit();setDraft(update);};
  useEffect(()=>{mounted.current=true;return()=>{mounted.current=false;readSequence.current++;fileReadSequence.current++;};},[]);
  useEffect(()=>{readSequence.current++;fileReadSequence.current++;pendingFiles.current=undefined;setReading(false);},[active]);
  useEffect(()=>{let current=true;setReferenceSize(undefined);setReferenceStatus('loading');if(draft.provider==='openai_compatible'&&(draft.recipe.size_mode==='auto4k'||panel==='size')&&draft.inputs[0])void verifiedInput(draft.inputs[0]).then(async data=>{const image=new Image();image.src=data;await image.decode();if(current){referenceSource.current=draft.inputs[0];setReferenceSize({width:image.naturalWidth,height:image.naturalHeight});setReferenceStatus('ready');}}).catch(()=>{if(current)setReferenceStatus('error');});return()=>{current=false;};},[draft.provider,draft.recipe.size_mode,draft.inputs[0],panel]);
  const provider=providers.find(p=>p.provider===draft.provider);
  const profile=profiles.find(p=>p.id===draft.profileId);
  const protocol=profile?.protocol||'openai_compatible';
  const museApi=draft.provider==='openai_compatible'&&profile?.service_preset==='muse';
  const presetChanged=draft.provider==='openai_compatible'&&(draft.recipe.service_preset||'generic')!==(profile?.service_preset||'generic');
  const limit=museApi?4:provider?.max_input_images||4;
  const nativeApi=draft.provider==='openai_compatible'&&protocol!=='openai_compatible';
  const reopening=draftCleared&&preferences.persistInputOnRestart;
  const draftBlocked=preferences.persistInputOnRestart&&(draftReadFailed||draftCleared);
  const ready=draft.provider==='openai_compatible'?Boolean(profile?.configured):Boolean(provider?.can_generate??provider?.available);
  function restoreReceipt(id: string | undefined) {
    const pending=api.pendingGeneration('gallery',id);
    if(!pending)return false;
    setPendingReceipt(pending);
    setUncertain(true);
    setCount(pending.setCount??1);
    return true;
  }
  // Only first initialization gates history restoration. Refreshing configuration
  // must not invalidate an accepted recipe command or an in-flight file read.
  useEffect(()=>{
    let alive=true;
    catalogUpdates.current.clear();
    const opening=initialization.current==='opening';
    if(opening)setLoading(true);
    setRefreshing(true);
    // Once editing starts, a settings refresh must keep the original read,
    // including its version and receipt identity, even if it is still pending.
    const restore=opening&&preferences.persistInputOnRestart;
    if(restore&&(!openingDraft.current||canRestore())){
      const version:GalleryDraftVersion={};
      openingDraft.current={version,read:readGalleryDraft(version)};
    }
    const snapshot=restore?openingDraft.current:undefined;
    // A failed metadata request must not disable local draft recovery or saving.
    Promise.allSettled([api.generationProviders(),api.openAICompatibleProfiles(),snapshot?.read]).then(async([providersResult,profilesResult,read])=>{
      if(!alive)return;
      const available=providersResult.status==='fulfilled'?providersResult.value:undefined;
      const store=profilesResult.status==='fulfilled'?profilesResult.value:undefined;
      if(available&&store){
        setConfigurationError('');
        setProviders(available.filter(p=>p.provider!=='manual_upload'));
        setProfiles(store.profiles.map(profile=>catalogUpdates.current.has(profile.id)?{...profile,model_catalog:catalogUpdates.current.get(profile.id)}:profile));
      }else if(providersResult.status==='rejected')setConfigurationError(String(providersResult.reason));
      else if(profilesResult.status==='rejected')setConfigurationError(String(profilesResult.reason));
      if(opening){
        if(read.status==='rejected')setDraftReadFailed(true);
        const stored=read.status==='fulfilled'?read.value:undefined;
        let restored=stored;
        // A batch was selected against the empty composer. Do not merge a
        // late draft into its slots or let a rejected file erase that draft.
        while(alive&&canRestore()&&pendingFiles.current)await pendingFiles.current;
        if(!alive)return;
        if(stored&&canRestore()){
          try{
            // Keep the original identity of an unavailable preview for the next visit.
            const inputs=await restoreRecipeInputs(stored.inputs,verifiedInput);
            inputs.forEach((input,i)=>{
              if(input.missing&&!stored.inputs[i].missing)unverifiedInputs.current.set(input,stored.inputs[i]);
            });
            restored={...stored,inputs};
          }catch{if(alive)setDraftReadFailed(true);}
        }
        // A file can also be selected while a saved preview is decoding.
        while(alive&&canRestore()&&pendingFiles.current)await pendingFiles.current;
        if(!alive)return;
        draftVersion.current=snapshot?.version??{};
        openingDraft.current=undefined;
        initialization.current='ready';
        const savedId=restored?.draftId??draftVersion.current.draftId;
        if(savedId){
          setDraftId(savedId);
          restoreReceipt(savedId);
        }
        if(!canRestore())return;
        if(restored){
          if(restored.inputs.some(input=>input.missing))setError('部分参考图无法恢复，请重新添加或明确移除缺失图片后再生成');
          // Only an unbound legacy draft needs the composer's new ID.
          initialDraft.current=restored.draftId?restored:undefined;
          setDraft(restored);
          return;
        }
        initialDraft.current=draft;
        initialization.current='awaiting-defaults';
      }
      if(!available||!store||initialization.current!=='awaiting-defaults'||!canRestore())return;
      initialization.current='ready';
      const selected=store.profiles.find(p=>p.id===lastGenerationProfile(localStorage))||store.profiles.find(p=>p.id===store.default_profile_id);
      const preferred=available.find(p=>p.provider===preferredProvider&&p.can_generate);
      const fallback=preferred?.provider||(selected?'openai_compatible':available.find(p=>p.can_generate)?.provider)||'openai_compatible';
      const initial={...emptyGalleryDraft(),provider:fallback,profileId:selected?.id||'',recipe:fallback==='openai_compatible'&&selected?readGenerationPreference(localStorage,selected.id,selected.model,selected.protocol,selected.service_preset):{...emptyGalleryDraft().recipe,model:available.find(p=>p.provider===fallback)?.default_image_model||'gpt-image-2',quality:'medium'}};
      initialDraft.current=initial;
      setDraft(initial);
    }).catch(e=>alive&&setError(String(e))).finally(()=>{
      if(alive){setLoading(false);setRefreshing(false);}
    });
    return()=>{alive=false;};
  },[configurationRevision]);
  useEffect(()=>{
    let alive=true;
    const requests=new Map<string,number>();
    const changed=(event:Event)=>{
      const id=(event as CustomEvent<{profileId?:string}>).detail?.profileId;
      if(typeof id!=='string'||!id)return;
      const sequence=(requests.get(id)||0)+1;requests.set(id,sequence);
      // Read the current server cache, never a late refresh response's payload.
      // Candidate updates do not own the draft or cancel attachment/history reads.
      void api.openAICompatibleModels(id).then(catalog=>{
        if(!alive||requests.get(id)!==sequence)return;
        catalogUpdates.current.set(id,catalog);
        setProfiles(current=>current.map(profile=>profile.id===id?{...profile,model_catalog:catalog}:profile));
      }).catch(()=>{/* Keep the last candidates if the local cache is unavailable. */});
    };
    window.addEventListener('ipl:model-catalog-changed',changed);
    return()=>{alive=false;window.removeEventListener('ipl:model-catalog-changed',changed);};
  },[configurationRevision]);
  const draftToSave=preferences.persistInputOnRestart?draft:undefined;
  useEffect(()=>{
    if(!reopening||draftReadFailed||uncertain)return;
    // A successful opt-out removed the old reservation. Rejoin only an empty
    // buffer and its receipt, never rebase our text on another tab's edits.
    if(restoreReceipt(draftId))return;
    let alive=true;
    const next:GalleryDraftVersion={};
    readGalleryDraft(next).then(stored=>{
      if(!alive)return;
      if(next.draftId){
        if(!stored){
          draftVersion.current=next;
          setDraftId(next.draftId);
        }
        restoreReceipt(next.draftId);
      }
      setDraftCleared(false);
    }).catch(()=>{if(alive)setDraftReadFailed(true);});
    return()=>{alive=false;};
  },[reopening,draftReadFailed,uncertain,draftId]);
  useEffect(()=>{
    if(loading||initialization.current==='opening'||draftReadFailed||reopening)return;
    // Restoring a draft is not an edit. A slower tab must not write back its
    // snapshot over changes saved elsewhere while the images were loading.
    if(draftToSave&&draftToSave===initialDraft.current)return;
    initialDraft.current=undefined;
    const timer=setTimeout(()=>{
      persistSequence.current=persistSequence.current.then(()=>{
        // A stale tab must not delete a newer draft or save after opt-out.
        const enabled=readLocalPreferences({requireDraftPreference:true}).persistInputOnRestart;
        if(enabled!==Boolean(draftToSave))throw Error('草稿保存设置已改变。');
        return saveGalleryDraft(draftToSave?{
          ...draftToSave,draftId,inputs:draftToSave.inputs.map(input=>unverifiedInputs.current.get(input)??input),
        }:undefined,draftVersion.current);
      })
        .then(()=>{
          if(!mounted.current)return;
          setDraftWriteError('');
          if(!draftToSave)setDraftCleared(true);
        },reason=>{
          if(!mounted.current)return;
          setDraftWriteError(reason?.code==='draft_conflict'
            ?'其他页面已修改画廊草稿，本页未覆盖它。请在刷新前保留本页需要的内容。'
            :draftToSave?'草稿未能写入浏览器存储，请保持此页打开。':'未能清除浏览器中保存的草稿，请检查存储权限。');
        });
    },300);
    return()=>clearTimeout(timer);
  },[draftToSave,draftId,loading,draftReadFailed,reopening]);
  useEffect(()=>{if(!loading&&draft.provider==='openai_compatible'&&draft.profileId)writeGenerationPreference(localStorage,draft.profileId,draft.recipe);},[draft.profileId,draft.recipe,loading]);
  useEffect(()=>{
    // Only an explicit default-model save changes the active model. Ordinary
    // profile refreshes must not replace manual choices or historical recipes.
    const saved=(event:Event)=>{
      const detail=(event as CustomEvent<{profileId:string;model:string}>).detail;
      if(!detail||draft.provider!=='openai_compatible'||draft.profileId!==detail.profileId||typeof detail.model!=='string')return;
      editDraft(current=>({...current,recipe:{...current.recipe,model:detail.model}}));
    };
    window.addEventListener('ipl:profile-model-saved',saved);
    return()=>window.removeEventListener('ipl:profile-model-saved',saved);
  },[draft.provider,draft.profileId,command?.id]);
  useEffect(()=>{
    const reset=(event:Event)=>{const id=(event as CustomEvent<{profileId?:string}>).detail?.profileId;if(!id||draft.provider!=='openai_compatible'||draft.profileId!==id)return;editDraft(current=>({...current,recipe:clearCompatibleTransportOverrides(readGenerationPreference(localStorage,id,profiles.find(profile=>profile.id===id)?.model||'',profiles.find(profile=>profile.id===id)?.protocol,profiles.find(profile=>profile.id===id)?.service_preset))}));};
    window.addEventListener('ipl:generation-preference-reset',reset);
    return()=>window.removeEventListener('ipl:generation-preference-reset',reset);
  },[profiles,draft.provider,draft.profileId]);
  useEffect(()=>{if(!active||!command||loading||consumedCommand.current===command.id)return;consumedCommand.current=command.id;editRevision.current++;fileReadSequence.current++;pendingFiles.current=undefined;const sequence=++readSequence.current;const current=()=>mounted.current&&sequence===readSequence.current;setReading(true);setError('');
    void (async()=>{
      let job=command.job;
      const selected=command.item?libraryRecipeImage(command.item,command.imageId):undefined;
      if(!job&&selected?.generation_provider){
        try{job=await api.generationJobForImage(selected.id);}
        catch(reason){
          if(!current())return;
          // Saved references can carry their provider's provenance without
          // being accepted results. Only an authoritative 404 permits a pick.
          if(selected.role!=='reference_image'||(reason as {status?:number})?.status!==404){
            setDraft({...emptyGalleryDraft(),prompt:command.item?.prompts.find(p=>p.is_original)?.text||command.item?.prompts[0]?.text||'',sourceItemId:command.item?.id,inputs:[{id:'missing-recipe',name:'原始参考图不可用',source:'uploaded',previewUrl:'',missing:true}]});
            throw new Error('历史生成配方缺失；请明确补齐参考图和参数');
          }
        }
      }
      if(!current())return;
      if(job?.parameters?.local_edit&&!command.editResult)throw new Error('此配方包含选区，请在画廊生成详情中恢复选区。');
      if(job&&['agent_native','agent_native_batch'].includes(job.provider)){if(onSendToAgent){onSendToAgent(job,command.editResult?'reference':'conversation');return;}const agent=agentJobSource(job);if(agent&&onOpenAgent){onOpenAgent(agent.conversationId);return;}throw new Error('此结果由 Agent Responses 生成，请在 Agent 会话中继续创作，或明确选择图片 API 开始新任务。');}
      if(job){let inputs=recipeInputs(job,mediaUrl);if(command.editResult){if(!job.result_path)throw new Error('结果图片不可用');inputs=[{id:`result-${job.id}`,name:job.id,source:'generated_result',editParentId:job.id,resultPath:job.result_path,previewUrl:mediaUrl(job.result_path)}];}
        const frozen=await restoreRecipeInputs(inputs,verifiedInput);
        if(current()){
          setDraft(draftFromJob(job,frozen));
          if(frozen.some(input=>input.missing))setError('参考图缺失或与原记录不符，请重新添加或明确移除后再生成');
        }
      }else if(command.item){const item=command.item;const inputs=selected?[{id:`library-${selected.id}`,name:item.title,source:'library' as const,previewUrl:mediaUrl(selected.original_path),imageId:selected.id,sourceItemId:item.id,role:selected.role}]:[];if(current())setDraft(previous=>({...previous,prompt:item.prompts.find(p=>p.is_original)?.text||item.prompts.find(p=>p.is_primary)?.text||item.prompts[0]?.text||'',sourceItemId:item.id,promptLanguage:item.prompts.find(p=>p.is_original)?.language,templateValues:undefined,inputs}));}
      if(current())textRef.current?.focus();
    })().catch(e=>current()&&setError(String(e))).finally(()=>current()&&setReading(false));
    return()=>{if(sequence===readSequence.current){readSequence.current++;setReading(false);}};
  },[command?.id,loading,active]);
  useEffect(()=>{
    if(!imageSettingsCommand||consumedImageSettings.current===imageSettingsCommand.id||loading||refreshing||reading||busy)return;
    consumedImageSettings.current=imageSettingsCommand.id;
    reportedImageSettings.current='';
    // Wait for pending restoration/submission to finish, then change only settings.
    // Do not cancel an attachment read or replace either workspace's input text.
    editRevision.current++;
    setDraft(current=>applyGalleryImageSettings(current,imageSettingsCommand.settings));
    setCount(sharedImageCount(imageSettingsCommand.settings.count));
    setAppliedImageSettings(imageSettingsCommand.id);
  },[imageSettingsCommand,loading,refreshing,reading,busy]);
  const recipe=(patch:Partial<GalleryDraft['recipe']>)=>editDraft(current=>({...current,recipe:{...current.recipe,...patch}}));
  function canAddReferences(count:number) {
    if(busy||!count)return false;
    if(pendingFiles.current){setError('上一批图片尚未读完，本次添加未处理；请稍后重新添加。');return false;}
    if(count+draft.inputs.filter(input=>!input.missing).length>limit){setError(`最多 ${limit} 张参考图，未截断本次选择`);return false;}
    return true;
  }
  function addReferences(current:GalleryDraft,added:RecipeInput[]) {
    // Switching providers can leave more slots than the new limit. Repair a
    // missing slot without silently dropping later originals from the recipe.
    return {...current,inputs:fillRecipeInputs(current.inputs,added,Math.max(limit,current.inputs.length))};
  }
  function pickReference(input:RecipeInput) {
    if(!canAddReferences(1))return;
    setError('');
    editDraft(current=>addReferences(current,[input]));
  }
  async function addFiles(files:File[]) {
    if(!canAddReferences(files.length))return;
    beginEdit(false);const sequence=++fileReadSequence.current;const current=()=>mounted.current&&sequence===fileReadSequence.current;
    setReading(true);setError('');
    const batch=Promise.all(files.map(async file=>{
        if(!file.type.startsWith('image/')||file.size>30*1024*1024)throw new Error('请选择 30 MB 内的图片文件');
        const dataUrl=await imageDataUrl(file);const image=new Image();image.src=dataUrl;await image.decode();
        return{id:crypto.randomUUID(),name:file.name,source:'uploaded' as const,previewUrl:dataUrl,dataUrl};
    }));
    pendingFiles.current=batch.then(()=>{},()=>{});
    try{
      const added=await batch;
      if(current()){
        editRevision.current++;
        setDraft(current=>addReferences(current,added));
      }
    }catch(e){if(current())setError(String(e));}
    finally{if(current()){pendingFiles.current=undefined;setReading(false);}}
  }
  async function submit() {
    if(submitLock.current||busy||reading||loading||refreshing||uncertain||draftBlocked||!ready)return;submitLock.current=true;const submittedRevision=editRevision.current;setBusy(true);setError('');let posted=false;
    try{if(presetChanged)throw new Error('服务适配已改变，请重新选择该连接；原草稿保留。');if(draft.provider==='openai_compatible'&&(draft.recipe.protocol||'openai_compatible')!==protocol)throw new Error('连接协议已改变；请重新选择该连接以使用对应参数。原草稿保留。');let dimensions: {width:number;height:number}|undefined;if(draft.provider==='openai_compatible'&&!museApi&&draft.recipe.size_mode==='auto4k'&&draft.inputs[0]){const data=await verifiedInput(draft.inputs[0]);const image=new Image();image.src=data;await image.decode();dimensions={width:image.naturalWidth,height:image.naturalHeight};}
      const payload=galleryPayload({...draft,recipe:{...draft.recipe,...(museApi?{service_preset:'muse' as const}:{})},promptLanguage:draft.promptLanguage||promptLanguage},limit,dimensions,promptVariablesEnabled);posted=true;
      const persistedId=preferences.persistInputOnRestart?draftId:undefined;
      const created=count===1?[await api.createGenerationJob(payload,'gallery',persistedId)]:(await api.createGenerationSet({job:payload,count},'gallery',persistedId)).jobs;
      onCreated(created);
      // A newer edit or accepted restore (even while its images are loading)
      // owns the composer. This receipt only clears the draft it submitted.
      if(mounted.current&&editRevision.current===submittedRevision){
        if(preferences.clearInputAfterSubmit)setDraft(current=>editRevision.current===submittedRevision?{...current,prompt:'',inputs:[],sourceItemId:undefined}:current);
        setPanel('');
      }
    }catch(e){
      const failure=e as {pendingSubmission?:PendingSubmission;rejectedSubmission?:boolean};
      setError(String(e));
      if(posted&&!failure?.rejectedSubmission){
        setPendingReceipt(failure?.pendingSubmission);
        setUncertain(true);
        setError(`${String(e)} · 未自动重试。先查看历史确认是否已创建任务，再决定是否再次提交。`);
      }
    }
    finally{submitLock.current=false;setBusy(false);}
  }
  async function checkReceipt(){
    if(!pendingReceipt||submitLock.current)return;
    submitLock.current=true;
    setBusy(true);
    try{
      const original=await api.checkSubmission(pendingReceipt);
      onCreated('jobs' in original ? original.jobs : [original]);
      setPendingReceipt(undefined);
      setUncertain(false);
      setError('');
    }catch(e){setError(String(e));}
    finally{submitLock.current=false;setBusy(false);}
  }
  const variables=promptVariablesEnabled?extractPromptTemplateVariableRecords(draft.prompt):[];
  useEffect(()=>{
    if(!onImageSettingsChange)return;
    // An Agent change owns the next report. An older render cannot echo stale
    // Gallery values back into the shared state before that change is applied.
    if(imageSettingsCommand&&imageSettingsCommand.id!==appliedImageSettings)return;
    const size=draft.recipe.size;
    let unavailable:string|undefined;
    const model=draft.recipe.model.trim();
    if(loading||refreshing)unavailable='画廊配置正在读取，请稍后使用。';
    else if(draft.provider!=='openai_compatible')unavailable='当前画廊供应商不能直接用于 Agent 图片接口，请选择 API 配置。';
    else if(!ready||!model)unavailable='请先完成画廊图片 API 配置并选择生图模型。';
    const validation=compatibleValidation({...draft.recipe,...(museApi?{service_preset:'muse' as const}:{}),model,size:draft.recipe.size_mode==='auto4k'?'auto':size});
    if(!unavailable&&validation)unavailable=nativeApi?(nativeParameterIssue({...draft.recipe,model,protocol})||t(validation)):t(validation);
    if(!unavailable&&draft.provider==='openai_compatible'&&(draft.recipe.protocol||'openai_compatible')!==protocol)unavailable='连接协议已改变，请重新选择该连接；原草稿保留。';
    if(!unavailable&&presetChanged)unavailable='服务适配已改变，请重新选择该连接；原草稿保留。';
    // Transfer only image settings; a historical transport override never owns
    // the Agent's endpoint, credentials, streaming or response format.
    const params:GalleryImageSettings['params']={...(museApi?{service_preset:'muse' as const,requested_aspect_ratio:museAspectRatio(draft.recipe)}:{}),size:museApi?'auto':size,quality:museApi?'auto':draft.recipe.quality,background:museApi?'auto':draft.recipe.background,output_format:museApi?'auto':draft.recipe.output_format as GalleryImageSettings['params']['output_format'],...(draft.recipe.output_format!=='png'&&draft.recipe.output_compression!==undefined?{output_compression:draft.recipe.output_compression}:{}),...(draft.recipe.moderation!==undefined?{moderation:draft.recipe.moderation}:{}),...(draft.recipe.provider_options?{provider_options:{...draft.recipe.provider_options}}:{})};
    const settings:GalleryImageSettings={...(museApi?{service_preset:'muse' as const}:{}),provider:draft.provider,profileId:draft.profileId,model,params,count,...(protocol!=='openai_compatible'?{protocol}:{}),...(!museApi&&draft.recipe.size_mode==='auto4k'?{sizeMode:'auto4k' as const}:{}),...(unavailable?{unavailable}:{})};
    const signature=JSON.stringify(settings);
    if(signature!==reportedImageSettings.current){reportedImageSettings.current=signature;onImageSettingsChange(settings);}
  },[onImageSettingsChange,draft.provider,draft.profileId,draft.recipe,count,ready,loading,refreshing,t,imageSettingsCommand,appliedImageSettings,protocol,nativeApi,museApi,presetChanged]);
  const sizePreview=!museApi&&draft.provider==='openai_compatible'&&draft.recipe.size_mode==='auto4k'?resolveAuto4k(variables.length?resolvePromptTemplate(draft.prompt,draft.templateValues||{}):draft.prompt,referenceSize):undefined;
  const models=draft.provider==='openai_compatible'?profileModelChoices(profile,draft.recipe.model):[...new Set([draft.recipe.model,provider?.default_image_model||'',...(provider?.image_models||[])].map(model=>model.trim()).filter(Boolean))];
  const catalog=draft.provider==='openai_compatible'?profile?.model_catalog:undefined;
  const absentFromCatalog=Boolean(catalog?.fetched_at&&draft.recipe.model&&!catalog.models.some(model=>model.id===draft.recipe.model));
  const providerLabel=draft.provider==='openai_compatible'?(profile?.display_name||'API 配置'):(provider?.display_name||'API 配置');
  const sizeValue=museApi?museAspectRatio(draft.recipe):nativeApi?(protocol==='gemini_native'?`${String(draft.recipe.provider_options?.aspect_ratio||'auto')} · ${String(draft.recipe.provider_options?.resolution||'auto')}`:draft.recipe.size):draft.provider==='openai_compatible'?(draft.recipe.size_mode==='auto4k'?`4K 自动比例${sizePreview&&!('error' in sizePreview)?` · ${sizePreview.size.replace('x',' × ')}`:''}`:draft.recipe.size.replace('x',' × ')):`${draft.aspectRatio}${draft.provider==='xai_grok_oauth'?` · ${draft.resolution}`:''}`;
  const sizeLabel=museApi?`画面比例 ${museAspectRatio(draft.recipe)}`:draft.provider==='openai_compatible'?(draft.recipe.size_mode==='auto4k'?'4K 自动比例':`请求尺寸 ${draft.recipe.size}`):draft.aspectRatio;
  const backgroundLabel=`透明 ${({auto:'auto',opaque:'false',transparent:'true'} as Record<string,string>)[draft.recipe.background||'auto']||draft.recipe.background}`;
  const moreValue=museApi?'Muse 服务决定':nativeApi?(protocol==='gemini_native'?'原生图像设置':`${draft.recipe.output_format.toUpperCase()} · 水印 ${String(draft.recipe.provider_options?.watermark??'默认')}`):draft.provider==='openai_compatible'?`${draft.recipe.output_format.toUpperCase()} · ${backgroundLabel} · 审核 ${draft.recipe.moderation||'auto'}${draft.recipe.output_format!=='png'&&draft.recipe.output_compression!==undefined?` · 压缩 ${draft.recipe.output_compression}`:''}`:'供应商默认';
  const chip=(name:string,label:string,value:string,ariaLabel=`${label} ${value}`)=><button type="button" className={`pg-param-chip pg-param-${name}${panel===name?' active':''}`} disabled={name==='count'&&busy} title={`${label} ${value}`} aria-label={ariaLabel} aria-expanded={panel===name} aria-haspopup={name==='size'&&draft.provider==='openai_compatible'&&!museApi?'dialog':undefined} aria-controls={name==='size'&&draft.provider==='openai_compatible'&&!museApi?'gallery-size-title':'gallery-parameter-panel'} onClick={()=>setPanel(panel===name?'':name)}>{label&&<span className="pg-param-label">{label}</span>}<span className="pg-param-value">{value}</span><ChevronDown size={12}/></button>;
  return <div className="pg-composer" data-input-bar hidden={!active} onKeyDown={event=>{if(event.key==='Escape'&&panel){event.stopPropagation();setPanel('');}}}>
    <div className="pg-composer-body">
    {draft.sourceItemId&&<div className="pg-composer-source">来自 Library 配方 <button onClick={()=>editDraft(current=>({...current,sourceItemId:undefined}))}>解除关联</button></div>}
    {draft.inputs.length>0&&<div className="pg-input-images">{draft.inputs.map((input,index)=><div key={input.id} className={input.missing?'missing':''}>{!input.missing&&<img src={input.previewUrl} alt={input.name}/>}<span>{index+1}. {input.missing?'图片缺失':input.name}</span><button aria-label={`移除参考图 ${index+1}`} disabled={busy} onClick={()=>editDraft(current=>({...current,inputs:current.inputs.filter((_,i)=>i!==index)}))}><X size={14}/></button></div>)}</div>}
    <textarea ref={textRef} aria-label="画廊提示词" placeholder="描述想要的画面，或拖入参考图继续创作…" value={draft.prompt} disabled={busy} onChange={e=>editDraft(current=>({...current,prompt:e.target.value}))} onPaste={e=>{const files=Array.from(e.clipboardData.files).filter(file=>file.type.startsWith('image/'));if(files.length){e.preventDefault();void addFiles(files);}}} onDragOver={e=>e.preventDefault()} onDrop={e=>{e.preventDefault();const files=Array.from(e.dataTransfer.files);if(files.length)void addFiles(files);else{const text=e.dataTransfer.getData('text/plain');if(text&&!/^https?:\/\//.test(text))editDraft(current=>({...current,prompt:current.prompt+text}));else setError('网页图片请使用复制图片或拖入已下载文件');}}} onKeyDown={e=>{if(e.key==='Enter'&&!e.nativeEvent.isComposing&&(e.ctrlKey||e.metaKey||(preferences.enterSubmit&&!e.shiftKey))){e.preventDefault();void submit();}}}/>
    {variables.length>0&&<details className="pg-template-fields" open><summary>提示词变量</summary>{variables.map(variable=><label key={variable.key}>{variable.key}<input value={draft.templateValues?.[variable.key]||''} onChange={e=>editDraft(current=>({...current,templateValues:{...current.templateValues,[variable.key]:e.target.value}}))}/></label>)}<pre>{resolvePromptTemplate(draft.prompt,draft.templateValues||{})}</pre></details>}
    {sizePreview&&<p className="pg-note">{'error' in sizePreview?'比例无效或冲突，请先明确本轮比例。':sizePreview.source==='default'&&draft.inputs.length&&!referenceSize?'正在读取参考图比例…':`请求 ${sizePreview.size} · ${sizePreview.ratio} · ${sizePreview.source==='prompt'?'来自提示词':sizePreview.source==='reference'?'来自首张参考图':'默认方形'}，以实际文件尺寸为准。`}</p>}
    {draft.provider==='openai_compatible'&&draft.recipe.transportLegacyDerived&&<p className="pg-note">旧记录未保存传输选项，按旧版默认值恢复</p>}
    {draftBlocked&&draftReadFailed&&<p className="pg-error" role="status">无法确认本地草稿，已暂停保存和生成。请检查浏览器存储后刷新，或关闭“重启后加载上次的输入框”再开始新任务。</p>}
    {reopening&&!draftReadFailed&&!uncertain&&<p className="pg-note" role="status">正在核对草稿…</p>}
    {draftWriteError&&<p className="pg-error" role="status">{draftWriteError}</p>}
    {configurationError&&<p className="pg-error" role="status">{configurationError}</p>}
    {(error||reading||(!ready&&!configurationError))&&<p className={error?'pg-error':'pg-note'} role="status">{error|| (reading?'正在读取原始参考图…':loading?'加载供应商…':'请选择已完成配置的接口；图库和收录功能不依赖接口。')}</p>}
    {pendingReceipt&&<><p className="pg-note" role="status">上次提交的 {pendingReceipt.setCount??1} 张图片尚未确认，请先检查原回执。</p><button type="button" disabled={busy} onClick={()=>void checkReceipt()}>检查原回执</button></>}
    {uncertain&&<button type="button" disabled={busy} onClick={()=>{
      if(pendingReceipt)api.releaseSubmission(pendingReceipt);
      setPendingReceipt(undefined);setUncertain(false);setError('');onCreated();
    }}>我已检查历史，允许新的提交</button>}
    </div>
    <div className="pg-provider-line"><span>供应商</span><button type="button" className="pg-provider-trigger" aria-label={providerLabel} title="选择供应商" aria-expanded={panel==='provider'} aria-controls="gallery-parameter-panel" onClick={()=>setPanel(panel==='provider'?'':'provider')}><Settings2 size={13}/><span>{providerLabel}</span><ChevronDown size={11}/></button></div>
    <div className={`pg-composer-toolbar${museApi?' pg-composer-toolbar-muse':''}`}>
      <div className="pg-parameter-chips" aria-label="图片请求参数">
        {chip('model','',draft.recipe.model||'选择模型',`请求模型 ${draft.recipe.model||'未选择'}`)}
        {chip('size',museApi?'比例':'尺寸',museApi&&sizeValue==='auto'?'服务默认':sizeValue,sizeLabel)}
        {!nativeApi&&!museApi&&chip('quality','质量',draft.recipe.quality)}
        {chip('count','数量',`${count} 张`,'生成数量')}
        {!museApi&&chip('more','更多',moreValue)}
      </div>
      <div className="pg-composer-actions">
        <button type="button" className={`pg-add-image${panel==='add'?' active':''}`} title="添加参考图" aria-label="添加参考图" aria-expanded={panel==='add'} aria-controls="gallery-parameter-panel" disabled={busy} onClick={()=>setPanel(panel==='add'?'':'add')}><Plus size={21}/></button>
        <button type="button" className="pg-submit" aria-busy={busy} title={busy?'提交中':reading?'读取中':loading||refreshing?'加载中':count===1?'生成图片':`生成 ${count} 张图片`} disabled={loading||refreshing||reading||busy||uncertain||draftBlocked||!ready||!draft.prompt.trim()||draft.inputs.some(i=>i.missing)} onClick={()=>void submit()} aria-label="生成图片">{busy||reading||loading||refreshing?<LoaderCircle size={20} className="spin"/>:<ArrowRight size={21}/>}</button>
      </div>
    </div>
    {panel&&!(panel==='size'&&draft.provider==='openai_compatible'&&!nativeApi&&!museApi)&&<div id="gallery-parameter-panel" className="pg-control-popover pg-parameters-panel" data-panel={panel} role="region" aria-label="生成参数">
      <header><b>{museApi&&panel==='size'?'画面比例':{provider:'API 配置',model:'请求模型',size:'请求尺寸',quality:'图片质量',count:'生成数量',more:'输出设置',add:'添加参考图'}[panel]}</b><button aria-label="关闭参数" onClick={()=>setPanel('')}><X size={16}/></button></header>
      {panel==='add'&&<div className="pg-add-options"><button type="button" aria-label="上传参考图" onClick={()=>{setPanel('');fileRef.current?.click();}}><ImagePlus size={18}/><span>上传图片文件</span></button><button type="button" aria-label="从 Library 或画廊选择参考图" onClick={()=>{setPanel('');setPicker(true);}}><Layers size={18}/><span>从 Library 或画廊选择</span></button><small>也可以粘贴图片或拖入文件，保留原图。</small></div>}
      {panel==='provider'&&<><div className="pg-option-list">{profiles.map(p=><button key={p.id} aria-pressed={draft.provider==='openai_compatible'&&draft.profileId===p.id} onClick={()=>{editDraft(current=>({...current,provider:'openai_compatible',profileId:p.id,aspectRatio:'auto',aspectInjection:undefined,recipe:clearCompatibleTransportOverrides(readGenerationPreference(localStorage,p.id,p.model,p.protocol,p.service_preset))}));setPanel('');}}>{p.display_name}<small>{p.configured?'已配置 · 调用能力以实际响应为准':'未完成配置'}</small></button>)}{providers.filter(p=>p.provider!=='openai_compatible'&&(!['openai_codex_oauth_native','xai_grok_oauth'].includes(p.provider)||p.authenticated===true)).map(p=><button key={p.provider} onClick={()=>{editDraft(current=>({...current,provider:p.provider,recipe:{...clearCompatibleTransportOverrides(current.recipe),model:p.default_image_model||p.model||'',quality:'medium'}}));setPanel('');}}>{p.display_name}<small>{p.can_generate?'可用':'未连接'}</small></button>)}</div><button onClick={onOpenSettings}>管理 API 配置</button></>}
      {panel==='model'&&<>
        <input className="pg-model-input" aria-label="请求模型完整 ID" value={draft.recipe.model} spellCheck={false} onChange={e=>recipe({model:e.target.value})}/>
        <input type="search" className="pg-model-search" aria-label="搜索生图模型" placeholder="搜索模型清单…" value={modelQuery} onChange={e=>setModelQuery(e.target.value)}/>
        <div className="pg-option-list pg-model-options" aria-label="此配置的模型">{models.filter(model=>model.toLowerCase().includes(modelQuery.trim().toLowerCase())).map(model=>{
          const detected=profileModelInfo(profile,model);
          const kind=imageModelCapability(detected);
          const capability=kind==='image'?(detected?.capability_source==='documentation'?'文档参考：图片输出（权限未验证）':'接口标注：图片输出（未验证）'):kind==='non-image'?'非图片输出，保留当前选择':'图片能力待确认';
          return <button type="button" key={model} data-model-id={model} aria-label={model} title={capability?`${model} · ${capability}`:model} aria-pressed={draft.recipe.model===model} onClick={()=>{recipe({model});setPanel('');}}>
            <span className="pg-model-name">{model}<small className="pg-model-capability">{capability}</small></span>
            {model===profile?.model&&<span className="pg-model-default">默认</span>}
            <span className="pg-model-check" aria-hidden="true">{draft.recipe.model===model&&<Check size={16}/>}</span>
          </button>;
        })}</div>
        <small className="pg-model-hint">{draft.provider==='openai_compatible'?'优先显示声明图片输出的模型；能力待确认仍可选择或手填，实际权限与协议支持以接口为准。':'可选择账号提供的图片模型，或填写完整模型 ID。'}</small>
        {absentFromCatalog&&<small role="status">上次读取的接口列表中未找到当前模型，已保留本次选择。可在设置中刷新列表。</small>}
        {catalog?.error&&<small role="status">最近读取模型列表失败，继续显示上次成功读取的结果。</small>}
        {draft.provider==='openai_compatible'&&profile?.model&&models.includes(profile.model)&&draft.recipe.model!==profile.model&&<button type="button" className="pg-model-reset" onClick={()=>{recipe({model:profile.model});setPanel('');}}>使用此配置的默认模型</button>}
      </>}
      {panel==='size'&&draft.provider!=='openai_compatible'&&<><select aria-label="宽高比" value={draft.aspectRatio} onChange={e=>editDraft(current=>({...current,aspectRatio:e.target.value}))}>{['auto','1:1','2:3','3:4','9:16','4:3','16:9'].map(r=><option key={r}>{r}</option>)}</select>{draft.provider==='xai_grok_oauth'&&<select aria-label="Grok 分辨率" value={draft.resolution} onChange={e=>editDraft(current=>({...current,resolution:e.target.value}))}><option>1k</option><option>2k</option></select>}</>}
      {museApi&&panel==='size'&&<div className="pg-muse-parameters">
        <div className="pg-option-list" aria-label="Muse 画面比例">
          {!MUSE_ASPECT_RATIOS.includes(sizeValue)&&<button type="button" disabled aria-pressed="true">{sizeValue} · 不支持</button>}
          {MUSE_ASPECT_RATIOS.map(ratio=><button type="button" key={ratio} disabled={busy} aria-pressed={sizeValue===ratio} onClick={()=>{
            if(busy)return;
            recipe({requested_aspect_ratio:ratio,size:'auto',quality:'auto',background:'auto',output_format:'auto',service_preset:'muse',size_mode:undefined,output_compression:undefined,moderation:undefined});setPanel('');
          }}>{ratio==='auto'?'服务默认':ratio}</button>)}
        </div>
        {!MUSE_ASPECT_RATIOS.includes(sizeValue)&&<p role="alert">请选择 Muse 支持的比例，原参数已保留。</p>}
        <small>质量、实际尺寸和文件格式由 Muse 决定；最多 4 张参考图，每张 10 MiB、合计 24 MiB。</small>
      </div>}
      {nativeApi&&(panel==='size'||panel==='more'||panel==='quality')&&<NativeImageParameters protocol={protocol} model={draft.recipe.model} params={draft.recipe} disabled={busy} onReset={()=>recipe({...nativeRecipeDefaults(protocol,draft.recipe.model),stream:undefined,partial_images:undefined,response_format:undefined,base_url_mode:undefined,size_mode:undefined,output_compression:undefined,moderation:undefined})} onChange={patch=>recipe({...patch,background:patch.background??draft.recipe.background,moderation:patch.moderation as 'auto'|'low'|undefined,output_compression:patch.output_compression??undefined,provider_options:patch.provider_options??draft.recipe.provider_options})}/>}
      {panel==='count'&&<div className="pg-option-list">{([1,3,5,10] as GenerationSetCount[]).map(n=><button type="button" key={n} disabled={busy} aria-pressed={count===n} onClick={()=>{if(busy)return;beginEdit(false);setCount(n);setPanel('');}}>{n} 张</button>)}</div>}
      {panel==='quality'&&!nativeApi&&!museApi&&<div className="pg-option-list">{(draft.provider==='openai_compatible'?IMAGE25_QUALITIES:draft.provider==='xai_grok_oauth'?['low','medium']:['low','medium','high']).map(quality=><button key={quality} aria-pressed={draft.recipe.quality===quality} onClick={()=>{recipe({quality});setPanel('');}}>{({auto:'自动',low:'低',medium:'中',high:'高',xhigh:'超高',max:'最高'} as Record<string,string>)[quality]} · {quality}</button>)}</div>}
      {panel==='more'&&!nativeApi&&!museApi&&(draft.provider==='openai_compatible'?<div className="pg-more-fields"><label><span>格式</span><select aria-label="输出格式" value={draft.recipe.output_format} onChange={e=>recipe({output_format:e.target.value})}>{['png','jpeg','webp'].map(value=><option key={value} value={value}>{value.toUpperCase()}</option>)}</select></label><label><span>透明</span><select aria-label="图片背景" value={draft.recipe.background} onChange={e=>recipe({background:e.target.value})}><option value="auto">auto</option><option value="opaque">false</option><option value="transparent">true</option></select></label><label><span>审核</span><select aria-label="审核强度" value={draft.recipe.moderation||'auto'} onChange={e=>recipe({moderation:e.target.value as 'auto'|'low'})}><option value="auto">auto</option><option value="low">low</option></select></label>{draft.recipe.output_format!=='png'&&<label><span>压缩 <small>0–100</small></span><input aria-label="输出压缩" type="number" min={0} max={100} placeholder="默认" value={draft.recipe.output_compression??''} onChange={e=>recipe({output_compression:e.target.value===''?undefined:Number(e.target.value)})}/></label>}<small>透明 auto 由服务决定；参数按当前接口支持情况发送。</small></div>:<p>此供应商使用其原有输出格式。</p>)}
    </div>}
    <input ref={fileRef} type="file" accept="image/*" multiple hidden onChange={e=>{void addFiles(Array.from(e.target.files||[]));e.target.value='';}}/>
    {panel==='size'&&draft.provider==='openai_compatible'&&!nativeApi&&!museApi&&active&&<SizeDialog recipe={draft.recipe} prompt={variables.length?resolvePromptTemplate(draft.prompt,draft.templateValues||{}):draft.prompt} referenceSize={measuredReferenceSize} referenceStatus={draft.inputs[0]?(measuredReferenceSize?'ready':referenceStatus==='error'?'error':'loading'):undefined} onApply={recipe} onClose={()=>setPanel('')}/>}
    {picker&&<ReferencePicker onClose={()=>setPicker(false)} onSelect={pickReference}/>}
  </div>;
}
