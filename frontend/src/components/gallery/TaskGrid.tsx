// Adapted from Playground TaskGrid: measured virtual rows and rectangle selection.
import { useEffect, useMemo, useRef, useState, type RefObject } from 'react';
import { Check, Copy, Download, RotateCcw, ImagePlus, CircleAlert, Clock3, MessageSquare } from 'lucide-react';
import type { GenerationJobRecord } from '../../types';
import { mediaUrl } from '../../api/client';
import { getIndexesInRect } from '../../utils/playground/virtualGrid';
import { useVirtualGrid } from '../../utils/playground/useVirtualGrid';
import { galleryJobPrompt, galleryStatus } from '../../utils/galleryRecipe';
import { copyTextToClipboard } from '../../utils/clipboard';
import { galleryImageDimensions, galleryTaskElapsed } from '../../utils/galleryCardMeta';
import { agentJobSource } from '../../utils/agentGalleryBridge';
import { localResultRecovery, localResultRecoveryLabel } from '../../utils/localResultRecovery';
import LocalResultRecovery from '../LocalResultRecovery';

interface Props {active?:boolean;jobs:GenerationJobRecord[];selected:Set<string>;onSelection:(ids:Set<string>)=>void;onOpen:(job:GenerationJobRecord)=>void;onReuse:(job:GenerationJobRecord,edit?:boolean)=>void;onRecovered?:(job?:GenerationJobRecord)=>void;onSendToAgent?:(job:GenerationJobRecord,intent:'reference'|'conversation')=>void;onMessage:(message:string)=>void;scrollRef?:RefObject<HTMLElement|null>}
function streamPreview(job:GenerationJobRecord):string|undefined {
  if(job.status!=='running')return;
  const preview=job.metadata?.stream_preview;
  if(!preview||typeof preview!=='object'||Array.isArray(preview))return;
  const {path,version}=preview as Record<string,unknown>;
  if(typeof path!=='string'||typeof version!=='string'||!/^[a-f0-9]{64}$/.test(version))return;
  if(!['png','jpg','webp'].some(extension=>path===`generation-results/${job.id}/stream-preview/image.${extension}`))return;
  return `${mediaUrl(path)}?preview=${version}`;
}
export default function TaskGrid({active=true,jobs,selected,onSelection,onOpen,onReuse,onRecovered,onSendToAgent,onMessage,scrollRef}:Props) {
  const gridRef=useRef<HTMLDivElement>(null),start=useRef<{x:number;y:number;initial:Set<string>}|null>(null);
  const [box,setBox]=useState<{left:number;top:number;width:number;height:number}>();
  const [copied,setCopied]=useState<{id:string;sequence:number}>();
  const [now,setNow]=useState(Date.now);
  const copySequence=useRef(0);
  useEffect(()=>{if(!copied)return;const timer=setTimeout(()=>setCopied(undefined),2200);return()=>clearTimeout(timer);},[copied]);
  useEffect(()=>()=>{copySequence.current++;},[]);
  const copyPrompt = useMemo(() => async (job: GenerationJobRecord) => {
    const sequence=++copySequence.current;
    try{if(!await copyTextToClipboard(galleryJobPrompt(job)))throw new Error('copy failed');if(sequence===copySequence.current)setCopied({id:job.id,sequence});}
    catch{if(sequence===copySequence.current){setCopied(undefined);onMessage('复制失败，请打开详情手动复制');}}
  }, [onMessage]);
  const {startIndex,endIndex,paddingTop,paddingBottom,metricsRef}=useVirtualGrid(gridRef,jobs.length,scrollRef);
  const visibleJobs = useMemo(() => jobs.slice(startIndex, endIndex), [jobs, startIndex, endIndex]);
  const hasRunning=active&&visibleJobs.some(job=>job.status==='running'&&galleryTaskElapsed(job));
  useEffect(()=>{if(!hasRunning)return;setNow(Date.now());const timer=setInterval(()=>{if(document.visibilityState==='visible')setNow(Date.now());},1000);return()=>clearInterval(timer);},[hasRunning]);
  const renderCard = useMemo(() => {
    const day = new Intl.DateTimeFormat(undefined, { month: 'numeric', day: 'numeric' });
    return (job: GenerationJobRecord, now?: number) => {
      const created = new Date(job.created_at);
      const dateLabel = Number.isFinite(created.getTime()) ? day.format(created) : created.toLocaleDateString();
      const hasImage=Boolean(job.result_path&&['succeeded','accepted'].includes(job.status)),preview=streamPreview(job),dimensions=hasImage?galleryImageDimensions(job):undefined,elapsed=galleryTaskElapsed(job,now),agentSource=agentJobSource(job);
      const original = hasImage ? mediaUrl(job.result_path!) : '';
      const card = job.status === 'accepted' && job.result_path?.startsWith('generation-results/')
        && Math.max(job.result_width || 0, job.result_height || 0) > 420
        ? original + '?gallery_card=1' : original;
      return <article key={job.id} className={`pg-task-card ${selected.has(job.id)?'selected':''}`}>
        <button className="pg-select-card" aria-label={`选择任务 ${job.id}`} aria-pressed={selected.has(job.id)} onClick={()=>{const next=new Set(selected);if(next.has(job.id))next.delete(job.id);else next.add(job.id);onSelection(next);}}>{selected.has(job.id)?<Check size={14}/>:null}</button>
        <button className="pg-card-image" aria-label={`查看任务 ${job.id}`} onClick={()=>onOpen(job)}>
          {hasImage ? <img src={card} alt={galleryJobPrompt(job)} loading="lazy"
            onError={card !== original ? event => {
              if (event.currentTarget.getAttribute('src') === card) event.currentTarget.src = original;
            } : undefined}/> : localResultRecovery(job)?<span className="pg-job-state">{localResultRecoveryLabel(job)}</span>:preview?<><img src={preview} alt="生成中预览，非最终结果"/><span className="pg-stream-preview-label">生成中 · 预览</span></>:<span className={`pg-job-state ${job.status}`}>{job.status==='failed'&&<CircleAlert size={28} strokeWidth={1.8} aria-hidden="true"/>}<span>{galleryStatus[job.status]||job.status}</span></span>}
          {dimensions&&<span className="pg-image-badges"><span className="pg-image-ratio" title={`实际宽高比 ${dimensions.exactRatio}`} aria-label={`实际宽高比 ${dimensions.ratio}`}>{dimensions.ratio}</span><span className="pg-image-dimensions" title="实际文件尺寸">{dimensions.pixels}</span></span>}
          {elapsed&&<span className={`pg-task-duration ${hasImage||preview?'has-image':''}`} title={`${elapsed.running?'已运行':'任务耗时'}（不含排队）`} aria-label={`${elapsed.running?'已运行':'任务耗时'} ${elapsed.label}`}><Clock3 size={12} aria-hidden="true"/>{elapsed.label}</span>}
        </button>
        <div className="pg-card-copy">
          <p title={galleryJobPrompt(job)}>{galleryJobPrompt(job)}</p>
          <div className="pg-card-tags"><span className={`pg-status-tag ${job.status}`}>{localResultRecoveryLabel(job,true)||galleryStatus[job.status]||job.status}</span>{agentSource&&(onSendToAgent?<button className="pg-agent-source" title="返回 Agent 会话" aria-label="返回 Agent 会话" onClick={()=>onSendToAgent(job,'conversation')}>来自 Agent</button>:<span>来自 Agent</span>)}{!dimensions&&<span title="实际文件尺寸">尺寸未返回</span>}{typeof job.parameters?.quality==='string'&&job.parameters.quality!=='auto'&&<span title="请求质量">{job.parameters.quality}</span>}</div>
          <small className="pg-card-model" title={job.model||'模型未报告'}>{job.model||'模型未报告'}</small>
          {localResultRecovery(job)&&<LocalResultRecovery job={job} onRecovered={onRecovered} onRefreshRequired={onRecovered}/>}
          <footer><button title="恢复完整配方" aria-label="恢复完整配方" disabled={Boolean(localResultRecovery(job))} onClick={()=>{if(!localResultRecovery(job))onReuse(job);}}><RotateCcw size={15}/></button><button title="使用结果继续编辑" aria-label="使用结果继续编辑" disabled={!hasImage} onClick={()=>onReuse(job,true)}><ImagePlus size={15}/></button>{hasImage&&onSendToAgent&&<button title="带到 Agent 继续" aria-label="带到 Agent 继续" onClick={()=>onSendToAgent(job,'reference')}><MessageSquare size={15}/></button>}<button className={`pg-copy-prompt ${copied?.id===job.id?'is-copied':''}`} title={copied?.id===job.id?'已复制提示词':'复制提示词'} aria-label={copied?.id===job.id?'已复制提示词':'复制提示词'} onClick={()=>void copyPrompt(job)}>{copied?.id===job.id?<Check size={15}/>:<Copy size={15}/>}<span className="pg-copy-feedback" role="status">{copied?.id===job.id?'已复制':''}</span></button>{hasImage&&<a href={original} download title="下载原图" aria-label="下载原图"><Download size={15}/></a>}<time dateTime={job.created_at} title={created.toLocaleString()}>{dateLabel}</time></footer>
        </div>
      </article>;
    };
  }, [
    selected, copied, onSelection, onOpen, onReuse, onRecovered, onSendToAgent, copyPrompt,
  ]);
  // Only running cards have a live clock. Keep the other elements intact
  // across ticks, and keep all cards intact when only the rectangle moves.
  const staticCards = useMemo(() => visibleJobs.map(job => job.status === 'running' ? undefined : renderCard(job)),
    [visibleJobs, renderCard]);
  const cards = useMemo(() => staticCards.map((card, index) => card ?? renderCard(visibleJobs[index], now)),
    [staticCards, visibleJobs, renderCard, now]);
  return <div className="pg-task-grid" ref={gridRef} style={{paddingTop,paddingBottom}} onPointerDown={event=>{
    if(event.button!==0||(event.target as Element).closest('button,a,input'))return;
    const rect=event.currentTarget.getBoundingClientRect();start.current={x:event.clientX-rect.left,y:event.clientY-rect.top,initial:new Set(event.ctrlKey||event.metaKey?selected:[])};event.currentTarget.setPointerCapture(event.pointerId);
  }} onPointerMove={event=>{if(!start.current)return;const rect=event.currentTarget.getBoundingClientRect(),point={x:event.clientX-rect.left,y:event.clientY-rect.top},origin=start.current;if(Math.hypot(point.x-origin.x,point.y-origin.y)<6)return;const left=Math.min(point.x,origin.x),top=Math.min(point.y,origin.y),right=Math.max(point.x,origin.x),bottom=Math.max(point.y,origin.y);setBox({left,top,width:right-left,height:bottom-top});const next=new Set(origin.initial);getIndexesInRect(jobs.length,metricsRef.current,{left,top,right,bottom}).forEach(index=>next.add(jobs[index].id));onSelection(next);}} onPointerUp={()=>{start.current=null;setBox(undefined);}} onPointerCancel={()=>{start.current=null;setBox(undefined);}}>
    {cards}
    {box&&<div className="pg-selection-box" style={box}/>}
  </div>;
}
