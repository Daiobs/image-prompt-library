export interface LocalPreferences {
  enterSubmit: boolean;
  clearInputAfterSubmit: boolean;
  persistInputOnRestart: boolean;
  notifyOnCompletion: boolean;
}

export const LOCAL_PREFERENCES_DEFAULTS: LocalPreferences = {
  enterSubmit: false,
  clearInputAfterSubmit: false,
  persistInputOnRestart: false,
  notifyOnCompletion: false,
};
export const LOCAL_PREFERENCES_KEY = 'image-prompt-library.local-preferences.v1';

export function readLocalPreferences(options?: { requireDraftPreference: true }): LocalPreferences {
  try {
    const raw = localStorage.getItem(LOCAL_PREFERENCES_KEY);
    const value = JSON.parse(raw ?? '{}') as Record<string, unknown>;
    // UI defaults are safe for display. They cannot authorize a queued
    // draft write or deletion when the saved preference is unreadable.
    if (options?.requireDraftPreference && raw != null && typeof value?.persistInputOnRestart !== 'boolean') {
      throw Error('无法确认草稿保存设置。');
    }
    return Object.fromEntries(Object.entries(LOCAL_PREFERENCES_DEFAULTS).map(([key, fallback]) =>
      [key, typeof value?.[key] === 'boolean' ? value[key] : fallback])) as unknown as LocalPreferences;
  } catch (reason) {
    if (options?.requireDraftPreference) throw reason;
    return { ...LOCAL_PREFERENCES_DEFAULTS };
  }
}

export function saveLocalPreferences(value: LocalPreferences): boolean {
  try {
    const safe = Object.fromEntries(Object.entries(LOCAL_PREFERENCES_DEFAULTS).map(([key, fallback]) => {
      const item = value[key as keyof LocalPreferences];
      return [key, typeof item === 'boolean' ? item : fallback];
    }));
    localStorage.setItem(LOCAL_PREFERENCES_KEY, JSON.stringify(safe));
    if (typeof window !== 'undefined') window.dispatchEvent(new Event('ipl:local-preferences-changed'));
    return true;
  } catch { return false; }
}
