import { mediaUrl } from '../../api/client';
import { useModalFocus } from '../../hooks/useModalFocus';
import { useReferencePicker } from '../../hooks/useReferencePicker';
import type { RecipeInput } from '../../utils/recipeInputs';

export default function ReferencePicker({onSelect, onClose}: {onSelect: (input: RecipeInput) => void; onClose: () => void}) {
  const {tab, query, items, detail, loading, hasMore, error, changeTab, setQuery, openDetail, leaveDetail, loadMore, close} = useReferencePicker(onClose);
  const {containerRef, handleModalKeyDown} = useModalFocus<HTMLDivElement>(close, {fallbackFocusSelector: '.pg-gallery:not([hidden]) .pg-add-image'});
  function pick(input: RecipeInput) {
    onSelect(input);
    close();
  }
  return <div className="pg-overlay" onClick={close}>
    <div className="pg-picker" ref={containerRef} onKeyDown={handleModalKeyDown} onClick={e => e.stopPropagation()} role="dialog" aria-modal="true" aria-label="选择参考图" tabIndex={-1}>
      <header><h2>选择参考图</h2><button onClick={close}>关闭</button></header>
      <nav>
        <button aria-pressed={tab === 'library'} onClick={() => changeTab('library')}>Library</button>
        <button aria-pressed={tab === 'gallery'} onClick={() => changeTab('gallery')}>画廊</button>
        <input aria-label="搜索参考图" placeholder="搜索" value={query} onChange={e => setQuery(e.target.value)} />
      </nav>
      {!detail && loading && <p>加载中…</p>}
      {error && <p role="alert">{error}</p>}
      {detail ? <>
        <button onClick={leaveDetail}>返回参考列表</button>
        <div className="pg-picker-grid">{detail.images.map(image => <button key={image.id} onClick={() => pick({
          id: `library-${image.id}`, name: detail.title, source: 'library', imageId: image.id, sourceItemId: detail.id,
          previewUrl: mediaUrl(image.preview_path || image.original_path), role: image.role,
        })}>
          <img src={mediaUrl(image.preview_path || image.original_path)} alt={detail.title} />
          <span>{image.role === 'reference_image' ? '参考图' : '结果图'}</span>
        </button>)}</div>
      </> : <div className="pg-picker-grid">{items.map(item => <button key={item.id} onClick={() => {
        if (tab === 'library') void openDetail(item.id);
        else if (item.result_path) pick({
          id: `result-${item.id}`, name: item.id, source: 'generated_result',
          resultPath: item.result_path, previewUrl: mediaUrl(item.result_path),
        });
      }}>
        <img loading="lazy" src={mediaUrl(item.preview_path)} alt="" />
        <span>{item.label}</span>
      </button>)}</div>}
      {!detail && !loading && !items.length && !error && <p>没有可选图片。</p>}
      {!detail && hasMore && <button disabled={loading} onClick={loadMore}>加载更多参考</button>}
      {!detail && error && !items.length && <button onClick={loadMore}>重试</button>}
    </div>
  </div>;
}
