import type { GenerationJobRecord } from '../types';

export type GenerationRetryGroupFields = Pick<GenerationJobRecord, 'generation_group_id' | 'generation_group_index' | 'generation_group_size'>;

export type GenerationRetryGroupResolution = {
  fields: GenerationRetryGroupFields;
  ancestorIds: string[];
};

/**
 * Read an optional batch mapping carried by a retry response. Only complete,
 * one-based slot metadata is trusted; a retry without it stays standalone.
 */
export function generationRetryGroupFields(job?: GenerationJobRecord): GenerationRetryGroupFields | undefined {
  if (!job || job.generation_group_id || typeof job.metadata?.retry_of_generation_job_id !== 'string') return undefined;
  const metadata = job.metadata || {};
  const generationGroupId = typeof metadata.generation_group_id === 'string'
    ? metadata.generation_group_id
    : typeof metadata.retry_generation_group_id === 'string' ? metadata.retry_generation_group_id : '';
  const generationGroupIndex = typeof metadata.generation_group_index === 'number'
    ? metadata.generation_group_index
    : typeof metadata.retry_generation_group_index === 'number' ? metadata.retry_generation_group_index : undefined;
  const generationGroupSize = typeof metadata.generation_group_size === 'number'
    ? metadata.generation_group_size
    : typeof metadata.retry_generation_group_size === 'number' ? metadata.retry_generation_group_size : undefined;
  if (!generationGroupId || typeof generationGroupIndex !== 'number' || typeof generationGroupSize !== 'number'
    || !Number.isInteger(generationGroupIndex) || !Number.isInteger(generationGroupSize)
    || generationGroupIndex < 1 || generationGroupSize <= 1 || generationGroupIndex > generationGroupSize) return undefined;
  return {
    generation_group_id: generationGroupId,
    generation_group_index: generationGroupIndex,
    generation_group_size: generationGroupSize,
  };
}

function explicitGenerationGroupFields(job: GenerationJobRecord): GenerationRetryGroupFields | undefined {
  if (!job.generation_group_id || !Number.isInteger(job.generation_group_index) || !Number.isInteger(job.generation_group_size)
    || (job.generation_group_index || 0) < 1 || (job.generation_group_size || 0) <= 1
    || (job.generation_group_index || 0) > (job.generation_group_size || 0)) return undefined;
  return {
    generation_group_id: job.generation_group_id,
    generation_group_index: job.generation_group_index,
    generation_group_size: job.generation_group_size,
  };
}

export function resolveGenerationRetryGroup(
  job: GenerationJobRecord,
  jobsById: ReadonlyMap<string, GenerationJobRecord>,
): GenerationRetryGroupResolution | undefined {
  const retryOf = job.metadata?.retry_of_generation_job_id;
  if (typeof retryOf !== 'string') return undefined;
  const visited = new Set([job.id]);
  const ancestorIds: string[] = [];
  let parentId: string | undefined = retryOf;
  let fields = explicitGenerationGroupFields(job) || generationRetryGroupFields(job);
  while (parentId) {
    if (visited.has(parentId)) return undefined;
    visited.add(parentId);
    const parent = jobsById.get(parentId);
    if (!parent) break;
    ancestorIds.push(parent.id);
    fields ??= explicitGenerationGroupFields(parent) || generationRetryGroupFields(parent);
    const nextRetryOf = parent.metadata?.retry_of_generation_job_id;
    parentId = typeof nextRetryOf === 'string' ? nextRetryOf : undefined;
  }
  return fields ? { fields, ancestorIds } : undefined;
}

export function mapGenerationRetryJob(job: GenerationJobRecord): GenerationJobRecord {
  const fields = generationRetryGroupFields(job);
  return fields ? { ...job, ...fields } : job;
}
