import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Download, Search, Trash2, RefreshCw, X } from 'lucide-react';
import OriginalZipWorker from './originalZip.worker?worker';
import { api, mediaUrl } from '../../api/client';
import type { GenerationJobList, GenerationJobRecord } from '../../types';
import type { Translator } from '../../utils/i18n';
import type { LocalPreferences } from '../../utils/localPreferences';
import { galleryMatches } from '../../utils/galleryRecipe';
import { localResultRecovery } from '../../utils/localResultRecovery';
import { agentJobSource, type GalleryImageSettings, type GalleryImageSettingsCommand } from '../../utils/agentGalleryBridge';
import { readGalleryFilter, saveGalleryFilter, galleryFilterStatuses, readGalleryHistory, saveGalleryHistory, clearGalleryHistory } from '../../utils/galleryHistory';
import InputBar, { type GalleryCommand } from './InputBar';
import TaskGrid from './TaskGrid';
import DetailModal from './DetailModal';
import Lightbox from './Lightbox';
import { clearGenerationQueueHistory } from '../../utils/generationQueueHistory';
import GenerationQueueDrawer, { groupGenerationQueueJobs } from '../GenerationQueueDrawer';
import { mapGenerationRetryJob } from '../../utils/generationSiblings';
import ToolbarSelect from '../ToolbarSelect';
import './GalleryWorkspace.css';

// A revision belongs to one server page at one offset. Never derive it from
// timestamps or the display-only session snapshot, which omits metadata.
type GalleryPage = { revision: string; jobs: GenerationJobRecord[] };
type GalleryPages = Map<number, GalleryPage>;

function galleryPageJobs(page: GenerationJobList, prior: GalleryPage | undefined, expected: number) {
  const order = page.gallery_order;
  if (!order?.length) return page.jobs;
  if (!prior || order.length !== expected) return;
  const received = new Map(page.jobs.map(job => [job.id, job]));
  if (received.size !== page.jobs.length) return;
  const saved = new Map(prior.jobs.map(job => [job.id, job]));
  const rows: GenerationJobRecord[] = [];
  for (const id of order) {
    const current = received.get(id);
    const job = current ?? saved.get(id);
    // All other states can gain a preview or local recovery evidence even
    // without an updated_at change. They must come from this response.
    if (!job || (!current && job.status !== 'succeeded' && job.status !== 'accepted')) return;
    rows.push(job);
    received.delete(id);
  }
  if (!received.size) return rows;
}

async function readGalleryPages(status: string, requestedLimit: number, fresh: boolean, previous: GalleryPages | undefined, current: () => boolean) {
  const params = { statuses: galleryFilterStatuses(status), prepare_references: false, gallery: true };
  // A moving offset or an incomplete delta must not replace the last good
  // page. Rebuild once from a fresh read without any previous revisions.
  for (const repair of [false, true]) {
    const pages: GalleryPages = new Map();
    const jobs: GenerationJobRecord[] = [];
    const ids = new Set<string>();
    let first: GenerationJobList | undefined;
    let nextId: string | null | undefined;
    while (jobs.length < requestedLimit) {
      const offset = jobs.length, limit = Math.min(1000, requestedLimit - offset);
      const prior = repair ? undefined : previous?.get(offset);
      const page = await api.generationJobs({ ...params, limit, offset: offset || undefined, gallery_revision: prior?.revision }, { fresh: fresh || repair });
      if (!current()) return;
      if (page.offset !== undefined && page.offset !== offset) break;
      // Demo mode returns an empty list with a fixed default limit.
      if (page.limit !== undefined && page.total && page.limit !== limit) break;
      first ??= page;
      const expected = Math.min(limit, first.total - offset);
      const rows = galleryPageJobs(page, prior, expected);
      if (!rows || page.total !== first.total || (!rows.length && expected > 0)) break;
      // An item leaving the front of a filter and another joining at the
      // end can leave both total and uniqueness unchanged. Check the first
      // reconstructed row, which may have been omitted from a delta.
      if (nextId !== undefined && nextId !== rows[0]?.id) break;
      nextId = page.gallery_next_id;
      for (const job of rows) ids.add(job.id);
      jobs.push(...rows);
      if (ids.size !== jobs.length) break;
      if (page.gallery_revision) pages.set(offset, { revision: page.gallery_revision, jobs: rows });
      if (jobs.length >= Math.min(requestedLimit, first.total)) {
        return { jobs: jobs.filter(job => job.status !== 'discarded'), total: first.total, status_counts: first.status_counts, pages };
      }
    }
  }
  throw new Error('生成历史已变化，请刷新后重试');
}

