export type RecipeInput = {
  id: string; name: string; source: 'uploaded' | 'generated_result' | 'library';
  previewUrl: string; dataUrl?: string; resultPath?: string; imageId?: string;
  sourceItemId?: string; role?: string; missing?: boolean; editParentId?: string;
  recipeSource?: { jobId: string; inputIndex: number; sha256?: string };
};

/** Keep missing inputs as ordered slots: a partial recipe must never become text-to-image. */
export function recipeInputs(job: { id?: string; mode?: string; parameters?: Record<string, unknown> }, mediaUrl: (path: string) => string): RecipeInput[] {
  const inputs = Array.isArray(job.parameters?.input_images) ? job.parameters.input_images : [];
  const restored = inputs.map((raw, index): RecipeInput => {
    const input = raw && typeof raw === 'object' ? raw as Record<string, unknown> : {};
    const path = typeof input.result_path === 'string' ? input.result_path : undefined;
    const data = typeof input.data_url === 'string' ? input.data_url : undefined;
    return {
      id: typeof input.id === 'string' ? input.id : `job-${job.id}-${index}`,
      name: typeof input.name === 'string' ? input.name : `Reference ${index + 1}`,
      recipeSource: job.id ? {
        jobId: job.id, inputIndex: index,
        sha256: typeof input.frozen_sha256 === 'string' ? input.frozen_sha256 : undefined,
      } : undefined,
      source: input.source === 'library' ? 'library' : input.source === 'generated_result' ? 'generated_result' : 'uploaded',
      resultPath: path, dataUrl: data,
      imageId: typeof input.image_id === 'string' ? input.image_id : undefined,
      sourceItemId: typeof input.source_item_id === 'string' ? input.source_item_id : undefined,
      role: typeof input.role === 'string' ? input.role : undefined,
      previewUrl: path ? mediaUrl(path) : data || '',
    };
  });
  return restored.length || !['image_edit', 'text_reference_to_image'].includes(job.mode || '') ? restored : [{ id: `missing-${job.id}`, name: 'Reference 1', source: 'uploaded', previewUrl: '', missing: true }];
}

export async function restoreRecipeInputs(inputs: RecipeInput[], read: (input: RecipeInput) => Promise<string>): Promise<RecipeInput[]> {
  return Promise.all(inputs.map(async input => {
    if (input.missing) return input;
    try {
      const dataUrl = await read(input);
      if (!dataUrl) throw new Error('Missing input');
      // A Gallery pick is still a pick after a draft reload. The decoded bytes
      // are a preview only. The server will freeze and validate the selected ID.
      if (!input.recipeSource && !input.editParentId &&
          ((input.source === 'library' && input.imageId) || (input.source === 'generated_result' && input.resultPath))) {
        return { ...input, dataUrl: undefined, previewUrl: dataUrl, missing: false };
      }
      // A historical recipe owns a frozen copy. Check it before previewing,
      // then let the server authenticate these bytes using the job and slot.
      const expected = input.recipeSource?.sha256;
      if (expected !== undefined) {
        const raw = atob(dataUrl.slice(dataUrl.indexOf(',') + 1));
        const bytes = new Uint8Array(raw.length);
        for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
        const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', bytes));
        if (Array.from(digest, byte => byte.toString(16).padStart(2, '0')).join('') !== expected.toLowerCase()) {
          throw new Error('Frozen reference changed');
        }
      }
      return { ...input, source: 'uploaded' as const, dataUrl, previewUrl: dataUrl, resultPath: undefined, imageId: undefined, missing: false };
    } catch {
      return { ...input, dataUrl: undefined, missing: true };
    }
  }));
}

export function recipeInputPayload(input: RecipeInput) {
  return {
    id: input.id, name: input.name, source: input.source, role: input.role,
    data_url: input.source === 'uploaded' ? input.dataUrl : undefined,
    result_path: input.resultPath, image_id: input.imageId, source_item_id: input.sourceItemId,
    ...(input.editParentId ? {edit_parent_id: input.editParentId} : {}),
    ...(input.recipeSource ? {
      recipe_job_id: input.recipeSource.jobId, recipe_input_index: input.recipeSource.inputIndex,
    } : {}),
  };
}

export function fillRecipeInputs(current: RecipeInput[], added: RecipeInput[], limit: number): RecipeInput[] {
  const remaining = [...added];
  const next = current.map(input => input.missing && remaining.length ? remaining.shift()! : input);
  return [...next, ...remaining].slice(0, limit);
}
