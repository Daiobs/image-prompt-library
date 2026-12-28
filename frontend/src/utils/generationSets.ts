import type { GenerationProviderQueueState } from '../types';

export function providerPauseSeconds(state: GenerationProviderQueueState, currentTime = Date.now()) {
  if (!state.paused || !state.paused_until) return 0;
  const pausedUntil = Date.parse(state.paused_until);
  if (!Number.isFinite(pausedUntil)) return Math.max(0, state.retry_after_seconds || 0);
  return Math.max(0, Math.ceil((pausedUntil - currentTime) / 1000));
}
