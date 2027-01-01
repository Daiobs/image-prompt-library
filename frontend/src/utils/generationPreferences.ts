import type { ApiProtocol } from '../types';
import { IMAGE25_QUALITIES, museRecipeDefaults, nativeRecipeDefaults, type CompatibleRecipe } from './compatibleRecipe';

const PREFIX = 'image-prompt-library:generation:v1:';
type Preset = CompatibleRecipe['service_preset'];
const preferenceKey = (profile: string, protocol: ApiProtocol = 'openai_compatible', preset?: Preset) =>
  PREFIX + profile + (protocol === 'openai_compatible' ? '' : ':' + protocol) + (preset === 'muse' ? ':muse' : '');
type StorageLike = Pick<Storage, 'getItem' | 'setItem'>;

function safeProviderOptions(protocol: ApiProtocol, options: CompatibleRecipe['provider_options']) {
  const allowed = protocol === 'gemini_native' ? ['aspect_ratio', 'resolution'] : ['watermark'];
  return Object.fromEntries(Object.entries(options ?? {}).filter(([key, value]) =>
    allowed.includes(key) && (typeof value === 'string' || typeof value === 'boolean' || Number.isFinite(value))));
}

/** Ordinary image choices only. Historical transport stays on the restored draft. */
export function normalizeGenerationPreference(value: unknown, defaultModel = '', protocol: ApiProtocol = 'openai_compatible', preset?: Preset): CompatibleRecipe {
  const saved = value && typeof value === 'object' && !Array.isArray(value) ? value as Partial<CompatibleRecipe> : {};
  const model = typeof saved.model === 'string' && saved.model.trim() ? saved.model : defaultModel;
  if (preset === 'muse') {
    const recipe = museRecipeDefaults(model);
    if (typeof saved.requested_aspect_ratio === 'string') recipe.requested_aspect_ratio = saved.requested_aspect_ratio;
    return recipe;
  }
  const recipe = nativeRecipeDefaults(protocol, model);
  const { quality, size, size_mode, background, output_format, moderation, output_compression } = saved;
  const native = protocol !== 'openai_compatible';
  if (native) recipe.provider_options = safeProviderOptions(protocol, saved.provider_options);
  if (quality && IMAGE25_QUALITIES.includes(quality)) recipe.quality = quality;
  if (typeof size === 'string' && (/^[1-9]\d*x[1-9]\d*$/.test(size) || native && ['1K', '1.5K', '2K', '3K', '4K'].includes(size))) recipe.size = size;
  if (size_mode === 'auto4k') recipe.size_mode = size_mode;
  if (background === 'opaque' || background === 'transparent') recipe.background = background;
  if (output_format && ['png', 'jpeg', 'webp'].includes(output_format)) recipe.output_format = output_format;
  if (moderation === 'auto' || moderation === 'low') recipe.moderation = moderation;
  if (output_compression !== undefined && Number.isInteger(output_compression) && output_compression >= 0 && output_compression <= 100) recipe.output_compression = output_compression;
  return recipe;
}
export function readGenerationPreference(storage: StorageLike, profile: string, model = '', protocol?: ApiProtocol, preset?: Preset): CompatibleRecipe {
  let value: unknown;
  try {
    const raw = storage.getItem(preferenceKey(profile, protocol, preset));
    if (raw) value = JSON.parse(raw);
  } catch { /* Unavailable or damaged browser storage uses profile defaults. */ }
  return normalizeGenerationPreference(value, model, protocol, preset);
}
export function writeGenerationPreference(storage: StorageLike, profile: string, recipe: CompatibleRecipe): void {
  try {
    // Explicit allowlist: never persist credentials, prompts, images, provider URLs,
    // or a historical card's transport overrides as defaults for future requests.
    const { model, quality, size, background, output_format, output_compression, moderation, size_mode, protocol, provider_options,service_preset,requested_aspect_ratio } = recipe;
    const safeOptions = protocol && protocol !== 'openai_compatible' ? safeProviderOptions(protocol, provider_options) : undefined;
    storage.setItem(preferenceKey(profile,protocol,service_preset), JSON.stringify({ service_preset,requested_aspect_ratio,model, quality, size, background, output_format, output_compression, moderation, size_mode, ...(safeOptions?{protocol,provider_options:safeOptions}:{}) }));
    storage.setItem(PREFIX + 'selected-profile', profile);
  } catch { /* Storage may be unavailable or full; generation still works. */ }
}
/** A saved profile model changes no other choices and never selects that profile. */
export function updateRememberedModel(storage: StorageLike, profile: string, model: string, protocol?: ApiProtocol, preset?: Preset): boolean {
  try {
    storage.setItem(preferenceKey(profile,protocol,preset), JSON.stringify({ ...readGenerationPreference(storage, profile, '', protocol,preset), model }));
    return true;
  } catch { return false; }
}
export function lastGenerationProfile(storage: StorageLike): string | null {
  try { return storage.getItem(PREFIX + 'selected-profile'); } catch { return null; }
}

/** Reset only this profile's recipe. Keep the selected profile, drafts and other APIs. */
export function resetGenerationPreference(storage: Pick<Storage, 'removeItem'>, profile: string, protocol?: ApiProtocol, preset?: Preset): boolean {
  try { storage.removeItem(preferenceKey(profile,protocol,preset)); return true; } catch { return false; }
}
