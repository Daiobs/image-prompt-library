/* Adapted from CookSleep/gpt_image_playground src/lib/agentImageReferences.ts
 * commit 1e9d5af60aadd9117a835cc2da43908b8e3370dd, MIT, Copyright (c) 2026 CookSleep.
 * Generation-job IDs replace the source application's separate image database.
 */
export type AgentReference = { kind: 'library'; imageId: string } | { kind: 'job'; jobId: string } | { kind: 'upload'; uploadId: string };
export interface ReferenceChoice { reference: AgentReference; label: string; url: string; missing?: boolean }
export function referenceKey(ref: AgentReference): string {
  return ref.kind === 'library' ? `library:${ref.imageId}` : ref.kind === 'job' ? `job:${ref.jobId}` : `upload:${ref.uploadId}`;
}
export function uniqueReferences(refs: AgentReference[]): AgentReference[] {
  const seen = new Set<string>();
  return refs.filter(ref => { const key = referenceKey(ref); if (seen.has(key)) return false; seen.add(key); return true; });
}

const currentMention = /@图([0-9０-９]+)/g;
const historyMention = /@(?:第)?([0-9０-９]+)轮图([0-9０-９]+)/g;
const numberOf = (digits: string) => Number(digits.normalize('NFKC'));
type ImageRound = { outputTaskIds: string[]; retryTaskIds?: string[] };

// Mirror all_output_ids: failed attempts still occupy their original slots.
export function roundImageIds(round: ImageRound) {
  return round.retryTaskIds?.length ? round.outputTaskIds.concat(round.retryTaskIds) : round.outputTaskIds;
}

function historyJob(rounds: ImageRound[], match: RegExpMatchArray) {
  const round = rounds[numberOf(match[1]) - 1];
  return round && roundImageIds(round)[numberOf(match[2]) - 1];
}

// A missing slot can be filled by a later attachment. Never silently turn
// an existing mention into a reference to a different image.
export function removeDraftReference(text: string, refs: ReferenceChoice[], index: number, rounds: ImageRound[]) {
  const removed = refs[index].reference;
  if (removed.kind === 'job') {
    for (const match of text.matchAll(historyMention)) {
      if (historyJob(rounds, match) === removed.jobId) return { blocked: match };
    }
  }
  for (const match of text.matchAll(currentMention)) {
    if (numberOf(match[1]) === index + 1) return { blocked: match };
  }
  const prompt = text.replace(currentMention, (original, digits: string) => {
    const slot = numberOf(digits);
    if (slot <= index + 1 || slot > refs.length) return original;
    const next = String(slot - 1).padStart(digits.length, '0');
    return '@图' + next.replace(/\d/g, (d, i) => digits[i] >= '０' ? String.fromCharCode(0xff10 + Number(d)) : d);
  });
  return { text: prompt, refs: refs.filter((_, i) => i !== index) };
}

export function resolveAgentPromptImageReferences(
  prompt: string,
  rounds: ImageRound[],
  availableJobIds: Set<string>,
  currentRefs: AgentReference[],
): { refs: AgentReference[]; missing: string[] } {
  const refs = [...currentRefs];
  const missing: string[] = [];
  for (const match of prompt.matchAll(historyMention)) {
    const jobId = historyJob(rounds, match);
    if (!jobId || !availableJobIds.has(jobId)) missing.push(match[0]);
    else refs.push({ kind: 'job', jobId });
  }
  for (const match of prompt.matchAll(currentMention)) {
    if (!currentRefs[numberOf(match[1]) - 1]) missing.push(match[0]);
  }
  return { refs: uniqueReferences(refs), missing: [...new Set(missing)] };
}

export function insertMention(text: string, start: number, end: number, mention: string) {
  const prefix = text.slice(0, start);
  const before = prefix.endsWith('@') ? prefix.slice(0, -1) : prefix;
  const next = `${before}${mention} ${text.slice(end)}`;
  return { text: next, caret: before.length + mention.length + 1 };
}
