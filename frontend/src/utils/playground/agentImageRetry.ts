export interface PendingImageRetry { retryId: string; sourceJobId: string; conversationId: string }
const KEY = 'ipl.agent.pending-image-retries.v1';
export function readImageRetries(storage: Pick<Storage, 'getItem'>): PendingImageRetry[] {
  try {
    const value: unknown = JSON.parse(storage.getItem(KEY) || '[]');
    return Array.isArray(value) ? value.filter((row): row is PendingImageRetry => Boolean(row && typeof row === 'object' && ['retryId', 'sourceJobId', 'conversationId'].every(key => typeof row[key] === 'string' && row[key]))) : [];
  } catch { return []; }
}
export function saveImageRetry(storage: Pick<Storage, 'getItem' | 'setItem'>, entry: PendingImageRetry) {
  storage.setItem(KEY, JSON.stringify([...readImageRetries(storage).filter(row => row.retryId !== entry.retryId), entry]));
}
export function clearImageRetry(storage: Pick<Storage, 'getItem' | 'setItem'>, retryId: string) {
  storage.setItem(KEY, JSON.stringify(readImageRetries(storage).filter(row => row.retryId !== retryId)));
}
