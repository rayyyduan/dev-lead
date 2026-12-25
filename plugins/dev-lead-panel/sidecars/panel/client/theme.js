/**
 * Frontend Theme & Scope Storage Helpers — Pure state persistence & resolution.
 * Zero DOM dependencies; directly unit-testable in Node.
 */

export const THEME_PREFERENCES = ['system', 'dark', 'light'];

const THEME_STORAGE_KEY = 'devLeadPanel.themePreference.v1';

export function normalizeThemePreference(value) {
  const v = String(value ?? '').trim().toLowerCase();
  if (v === 'dark' || v === 'light' || v === 'system') return v;
  if (v === 'auto') return 'system';
  return 'system';
}

export function parseThemeQueryParam(search) {
  if (!search) return null;
  try {
    const raw = String(search);
    const params = new URLSearchParams(raw.startsWith('?') ? raw : `?${raw}`);
    if (!params.has('theme')) return null;
    const v = String(params.get('theme') ?? '').trim().toLowerCase();
    if (v === 'dark' || v === 'light') return v;
    if (v === 'system' || v === 'auto') return 'system';
  } catch {
    // Ignore malformed search strings.
  }
  return null;
}

export function cycleThemePreference(current) {
  const normalized = normalizeThemePreference(current);
  const idx = THEME_PREFERENCES.indexOf(normalized);
  return THEME_PREFERENCES[(idx + 1) % THEME_PREFERENCES.length];
}

export function formatThemePreferenceLabel(pref) {
  switch (normalizeThemePreference(pref)) {
    case 'dark': return '深色';
    case 'light': return '浅色';
    default: return '跟随系统';
  }
}

export function createThemeStorage({ isInHost = false, localStorageRef = null } = {}) {
  const storage = !isInHost ? localStorageRef : null;
  return {
    key: THEME_STORAGE_KEY,
    load() {
      if (!storage) return 'system';
      try {
        const raw = storage.getItem(THEME_STORAGE_KEY);
        return raw ? normalizeThemePreference(raw) : 'system';
      } catch {
        return 'system';
      }
    },
    save(pref) {
      if (!storage) return;
      try {
        storage.setItem(THEME_STORAGE_KEY, normalizeThemePreference(pref));
      } catch {
        // Ignore storage errors inside restricted contexts.
      }
    },
  };
}

export function resolveEffectiveTheme({
  isInHost = false,
  hostBgLuminance = null,
  queryTheme = null,
  storedPreference = 'system',
  systemPrefersLight = false,
} = {}) {
  const hasHostLum = typeof hostBgLuminance === 'number' && Number.isFinite(hostBgLuminance);
  // Inside Antigravity host iframe: 100% follow host theme, ignoring standalone overrides.
  if (isInHost) {
    if (hasHostLum) return hostBgLuminance < 0.5 ? 'dark' : 'light';
    return systemPrefersLight ? 'light' : 'dark';
  }

  // Standalone browser: ?theme= query param > stored localStorage preference > system.
  if (queryTheme === 'dark' || queryTheme === 'light') return queryTheme;
  if (queryTheme === 'system') return systemPrefersLight ? 'light' : 'dark';

  const pref = normalizeThemePreference(storedPreference);
  if (pref === 'dark' || pref === 'light') return pref;
  if (hasHostLum) return hostBgLuminance < 0.5 ? 'dark' : 'light';
  return systemPrefersLight ? 'light' : 'dark';
}

export function createScopeStorage({
  isInHost = false,
  conversationId = '',
  localStorageRef = null,
  sessionStorageRef = null,
} = {}) {
  // Isolate host sidebar per conversation in sessionStorage so standalone browser
  // scope choices never override "sidebar defaults to current instance".
  const storage = isInHost ? sessionStorageRef : localStorageRef;
  const key = isInHost
    ? `devLeadPanel.hostScope.v1:${conversationId || 'unbound'}`
    : 'devLeadPanel.standaloneScope.v1';

  return {
    key,
    load() {
      if (!storage) return null;
      try {
        const raw = storage.getItem(key);
        if (!raw) return null;
        const parsed = JSON.parse(raw);
        if (parsed && (parsed.scope === 'current' || parsed.scope === 'all' || parsed.scope === 'lead')) {
          return { scope: parsed.scope, selectedLead: String(parsed.selectedLead || '') };
        }
      } catch {
        // Ignore storage errors inside restricted webviews.
      }
      return null;
    },
    save({ scope, selectedLead }) {
      if (!storage) return;
      try {
        storage.setItem(key, JSON.stringify({ scope, selectedLead: selectedLead || '' }));
      } catch {
        // Ignore storage errors.
      }
    },
  };
}
