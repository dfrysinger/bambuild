// Shared UI utilities for BamBuild web modules (zero-build ES module).

export function escHtml(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

export function safeCssColor(val, fallback = '#888888') {
  const s = String(val ?? '').trim();
  if (/^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$/.test(s)) return s;
  if (/^linear-gradient\(135deg,\s*#[0-9a-fA-F]{3,8},\s*#[0-9a-fA-F]{3,8}\)$/.test(s)) return s;
  return fallback;
}

export function safeClassToken(val) {
  return String(val ?? '').replace(/[^a-zA-Z0-9_-]/g, '');
}

export function fmtDuration(sec, { empty = null, minMinutes = false } = {}) {
  if (sec == null || Number.isNaN(Number(sec))) {
    return empty !== null ? empty : '0s';
  }
  const num = Number(sec);
  if (empty !== null && num <= 0 && !minMinutes) {
    return empty;
  }
  const s = Math.max(0, Math.round(num));
  if (minMinutes) {
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    return h > 0 ? `${h}h ${m}m` : `${Math.max(1, m)}m`;
  }
  if (s < 60) return `${s}s`;
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  if (h > 0) return m > 0 ? `${h}h ${m}m` : `${h}h`;
  return r > 0 && m < 10 ? `${m}m ${r}s` : `${m}m`;
}

export function fmtBytes(bytes, { emptyZero = false, decimalKb = false } = {}) {
  const n = Math.max(0, Number(bytes) || 0);
  if (emptyZero && n === 0) return '';
  if (n >= 1048576) return `${(n / 1048576).toFixed(1)} MB`;
  if (n >= 1024) return decimalKb ? `${(n / 1024).toFixed(1)} KB` : `${Math.round(n / 1024)} KB`;
  return `${Math.round(n)} B`;
}

export function fmtRelTime(sec, nowMs = Date.now()) {
  if (!sec) return '';
  const diff = Math.max(0, Math.floor(nowMs / 1000) - Number(sec));
  if (diff < 60) return 'just now';
  if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
  if (diff < 86400 * 7) return `${Math.floor(diff / 86400)}d ago`;
  try {
    return new Date(Number(sec) * 1000).toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
  } catch (_) {
    return '';
  }
}

export function fmtDateTime(ts) {
  if (!ts) return '';
  const d = new Date(Number(ts) * 1000);
  return d.toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
}

export function acceptRevision(tracker, nextBootId, nextRev) {
  if (!tracker || typeof nextRev !== 'number' || !Number.isFinite(nextRev)) return true;
  const bootId = nextBootId ? String(nextBootId) : '';
  if (bootId && tracker.retiredBoots?.has(bootId)) {
    return false;
  }
  if (bootId && tracker.bootId && bootId !== tracker.bootId) {
    if (!(tracker.retiredBoots instanceof Set)) {
      Object.defineProperty(tracker, 'retiredBoots', {
        value: new Set(),
        enumerable: false,
        configurable: true,
        writable: true,
      });
    }
    tracker.retiredBoots.add(tracker.bootId);
    tracker.bootId = bootId;
    tracker.rev = nextRev;
    return true;
  }
  if (typeof tracker.rev === 'number' && Number.isFinite(tracker.rev) && nextRev < tracker.rev) {
    return false;
  }
  if (bootId) tracker.bootId = bootId;
  tracker.rev = nextRev;
  return true;
}

export function expandRigidObjectIds(ids, partsMeta) {
  const input = [];
  const seenInput = new Set();
  if (ids) {
    for (const id of ids) {
      if (id == null || id === '' || seenInput.has(id)) continue;
      seenInput.add(id);
      input.push(id);
    }
  }
  if (!input.length || !partsMeta) return input;

  const entries = [];
  if (partsMeta instanceof Map) {
    for (const [key, val] of partsMeta.entries()) {
      const m = val && typeof val === 'object' && val.meta ? val.meta : val;
      const id = m?.id ?? key;
      if (id != null && id !== '') entries.push([id, m?.object_id]);
    }
  } else if (typeof partsMeta[Symbol.iterator] === 'function') {
    for (const item of partsMeta) {
      if (!item || typeof item !== 'object') continue;
      const m = item.meta || item;
      if (m.id != null && m.id !== '') entries.push([m.id, m.object_id]);
    }
  } else if (typeof partsMeta === 'object') {
    for (const [key, val] of Object.entries(partsMeta)) {
      const m = val && typeof val === 'object' && val.meta ? val.meta : val;
      const id = m?.id ?? key;
      if (id != null && id !== '') entries.push([id, m?.object_id]);
    }
  }
  if (!entries.length) return input;

  const byId = new Map(entries);
  const selectedOids = new Set();
  for (const id of input) {
    const oid = byId.get(id);
    if (oid != null && String(oid) !== '') selectedOids.add(String(oid));
  }
  if (!selectedOids.size) return input;

  const out = [...input];
  const seen = new Set(input);
  for (const [id, oid] of entries) {
    if (oid != null && selectedOids.has(String(oid)) && !seen.has(id)) {
      seen.add(id);
      out.push(id);
    }
  }
  return out;
}

/**
 * SSOT Assembly Rigid-Group helpers shared across selection, drag, rotate, and context menus.
 */
export function assemblyObjKey(part) {
  if (!part || part.object_id == null || String(part.object_id) === '') return null;
  return `${part.object_id}:${part.instance_id ?? 0}`;
}

export function findAssemblyGroupForObject(oid, iid, assemblyGroups) {
  if (oid == null || !Array.isArray(assemblyGroups) || !assemblyGroups.length) return null;
  const sOid = String(oid);
  const nIid = Number(iid ?? 0);
  for (const g of assemblyGroups) {
    if (!g || !Array.isArray(g.members)) continue;
    for (const m of g.members) {
      if (String(m?.oid ?? m?.object_id ?? '') === sOid && Number(m?.iid ?? m?.instance_id ?? 0) === nIid) {
        return g;
      }
    }
  }
  return null;
}

export function expandAssemblySelectionIds(partIds, metaParts, assemblyGroups = [], { drilledObjKey = null } = {}) {
  const parts = Array.isArray(metaParts) ? metaParts : [];
  const byId = new Map();
  const byObjKey = new Map();
  for (const p of parts) {
    if (!p?.id) continue;
    byId.set(p.id, p);
    const k = assemblyObjKey(p);
    if (k) {
      let arr = byObjKey.get(k);
      if (!arr) { arr = []; byObjKey.set(k, arr); }
      arr.push(p.id);
    }
  }
  const wantObjKeys = new Set();
  const out = new Set();
  for (const sid of (partIds || [])) {
    if (!sid) continue;
    out.add(sid);
    const p = byId.get(sid);
    const k = assemblyObjKey(p);
    if (!k) continue;
    wantObjKeys.add(k);
    if (drilledObjKey !== k) {
      const grp = findAssemblyGroupForObject(p.object_id, p.instance_id ?? 0, assemblyGroups);
      if (grp) {
        for (const m of grp.members) {
          wantObjKeys.add(`${m.oid}:${Number(m.iid ?? 0)}`);
        }
      }
    }
  }
  for (const k of wantObjKeys) {
    for (const pid of (byObjKey.get(k) || [])) out.add(pid);
  }
  return [...out];
}

export function describeAssemblySelection(selectedIds, metaParts, assemblyGroups = []) {
  const parts = Array.isArray(metaParts) ? metaParts : [];
  const byId = new Map(parts.map((p) => [p.id, p]));
  const objKeys = [];
  const seenKeys = new Set();
  const members = [];
  for (const sid of (selectedIds || [])) {
    const p = byId.get(sid);
    const k = assemblyObjKey(p);
    if (!k || seenKeys.has(k)) continue;
    seenKeys.add(k);
    objKeys.push(k);
    members.push({ oid: String(p.object_id), iid: Number(p.instance_id ?? 0), name: p.name || sid });
  }
  let activeGroup = null;
  if (objKeys.length >= 2 && Array.isArray(assemblyGroups)) {
    for (const g of assemblyGroups) {
      if (!Array.isArray(g?.members) || g.members.length !== objKeys.length) continue;
      if (g.members.every((m) => seenKeys.has(`${m.oid}:${Number(m.iid ?? 0)}`))) {
        activeGroup = g;
        break;
      }
    }
  }
  return {
    objKeys,
    members,
    activeGroup,
    canGroup: objKeys.length >= 2 && !activeGroup,
    canUngroup: Boolean(activeGroup),
  };
}

export function translateCameraTargetRigid(camPos, target, nextTarget) {
  const nx = Number(nextTarget.x);
  const ny = Number(nextTarget.y);
  const nz = Number(nextTarget.z);
  const dx = nx - Number(target.x);
  const dy = ny - Number(target.y);
  const dz = nz - Number(target.z);
  return {
    pos: {
      x: Number(camPos.x) + dx,
      y: Number(camPos.y) + dy,
      z: Number(camPos.z) + dz,
    },
    target: {
      x: nx,
      y: ny,
      z: nz,
    },
  };
}

export function createModeCoordinator({ idle = 'idle', handlers = {} } = {}) {
  let active = idle;
  let transitioning = false;

  function setMode(nextMode, payload) {
    const target = nextMode || idle;
    if (transitioning) return active;
    if (target === active && payload === undefined) return active;
    transitioning = true;
    const prev = active;
    try {
      if (prev !== idle && prev !== target) {
        active = idle;
        handlers[prev]?.exit?.({ nextMode: target, prevMode: prev });
      }
      active = target;
      if (target !== idle) {
        handlers[target]?.enter?.(payload, { prevMode: prev });
      }
    } finally {
      transitioning = false;
    }
    return active;
  }

  function exitMode(expectedMode = null, opts = undefined) {
    if (expectedMode && active !== expectedMode) return active;
    if (active === idle || transitioning) return active;
    transitioning = true;
    const prev = active;
    try {
      active = idle;
      handlers[prev]?.exit?.({ nextMode: idle, prevMode: prev, ...(opts || {}) });
    } finally {
      transitioning = false;
    }
    return active;
  }

  return {
    getMode: () => active,
    isMode: (m) => active === m,
    isIdle: () => active === idle,
    setMode,
    exitMode,
    register(mode, handler) {
      handlers[mode] = handler;
    },
  };
}

export function showToast(msg, opts = 2400) {
  if (typeof document === 'undefined') return;
  const el = document.getElementById('toast');
  if (!el) return;
  const cfg = typeof opts === 'number' ? { ms: opts } : (opts || {});
  const hasAction = typeof cfg.onAction === 'function' || typeof cfg.onUndo === 'function';
  const actionFn = typeof cfg.onAction === 'function' ? cfg.onAction : cfg.onUndo;
  const actionLabel = cfg.actionLabel || cfg.undoLabel || 'Undo';
  const ms = cfg.ms ?? (hasAction ? 5200 : 2400);
  clearTimeout(el._toastTimer);
  el._toastTimer = null;
  if (hasAction) {
    el.innerHTML = '';
    const sp = document.createElement('span');
    sp.textContent = String(msg ?? '');
    const btn = document.createElement('button');
    btn.className = 'toast-undo-btn';
    btn.textContent = actionLabel;
    btn.onclick = () => {
      clearTimeout(el._toastTimer);
      el._toastTimer = null;
      el.classList.add('hidden');
      actionFn();
    };
    el.appendChild(sp);
    el.appendChild(btn);
  } else {
    el.textContent = String(msg ?? '');
  }
  el.classList.remove('hidden');
  el._toastTimer = setTimeout(() => {
    el._toastTimer = null;
    el.classList.add('hidden');
  }, ms);
}

/** Compact FNV-1a base36 hash of a print part's baked `buf_pose` for IndexedDB mesh cache keying. */
export function hashBufPose(bp) {
  if (!bp || typeof bp !== 'object') return '';
  const sc = Number(bp.scale ?? 1.0);
  const vals = [
    Number(bp.cx || 0),
    Number(bp.cy || 0),
    Number(bp.rot_z_deg || 0),
    sc,
    Number(bp.scale_x ?? sc),
    Number(bp.scale_y ?? sc),
    Number(bp.scale_z ?? sc),
  ];
  let h = 2166136261;
  for (let i = 0; i < vals.length; i += 1) {
    const s = String(Math.round(vals[i] * 10000));
    for (let k = 0; k < s.length; k += 1) {
      h = Math.imul(h ^ s.charCodeAt(k), 16777619);
    }
    h = Math.imul(h ^ 44, 16777619);
  }
  return (h >>> 0).toString(36);
}

/** Clean noisy Bambu slicer filenames (e.g. "Plate 1.gcode_Foo_Bar.gcode.3mf") for Recent Recordings & Print History titles. */
export function cleanRecordingTitle(rawName, fallback = 'Print') {
  const orig = String(rawName ?? '').trim();
  if (!orig) return String(fallback || 'Print');
  let s = orig;
  // Strip path prefixes if any
  const slashIdx = Math.max(s.lastIndexOf('/'), s.lastIndexOf('\\'));
  if (slashIdx >= 0) s = s.slice(slashIdx + 1);
  // Strip leading "Plate 1.gcode_" or "plate_2.gcode_" or "<prefix>.gcode_"
  s = s.replace(/^(?:plate[\s_-]*\d+|[^/\\]+?)\.gcode[_\s-]+/i, '');
  // Strip trailing ".gcode.3mf", ".3mf", ".gcode"
  s = s.replace(/(?:\.gcode)?\.(?:3mf|gcode)$/i, '');
  // Replace underscores with spaces only when the cleaned string has underscores and no regular spaces
  if (s.includes('_') && !s.includes(' ')) {
    s = s.replace(/_+/g, ' ');
  }
  s = s.replace(/\s+/g, ' ').trim();
  return s || orig;
}
