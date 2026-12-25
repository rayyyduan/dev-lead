/**
 * Frontend Theme Sync Controller — Bridges Antigravity host theme luminance/events
 * and standalone browser preference (?theme= > localStorage > system).
 */

import {
  createThemeStorage,
  cycleThemePreference,
  parseThemeQueryParam,
  resolveEffectiveTheme,
} from './store.js';

function readHostBgLuminance() {
  const hostBg = document.documentElement.style.getPropertyValue('--background').trim();
  if (!hostBg) return null;
  const probe = document.createElement('span');
  probe.style.cssText = 'position:absolute;visibility:hidden;color:var(--background)';
  document.documentElement.appendChild(probe);
  const computed = getComputedStyle(probe).color;
  probe.remove();
  const nums = (computed.match(/[\d.]+/g) || []).map(Number);
  if (nums.length < 3) return null;
  const scale = computed.startsWith('color(') ? 1 : 255;
  const [r, g, b] = nums.slice(0, 3).map((v) => v / scale);
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

export function createThemeSyncController({ isInHost, localStorageRef }) {
  const lightMedia = window.matchMedia('(prefers-color-scheme: light)');
  const themeStorage = createThemeStorage({ isInHost, localStorageRef });
  let storedThemePref = themeStorage.load();
  let activeQueryTheme = isInHost ? null : parseThemeQueryParam(window.location.search);

  function getThemePreference() {
    if (isInHost) return 'system';
    return activeQueryTheme || storedThemePref;
  }

  function syncTheme() {
    const effective = resolveEffectiveTheme({
      isInHost,
      hostBgLuminance: readHostBgLuminance(),
      queryTheme: activeQueryTheme,
      storedPreference: storedThemePref,
      systemPrefersLight: lightMedia.matches,
    });
    document.documentElement.dataset.theme = effective;
  }

  function cycleStandaloneTheme() {
    if (isInHost) return 'system';
    const next = cycleThemePreference(getThemePreference());
    activeQueryTheme = null;
    storedThemePref = next;
    themeStorage.save(next);
    try {
      const cleaned = new URL(window.location.href);
      if (cleaned.searchParams.has('theme')) {
        cleaned.searchParams.delete('theme');
        window.history.replaceState(null, '', `${cleaned.pathname}${cleaned.search}${cleaned.hash}`);
      }
    } catch {
      // Ignore restricted history APIs.
    }
    syncTheme();
    return next;
  }

  syncTheme();
  new MutationObserver(syncTheme).observe(document.documentElement, {
    attributes: true,
    attributeFilter: ['style'],
  });
  window.addEventListener('message', (event) => {
    if (event.data && event.data.type === 'theme-change') {
      queueMicrotask(syncTheme);
    }
  });
  if (typeof lightMedia.addEventListener === 'function') {
    lightMedia.addEventListener('change', syncTheme);
  }

  return { getThemePreference, syncTheme, cycleStandaloneTheme };
}
