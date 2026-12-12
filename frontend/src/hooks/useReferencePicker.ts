import { useEffect, useRef, useState } from 'react';
import { api, type ReferenceImage, type ReferenceSource } from '../api/client';
import type { ItemDetail } from '../types';

const emptyList = {items: [] as ReferenceImage[], loading: true, error: '', hasMore: false};

export function useReferencePicker(onClose: () => void) {
  const [filter, setFilter] = useState<{source: ReferenceSource; q: string}>({source: 'library', q: ''});
  const [list, setList] = useState(emptyList);
  const [detail, setDetail] = useState<ItemDetail>();
  const [detailError, setDetailError] = useState('');
  const detailSequence = useRef(0);
  const request = useRef<{load: () => void; cancel: () => void} | null>(null);

  useEffect(() => {
    let cancelled = false, pending = false, offset = 0;
    async function load() {
      if (cancelled || pending) return;
      pending = true;
      setList(current => ({...current, loading: true, error: ''}));
      try {
        const page = await api.referenceImages({...filter, limit: 60, offset});
        if (cancelled) return;
        // A row can move across the page boundary while the picker is open.
        // Advance by the number returned, even when a duplicate is hidden.
        offset += page.items.length;
        const hasMore = page.items.length > 0 && offset < page.total;
        setList(current => {
          const seen = new Set(current.items.map(item => item.id));
          const items = [...current.items, ...page.items.filter(item => !seen.has(item.id))];
          return {items, hasMore, loading: false, error: ''};
        });
      } catch (error) {
        if (!cancelled) setList(current => ({...current, loading: false, error: String(error)}));
      } finally {
        pending = false;
      }
    }
    const timer = setTimeout(load, filter.q ? 180 : 0);
    function cancel() {
      cancelled = true;
      clearTimeout(timer);
      detailSequence.current++;
    }
    request.current = {load, cancel};
    return cancel;
  }, [filter]);

  function leaveDetail() {
    detailSequence.current++;
    setDetail(undefined);
    setDetailError('');
  }

  function changeFilter(source: ReferenceSource, q: string) {
    leaveDetail();
    if (source === filter.source && q === filter.q) return;
    request.current?.cancel();
    setList(emptyList);
    setFilter({source, q});
  }

  async function openDetail(id: string) {
    const sequence = ++detailSequence.current;
    setDetailError('');
    try {
      const item = await api.item(id);
      if (sequence === detailSequence.current) setDetail(item);
    } catch (error) {
      if (sequence === detailSequence.current) setDetailError(String(error));
    }
  }

  return {
    ...list, error: detailError || (detail ? '' : list.error), detail, openDetail, leaveDetail,
    tab: filter.source, query: filter.q,
    changeTab: (source: ReferenceSource) => changeFilter(source, filter.q),
    setQuery: (q: string) => changeFilter(filter.source, q),
    loadMore: () => request.current?.load(),
    close: () => { request.current?.cancel(); onClose(); },
  };
}
