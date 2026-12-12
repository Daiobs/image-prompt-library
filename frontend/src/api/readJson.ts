// Only metadata GETs use this deadline and sharing. Never retry image POSTs.
export type MetadataReadOptions = { fresh?: boolean; revision?: symbol };
const pendingReads = new Map<string, { result: Promise<unknown>; revision?: symbol }>();
export const READ_TIMEOUT_MS = 15000;

export function readJson<T>(url: string, timeoutMs = READ_TIMEOUT_MS, options?: MetadataReadOptions): Promise<T> {
  const pending = pendingReads.get(url);
  if (pending && !options?.fresh && pending.revision === options?.revision) return pending.result as Promise<T>;
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout>;
  const deadline = new Promise<never>((_, reject) => {
    timer = setTimeout(() => {
      controller.abort();
      reject(new Error('Request timed out. Please retry.'));
    }, timeoutMs);
  });
  const request = (async () => {
    const response = await fetch(url, { signal: controller.signal });
    if (!response.ok) throw new Error(`Request failed (${response.status})`);
    return response.json() as Promise<T>;
  })();
  const result = Promise.race([request, deadline]).finally(() => {
    clearTimeout(timer);
    // A mutation may have started a fresh read while this older read was pending.
    if (pendingReads.get(url)?.result === result) pendingReads.delete(url);
  });
  pendingReads.set(url, { result, revision: options?.revision });
  return result;
}
