// Persistent UI Navigation State (URL hash for per-tab desktop isolation +
// localStorage fallback for iOS Safari / PWA reloads on bare '/').

export const UI_NAV_STORAGE_KEY = 'bambuild_ui_nav_v1';
export const UI_NAV_TAB_STORAGE_KEY = 'bambuild_ui_nav_tab_v1';
export const HISTORY_PREFS_STORAGE_KEY = 'bambuild_history_prefs_v1';

const VALID_SURFACES = new Set([
  'history',
  'history-slicer',
  'dashboard',
  'print',
  'printers',
  'mob-drawer',
]);

function safeDecode(seg) {
  try {
    return decodeURIComponent(seg);
  } catch (_) {
    return seg;
  }
}

export function encodeUiNavHash(nav) {
  if (!nav || typeof nav !== 'object' || !VALID_SURFACES.has(nav.surface)) return '';
  const enc = (v) => encodeURIComponent(String(v));
  if (nav.surface === 'history') {
    if (nav.printerId && nav.clipId) {
      return `#history/${enc(nav.printerId)}/${enc(nav.clipId)}`;
    }
    return '#history';
  }
  if (nav.surface === 'history-slicer') {
    if (nav.printerId && nav.clipId) {
      return `#history-slicer/${enc(nav.printerId)}/${enc(nav.clipId)}`;
    }
    return '#history';
  }
  if (nav.surface === 'dashboard') {
    return nav.printerId ? `#dashboard/${enc(nav.printerId)}` : '#dashboard';
  }
  if (nav.surface === 'print') return '#print';
  if (nav.surface === 'printers') return '#printers';
  // mob-drawer uses localStorage only (no URL hash noise)
  return '';
}

