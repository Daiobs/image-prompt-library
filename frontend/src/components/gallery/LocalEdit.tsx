import { useEffect, useRef, useState } from 'react';
import { ArrowLeft, WandSparkles } from 'lucide-react';
import { api, mediaUrl } from '../../api/client';
import type { PendingSubmission } from '../../api/generationSubmission';
import { useModalFocus } from '../../hooks/useModalFocus';
import type { ApiConnectionProfile, GenerationJobRecord } from '../../types';
import { imageModelCapability, profileModelInfo } from '../../utils/profileSettings';
import { galleryJobPrompt } from '../../utils/galleryRecipe';
import EditCanvas, { type EditStroke } from './EditCanvas';
import { imageDataUrl } from './InputBar';
import './LocalEdit.css';

interface Props {
  job: GenerationJobRecord;
  restoring: boolean;
  onCreated: (created: GenerationJobRecord) => void;
  onBack: () => void;
}
type Frame = { src: string; blob: Blob; sha256: string; width: number; height: number };

async function sourceFrame(parent: GenerationJobRecord, signal: AbortSignal): Promise<Frame> {
  if (!parent.result_path || !parent.result_sha256 || !['succeeded', 'accepted'].includes(parent.status)) {
    throw new Error('原版本已不可用，无法局部编辑。');
  }
  const response = await fetch(mediaUrl(parent.result_path), { cache: 'no-store', signal });
  if (!response.ok) throw new Error('读取原图失败，请检查文件。');
  if (!globalThis.crypto?.subtle) throw new Error('请使用 localhost 或 HTTPS 打开应用以核对原图。');
  const blob = await response.blob();
  const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', await blob.arrayBuffer()));
  const sha256 = Array.from(digest, byte => byte.toString(16).padStart(2, '0')).join('');
  if (sha256 !== parent.result_sha256) throw new Error('原图与所选版本不一致，无法局部编辑。');
  signal.throwIfAborted();
  const src = URL.createObjectURL(blob);
  signal.addEventListener('abort', () => URL.revokeObjectURL(src), {once:true});
  const image = new Image();
  image.src = src;
  await image.decode();
  const { naturalWidth: width, naturalHeight: height } = image;
  if (width * height > 20_000_000 || Math.max(width, height) > 16384) throw new Error('原图超过局部编辑的像素限制。');
  return { src, blob, sha256, width, height };
}

