import { useState } from 'react';
import { ArrowLeft, Check, LoaderCircle, Search, X } from 'lucide-react';
import { mediaUrl } from '../../api/client';
import { useReferencePicker } from '../../hooks/useReferencePicker';
import { referenceKey, type ReferenceChoice } from '../../utils/playground/agentImageReferences';
import { useModalFocus } from '../../hooks/useModalFocus';
import './AgentReferencePicker.css';

export function AgentReferencePicker({ onClose, onSelect, remaining }: { onClose: () => void; onSelect: (items: ReferenceChoice[]) => void; remaining: number }) {
  const {tab, query, items, detail, loading, hasMore, error, changeTab, setQuery, openDetail, leaveDetail, loadMore, close} = useReferencePicker(onClose);
  const [selected, setSelected] = useState<ReferenceChoice[]>([]);
  const { containerRef, handleModalKeyDown } = useModalFocus<HTMLDivElement>(close);
  const choices: ReferenceChoice[] = detail ? detail.images.map(image => ({
    reference: { kind: 'library', imageId: image.id }, label: detail.title,
    url: mediaUrl(image.thumb_path || image.preview_path || image.original_path),
  })) : items.map(item => ({
    reference: tab === 'library' ? { kind: 'library', imageId: item.image_id! } : { kind: 'job', jobId: item.id },
    label: item.label, url: mediaUrl(tab === 'library' ? item.preview_path : item.result_path!),
  }));
  function toggle(choice: ReferenceChoice) {
    setSelected(old => old.some(item => referenceKey(item.reference) === referenceKey(choice.reference)) ? old.filter(item => referenceKey(item.reference) !== referenceKey(choice.reference)) : old.length < remaining ? [...old, choice] : old);
  }
  return <div className="agent-modal-backdrop" onMouseDown={event => { if (event.target === event.currentTarget) close(); }}>
    <div className="agent-reference-picker agent-reference-picker-layout" role="dialog" aria-modal="true" aria-label="选择引用图片" ref={containerRef} onKeyDown={handleModalKeyDown}>
      <header className="agent-picker-header">
        <div className="agent-picker-title"><strong>{detail ? detail.title : '选择引用图片'}</strong><button type="button" aria-label="关闭选择图片" onClick={close}><X size={19} /></button></div>
        <div className="agent-picker-toolbar">{detail ? <button onClick={leaveDetail}><ArrowLeft size={16} />返回列表</button> : <>
          <button className={tab === 'library' ? 'selected' : ''} onClick={() => changeTab('library')}>Library</button>
          <button className={tab === 'gallery' ? 'selected' : ''} onClick={() => changeTab('gallery')}>画廊</button>
          <label><Search size={16} /><input aria-label="搜索引用图片" value={query} onChange={event => setQuery(event.target.value)} placeholder={tab === 'library' ? '搜索 Library' : '搜索画廊'} /></label>
        </>}</div>
        <p className="agent-help">仅选中的图片会加入本轮上下文。</p>
      </header>
      <div className="agent-picker-content">
        {error && <p role="alert" className="agent-error">{error}</p>}
        <div className="agent-picker-grid">{choices.map((choice, index) => {
          const key = referenceKey(choice.reference);
          const chosen = selected.some(item => referenceKey(item.reference) === key);
          const item = detail ? undefined : items[index];
          return <div key={key} className={chosen ? 'chosen' : ''}>
            <button type="button" onClick={() => toggle(choice)} aria-pressed={chosen} aria-label={`选择 ${choice.label}`}><img src={item ? mediaUrl(item.preview_path) : choice.url} alt={choice.label} loading="lazy" /><span>{chosen && <Check size={15} />}{choice.label}</span></button>
            {item && tab === 'library' && <button className="agent-text-button" onClick={() => void openDetail(item.id)}>查看此条目的全部图片</button>}
          </div>;
        })}</div>
        {!detail && loading && <p className="agent-help"><LoaderCircle size={16} className="spin" />读取中…</p>}
        {!loading && !error && !choices.length && <p className="agent-help">没有可选图片。</p>}
        {!detail && hasMore && <button disabled={loading} onClick={loadMore}>加载更多参考</button>}
        {!detail && error && !items.length && <button onClick={loadMore}>重试</button>}
      </div>
      <footer className="agent-picker-footer">
        <span className="agent-picker-selection" role="status" aria-live="polite">已选 {selected.length} / {remaining} 张</span>
        <div className="agent-picker-actions"><button type="button" onClick={close}>取消</button><button type="button" className="agent-primary" disabled={!selected.length} onClick={() => { onSelect(selected); close(); }}>添加 {selected.length} 张</button></div>
      </footer>
    </div>
  </div>;
}