export function parseUiNavHash(hashStr) {
  const raw = String(hashStr || '').replace(/^#/, '').trim();
  if (!raw) return null;
  const parts = raw.split('/').filter(Boolean);
  if (!parts.length) return null;
  const head = parts[0].toLowerCase();
  if (head === 'history') {
    if (parts.length >= 3) {
      return {
        surface: 'history',
        printerId: safeDecode(parts[1]),
        clipId: safeDecode(parts[2]),
      };
    }
    return { surface: 'history', printerId: '', clipId: null };
  }
  if (head === 'history-slicer') {
    if (parts.length >= 3) {
      return {
        surface: 'history-slicer',
        printerId: safeDecode(parts[1]),
        clipId: safeDecode(parts[2]),
      };
    }
    return { surface: 'history', printerId: '', clipId: null };
  }
  if (head === 'dashboard') {
    return {
      surface: 'dashboard',
      printerId: parts.length >= 2 ? safeDecode(parts[1]) : '',
    };
  }
  if (head === 'print') return { surface: 'print' };
  if (head === 'printers') return { surface: 'printers' };
  return null;
}

function defaultStorage() {
  try {
    return typeof localStorage !== 'undefined' ? localStorage : null;
  } catch (_) {
    return null;
  }
}

function defaultSessionStorage() {
  try {
    return typeof sessionStorage !== 'undefined' ? sessionStorage : null;
  } catch (_) {
    return null;
  }
}

function defaultLocation() {
  try {
    return typeof window !== 'undefined' ? window.location : null;
  } catch (_) {
    return null;
  }
}

function defaultHistory() {
  try {
    return typeof window !== 'undefined' ? window.history : null;
  } catch (_) {
    return null;
  }
}

function sanitizeNav(nav) {
  if (!nav || typeof nav !== 'object' || !VALID_SURFACES.has(nav.surface)) return null;
  const out = { v: 1, surface: nav.surface };
  if (nav.surface === 'history' || nav.surface === 'history-slicer') {
    if (nav.printerId) out.printerId = String(nav.printerId);
    if (nav.clipId) out.clipId = String(nav.clipId);
    if (nav.filterPrinter) out.filterPrinter = String(nav.filterPrinter);
    if (nav.filterKind === 'print' || nav.filterKind === 'failure') out.filterKind = nav.filterKind;
    if (Number.isFinite(Number(nav.t)) && Number(nav.t) >= 0) out.t = Math.round(Number(nav.t) * 10) / 10;
    if (Number.isFinite(Number(nav.layerNum)) && Number(nav.layerNum) > 0) out.layerNum = Math.round(Number(nav.layerNum));
  } else if (nav.surface === 'dashboard') {
    if (nav.printerId) out.printerId = String(nav.printerId);
    if (nav.heroMode === 'camera' || nav.heroMode === '3d_sliced' || nav.heroMode === '3d_model') {
      out.heroMode = nav.heroMode;
    }
    if (typeof nav.maintOpen === 'boolean') out.maintOpen = nav.maintOpen;
  } else if (nav.surface === 'printers') {
    out.mode = nav.mode === 'select' ? 'select' : 'dashboard';
  } else if (nav.surface === 'mob-drawer') {
    if (nav.drawer !== 'left' && nav.drawer !== 'right') return null;
    out.drawer = nav.drawer;
  }
  return out;
}

function replaceUrlHash(hash, locationObj, historyObj) {
  if (!locationObj || !historyObj || typeof historyObj.replaceState !== 'function') return;
  try {
    const base = `${locationObj.pathname || '/'}${locationObj.search || ''}`;
    const target = hash ? `${base}${hash}` : base;
    if (`${base}${locationObj.hash || ''}` !== target) {
      historyObj.replaceState(null, '', target);
    }
  } catch (_) {}
}

export function saveUiNavState(nav, {
  storage = defaultStorage(),
  tabStorage = defaultSessionStorage(),
  locationObj = defaultLocation(),
  historyObj = defaultHistory(),
} = {}) {
  const clean = sanitizeNav(nav);
  if (!clean) {
    clearUiNavState({ storage, tabStorage, locationObj, historyObj });
    return null;
  }
  const serialized = JSON.stringify(clean);
  if (tabStorage) {
    try {
      tabStorage.setItem(UI_NAV_TAB_STORAGE_KEY, serialized);
    } catch (_) {}
  }
  if (storage) {
    try {
      storage.setItem(UI_NAV_STORAGE_KEY, serialized);
    } catch (_) {}
  }
  replaceUrlHash(encodeUiNavHash(clean), locationObj, historyObj);
  return clean;
}

export function clearUiNavState({
  storage = defaultStorage(),
  tabStorage = defaultSessionStorage(),
  locationObj = defaultLocation(),
  historyObj = defaultHistory(),
} = {}) {
  if (tabStorage) {
    try {
      tabStorage.removeItem(UI_NAV_TAB_STORAGE_KEY);
    } catch (_) {}
  }
  if (storage) {
    try {
      storage.removeItem(UI_NAV_STORAGE_KEY);
    } catch (_) {}
  }
  replaceUrlHash('', locationObj, historyObj);
}

function readStoredSnapshot(store, key) {
  if (!store) return null;
  try {
    const raw = store.getItem(key);
    return raw ? sanitizeNav(JSON.parse(raw)) : null;
  } catch (_) {
    return null;
  }
}

export function loadUiNavState({
  storage = defaultStorage(),
  tabStorage = defaultSessionStorage(),
  locationObj = defaultLocation(),
} = {}) {
  const tabStored = readStoredSnapshot(tabStorage, UI_NAV_TAB_STORAGE_KEY);
  const sharedStored = readStoredSnapshot(storage, UI_NAV_STORAGE_KEY);
  const fromHash = locationObj ? parseUiNavHash(locationObj.hash) : null;
  if (fromHash) {
    // Explicit hash URL: merge saved fields ONLY from this tab's sessionStorage so fresh deep links stay isolated
    if (tabStored && tabStored.surface === fromHash.surface) {
      const sameTarget = (
        (fromHash.surface === 'history' || fromHash.surface === 'history-slicer')
          ? ((tabStored.printerId || '') === (fromHash.printerId || '') && (tabStored.clipId || null) === (fromHash.clipId || null))
          : (fromHash.surface === 'dashboard'
            ? ((tabStored.printerId || '') === (fromHash.printerId || ''))
            : true)
      );
      if (sameTarget) return { ...tabStored, ...fromHash };
    }
    return fromHash;
  }
  return tabStored || sharedStored;
}

export function readHistoryPrefs(storage = defaultStorage()) {
  const defaults = { layout: 'split', pinnedTooltip: false, hiddenSeries: [] };
  if (!storage) return defaults;
  try {
    const raw = storage.getItem(HISTORY_PREFS_STORAGE_KEY);
    if (!raw) return defaults;
    const obj = JSON.parse(raw);
    if (!obj || typeof obj !== 'object') return defaults;
    return {
      layout: obj.layout === 'stack' ? 'stack' : 'split',
      pinnedTooltip: Boolean(obj.pinnedTooltip),
      hiddenSeries: Array.isArray(obj.hiddenSeries) ? obj.hiddenSeries.map(String).slice(0, 12) : [],
    };
  } catch (_) {
    return defaults;
  }
}

export function writeHistoryPrefs(prefs, storage = defaultStorage()) {
  if (!storage || !prefs || typeof prefs !== 'object') return;
  try {
    storage.setItem(HISTORY_PREFS_STORAGE_KEY, JSON.stringify({
      layout: prefs.layout === 'stack' ? 'stack' : 'split',
      pinnedTooltip: Boolean(prefs.pinnedTooltip),
      hiddenSeries: Array.isArray(prefs.hiddenSeries) ? prefs.hiddenSeries.map(String).slice(0, 12) : [],
    }));
  } catch (_) {}
}