export default function LocalEdit({ job, restoring, onBack, onCreated }: Props) {
  // Only an explicit restore uses the frozen parent. A new edit always starts on the viewed result.
  const sourceJob = useRef(job).current;
  const parentId = restoring ? (sourceJob.metadata?.gallery_edit as {parent_id?: string})?.parent_id : sourceJob.id;
  const composer = `local-edit-${parentId}` as const;
  const [pending, setPending] = useState(() => api.pendingGeneration(composer));
  const [profiles, setProfiles] = useState<ApiConnectionProfile[]>([]);
  const [connection, setConnection] = useState('');
  const [prompt, setPrompt] = useState(restoring ? galleryJobPrompt(sourceJob) : '');
  const [strokes, setStrokes] = useState<EditStroke[]>([]);
  const [frame, setFrame] = useState<Frame>();
  const [busy, setBusy] = useState(false);
  const [drawing, setDrawing] = useState(false);
  const [error, setError] = useState('');
  const locked = useRef(false);
  const mounted = useRef(false);
  const dirty = useRef(false);
  const profile = profiles.find(p => p.id === connection);
  function back() {
    if (locked.current || drawing) return;
    if (!dirty.current || window.confirm('退出后不会保存本次选区和说明，确定返回详情？')) onBack();
  }
  const { containerRef, handleModalKeyDown } = useModalFocus<HTMLDivElement>(back);

  useEffect(() => {
    mounted.current = true;
    const controller = new AbortController();
    async function load() {
      if (typeof parentId !== 'string' || !/^[a-zA-Z0-9_-]{1,160}$/.test(parentId)) throw new Error('找不到选区对应的原版本。');
      const inputs = sourceJob.parameters?.input_images;
      if (restoring && (!Array.isArray(inputs) || inputs.length !== 1 || inputs[0]?.source_generation_job_id !== parentId)) {
        throw new Error('选区来源与原始参考不一致，无法恢复。');
      }
      const parent = restoring ? await api.generationJob(parentId, {fresh:true}) : sourceJob;
      if (parent.id !== parentId) throw new Error('原图版本不匹配。');
      const [original, store] = await Promise.all([sourceFrame(parent, controller.signal), api.openAICompatibleProfiles()]);
      if (controller.signal.aborted) return;
      if (restoring) {
        const binding = sourceJob.metadata?.gallery_edit as {parent_sha256?: string};
        if (binding.parent_sha256 !== undefined && binding.parent_sha256 !== original.sha256) {
          throw new Error('选区对应的原图已更改，无法恢复。');
        }
        const spec = sourceJob.parameters?.local_edit as { version: number; width: number; height: number; strokes: EditStroke[] };
        if (spec?.version !== 1 || spec.width !== original.width || spec.height !== original.height ||
            !Array.isArray(spec.strokes) || !spec.strokes.length || spec.strokes.length > 128 ||
            !spec.strokes.every(s => (s?.action === 'paint' || s?.action === 'erase') && s.radius >= .001 && s.radius <= .2 &&
              Array.isArray(s.points) && s.points.length && s.points.length <= 2048 &&
              s.points.every(p => Array.isArray(p) && p.length === 2 && p.every(n => Number.isFinite(n) && n >= 0 && n <= 1)))) {
          throw new Error('选区与原图不匹配，请重新选择。');
        }
        setStrokes(spec.strokes);
      }
      const available = store.profiles.filter(p => p.configured && p.model && (p.protocol ?? 'openai_compatible') === 'openai_compatible'
        && (p.service_preset ?? 'generic') === 'generic' && imageModelCapability(profileModelInfo(p, p.model)) !== 'non-image');
      setProfiles(available);
      const previous = available.find(p => p.id === sourceJob.parameters?.compatible_profile_id && p.model === sourceJob.model);
      if (previous) setConnection(previous.id);
      setFrame(original);
    }
    void load().catch(reason => {
      if (controller.signal.aborted) return;
      controller.abort();
      setError(String(reason));
    });
    return () => { mounted.current = false; controller.abort(); };
  }, [parentId, restoring, sourceJob]);

  async function submit() {
    if (locked.current || drawing || !parentId) return;
    locked.current = true;
    setBusy(true);
    setError('');
    try {
      let result;
      if (pending) {
        result = await api.checkSubmission(pending);
      } else {
        if (!profile || !frame || !strokes.length || !prompt.trim()) return;
        const request = {
          provider: 'openai_compatible', mode: 'image_edit', model: profile.model, prompt_text: prompt,
          parameters: {
            compatible_profile_id: profile.id, protocol: 'openai_compatible', service_preset: 'generic',
            output_format: 'png', size: 'auto', quality: 'auto',
            input_images: [{source:'generated_result', edit_parent_id:parentId, edit_parent_sha256:frame.sha256}],
            local_edit: {version:1, width:frame.width, height:frame.height, strokes},
          },
        };
        result = await api.createGenerationJob(request, composer, undefined, async () => ({
          ...request, parameters: {...request.parameters,
            input_images: [{source:'uploaded', edit_parent_id:parentId, data_url:await imageDataUrl(frame.blob)}]},
        }));
      }
      if (mounted.current && 'id' in result) onCreated(result);
    } catch (reason) {
      if (!mounted.current) return;
      setError(String(reason));
      setPending((reason as {pendingSubmission?: PendingSubmission})?.pendingSubmission ?? api.pendingGeneration(composer));
    } finally {
      locked.current = false;
      if (mounted.current) setBusy(false);
    }
  }

  const disabled = busy || !!pending;
  return <div className="pg-overlay pg-detail-overlay">
    <div className="pg-local-edit" ref={containerRef} role="dialog" aria-modal="true" aria-label="局部编辑" tabIndex={-1}
      onKeyDown={e => { if (!e.nativeEvent.isComposing) handleModalKeyDown(e); }}>
      <header>
        <button type="button" data-modal-initial-focus onClick={back} disabled={busy || drawing}><ArrowLeft size={16}/>返回详情</button>
        <strong>局部编辑</strong><small>{frame && frame.width + ' × ' + frame.height}</small>
      </header>
      <div className="pg-local-workspace">
        {frame ? <EditCanvas {...frame} strokes={strokes} disabled={disabled} onDrawing={setDrawing}
          onChange={value => { dirty.current = true; setStrokes(value); }}/> :
          <div className="pg-local-loading">{!error && '正在读取原图…'}</div>}
        <aside>
          <label>修改说明
            <textarea disabled={disabled} value={prompt} placeholder="描述蓝色选区中想要的变化" onChange={e => {dirty.current = true; setPrompt(e.target.value);}}/>
          </label>
          <label>图片连接与模型
            <select disabled={disabled || !profiles.length} value={connection} onChange={e => setConnection(e.target.value)}>
              <option value="">选择图片连接</option>
              {profiles.map(p => <option key={p.id} value={p.id}>{p.display_name} · {p.model}</option>)}
            </select>
          </label>
          <small>{frame && !profiles.length ? '请先在设置中配置支持遮罩的 OpenAI 兼容图片连接。'
            : '需支持 Images 编辑与遮罩。提交时发送整张原图和选区，合成后保留选区外的像素，另存为 PNG 新版本。'}</small>
          {error && <p className="pg-error" role="alert">{error}</p>}
          {pending && <small role="status">上次提交结果待核对。仅检查原回执，不会重新生成。</small>}
          <button type="button" className="pg-local-submit" onClick={() => void submit()}
            disabled={busy || drawing || (!pending && (!frame || !profile || !prompt.trim() || !strokes.length))}>
            <WandSparkles size={16}/>{busy ? '正在确认…' : pending ? '检查原回执' : '生成 1 张 · 可能收费'}
          </button>
          {pending && <button type="button" disabled={busy} onClick={() => {
            api.releaseSubmission(pending);
            setPending(undefined);
            setError('');
          }}>我已检查历史，允许新的提交</button>}
        </aside>
      </div>
    </div>
  </div>;
}