interface Props {active:boolean;queueOpen:boolean;onQueueOpenChange:(open:boolean)=>void;t:Translator;preferences:LocalPreferences;libraryScope?:string;awaitingLibrary?:boolean;command?:GalleryCommand;imageSettingsCommand?:GalleryImageSettingsCommand;focusJobId?:string;refreshKey:number;configurationRevision:number;promptVariablesEnabled?:boolean;promptLanguage?:string;preferredProvider?:string;onOpenAgent?:(id:string)=>void;onImageSettingsChange?:(settings:GalleryImageSettings)=>void;onSendToAgent?:(job:GenerationJobRecord,intent:'reference'|'conversation')=>void;onOpenSettings:()=>void;onAccepted:(id:string,autoTitle?:boolean,mode?:'background')=>void;onQueueChanged:()=>void;onCloseDetail?:()=>void}
export default function GalleryWorkspace({active,queueOpen,onQueueOpenChange,t,preferences,libraryScope,awaitingLibrary,command,imageSettingsCommand,focusJobId,refreshKey,configurationRevision,promptVariablesEnabled,promptLanguage,preferredProvider,onOpenAgent,onImageSettingsChange,onSendToAgent,onOpenSettings,onAccepted,onQueueChanged,onCloseDetail}:Props) {
  const [jobs,setJobs]=useState<GenerationJobRecord[]>([]),[total,setTotal]=useState(0),[loading,setLoading]=useState(true),[error,setError]=useState(''),[loadError,setLoadError]=useState(''),[message,setMessage]=useState('');
  const [query,setQuery]=useState(''),[status,setStatus]=useState(readGalleryFilter),[selected,setSelected]=useState<Set<string>>(new Set()),[detail,setDetail]=useState<GenerationJobRecord>(),[lightbox,setLightbox]=useState<string>(),[localCommand,setLocalCommand]=useState<GalleryCommand>(),[busy,setBusy]=useState(false);
  const [refreshing,setRefreshing]=useState(false),[fromCache,setFromCache]=useState(false);
  const pageLimit=useRef(48),readSequence=useRef(0),previous=useRef(new Map<string,string>()),completionCount=useRef<number|undefined>(undefined),alive=useRef(true),detailSequence=useRef(0);
  const readLock=useRef<{key:string;periodic:boolean}|undefined>(undefined);
  const pendingReads=useRef(0);
  const resultsRef=useRef<HTMLDivElement>(null);
  const draftRevision=useRef(0);
  const activeDetail=useRef<GenerationJobRecord | undefined>(undefined);
  const pendingDetail=useRef<{id:string;status:string|undefined}|undefined>(undefined);
  // A second selection after registration must not join a GET started before it.
  // Same-version clicks can still share a read within this revision.
  const detailMutation=useRef<symbol | undefined>(undefined);
  const [batchOpenVersion,setBatchOpenVersion]=useState(0),[mutationRevision,setMutationRevision]=useState(0);
  const displayedScope=useRef<{value:string|undefined}|undefined>(undefined),forceFresh=useRef(false);
  // A previous visit to the same library must not regain ownership of a
  // receipt, selection or bulk operation after A -> B -> A.
  const scope=useMemo(()=>({value:libraryScope}),[libraryScope]);
  const currentScope=useRef(scope);
  currentScope.current=scope;
  // Don't show a previous library's cards or modal during the render
  // before the new library's page has been restored.
  const scopeReady=displayedScope.current===scope;
  activeDetail.current=active&&scopeReady?detail:undefined;
  const ownsScope=useCallback(()=>alive.current&&currentScope.current===scope,[scope]);
  const beginDetailRead=useCallback((id:string)=>{
    const sequence=++detailSequence.current;
    const request={id,status:previous.current.get(id)};
    pendingDetail.current=request;
    return {
      request,
      current:()=>ownsScope()&&sequence===detailSequence.current&&pendingDetail.current===request,
      finish(){if(pendingDetail.current===request)pendingDetail.current=undefined;},
    };
  },[ownsScope]);
  const syncDetail=useCallback((rows:GenerationJobRecord[])=>{
    // A list or batch can finish before the selected recipe GET. Track its
    // status without replacing prepared references with the compact row.
    const pending=pendingDetail.current;
    if(pending){
      const row=rows.find(job=>job.id===pending.id);
      if(row)pending.status=row.status;
    }
    setDetail(current=>{
      const updated=current&&rows.find(job=>job.id===current.id);
      return current&&updated?{...updated,parameters:current.parameters}:current;
    });
  },[]);
  function discardDetail(id:string, updated?:GenerationJobRecord) {
    // A later explicit open from execution history needs a post-discard GET.
    detailMutation.current=Symbol();
    if(pendingDetail.current?.id===id)pendingDetail.current=undefined;
    setDetail(current=>current?.id===id?updated&&{...updated,parameters:current.parameters}:current);
    setLightbox(current=>current===id?undefined:current);
  }
  const cardMessage=useCallback((message:string)=>{if(ownsScope())setError(message);},[ownsScope]);
  const focused=useRef<{id:string;scope:typeof scope}|undefined>(undefined);
  const bulk=useRef<AbortController|undefined>(undefined);
  const cancelBulk=useCallback(()=>{
    bulk.current?.abort();
    bulk.current=undefined;
  },[]);
  // Keep each visited filter's authoritative page in memory. The persisted snapshot is
  // intentionally just one small, display-only page and cannot serve a round trip to All.
  const filterPages=useRef(new Map<string,{jobs:GenerationJobRecord[];total:number;limit:number;pages?:GalleryPages}>());
  const lastRefreshKey=useRef(refreshKey);
  const invalidateHistory=useCallback(()=>{filterPages.current.clear();clearGalleryHistory();clearGenerationQueueHistory();readSequence.current++;readLock.current=undefined;forceFresh.current=true;},[]);
  const [storedBatch,setBatch]=useState<{id:string;jobs:GenerationJobRecord[];total:number}>();
  const batch=scopeReady?storedBatch:undefined;
  useEffect(()=>{alive.current=true;return()=>{alive.current=false;};},[]);
  useEffect(()=>{setBusy(false);return cancelBulk;},[scope,active,cancelBulk]);
  useEffect(()=>{
    if(active)return;
    detailSequence.current++;
    readSequence.current++;
    readLock.current=undefined;
  },[active]);
  useEffect(()=>{
    if(lastRefreshKey.current!==refreshKey){lastRefreshKey.current=refreshKey;invalidateHistory();}
  },[refreshKey]);
  useEffect(()=>{
    readSequence.current++;readLock.current=undefined;
    const previousLibrary=displayedScope.current?.value;
    const scopeChanged=previousLibrary!==libraryScope;
    const firstRead=!displayedScope.current;
    if(scopeChanged)filterPages.current.clear();
    displayedScope.current=scope;
    const cached=filterPages.current.get(status)||(libraryScope?readGalleryHistory(libraryScope,status):undefined);
    pageLimit.current=cached&&'limit' in cached?cached.limit:Math.max(48,cached?.jobs.length||0);
    if(cached)filterPages.current.set(status,{jobs:cached.jobs,total:cached.total,limit:pageLimit.current});
    if(firstRead||scopeChanged){
      forceFresh.current=scopeChanged;
      setJobs(cached?.jobs||[]);setTotal(cached?.total||0);setLoading(!cached);setFromCache(Boolean(cached));
      if(scopeChanged){
        // The first config response identifies the startup library. Treating
        // it as an edit would skip the saved draft and persist an empty one.
        if(previousLibrary!==undefined)draftRevision.current++;
        setError('');setMessage('');
        setBatch(undefined);setDetail(undefined);setLightbox(undefined);detailSequence.current++;detailMutation.current=Symbol();
      }
      previous.current=new Map();completionCount.current=undefined;
    }else{
      forceFresh.current=true;
      // Filter the cards already on screen immediately; refresh the authoritative page in the background.
      if(cached){setJobs(cached.jobs);setTotal(cached.total);setFromCache(true);}
      else{setTotal(0);setFromCache(true);}
      setLoading(false);
    }
    setSelected(new Set());setLoadError('');
  },[libraryScope,status,scope]);
  const refresh=useCallback(async(reason:'refresh'|'periodic'|'more'|'fresh'='refresh')=>{
    if(!ownsScope())return;
    const key=JSON.stringify([libraryScope,status,batch?.id]), periodic=reason==='periodic';
    // Foreground reads can replace a poll, never another foreground read.
    const pending=readLock.current;
    if(pending?.key===key&&(!pending.periodic||periodic))return;
    const reset=reason==='fresh'||forceFresh.current;
    // A superseded GET can still be shared by URL, even on a later poll
    // with the same revision. Keep the last confirmed delta usable for paging.
    const fresh=reset||pendingReads.current>0;
    // Only commit the larger limit after this read succeeds. A second click,
    // an error or a switch to a different filter must not consume a page.
    const requestedLimit=pageLimit.current+(reason==='more'?48:0);
    pendingReads.current++;
    readLock.current={key,periodic};const sequence=++readSequence.current;forceFresh.current=false;setRefreshing(!periodic);
    const current=()=>ownsScope()&&sequence===readSequence.current;
    try{
    const prior=!reset&&(periodic||reason==='more')?filterPages.current.get(status):undefined;
    const result=await readGalleryPages(status,requestedLimit,fresh,prior?.pages,current);
    if(!result||!current())return;
    // Preserve the grid and its search results only when every row is the
    // exact same server-confirmed object, in the same order.
    if(prior?.pages&&prior.jobs.length===result.jobs.length&&result.jobs.every((job,i)=>job===prior.jobs[i]))result.jobs=prior.jobs;
    pageLimit.current=requestedLimit;
    const completed=result.status_counts?result.status_counts.succeeded+result.status_counts.accepted+result.status_counts.failed:undefined;
    if(preferences.notifyOnCompletion&&(result.jobs.some(job=>previous.current.get(job.id)==='running'&&['succeeded','failed'].includes(job.status))||(completed!==undefined&&completionCount.current!==undefined&&completed>completionCount.current)))setMessage('生成任务已有新结果');
    completionCount.current=completed;
    previous.current=new Map(result.jobs.map(job=>[job.id,job.status]));setJobs(result.jobs);setTotal(result.total);setFromCache(false);setLoading(false);syncDetail(result.jobs);setLoadError('');
    filterPages.current.set(status,{jobs:result.jobs,total:result.total,limit:pageLimit.current,pages:result.pages});
    if(libraryScope)saveGalleryHistory(libraryScope,status,result);
    let batchRows:GenerationJobRecord[]=[];
    if(batch?.id){
      const expanded=await api.generationSet(batch.id,{fresh});if(!current())return;
      const mapped=expanded.jobs.map(mapGenerationRetryJob);
      const group=groupGenerationQueueJobs(mapped).find(candidate=>candidate.generationGroupId===batch.id);
      batchRows=(group?.jobs||mapped).filter(job=>job.status!=='discarded');
      setBatch(current=>current?.id===batch.id?{id:batch.id,jobs:batchRows,total:expanded.total}:current);
      syncDetail(batchRows);
    }
    // The selected version may be outside the current page, filter or batch.
    // A separate metadata read should not stall ordinary list polling.
    // Idle retained results need no polling. Recheck on user refresh or
    // mutation, bypassing any metadata GET started before registration.
    const row=activeDetail.current, selection=detailSequence.current;
    const reconcile=Boolean(!periodic&&row&&localResultRecovery(row)?.can_recover);
    const id=row&&(reconcile||['queued','running'].includes(row.status))?row.id:undefined;
    if(id&&!result.jobs.some(job=>job.id===id)&&!batchRows.some(job=>job.id===id)){
      // A periodic page refresh can overlap the one-off recovery GET.
      // Only a replacement of the selected record should supersede it.
      const selected=()=>ownsScope()&&selection===detailSequence.current&&activeDetail.current===row&&(reconcile||current());
      void api.generationJob(id,{fresh:reconcile,revision:detailMutation.current}).then(job=>{
        if(selected()&&job.id===id)setDetail(previous=>previous===row?job:previous);
      }).catch(reason=>{if(selected())setLoadError(String(reason));});
    }
  }catch(e){if(current())setLoadError(String(e));}finally{
    pendingReads.current--;
    if(current()){readLock.current=undefined;setLoading(false);setRefreshing(false);}
  }},[preferences.notifyOnCompletion,batch?.id,status,libraryScope,ownsScope,syncDetail]);
  const refreshAfterChange=()=>{invalidateHistory();return refresh('fresh');};
  const updateDetail=useCallback((updated?:GenerationJobRecord)=>{
    if(!ownsScope())return;
    detailMutation.current=Symbol();
    // A recovered or collected version may be outside the page and batch.
    const pending = pendingDetail.current;
    if (pending && updated?.id === pending.id) pending.status = updated.status;
    if(updated)setDetail(current=>current?.id===updated.id?{...updated,parameters:current.parameters}:current);
    // Run the next read with the current filter and batch, even if the
    // notification came from a detail or card that has since unmounted.
    invalidateHistory();
    setMutationRevision(value=>value+1);
  },[ownsScope,invalidateHistory]);
  useEffect(()=>{
    if(!active||awaitingLibrary)return;
    void refresh();
    const timer=setInterval(()=>{if(document.visibilityState==='visible')void refresh('periodic');},4000);
    return()=>clearInterval(timer);
  },[active,awaitingLibrary,refresh,refreshKey,mutationRevision]);
  const openJob=useCallback(async({id}:Pick<GenerationJobRecord,'id'>)=>{
    if(!ownsScope())return;
    const {request,current:selected,finish}=beginDetailRead(id), revision=detailMutation.current;
    try {
      let fresh=await api.generationJob(id,{revision});
      if(!selected()||fresh.id!==id)return;
      const advanced=request.status&&request.status!==fresh.status&&(
        fresh.status==='queued'||(fresh.status==='running'&&request.status!=='queued')||
        (fresh.status==='succeeded'&&request.status==='accepted'));
      // Recheck at most once if the history advanced or a local result was
      // registered during the request. Only a detail response has the recipe.
      if(advanced||(revision!==detailMutation.current&&localResultRecovery(fresh)?.can_recover)){
        fresh=await api.generationJob(id,{fresh:true,revision:detailMutation.current});
      }
      if(selected()&&fresh.id===id)setDetail(fresh);
    }catch(e){if(selected())setError(String(e));}finally{finish();}
  },[ownsScope,beginDetailRead]);
  useEffect(()=>{
    if(!focusJobId){focused.current=undefined;return;}
    const previous=focused.current;
    // Startup may resolve the library after the first focus request. Retry
    // that read once in the known library, never carry known-library focus
    // into another visit just because the parent still has the same ID.
    if(previous?.id===focusJobId&&previous.scope!==scope&&previous.scope.value!==undefined)return;
    focused.current={id:focusJobId,scope};
    void openJob({id:focusJobId});
    return()=>{detailSequence.current++;};
  },[focusJobId,openJob,scope]);
  useEffect(()=>{if(command)setLocalCommand(command);},[command?.id]);
  useEffect(()=>{if(!message)return;const timer=setTimeout(()=>setMessage(''),3500);return()=>clearTimeout(timer);},[message]);
  useEffect(()=>{if(batchOpenVersion){resultsRef.current?.scrollTo({top:0});resultsRef.current?.focus({preventScroll:true});}},[batchOpenVersion]);
  const pageJobs = batch?.jobs || jobs;
  const visibleJobs = useMemo(() => scopeReady ? pageJobs.filter(job => job.status !== 'discarded') : [], [scopeReady, pageJobs]);
  // Compare with the latest queued selection, not the last render. Pointer
  // updates can cross a card edge and return before React commits.
  const selectJobs = useCallback((next: Set<string>) => {
    if (!ownsScope()) return;
    setSelected(current => {
      if (current.size !== next.size) return next;
      const old = current.values();
      for (const id of next) if (old.next().value !== id) return next;
      return current;
    });
  }, [ownsScope]);
  const selectedJobs=selected.size?visibleJobs.filter(job=>selected.has(job.id)):[];
  const cleanupJobs=selectedJobs.filter(job=>job.status==='succeeded'&&!job.accepted_image_id&&job.result_path);
  const downloadJobs=selectedJobs.filter(job=>job.result_path&&['succeeded','accepted'].includes(job.status));
  const cleanupHint=cleanupJobs.length?'清理图片后从画廊隐藏，历史保留任务记录。':'没有可清理的未收录图片。';
  const filtered=useMemo(()=>visibleJobs.filter(job=>galleryMatches(job,query,status)),[visibleJobs,query,status]);
  const resultJobs=lightbox?filtered.filter(job=>job.result_path&&['succeeded','accepted'].includes(job.status)):[];
  if(lightbox&&detail?.result_path&&['succeeded','accepted'].includes(detail.status)&&!resultJobs.some(job=>job.id===detail.id))resultJobs.push(detail);
  const largeIndex=resultJobs.findIndex(job=>job.id===lightbox),largeJob=resultJobs[largeIndex];
  const closeDetail=useCallback(()=>{if(!ownsScope())return;detailSequence.current++;setDetail(undefined);setLightbox(undefined);onCloseDetail?.();},[onCloseDetail,ownsScope]);
  const sendToAgent=useMemo(()=>onSendToAgent?((job:GenerationJobRecord,intent:'reference'|'conversation')=>{if(!ownsScope())return;closeDetail();onSendToAgent(job,intent);}):undefined,[closeDetail,onSendToAgent,ownsScope]);
  const reuse=useCallback(async(job:GenerationJobRecord,editResult=false)=>{
    if(!ownsScope())return;
    const read=beginDetailRead(job.id), revision=draftRevision.current;
    const current=()=>read.current()&&revision===draftRevision.current;
    try{
    const fresh=await api.generationJob(job.id,{revision:detailMutation.current});if(!current())return;
    if(!editResult&&fresh.parameters?.local_edit){setDetail(fresh);return;}
    if(['agent_native','agent_native_batch'].includes(fresh.provider)){if(sendToAgent){sendToAgent(fresh,editResult?'reference':'conversation');return;}const agent=agentJobSource(fresh);if(agent&&onOpenAgent){closeDetail();onOpenAgent(agent.conversationId);return;}setError('此原生 Responses 结果的 Agent 会话已不可用，请从 Agent 开始新会话并主动选择该图。');return;}
    setLocalCommand({id:Date.now(),job:fresh,editResult});closeDetail();
  }catch(e){if(current())setError(String(e));}finally{read.finish();}},[sendToAgent,onOpenAgent,closeDetail,ownsScope,beginDetailRead]);
  function beginBulk() {
    if (!active || !ownsScope() || busy || bulk.current) return;
    const controller = new AbortController();
    bulk.current = controller;
    setBusy(true);
    setError('');
    const current = () => ownsScope() && bulk.current === controller && !controller.signal.aborted;
    return {
      signal: controller.signal, current,
      finish() { if (current()) { bulk.current = undefined; setBusy(false); } },
    };
  }
  async function downloadSelected() {
    const operation = beginBulk();
    if (!operation) return;
    try {
      if (!downloadJobs.length) throw new Error('没有可下载的结果');
      const files: Record<string, Uint8Array<ArrayBuffer>> = {};
      let bytes = 0;
      for (const job of downloadJobs) {
        if (!operation.current()) return;
        const result = await fetch(mediaUrl(job.result_path!), { signal: operation.signal });
        if (!operation.current()) return;
        if (!result.ok) throw new Error(`无法下载 ${job.id}`);
        const data = new Uint8Array(await result.arrayBuffer());
        if (!operation.current()) return;
        bytes += data.byteLength;
        if (bytes > 300 * 1024 * 1024) throw new Error('本次下载超过 300 MB，请减少选择后重试');
        files[`${job.id}.${job.result_path!.split('.').pop()}`] = data;
      }
      // Transfer ownership of the originals; keep CRCs and the archive copy
      // off the UI thread. A cancelled operation never publishes a download.
      const worker = new OriginalZipWorker();
      let archive: Blob;
      try {
        archive = await new Promise<Blob>((resolve, reject) => {
          worker.onmessage = event => resolve(event.data);
          worker.onerror = worker.onmessageerror = () => reject(new Error('原图打包失败，请重试'));
          operation.signal.addEventListener('abort', () => reject(operation.signal.reason), { once:true });
          worker.postMessage(files, Object.values(files).map(file => file.buffer));
        });
      } finally {
        worker.terminate();
      }
      if (!operation.current()) return;
      const url = URL.createObjectURL(archive);
      const link = document.createElement('a');
      link.href = url;
      link.download = 'generation-results.zip';
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 60000);
    } catch (e) { if (operation.current()) setError(String(e)); }
    finally { operation.finish(); }
  }
  async function cleanup() {
    if (!active || !ownsScope() || busy || bulk.current || !cleanupJobs.length) return;
    if(!window.confirm(`清理 ${cleanupJobs.length} 项未收录的结果图片？图片将从画廊隐藏，任务记录和原始请求仍保留在历史中；这不会删除记录。已收录的 Library 资产不会清理。${selected.size>cleanupJobs.length?`\n其余 ${selected.size-cleanupJobs.length} 项不适用，将跳过。`:''}\n被其他任务或 Agent 引用的结果会受到保护。`))return;
    const operation = beginBulk();
    if (!operation) return;
    invalidateHistory();
    const failures: string[] = [], removed = new Set<string>();
    try {
      for (const job of cleanupJobs) {
        if (!operation.current()) return;
        try {
          // A dispatched removal may already have committed. Never repeat
          // it or let its late receipt start another request in a new scope.
          await api.discardGenerationJob(job.id);
          if (!operation.current()) return;
          removed.add(job.id);
          setJobs(current => current.filter(row => row.id !== job.id));
          if (jobs.some(row => row.id === job.id)) setTotal(current => Math.max(0, current - 1));
          setBatch(current => current ? { ...current, jobs: current.jobs.filter(row => row.id !== job.id) } : current);
          discardDetail(job.id);
        } catch (e) {
          if (!operation.current()) return;
          failures.push(String(e));
        }
      }
      setSelected(current => current === selected ? new Set() : new Set([...current].filter(id => !removed.has(id))));
      await refreshAfterChange();
      if (!operation.current()) return;
      if (failures.length) setError(failures.join('\n'));
      onQueueChanged();
    } finally { operation.finish(); }
  }
  const createdJobs=(created?:GenerationJobRecord[])=>{
      if(!ownsScope())return;
      invalidateHistory();
      if(created?.length){
        const ids=new Set(created.map(job=>job.id));
        setJobs(current=>[...created,...current.filter(job=>!ids.has(job.id))]);
        setTotal(current=>current+created.filter(job=>!jobs.some(existing=>existing.id===job.id)).length);
        setLoading(false);setFromCache(false);setStatus('');saveGalleryFilter('');setQuery('');
      }
      setBatch(undefined);setSelected(new Set());setMessage('');resultsRef.current?.scrollTo({top:0});setMutationRevision(value=>value+1);onQueueChanged();
    };
  // Collection can finish after closing, reopening the same job or starting
  // another detail read. Refresh the library without stealing the newer view.
  const visit = detailSequence.current;
  function collected(id: string, autoTitle?: boolean) {
    if (!ownsScope()) return;
    if (visit !== detailSequence.current || activeDetail.current?.id !== detail?.id) {
      onAccepted(id, autoTitle, 'background');
      return;
    }
    closeDetail();
    onAccepted(id, autoTitle);
  }
  return <section className="pg-gallery" hidden={!active} aria-label="画廊工作区">
    <header className="pg-gallery-header"><div className={`pg-gallery-filters ${selected.size?'is-inactive':''}`} inert={selected.size>0} aria-hidden={selected.size>0||undefined}><ToolbarSelect className="pg-status-filter" label="任务状态筛选" value={status} disabled={!active||selected.size>0} onChange={value=>{setStatus(value);saveGalleryFilter(value);setSelected(new Set());}} options={[{value:'',label:'全部状态'},{value:'active',label:'进行中'},{value:'successful',label:'成功'},{value:'accepted',label:'已收录'},{value:'failed',label:'失败'}]}/><label><Search size={17}/><input aria-label="搜索生成历史" placeholder="搜索提示词、模型或任务…" value={query} onChange={e=>setQuery(e.target.value)}/></label><button aria-label="刷新生成历史" title={fromCache?'上次列表 · 正在后台更新':refreshing?'正在更新生成历史':'刷新生成历史'} aria-busy={refreshing} onClick={()=>void refresh()}><RefreshCw size={17} className={refreshing?'pg-history-refreshing':undefined}/></button>
      {active&&<GenerationQueueDrawer t={t} libraryScope={libraryScope} awaitingLibrary={awaitingLibrary} placement="gallery" open={queueOpen} refreshKey={refreshKey} onChanged={(updated?:GenerationJobRecord)=>{if(!ownsScope())return;invalidateHistory();if(updated?.status==='discarded'){setJobs(current=>current.filter(job=>job.id!==updated.id));if(jobs.some(job=>job.id===updated.id))setTotal(current=>Math.max(0,current-1));setBatch(current=>current?{...current,jobs:current.jobs.filter(job=>job.id!==updated.id)}:current);discardDetail(updated.id,updated);setSelected(current=>{const next=new Set(current);next.delete(updated.id);return next;});}setMutationRevision(value=>value+1);}} onOpen={()=>{if(ownsScope())onQueueOpenChange(true);}} onClose={()=>{if(!ownsScope())return;onQueueOpenChange(false);void refresh();}} onOpenJob={job=>{if(!ownsScope())return;onQueueOpenChange(false);void openJob(job);}} onOpenBatch={(batchJobs,batchTotal,groupId)=>{if(!ownsScope())return;onQueueOpenChange(false);closeDetail();setBatch({id:groupId,jobs:batchJobs.filter(job=>job.status!=='discarded'),total:batchTotal});setBatchOpenVersion(value=>value+1);setSelected(new Set());setQuery('');setStatus('');resultsRef.current?.scrollTo({top:0});}} onOpenProviders={()=>{if(!ownsScope())return;onQueueOpenChange(false);onOpenSettings();}}/>}
    </div>
    <div className={`pg-selection-toolbar ${selected.size?'is-active':''}`} role="group" aria-label="批量操作" aria-hidden={!selected.size||undefined} inert={!selected.size}>
      <span className="pg-selection-count" role="status" aria-live="polite">已选择 <b>{selected.size}</b> 项</span><button className="pg-select-all" onClick={()=>setSelected(new Set(filtered.map(job=>job.id)))}>全选当前列表</button><button className="pg-selection-cancel" onClick={()=>{cancelBulk();setBusy(false);setSelected(new Set());resultsRef.current?.focus({preventScroll:true});}}>取消选择</button>
      <span className="pg-selection-note" title={cleanupHint}>{cleanupHint}</span>
      <div className="pg-bulk-actions"><button disabled={busy||!downloadJobs.length} onClick={()=>void downloadSelected()}><Download size={16}/>打包原图</button><button disabled={busy||!cleanupJobs.length} title={cleanupHint} className="pg-cleanup-action" onClick={()=>void cleanup()}><Trash2 size={16}/>清理图片</button></div>
    </div></header>
    <div className="pg-gallery-results" ref={resultsRef} tabIndex={0} role="region" aria-label="画廊结果列表">
    {batch&&<div className="pg-batch-scope"><span>生成批次 · 显示 {batch.jobs.length} 项 / 原批次 {batch.total} 项</span><button onClick={()=>{setBatch(undefined);setStatus(readGalleryFilter());setSelected(new Set());}}>返回全部历史</button></div>}
    {!scopeReady||loading?<div className="pg-empty">加载生成历史…</div>:filtered.length?<TaskGrid active={active} scrollRef={resultsRef} jobs={filtered} selected={selected} onSelection={selectJobs} onOpen={openJob} onReuse={reuse} onRecovered={updateDetail} onMessage={cardMessage} onSendToAgent={sendToAgent}/>:<div className="pg-empty"><h2>{batch?'此批次暂无可显示的图片或任务':refreshing&&fromCache?'正在更新生成历史':jobs.length?'没有匹配的任务':'从一个想法开始'}</h2><p>{batch?'已清理图片的任务仍可在历史中查看。':refreshing&&fromCache?'正在获取该状态的最新任务。':jobs.length?'试试其他关键词或状态。':'输入提示词，或从 Library 带入配方。快捷收录无需配置生成接口。'}</p></div>}
    {scopeReady&&!batch&&jobs.length<total&&<button className="pg-load-more" disabled={refreshing} onClick={()=>void refresh('more')}>已加载 {jobs.length} / {total} · 加载更多</button>}
    </div>
    {(error||loadError||message)&&<div className={`pg-gallery-feedback ${error||loadError?'is-error':''}`} role={error||loadError?'alert':'status'}><span>{error||(loadError?`${fromCache?'当前显示上次列表，历史更新失败：':''}${loadError}`:message)}</span><button aria-label="关闭画廊提示" onClick={()=>{setError('');setLoadError('');setMessage('');}}><X size={15}/></button></div>}
    <InputBar active={active} draftRevision={draftRevision} command={localCommand} imageSettingsCommand={imageSettingsCommand} preferences={preferences} t={t} onCreated={createdJobs} onOpenSettings={onOpenSettings} configurationRevision={configurationRevision} promptVariablesEnabled={promptVariablesEnabled} promptLanguage={promptLanguage} preferredProvider={preferredProvider} onOpenAgent={onOpenAgent} onImageSettingsChange={onImageSettingsChange} onSendToAgent={sendToAgent}/>
    {scopeReady&&detail&&active&&!largeJob&&<DetailModal key={detail.id} job={detail} onVersion={id=>void openJob({id})} t={t} onClose={closeDetail}
      onBeginEdit={()=>{detailSequence.current++;pendingDetail.current=undefined;}} onEdited={job=>{
      if(!ownsScope()||activeDetail.current?.id!==detail.id)return;
      closeDetail();createdJobs([job]);
    }} onChange={updateDetail} onAccepted={collected} onReuse={reuse} onSendToAgent={sendToAgent} onLightbox={()=>{if(ownsScope()){detailSequence.current++;setLightbox(detail.id);}}}/ >}
    {scopeReady&&largeJob&&active&&<Lightbox src={mediaUrl(largeJob.result_path!)} currentIndex={largeIndex} total={resultJobs.length} onClose={()=>setLightbox(undefined)} onPrev={()=>setLightbox(resultJobs[(largeIndex-1+resultJobs.length)%resultJobs.length].id)} onNext={()=>setLightbox(resultJobs[(largeIndex+1)%resultJobs.length].id)}/>}
  </section>;
}
