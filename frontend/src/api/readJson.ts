// Only metadata GETs use this deadline and sharing. Never retry image POSTs.
export type MetadataReadOptions = { fresh?: boolean; revision?: symbol };
const pendingReads = new Map<string, { result: Promise<unknown>; revision?: symbol; refresh: () => void }>();
export const READ_TIMEOUT_MS = 15000;

export function readJson<T>(url: string, timeoutMs = READ_TIMEOUT_MS, options?: MetadataReadOptions): Promise<T> {
  const pending = pendingReads.get(url);
  if (pending && !options?.fresh && pending.revision === options?.revision) return pending.result as Promise<T>;
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout>;
  const request = async () => {
    const response = await fetch(url, { signal: controller.signal });
    if (!response.ok) throw new Error(`Request failed (${response.status})`);
    return response.json() as Promise<T>;
  };
  let refresh!: () => void;
  const result = new Promise<T>((resolve, reject) => {
    refresh = () => {
      // All subscribers, including the original reader, follow one fresh GET.
      // A write receipt can already be stale when two edits finish out of order.
      resolve(readJson<T>(url, timeoutMs, { ...options, fresh: true }));
      clearTimeout(timer);
      controller.abort();
    };
    timer = setTimeout(() => {
      controller.abort();
      reject(new Error('Request timed out. Please retry.'));
    }, timeoutMs);
    request().then(resolve, reject);
  }).finally(() => {
    clearTimeout(timer);
    // A mutation may have started a fresh read while this older read was pending.
    if (pendingReads.get(url)?.result === result) pendingReads.delete(url);
  });
  pendingReads.set(url, { result, revision: options?.revision, refresh });
  return result;
}

// Invalidate only subscribed metadata. Never start an idle GET.
readJson.refreshPending = (url: string) => pendingReads.get(url)?.refresh();
