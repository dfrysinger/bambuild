// Schema-Driven Slicer Settings Inspector Controller
// Hierarchy: Universal Search -> Base Process Preset -> Scope (Project/Plate/Part) + Mod/Adv -> Category Tabs.
// Features anchor-preserving scroll restoration, global cross-scope Modified audit view,
// and Cancel (revert only unsliced session edits while preserving existing .3mf overrides).

import { escHtml } from './shared/utils.js';
import {
  bindFieldControlEvents,
  evalDependsOn,
  isFullWidthWidget,
  preserveListShape,
  renderFieldControlHtml,
} from './settings_widgets.js';

function cloneVal(v) {
  if (Array.isArray(v)) return v.map((x) => String(x));
  return v == null ? null : String(v);
}

function sameVal(a, b) {
  if (Array.isArray(a) && Array.isArray(b)) {
    if (a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) {
      if (String(a[i]) !== String(b[i])) return false;
    }
    return true;
  }
  if (Array.isArray(a) && !Array.isArray(b)) {
    return a.length > 0 && a.every((x) => String(x) === String(b ?? ''));
  }
  if (!Array.isArray(a) && Array.isArray(b)) {
    return b.length > 0 && b.every((x) => String(x) === String(a ?? ''));
  }
  return String(a ?? '') === String(b ?? '');
}

function makeRowId(target, key) {
  return `${target.scope}|${target.plate_num ?? ''}|${target.object_id ?? ''}|${target.part_id ?? ''}|${key}`;
}

function formatPlateHeading(plateNum, name) {
  const clean = String(name || '').trim();
  if (!clean || /^plate\s*\d+$/i.test(clean)) return `Plate ${plateNum}`;
  return `Plate ${plateNum} · ${clean}`;
}

export function computeSettingsProjectSig(st) {
  if (!st) return '';
  const pr = st.selected_printer_id || '';
  const eng = st.slicer_engine || '';
  let base = '';
  if (st.assembly_project_id) {
    base = `proj:${st.assembly_project_id}`;
  } else {
    const firstPlate = Array.isArray(st.plates) && st.plates.length ? st.plates[0] : null;
    if (firstPlate?.file) base = `file:${firstPlate.file}`;
    else if (st.project_name) base = `name:${st.project_name}`;
    else if (st.active_plate_id) base = `pl:${st.active_plate_id}`;
  }
  return base ? `${base}|pr:${pr}|eng:${eng}` : '';
}

export function createSerializedWriteQueue(executeFn, { mergeMeta = null } = {}) {
  const pending = [];
  let running = false;

  async function drain() {
    if (running) return;
    running = true;
    try {
      while (pending.length > 0) {
        const item = pending.shift();
        try {
          const res = item.exclusive ? await item.exclusive() : await executeFn(item);
          for (const r of item.resolvers) r.resolve(res);
        } catch (err) {
          for (const r of item.resolvers) r.reject(err);
        }
      }
    } finally {
      running = false;
    }
  }

  function enqueue(targetKey, patch, meta = {}) {
    return new Promise((resolve, reject) => {
      if (running && targetKey != null) {
        let lastExclIdx = -1;
        for (let i = pending.length - 1; i >= 0; i -= 1) {
          if (pending[i].exclusive) {
            lastExclIdx = i;
            break;
          }
        }
        let existing = null;
        for (let i = lastExclIdx + 1; i < pending.length; i += 1) {
          if (!pending[i].exclusive && pending[i].targetKey === targetKey) {
            existing = pending[i];
            break;
          }
        }
        if (existing) {
          existing.patch = { ...existing.patch, ...patch };
          existing.meta = mergeMeta ? mergeMeta(existing.meta, meta) : { ...existing.meta, ...meta };
          existing.resolvers.push({ resolve, reject });
          return;
        }
      }
      pending.push({
        targetKey,
        patch: { ...patch },
        meta,
        exclusive: null,
        resolvers: [{ resolve, reject }],
      });
      drain();
    });
  }

  function runExclusive(fn) {
    return new Promise((resolve, reject) => {
      pending.push({
        targetKey: null,
        patch: null,
        meta: null,
        exclusive: fn,
        resolvers: [{ resolve, reject }],
      });
      drain();
    });
  }

  return {
    enqueue,
    runExclusive,
    hasPending: () => pending.length > 0,
    hasPendingPatch: () => pending.length > 0 && !pending[0].exclusive,
    pendingCount: () => pending.length,
    isBusy: () => running || pending.length > 0,
  };
}

export function createSettingsUI({
  $,
  getState,
  getSelectedPartInfo,
  apiGet,
  apiPost,
  toast,
  onStartSlice,
  onStateUpdated,
  onFocusObject,
  onSelectPlate,
}) {
  let schema = null;
  let schemaKey = '';
  let slicerState = null;
  let scope = 'project'; // 'project' | 'plate' | 'object'
  let activeTab = 'essentials';
  let searchQuery = '';
  let showAdvanced = false;
  let showDeveloper = false;
  let modifiedOnly = false;
  let visible = false;
  let loading = false;
  let codeModalField = null;
  let codeModalTarget = null;
  let codeModalRowId = null;
  const expandedHelpRows = new Set(); // rowIds with open help accordion
  let pendingJumpRowId = null;
  let pendingJumpKey = null;

  // Session-level change tracking since last slice (for Cancel / Revert)
  let sessionProjectSig = '';
  const sessionEdits = new Map(); // rowId -> { target, key, wasModified, origValue }
  let sessionPresetBackup = null; // { presetId, projectSnapshot, projectModified }
  const revertedRows = new Map(); // rowId -> { target, key, prevValue, sectionTitle, focusOid, showInRegular, showInMod, reason }
  const lastSlicedByPlate = new Map(); // plateId -> boolean
  let awaitingSliceComplete = false;
  let suppressWorkspaceRefresh = false;
  let refreshSeq = 0;
  let inFlightCommits = 0;
  let lastHandledStateRev = -1;
  let lastHandledBootId = null;
  let lastHandledSig = '';
  let lastHandledPlateId = null;
  let pendingExternalForceSchema = false;
  let pendingExternalRefresh = false;
  let searchTimer = null;
  const batchPreModInfo = new Map(); // rowId -> { target, key, info }
  const pendingCancelOrigins = new Map(); // rowId -> pre-Cancel baseline while Cancel is queued/in-flight

  const fieldByKey = new Map();
  const tabLabelById = new Map();

  function activePlateId() {
    return getState()?.active_plate_id || null;
  }

  function activePrinterId() {
    return getState()?.selected_printer_id || null;
  }

  function selectedObj() {
    return getSelectedPartInfo?.() || null;
  }

  function computeProjectSig() {
    return computeSettingsProjectSig(getState());
  }

  function recordHandledStateRev(st) {
    if (!st) return;
    const rev = st.state_rev;
    if (typeof rev !== 'number' || !Number.isFinite(rev)) return;
    const bootId = st.server_boot_id ? String(st.server_boot_id) : null;
    if (bootId && lastHandledBootId && bootId !== lastHandledBootId) {
      lastHandledStateRev = rev;
    } else if (rev > lastHandledStateRev) {
      lastHandledStateRev = rev;
    }
    if (bootId) lastHandledBootId = bootId;
    lastHandledSig = computeSettingsProjectSig(st);
    lastHandledPlateId = st.active_plate_id || null;
  }

  function isDuplicateStateEcho(st) {
    if (!st) return false;
    const rev = st.state_rev;
    if (typeof rev !== 'number' || !Number.isFinite(rev) || lastHandledStateRev < 0) return false;
    const bootId = st.server_boot_id ? String(st.server_boot_id) : null;
    if (bootId && lastHandledBootId && bootId !== lastHandledBootId) return false;
    if (computeSettingsProjectSig(st) !== lastHandledSig) return false;
    if ((st.active_plate_id || null) !== lastHandledPlateId) return false;
    return rev <= lastHandledStateRev;
  }

  function syncSessionLifecycle() {
    const sig = computeProjectSig();
    if (sig && sessionProjectSig && sig !== sessionProjectSig) {
      sessionEdits.clear();
      sessionPresetBackup = null;
      revertedRows.clear();
      lastSlicedByPlate.clear();
      awaitingSliceComplete = false;
    }
    if (sig) sessionProjectSig = sig;

    const plId = activePlateId();
    if (plId && slicerState) {
      const nowSliced = Boolean(slicerState.sliced);
      const prevSliced = lastSlicedByPlate.get(plId);
      if (nowSliced && (prevSliced === false || awaitingSliceComplete)) {
        sessionEdits.clear();
        sessionPresetBackup = null;
        revertedRows.clear();
        awaitingSliceComplete = false;
      }
      lastSlicedByPlate.set(plId, nowSliced);
    }
  }

  function pendingCancelCount() {
    return sessionEdits.size + (sessionPresetBackup ? 1 : 0);
  }

  function defaultTargetForScope(targetScope = scope) {
    const sel = selectedObj();
    if (targetScope === 'object') {
      return {
        scope: 'object',
        plate_num: slicerState?.plate_num ?? null,
        object_id: sel?.object_id != null ? String(sel.object_id) : null,
        part_id: null,
      };
    }
    if (targetScope === 'plate') {
      return {
        scope: 'plate',
        plate_num: slicerState?.plate_num ?? null,
        object_id: null,
        part_id: null,
      };
    }
    return { scope: 'project', plate_num: null, object_id: null, part_id: null };
  }

  function findChildEntry(key, target) {
    const list = slicerState?.child_overrides?.[key];
    if (!Array.isArray(list)) return null;
    return list.find((c) => {
      if (c.scope !== target.scope) return false;
      if (target.scope === 'plate') return Number(c.plate_num) === Number(target.plate_num);
      if (target.scope === 'object') return String(c.object_id) === String(target.object_id);
      if (target.scope === 'part') {
        return String(c.object_id) === String(target.object_id)
          && String(c.part_id) === String(target.part_id);
      }
      return false;
    }) || null;
  }

  function getValueForTarget(key, target) {
    const ss = slicerState;
    if (!ss) return '';
    const sc = target?.scope || scope;
    if (sc === 'part') {
      const entry = findChildEntry(key, target);
      if (entry) return entry.value;
      if (ss.object_id != null && String(ss.object_id) === String(target.object_id) && ss.object && key in ss.object) {
        return ss.object[key];
      }
      if (ss.plate && key in ss.plate) return ss.plate[key];
      if (ss.project && key in ss.project) return ss.project[key];
      return ss.preset_defaults?.[key] ?? '';
    }
    if (sc === 'object') {
      if (ss.object_id != null && String(ss.object_id) === String(target.object_id) && ss.object && key in ss.object) {
        return ss.object[key];
      }
      const entry = findChildEntry(key, target);
      if (entry) return entry.value;
      if (ss.plate && key in ss.plate) return ss.plate[key];
      if (ss.project && key in ss.project) return ss.project[key];
      return ss.preset_defaults?.[key] ?? '';
    }
    if (sc === 'plate') {
      if (target.plate_num == null || Number(target.plate_num) === Number(ss.plate_num)) {
        if (ss.plate && key in ss.plate) return ss.plate[key];
      } else {
        const entry = findChildEntry(key, target);
        if (entry) return entry.value;
      }
      if (ss.project && key in ss.project) return ss.project[key];
      return ss.preset_defaults?.[key] ?? '';
    }
    if (ss.project && key in ss.project) return ss.project[key];
    return ss.preset_defaults?.[key] ?? '';
  }

  function isModifiedForTarget(key, target) {
    const ss = slicerState;
    if (!ss) return false;
    const sc = target?.scope || scope;
    if (sc === 'project') {
      return Array.isArray(ss.project_modified) && ss.project_modified.includes(key);
    }
    if (sc === 'plate') {
      if (target.plate_num == null || Number(target.plate_num) === Number(ss.plate_num)) {
        return Boolean(ss.plate && key in ss.plate);
      }
      return Boolean(findChildEntry(key, target));
    }
    if (sc === 'object') {
      if (ss.object_id != null && String(ss.object_id) === String(target.object_id)) {
        return Boolean(ss.object && key in ss.object);
      }
      return Boolean(findChildEntry(key, target));
    }
    if (sc === 'part') {
      return Boolean(findChildEntry(key, target));
    }
    return false;
  }

  function inheritedSourceLabel(key, target) {
    const ss = slicerState;
    if (!ss || isModifiedForTarget(key, target)) return '';
    const sc = target?.scope || scope;
    if (sc === 'object' || sc === 'part') {
      if (ss.plate && key in ss.plate) return 'from Plate';
      if (Array.isArray(ss.project_modified) && ss.project_modified.includes(key)) return 'from Project';
      return 'Preset';
    }
    if (sc === 'plate') {
      if (Array.isArray(ss.project_modified) && ss.project_modified.includes(key)) return 'from Project';
      return 'Preset';
    }
    return '';
  }

  function scopeFields(targetScope = scope) {
    if (!schema?.fields) return [];
    const want = targetScope === 'object' ? 'object' : targetScope;
    return schema.fields.filter((f) => Array.isArray(f.scopes) && f.scopes.includes(want));
  }

  function countModifiedForScope(targetScope = scope) {
    const target = defaultTargetForScope(targetScope);
    if (targetScope === 'object' && target.object_id == null) return 0;
    let n = 0;
    for (const f of scopeFields(targetScope)) {
      if (isModifiedForTarget(f.key, target)) n += 1;
    }
    return n;
  }

  function matchesSearch(f, q) {
    if (!q) return true;
    const hay = [
      f.label || '',
      f.key || '',
      f.group || '',
      f.tab || '',
      tabLabelById.get(f.tab) || '',
      ...(Array.isArray(f.aliases) ? f.aliases : []),
    ].join(' ').toLowerCase();
    return q.split(/\s+/).every((tok) => hay.includes(tok));
  }

  function inferSectionMeta(target, key) {
    if (target.scope === 'project') {
      return { title: 'Project', focusOid: null };
    }
    if (target.scope === 'plate') {
      const pn = Number(target.plate_num ?? slicerState?.plate_num ?? 1);
      const child = findChildEntry(key, target);
      const stPlate = (getState()?.plates || []).find((p) => Number(p.plate_num) === pn);
      const name = child?.name || stPlate?.name || (pn === Number(slicerState?.plate_num) ? slicerState?.plate_name : '') || `Plate ${pn}`;
      return { title: formatPlateHeading(pn, name), focusOid: null };
    }
    const child = findChildEntry(key, target);
    const sel = selectedObj();
    const rawName = child?.name || (sel && String(sel.object_id) === String(target.object_id) ? sel.name : '') || `Object ${target.object_id}`;
    return {
      title: target.scope === 'part' ? `Sub-part · ${rawName}` : `Part · ${rawName}`,
      focusOid: target.object_id || null,
    };
  }

  // Build unified cross-scope Modified sections across Project + all Plates + all Objects/Parts
  function buildGlobalModifiedSections(q = '', { includePlaceholders = false } = {}) {
    if (!schema?.fields || !slicerState) return [];
    const sections = [];
    const schemaIdx = new Map();
    schema.fields.forEach((f, idx) => schemaIdx.set(f.key, idx));

    // 1. Project section (preserving schema field order, keeping reverted placeholders in slot)
    const projTarget = { scope: 'project', plate_num: null, object_id: null, part_id: null };
    const projItems = [];
    const projActiveKeys = [];
    for (const f of schema.fields) {
      if (!Array.isArray(f.scopes) || !f.scopes.includes('project')) continue;
      if (q && !matchesSearch(f, q)) continue;
      const rId = makeRowId(projTarget, f.key);
      if (isModifiedForTarget(f.key, projTarget)) {
        projItems.push({ field: f, reverted: null });
        projActiveKeys.push(f.key);
      } else if (includePlaceholders) {
        const rev = revertedRows.get(rId);
        if (rev?.showInMod) {
          projItems.push({ field: f, reverted: rev });
        }
      }
    }
    if (projItems.length) {
      sections.push({
        id: 'mod-project',
        title: 'Project',
        target: projTarget,
        items: projItems,
        activeKeys: projActiveKeys,
        focusOid: null,
      });
    }

    // 2. Gather child overrides (all Plates, Objects, Parts) in schema order
    const plateMap = new Map(); // plate_num -> { plateNum, title, target, items: [], activeKeys: [], seenKeys: Set }
    const objMap = new Map(); // `${scope}|${oid}|${pid}` -> { scope, oid, pid, title, sortName, target, items: [], activeKeys: [], seenKeys: Set }

    const childOv = slicerState.child_overrides || {};
    for (const f of schema.fields) {
      const list = childOv[f.key];
      if (!Array.isArray(list) || !list.length) continue;
      if (q && !matchesSearch(f, q)) continue;
      for (const c of list) {
        if (c.scope === 'plate') {
          const pn = Number(c.plate_num);
          let bucket = plateMap.get(pn);
          if (!bucket) {
            bucket = {
              plateNum: pn,
              title: formatPlateHeading(pn, c.name || `Plate ${pn}`),
              target: { scope: 'plate', plate_num: pn, object_id: null, part_id: null },
              items: [],
              activeKeys: [],
              seenKeys: new Set(),
            };
            plateMap.set(pn, bucket);
          }
          if (!bucket.seenKeys.has(f.key)) {
            bucket.seenKeys.add(f.key);
            bucket.items.push({ field: f, reverted: null });
            bucket.activeKeys.push(f.key);
          }
        } else if (c.scope === 'object' || c.scope === 'part') {
          const oid = String(c.object_id || '');
          const pid = c.scope === 'part' ? String(c.part_id || '') : '';
          const bKey = `${c.scope}|${oid}|${pid}`;
          let bucket = objMap.get(bKey);
          if (!bucket) {
            const name = c.name || `Object ${oid}`;
            bucket = {
              scope: c.scope,
              oid,
              pid: pid || null,
              sortName: name,
              title: c.scope === 'part' ? `Sub-part · ${name}` : `Part · ${name}`,
              target: { scope: c.scope, plate_num: null, object_id: oid, part_id: pid || null },
              items: [],
              activeKeys: [],
              seenKeys: new Set(),
            };
            objMap.set(bKey, bucket);
          }
          if (!bucket.seenKeys.has(f.key)) {
            bucket.seenKeys.add(f.key);
            bucket.items.push({ field: f, reverted: null });
            bucket.activeKeys.push(f.key);
          }
        }
      }
    }

    // 3. Inject reverted placeholders for Plates / Objects / Parts (preserving original schema slot & section)
    if (includePlaceholders) {
      for (const rev of revertedRows.values()) {
        if (!rev.showInMod || rev.target.scope === 'project') continue;
        const f = fieldByKey.get(rev.key);
        if (!f) continue;
        if (q && !matchesSearch(f, q)) continue;
        if (rev.target.scope === 'plate') {
          const pn = Number(rev.target.plate_num ?? slicerState?.plate_num ?? 1);
          let bucket = plateMap.get(pn);
          if (!bucket) {
            bucket = {
              plateNum: pn,
              title: rev.sectionTitle || `Plate ${pn}`,
              target: { scope: 'plate', plate_num: pn, object_id: null, part_id: null },
              items: [],
              activeKeys: [],
              seenKeys: new Set(),
            };
            plateMap.set(pn, bucket);
          }
          if (!bucket.seenKeys.has(f.key)) {
            bucket.seenKeys.add(f.key);
            bucket.items.push({ field: f, reverted: rev });
          }
        } else if (rev.target.scope === 'object' || rev.target.scope === 'part') {
          const oid = String(rev.target.object_id || '');
          const pid = rev.target.scope === 'part' ? String(rev.target.part_id || '') : '';
          const bKey = `${rev.target.scope}|${oid}|${pid}`;
          let bucket = objMap.get(bKey);
          if (!bucket) {
            const title = rev.sectionTitle || (rev.target.scope === 'part' ? `Sub-part · Object ${oid}` : `Part · Object ${oid}`);
            bucket = {
              scope: rev.target.scope,
              oid,
              pid: pid || null,
              sortName: title,
              title,
              target: { scope: rev.target.scope, plate_num: null, object_id: oid, part_id: pid || null },
              items: [],
              activeKeys: [],
              seenKeys: new Set(),
            };
            objMap.set(bKey, bucket);
          }
          if (!bucket.seenKeys.has(f.key)) {
            bucket.seenKeys.add(f.key);
            bucket.items.push({ field: f, reverted: rev });
          }
        }
      }
    }

    const bySchemaOrder = (a, b) => (schemaIdx.get(a.field.key) ?? 9999) - (schemaIdx.get(b.field.key) ?? 9999);

    const sortedPlates = [...plateMap.values()].sort((a, b) => a.plateNum - b.plateNum);
    for (const pb of sortedPlates) {
      pb.items.sort(bySchemaOrder);
      sections.push({
        id: `mod-plate-${pb.plateNum}`,
        title: pb.title,
        target: pb.target,
        items: pb.items,
        activeKeys: pb.activeKeys,
        focusOid: null,
      });
    }

    const sortedObjs = [...objMap.values()].sort((a, b) => a.sortName.localeCompare(b.sortName));
    for (const ob of sortedObjs) {
      ob.items.sort(bySchemaOrder);
      sections.push({
        id: `mod-${ob.scope}-${ob.oid}-${ob.pid || ''}`,
        title: ob.title,
        target: ob.target,
        items: ob.items,
        activeKeys: ob.activeKeys,
        focusOid: ob.oid,
      });
    }

    return sections;
  }

  function countGlobalModified() {
    let total = 0;
    for (const sec of buildGlobalModifiedSections('', { includePlaceholders: false })) {
      total += sec.activeKeys.length;
    }
    return total;
  }

  function captureScrollState(host, anchorRowId = null) {
    if (!host) return null;
    const body = host.querySelector('#ss-scroll-body');
    const tabs = host.querySelector('.ss-cat-tabs');
    const snap = {
      scrollTop: body ? body.scrollTop : 0,
      tabsLeft: tabs ? tabs.scrollLeft : 0,
      anchorRowId,
      anchorOffsetY: null,
    };
    if (body && anchorRowId) {
      const rows = body.querySelectorAll('.ss-row[data-row-id]');
      for (const r of rows) {
        if (r.dataset.rowId === anchorRowId) {
          snap.anchorOffsetY = r.getBoundingClientRect().top - body.getBoundingClientRect().top;
          break;
        }
      }
    }
    return snap;
  }

  function restoreScrollState(host, snap) {
    if (!host || !snap) return;
    const tabs = host.querySelector('.ss-cat-tabs');
    if (tabs && snap.tabsLeft) {
      tabs.scrollLeft = snap.tabsLeft;
    }
    const body = host.querySelector('#ss-scroll-body');
    if (!body) return;
    body.scrollTop = snap.scrollTop || 0;
    if (snap.anchorRowId && snap.anchorOffsetY != null) {
      const rows = body.querySelectorAll('.ss-row[data-row-id]');
      for (const r of rows) {
        if (r.dataset.rowId === snap.anchorRowId) {
          const nextOffsetY = r.getBoundingClientRect().top - body.getBoundingClientRect().top;
          const delta = nextOffsetY - snap.anchorOffsetY;
          if (Math.abs(delta) > 0.5) {
            body.scrollTop = Math.max(0, body.scrollTop + delta);
          }
          break;
        }
      }
    }
  }

  function recordSessionEditBeforePatch(target, patchObj) {
    for (const [key, nextVal] of Object.entries(patchObj)) {
      const rId = makeRowId(target, key);
      if (!sessionEdits.has(rId)) {
        const cancelBase = pendingCancelOrigins.get(rId);
        const wasModified = cancelBase ? cancelBase.wasModified : isModifiedForTarget(key, target);
        const origValue = cancelBase ? cloneVal(cancelBase.origValue) : cloneVal(getValueForTarget(key, target));
        sessionEdits.set(rId, {
          target: { ...target },
          key,
          wasModified,
          origValue,
        });
      }
      // If user edited back to exact original pre-session state, remove from pending Cancel set
      const rec = sessionEdits.get(rId);
      if (rec) {
        const restoringDefault = nextVal === null && !rec.wasModified;
        const restoringExact = nextVal !== null && sameVal(nextVal, rec.origValue) && (rec.wasModified || sameVal(nextVal, slicerState?.preset_defaults?.[key]));
        if (restoringDefault || restoringExact) {
          sessionEdits.delete(rId);
        }
      }
    }
  }

  async function refresh({ forceSchema = false, scrollSnap = null, onAfterStateLoaded = null } = {}) {
    if (!visible) return;
    const host = $('settings-panel-host');
    const capturedSnap = scrollSnap || captureScrollState(host);
    const seq = ++refreshSeq;
    const preFetchState = getState();
    const plId = activePlateId();
    const prId = activePrinterId();
    const engId = String(preFetchState?.slicer_engine || 'bambu_studio');
    const sel = selectedObj();
    if (!plId) {
      slicerState = null;
      render({ resetScroll: true });
      return;
    }

    const nextKey = `${prId || ''}|${plId}|${engId}`;
    loading = true;
    try {
      const promises = [];
      if (forceSchema || !schema || schemaKey !== nextKey) {
        const qs = new URLSearchParams();
        if (plId) qs.set('plate_id', plId);
        if (prId) qs.set('printer_id', prId);
        if (engId) qs.set('slicer_engine', engId);
        promises.push(apiGet(`/api/slicer/schema?${qs.toString()}`).then((d) => {
          if (d?.ok && seq === refreshSeq) {
            schema = d;
            schemaKey = nextKey;
            fieldByKey.clear();
            tabLabelById.clear();
            for (const t of d.tabs || []) tabLabelById.set(t.id, t.label);
            for (const f of d.fields || []) fieldByKey.set(f.key, f);
          }
        }));
      }
      const stQs = new URLSearchParams();
      if (plId) stQs.set('plate_id', plId);
      if (sel?.object_id != null) stQs.set('object_id', String(sel.object_id));
      promises.push(apiGet(`/api/slicer/state?${stQs.toString()}`).then((d) => {
        if (d?.ok && seq === refreshSeq) slicerState = d;
      }));
      await Promise.all(promises);
    } catch (err) {
      if (seq === refreshSeq) {
        toast(`Failed to load slicer settings: ${err.message}`, 2400);
      }
    } finally {
      if (seq === refreshSeq) {
        loading = false;
        recordHandledStateRev(preFetchState);
        syncSessionLifecycle();
        if (onAfterStateLoaded) onAfterStateLoaded();
        render({ scrollSnap: capturedSnap });
      }
    }
  }

  function readRowTarget(el) {
    const row = el?.closest?.('.ss-row');
    if (row?.dataset.rowScope) {
      return {
        target: {
          scope: row.dataset.rowScope,
          plate_num: row.dataset.rowPlateNum ? Number(row.dataset.rowPlateNum) : null,
          object_id: row.dataset.rowOid || null,
          part_id: row.dataset.rowPid || null,
        },
        rowId: row.dataset.rowId || null,
      };
    }
    const def = defaultTargetForScope(scope);
    return { target: def, rowId: null };
  }

  function mergeWriteMeta(prev, next) {
    const mergedPre = new Map(prev?.preModInfo || []);
    for (const rId of (next?.clearedRevertRowIds || [])) {
      mergedPre.delete(rId);
    }
    for (const [rId, entry] of (next?.preModInfo || [])) {
      const prevEntry = mergedPre.get(rId);
      mergedPre.set(rId, prevEntry ? { ...prevEntry, explicitReset: entry.explicitReset } : entry);
    }
    return {
      plId: next?.plId || prev?.plId,
      effTarget: next?.effTarget || prev?.effTarget,
      scrollSnap: next?.scrollSnap || prev?.scrollSnap || null,
      successToast: next?.successToast ?? prev?.successToast ?? null,
      preModInfo: mergedPre,
      clearedRevertRowIds: [...new Set([...(prev?.clearedRevertRowIds || []), ...(next?.clearedRevertRowIds || [])])],
    };
  }

  function flushPendingExternalRefresh() {
    if (inFlightCommits === 0 && (pendingExternalRefresh || pendingExternalForceSchema) && !writeQueue.hasPending()) {
      const forceSchema = pendingExternalForceSchema;
      pendingExternalForceSchema = false;
      pendingExternalRefresh = false;
      refresh({ forceSchema });
    }
  }

  const writeQueue = createSerializedWriteQueue(async (item) => {
    const { plId, effTarget, scrollSnap, successToast, preModInfo, clearedRevertRowIds } = item.meta;
    const patchObj = item.patch;
    inFlightCommits += 1;
    try {
      const body = {
        plate_id: plId,
        scope: effTarget.scope,
        settings: patchObj,
      };
      if (effTarget.scope === 'plate' && effTarget.plate_num != null) {
        body.plate_num = Number(effTarget.plate_num);
      }
      if (effTarget.scope === 'object' || effTarget.scope === 'part') {
        body.object_id = String(effTarget.object_id);
      }
      if (effTarget.scope === 'part' && effTarget.part_id != null) {
        body.part_id = String(effTarget.part_id);
      }
      const res = await apiPost('/api/plates/settings', body);
      if (res?.state) {
        recordHandledStateRev(res.state);
        suppressWorkspaceRefresh = true;
        try {
          onStateUpdated?.(res.state);
        } finally {
          suppressWorkspaceRefresh = false;
        }
      }
      for (const rId of (clearedRevertRowIds || [])) {
        batchPreModInfo.delete(rId);
      }
      for (const [rId, entry] of (preModInfo || [])) {
        if (!batchPreModInfo.has(rId)) {
          batchPreModInfo.set(rId, entry);
        } else {
          batchPreModInfo.get(rId).explicitReset = entry.explicitReset;
        }
      }
      if (!writeQueue.hasPendingPatch()) {
        const finalPreMod = new Map(batchPreModInfo);
        batchPreModInfo.clear();
        const forceSchema = pendingExternalForceSchema;
        pendingExternalForceSchema = false;
        pendingExternalRefresh = false;
        await refresh({
          forceSchema,
          scrollSnap,
          onAfterStateLoaded: () => {
            for (const [rId, info] of finalPreMod.entries()) {
              const stillMod = isModifiedForTarget(info.key, info.target);
              if (!stillMod) {
                revertedRows.set(rId, {
                  target: { ...info.target },
                  key: info.key,
                  prevValue: info.prevValue,
                  sectionTitle: info.sectionTitle,
                  focusOid: info.focusOid,
                  showInRegular: info.explicitReset,
                  showInMod: true,
                  reason: info.explicitReset ? 'reverted to default' : 'matches default',
                });
              } else {
                revertedRows.delete(rId);
              }
            }
          },
        });
        if (successToast) toast(successToast, 1400);
      }
    } catch (err) {
      batchPreModInfo.clear();
      toast(`Setting update failed: ${err.message}`, 2400);
      await refresh({ scrollSnap });
    } finally {
      inFlightCommits = Math.max(0, inFlightCommits - 1);
      flushPendingExternalRefresh();
    }
  }, { mergeMeta: mergeWriteMeta });

  async function commitPatch(patchObj, {
    target = null,
    anchorRowId = null,
    successToast = null,
    trackSession = true,
    trackRevert = true,
    sectionMeta = null,
  } = {}) {
    const plId = activePlateId();
    if (!plId) return;
    const effTarget = target || defaultTargetForScope(scope);
    if ((effTarget.scope === 'object' || effTarget.scope === 'part') && !effTarget.object_id) {
      toast('Select a part first to edit Part overrides', 1800);
      return;
    }

    const host = $('settings-panel-host');
    const firstKey = Object.keys(patchObj)[0];
    const effRowId = anchorRowId || (firstKey ? makeRowId(effTarget, firstKey) : null);
    const scrollSnap = captureScrollState(host, effRowId);

    // Snapshot pre-patch modified state so we can show Undo inline or as a Mod placeholder if removed
    const preModInfo = new Map();
    const clearedRevertRowIds = [];
    for (const [k, nextVal] of Object.entries(patchObj)) {
      const rId = makeRowId(effTarget, k);
      if (trackRevert && isModifiedForTarget(k, effTarget)) {
        const meta = sectionMeta || inferSectionMeta(effTarget, k);
        preModInfo.set(rId, {
          target: { ...effTarget },
          key: k,
          prevValue: cloneVal(getValueForTarget(k, effTarget)),
          explicitReset: nextVal === null,
          sectionTitle: meta.title,
          focusOid: meta.focusOid,
        });
      } else if (nextVal !== null) {
        revertedRows.delete(rId);
        clearedRevertRowIds.push(rId);
      }
    }

    if (trackSession) {
      recordSessionEditBeforePatch(effTarget, patchObj);
    }

    const targetKey = `${plId}|${effTarget.scope}|${effTarget.plate_num ?? ''}|${effTarget.object_id ?? ''}|${effTarget.part_id ?? ''}`;
    await writeQueue.enqueue(targetKey, patchObj, {
      plId,
      effTarget: { ...effTarget },
      scrollSnap,
      successToast,
      preModInfo,
      clearedRevertRowIds,
    });
  }

  async function undoRevertedRow(rowId) {
    const rec = revertedRows.get(rowId);
    if (!rec) return;
    revertedRows.delete(rowId);
    await commitPatch({ [rec.key]: rec.prevValue }, {
      target: rec.target,
      anchorRowId: rowId,
      successToast: 'Restored setting',
      trackRevert: false,
    });
  }

  async function applyPreset(presetId, keepOverrides = true) {
    const plId = activePlateId();
    if (!plId || !presetId) return;
    await writeQueue.runExclusive(async () => {
      batchPreModInfo.clear();
      const scrollSnap = captureScrollState($('settings-panel-host'));
      const prevPresetBackup = sessionPresetBackup;
      let nextPresetBackup = prevPresetBackup;
      if (!prevPresetBackup && slicerState?.preset_id && slicerState.preset_id !== presetId) {
        const snapProj = {};
        for (const k of (slicerState.project_modified || [])) {
          if (slicerState.project && k in slicerState.project) {
            snapProj[k] = cloneVal(slicerState.project[k]);
          }
        }
        nextPresetBackup = {
          presetId: slicerState.preset_id,
          projectOverrides: snapProj,
        };
      } else if (prevPresetBackup && prevPresetBackup.presetId === presetId) {
        nextPresetBackup = null;
      }

      inFlightCommits += 1;
      try {
        const res = await apiPost('/api/slicer/preset', {
          plate_id: plId,
          preset_id: presetId,
          keep_overrides: keepOverrides,
        });
        sessionPresetBackup = nextPresetBackup;
        if (res?.state) {
          recordHandledStateRev(res.state);
          suppressWorkspaceRefresh = true;
          try {
            onStateUpdated?.(res.state);
          } finally {
            suppressWorkspaceRefresh = false;
          }
        }
        pendingExternalForceSchema = false;
        pendingExternalRefresh = false;
        await refresh({ forceSchema: true, scrollSnap });
        toast('Switched preset', 1500);
      } catch (err) {
        sessionPresetBackup = prevPresetBackup;
        toast(`Preset switch failed: ${err.message}`, 2400);
        await refresh({ scrollSnap });
      } finally {
        inFlightCommits = Math.max(0, inFlightCommits - 1);
        flushPendingExternalRefresh();
      }
    });
  }

  async function cancelSessionEdits() {
    const total = pendingCancelCount();
    if (!total) return;
    const plId = activePlateId();
    if (!plId) return;
    const cancelSig = sessionProjectSig;
    const editsToRevert = new Map(sessionEdits);
    const presetBackupToRevert = sessionPresetBackup;
    for (const [rId, rec] of editsToRevert.entries()) {
      pendingCancelOrigins.set(rId, rec);
    }
    sessionEdits.clear();
    sessionPresetBackup = null;
    await writeQueue.runExclusive(async () => {
      batchPreModInfo.clear();
      const scrollSnap = captureScrollState($('settings-panel-host'));

      inFlightCommits += 1;
      try {
        let lastState = null;

        // 1. If preset was changed during this unsliced session, restore original preset + its original overrides
        if (presetBackupToRevert) {
          const bak = presetBackupToRevert;
          const pRes = await apiPost('/api/slicer/preset', {
            plate_id: plId,
            preset_id: bak.presetId,
            keep_overrides: false,
          });
          if (pRes?.state) lastState = pRes.state;
          if (bak.projectOverrides && Object.keys(bak.projectOverrides).length) {
            const ovRes = await apiPost('/api/plates/settings', {
              plate_id: plId,
              scope: 'project',
              settings: bak.projectOverrides,
            });
            if (ovRes?.state) lastState = ovRes.state;
          }
        }

        // 2. Group remaining per-key session edits by target scope and revert in batches
        const batches = new Map();
        for (const rec of editsToRevert.values()) {
          if (presetBackupToRevert && rec.target.scope === 'project') continue;
          const bKey = `${rec.target.scope}|${rec.target.plate_num ?? ''}|${rec.target.object_id ?? ''}|${rec.target.part_id ?? ''}`;
          let batch = batches.get(bKey);
          if (!batch) {
            batch = { target: rec.target, settings: {} };
            batches.set(bKey, batch);
          }
          batch.settings[rec.key] = rec.wasModified ? rec.origValue : null;
        }

        for (const { target, settings } of batches.values()) {
          if (!Object.keys(settings).length) continue;
          const body = { plate_id: plId, scope: target.scope, settings };
          if (target.scope === 'plate' && target.plate_num != null) body.plate_num = Number(target.plate_num);
          if (target.scope === 'object' || target.scope === 'part') body.object_id = String(target.object_id);
          if (target.scope === 'part' && target.part_id != null) body.part_id = String(target.part_id);
          const r = await apiPost('/api/plates/settings', body);
          if (r?.state) lastState = r.state;
        }

        const forceSchema = Boolean(presetBackupToRevert) || pendingExternalForceSchema;
        pendingExternalForceSchema = false;
        pendingExternalRefresh = false;
        revertedRows.clear();

        if (lastState) {
          recordHandledStateRev(lastState);
          suppressWorkspaceRefresh = true;
          try {
            onStateUpdated?.(lastState);
          } finally {
            suppressWorkspaceRefresh = false;
          }
        }
        await refresh({ forceSchema, scrollSnap });
        toast(`Cancelled ${total} unsliced change${total === 1 ? '' : 's'}`, 1600);
      } catch (err) {
        if (sessionProjectSig === cancelSig) {
          for (const [rId, rec] of editsToRevert.entries()) {
            if (!sessionEdits.has(rId)) {
              sessionEdits.set(rId, rec);
            }
          }
          if (presetBackupToRevert && !sessionPresetBackup) {
            sessionPresetBackup = presetBackupToRevert;
          }
        }
        toast(`Cancel failed: ${err.message}`, 2400);
        await refresh({ scrollSnap });
      } finally {
        for (const [rId, rec] of editsToRevert.entries()) {
          if (pendingCancelOrigins.get(rId) === rec) {
            pendingCancelOrigins.delete(rId);
          }
        }
        inFlightCommits = Math.max(0, inFlightCommits - 1);
        flushPendingExternalRefresh();
      }
    });
  }

  async function resetSection(target, keys, label, focusOid = null) {
    if (!keys.length) return;
    const patch = {};
    for (const k of keys) patch[k] = null;
    await commitPatch(patch, {
      target,
      sectionMeta: { title: label, focusOid },
      successToast: `Reset ${keys.length} setting${keys.length === 1 ? '' : 's'} in ${label}`,
    });
  }

  function openCodeModal(field, currentVal, el = null) {
    const resolved = readRowTarget(el);
    codeModalField = field;
    codeModalTarget = resolved.target;
    codeModalRowId = resolved.rowId;
    const modal = $('slicer-code-modal');
    if (!modal) return;
    $('slicer-code-title').textContent = field.label || field.key;
    $('slicer-code-key').textContent = field.key;
    $('slicer-code-text').value = currentVal || '';
    modal.classList.remove('hidden');
    $('slicer-code-text').focus();
  }

  function closeCodeModal() {
    codeModalField = null;
    codeModalTarget = null;
    codeModalRowId = null;
    $('slicer-code-modal')?.classList.add('hidden');
  }

  function renderHelpAccordionHtml(f, target, { showJumpBtn = false } = {}) {
    const scopeNames = (Array.isArray(f.scopes) ? f.scopes : ['project']).map((s) => (
      s === 'object' ? 'Part' : (s === 'part' ? 'Sub-part' : `${s[0].toUpperCase()}${s.slice(1)}`)
    ));
    const rangeBits = [];
    if (f.min != null && f.max != null) rangeBits.push(`${f.min}–${f.max}${f.unit ? ` ${f.unit}` : ''}`);
    else if (f.unit) rangeBits.push(f.unit);
    rangeBits.push(scopeNames.join(', '));
    const tabLbl = tabLabelById.get(f.tab) || f.tab || '';
    const tierLbl = f.tier === 'developer' ? 'Developer' : (f.tier === 'advanced' ? 'Advanced' : 'Standard');
    const desc = f.tooltip || `${tierLbl} slicer setting in ${tabLbl}${f.group ? ` › ${f.group}` : ''}.`;
    if (f.tier === 'developer' || f.tier === 'advanced') rangeBits.push(tierLbl);
    const mediaHtml = f.help_media
      ? `<div class="ss-help-media"><img class="ss-help-img" src="${escHtml(f.help_media)}" alt="${escHtml(f.label)}" loading="lazy" /></div>`
      : '';
    const jumpLabel = target.scope === 'plate' ? 'Plate' : (tabLbl || 'Context');
    const jumpBtn = showJumpBtn
      ? `<button type="button" class="ss-help-jump" data-jump-key="${escHtml(f.key)}">Open in ${escHtml(jumpLabel)}</button>`
      : '';
    const isOrca = schema?.slicer_engine?.family === 'orca';
    const wikiUrl = isOrca
      ? `https://github.com/SoftFever/OrcaSlicer/wiki`
      : `https://wiki.bambulab.com/en/search?q=${encodeURIComponent(f.label || f.key)}`;
    return (
      `<div class="ss-help-body">`
      + `<p class="ss-help-desc">${escHtml(desc)}</p>`
      + mediaHtml
      + `<div class="ss-help-foot">`
      + `<code class="ss-help-key">${escHtml(f.key)}</code>`
      + `<span class="ss-help-meta">${escHtml(rangeBits.join(' · '))}</span>`
      + `<span class="ss-help-links">${jumpBtn}<a class="ss-help-wiki" href="${escHtml(wikiUrl)}" target="_blank" rel="noopener noreferrer">Wiki</a></span>`
      + `</div>`
      + `</div>`
    );
  }

  function renderRowHtml(f, target, { showContextTag = false, contextTag = '', showChildBadges = true } = {}) {
    const widgetCtx = {
      filaments: slicerState.filaments || [],
      nozzleCount: Number(schema?.capabilities?.nozzle_count) || 1,
    };
    const val = getValueForTarget(f.key, target);
    const mod = isModifiedForTarget(f.key, target);
    const inh = inheritedSourceLabel(f.key, target);
    const fullW = isFullWidthWidget(f);
    const rowId = makeRowId(target, f.key);
    const isSessionEdited = sessionEdits.has(rowId);
    const helpOpen = expandedHelpRows.has(rowId);
    const hasMedia = Boolean(f.help_media);

    const childList = (showChildBadges && target.scope !== 'object' && target.scope !== 'part' && slicerState.child_overrides?.[f.key])
      ? slicerState.child_overrides[f.key].filter((c) => (target.scope === 'project' ? true : c.scope !== 'plate'))
      : [];
    const childBadge = childList.length
      ? `<button type="button" class="ss-child-pill" data-child-key="${escHtml(f.key)}" data-child-label="${escHtml(f.label || f.key)}" title="Show all ${childList.length} overrides in Mod view (${escHtml(childList.map((c) => `${c.name}: ${c.value}`).join(', '))})">${childList.length} ${childList.length === 1 ? 'override' : 'overrides'}</button>`
      : '';
    const revRec = !mod ? revertedRows.get(rowId) : null;
    const resetOrUndoBtn = mod
      ? `<button type="button" class="ss-reset-btn" data-reset-key="${escHtml(f.key)}" title="Reset to inherited default">↺</button>`
      : (revRec?.showInRegular
        ? `<button type="button" class="ss-undo-btn" data-undo-row-id="${escHtml(rowId)}" title="Restore previous value">Undo</button>`
        : '');
    const ctxText = contextTag || (showContextTag ? (tabLabelById.get(f.tab) || f.tab || '') : '');
    const ctxBadge = ctxText
      ? (showContextTag
        ? `<button type="button" class="ss-ctx-tag ss-ctx-jump" data-jump-key="${escHtml(f.key)}" title="Jump to ${escHtml(f.label)} in ${escHtml(ctxText)}">${escHtml(ctxText)}</button>`
        : `<span class="ss-ctx-tag">${escHtml(ctxText)}</span>`)
      : '';

    const dataAttrs = (
      ` data-row-id="${escHtml(rowId)}"`
      + ` data-row-key="${escHtml(f.key)}"`
      + ` data-row-scope="${escHtml(target.scope)}"`
      + (target.plate_num != null ? ` data-row-plate-num="${escHtml(target.plate_num)}"` : '')
      + (target.object_id != null ? ` data-row-oid="${escHtml(target.object_id)}"` : '')
      + (target.part_id != null ? ` data-row-pid="${escHtml(target.part_id)}"` : '')
      + (showContextTag ? ' data-row-ctx="1"' : '')
    );

    const isDev = f.tier === 'developer';
    return (
      `<div class="ss-row${mod ? ' modified' : ''}${isSessionEdited ? ' session-dirty' : ''}${isDev ? ' tier-dev' : ''}${fullW ? ' full-width' : ''}${helpOpen ? ' help-open' : ''}"${dataAttrs}>`
      + `<div class="ss-row-main">`
      + `<div class="ss-row-head">`
      + `<button type="button" class="ss-lbl-btn${hasMedia ? ' has-media' : ''}" data-help-row-id="${escHtml(rowId)}" aria-expanded="${helpOpen ? 'true' : 'false'}" title="Tap for help${hasMedia ? ' & diagram' : ''}">`
      + `${mod ? '<i class="ss-mod-dot"></i>' : ''}<span>${escHtml(f.label)}</span>`
      + `</button>`
      + ctxBadge
      + (inh && !showContextTag ? `<span class="ss-inh-tag">${escHtml(inh)}</span>` : '')
      + childBadge
      + resetOrUndoBtn
      + `</div>`
      + `<div class="ss-row-ctrl">${renderFieldControlHtml(f, val, widgetCtx)}</div>`
      + `</div>`
      + (helpOpen ? renderHelpAccordionHtml(f, target, { showJumpBtn: showContextTag }) : '')
      + `</div>`
    );
  }

  function renderRevertedPlaceholderHtml(f, target, rev) {
    const rowId = makeRowId(target, f.key);
    const ctxText = tabLabelById.get(f.tab) || f.tab || '';
    const ctxBadge = ctxText ? `<span class="ss-ctx-tag">${escHtml(ctxText)}</span>` : '';
    return (
      `<div class="ss-row ss-row-reverted" data-row-id="${escHtml(rowId)}">`
      + `<div class="ss-row-head">`
      + `<span class="ss-reverted-name">${escHtml(f.label)}</span>`
      + ctxBadge
      + `<span class="ss-reverted-meta">${escHtml(rev.reason || 'reverted to default')}</span>`
      + `</div>`
      + `<div class="ss-row-ctrl">`
      + `<button type="button" class="ss-undo-btn" data-undo-row-id="${escHtml(rowId)}" title="Restore previous value">Undo</button>`
      + `</div>`
      + `</div>`
    );
  }

  function buildScrollBodyHtml(curTarget, allScopeFields, q) {
    let bodyHtml = '';

    if (modifiedOnly) {
      // Global cross-scope Modified Audit View (all tabs, all plates, all parts + reverted placeholders)
      const sections = buildGlobalModifiedSections(q, { includePlaceholders: true });
      const totalModMatches = sections.reduce((acc, s) => acc + s.activeKeys.length, 0);
      const searchBanner = q
        ? (
          `<div class="ss-search-banner mod-scope">`
          + `<span>Filtering <strong>Mod</strong> (all scopes) · ${totalModMatches} ${totalModMatches === 1 ? 'match' : 'matches'}</span>`
          + `<button type="button" class="ss-banner-btn" data-search-broaden="1">Search all</button>`
          + `</div>`
        )
        : '';
      if (!sections.length) {
        bodyHtml = searchBanner + `<div class="ss-empty muted">${q ? `No modified settings match "${escHtml(searchQuery)}".` : 'No modified settings anywhere in this project.'}</div>`;
      } else {
        bodyHtml = searchBanner + sections.map((sec) => {
          const rowsHtml = sec.items.map(({ field, reverted }) => (
            reverted
              ? renderRevertedPlaceholderHtml(field, sec.target, reverted)
              : renderRowHtml(field, sec.target, { showContextTag: true, showChildBadges: false })
          )).join('');
          const focusBtn = sec.focusOid
            ? `<button type="button" class="ss-sec-action" data-focus-oid="${escHtml(sec.focusOid)}" title="Select this part on the canvas">Select</button>`
            : '';
          const resetSecBtn = sec.activeKeys.length
            ? (
              `<button type="button" class="ss-sec-action ss-sec-reset"`
              + ` data-reset-sec-scope="${escHtml(sec.target.scope)}"`
              + (sec.target.plate_num != null ? ` data-reset-sec-plate="${escHtml(sec.target.plate_num)}"` : '')
              + (sec.target.object_id != null ? ` data-reset-sec-oid="${escHtml(sec.target.object_id)}"` : '')
              + (sec.target.part_id != null ? ` data-reset-sec-pid="${escHtml(sec.target.part_id)}"` : '')
              + (sec.focusOid ? ` data-reset-sec-focus="${escHtml(sec.focusOid)}"` : '')
              + ` data-reset-sec-label="${escHtml(sec.title)}"`
              + ` data-reset-sec-keys="${escHtml(sec.activeKeys.join(','))}"`
              + ` title="Reset all ${sec.activeKeys.length} override(s) in ${escHtml(sec.title)}">Reset</button>`
            )
            : '';
          const secJumpAttrs = (
            ` data-jump-sec-scope="${escHtml(sec.target.scope)}"`
            + (sec.target.plate_num != null ? ` data-jump-sec-plate="${escHtml(sec.target.plate_num)}"` : '')
            + (sec.target.object_id != null ? ` data-jump-sec-oid="${escHtml(sec.target.object_id)}"` : '')
          );
          return (
            `<div class="ss-group ss-mod-section">`
            + `<div class="ss-group-head">`
            + `<button type="button" class="ss-group-title ss-sec-jump"${secJumpAttrs} title="Open ${escHtml(sec.title)} settings">${escHtml(sec.title)} <em>(${sec.activeKeys.length})</em></button>`
            + `<span class="ss-group-actions">${focusBtn}${resetSecBtn}</span>`
            + `</div>`
            + rowsHtml
            + `</div>`
          );
        }).join('');
      }
    } else if (q) {
      // Universal Search across ALL tabs, ALL tiers, and ALL scopes
      const primaryFields = allScopeFields.filter((f) => matchesSearch(f, q));
      const seenKeys = new Set(primaryFields.map((f) => f.key));
      const otherScopeBuckets = []; // [{ title, target, scopeTag, fields }]

      // Surface matching fields that only exist in another scope (e.g. Plate-only or Project-only)
      const fallbackScopes = scope === 'plate'
        ? [{ sc: 'project', title: 'Project settings', tag: 'Project' }]
        : [{ sc: 'plate', title: 'Plate settings', tag: 'Plate' }];

      for (const fb of fallbackScopes) {
        const extra = scopeFields(fb.sc).filter((f) => !seenKeys.has(f.key) && matchesSearch(f, q));
        if (extra.length) {
          for (const f of extra) seenKeys.add(f.key);
          otherScopeBuckets.push({
            title: fb.title,
            target: defaultTargetForScope(fb.sc),
            tag: fb.tag,
            fields: extra,
          });
        }
      }

      const totalSearchMatches = primaryFields.length + otherScopeBuckets.reduce((a, b) => a + b.fields.length, 0);
      const searchBanner = (
        `<div class="ss-search-banner">`
        + `<span>Searching <strong>all tabs &amp; tiers</strong> · ${totalSearchMatches} ${totalSearchMatches === 1 ? 'match' : 'matches'}</span>`
        + `<button type="button" class="ss-banner-btn" data-search-clear="1">Clear</button>`
        + `</div>`
      );

      const sectionsHtml = [];
      if (primaryFields.length) {
        const groups = [];
        const gMap = new Map();
        for (const f of primaryFields) {
          const gname = f.group || 'General';
          let arr = gMap.get(gname);
          if (!arr) {
            arr = [];
            gMap.set(gname, arr);
            groups.push([gname, arr]);
          }
          arr.push(f);
        }
        for (const [gname, fields] of groups) {
          const rows = fields.map((f) => renderRowHtml(f, curTarget, { showContextTag: true })).join('');
          sectionsHtml.push(`<div class="ss-group"><div class="ss-group-title">${escHtml(gname)}</div>${rows}</div>`);
        }
      }
      for (const b of otherScopeBuckets) {
        const rows = b.fields.map((f) => renderRowHtml(f, b.target, { showContextTag: true, contextTag: b.tag })).join('');
        sectionsHtml.push(`<div class="ss-group"><div class="ss-group-title">${escHtml(b.title)}</div>${rows}</div>`);
      }

      bodyHtml = searchBanner + (sectionsHtml.length
        ? sectionsHtml.join('')
        : `<div class="ss-empty muted">No settings match "${escHtml(searchQuery)}".</div>`);
    } else {
      // Standard Tabbed Browse for Active Scope
      const getEffective = (k) => getValueForTarget(k, curTarget);
      const visibleFields = allScopeFields.filter((f) => {
        if (scope !== 'plate') {
          if (activeTab === 'essentials') {
            if (f.tier !== 'essential') return false;
          } else if (f.tab !== activeTab) {
            return false;
          }
          if (activeTab !== 'essentials') {
            const hideAdv = !showAdvanced && f.tier === 'advanced';
            const hideDev = !showDeveloper && f.tier === 'developer';
            if (hideAdv || hideDev) {
              const rId = makeRowId(curTarget, f.key);
              if (!isModifiedForTarget(f.key, curTarget) && !revertedRows.get(rId)?.showInRegular) return false;
            }
          }
        }
        if (!evalDependsOn(f, getEffective)) return false;
        return true;
      });

      const groups = [];
      const groupMap = new Map();
      for (const f of visibleFields) {
        const gname = f.group || 'General';
        let arr = groupMap.get(gname);
        if (!arr) {
          arr = [];
          groupMap.set(gname, arr);
          groups.push([gname, arr]);
        }
        arr.push(f);
      }

      if (!groups.length) {
        bodyHtml = `<div class="ss-empty muted">No settings in this section.</div>`;
      } else {
        bodyHtml = groups.map(([gname, fields]) => {
          const rows = fields.map((f) => renderRowHtml(f, curTarget)).join('');
          return `<div class="ss-group"><div class="ss-group-title">${escHtml(gname)}</div>${rows}</div>`;
        }).join('');
      }
    }

    // Quiet active slicer version micro-caption at bottom of scroll body (out of crowded header)
    const engName = schema.slicer_engine?.name || 'Bambu Studio';
    const verFooterHtml = schema.studio_version
      ? `<div class="ss-ver-foot">${escHtml(engName)} ${escHtml(schema.studio_version)}${schema.printer_model ? ` · ${escHtml(schema.printer_model)}` : ''}</div>`
      : '';

    return bodyHtml + verFooterHtml;
  }

  function updateSearchBodyOnly() {
    if (!visible || !schema || !slicerState) return;
    const host = $('settings-panel-host');
    const body = host?.querySelector('#ss-scroll-body');
    if (!body) {
      render({ resetScroll: true });
      return;
    }
    const q = searchQuery.trim().toLowerCase();
    const curTarget = defaultTargetForScope(scope);
    const allScopeFields = scopeFields(scope);
    host.querySelector('#ss-search-clear')?.classList.toggle('hidden', !searchQuery);
    host.querySelector('.ss-search-wrap')?.classList.toggle('has-query', Boolean(searchQuery));
    host.querySelector('.ss-tabs-bar')?.classList.toggle('hidden', Boolean(q));
    body.innerHTML = buildScrollBodyHtml(curTarget, allScopeFields, q);
    body.scrollTop = 0;
  }

  function render({ resetScroll = false, scrollSnap = null } = {}) {
    clearTimeout(searchTimer);
    searchTimer = null;
    const host = $('settings-panel-host');
    if (!host) return;
    const prevSnap = resetScroll ? null : (scrollSnap || captureScrollState(host));

    const st = getState();
    const sel = selectedObj();

    if (!st?.active_plate_id) {
      host.innerHTML = `<div class="ss-empty muted">Open a .3mf project to view and edit slicer settings.</div>`;
      return;
    }
    if (!schema || !slicerState) {
      host.innerHTML = `<div class="ss-empty muted">${loading ? 'Loading slicer settings…' : 'Settings unavailable for this file.'}</div>`;
      return;
    }

    // If user deselected a part while in Part scope, gracefully drop back to Project
    if (scope === 'object' && sel?.object_id == null) {
      scope = 'project';
    }

    const projModCount = countModifiedForScope('project');
    const plateModCount = countModifiedForScope('plate');
    const objModCount = sel?.object_id != null ? countModifiedForScope('object') : 0;
    const globalModCount = countGlobalModified();

    const curTarget = defaultTargetForScope(scope);
    const allScopeFields = scopeFields(scope);
    const q = searchQuery.trim().toLowerCase();

    // Determine available category subtabs for active scope (when browsing normally)
    const availTabs = [];
    if (scope !== 'plate') {
      const hasEss = allScopeFields.some((f) => f.tier === 'essential');
      if (hasEss) availTabs.push({ id: 'essentials', label: 'Essentials' });
      for (const t of (schema.tabs || [])) {
        if (t.id === 'essentials') continue;
        if (allScopeFields.some((f) => f.tab === t.id)) {
          availTabs.push(t);
        }
      }
      if (!availTabs.some((t) => t.id === activeTab)) {
        activeTab = availTabs[0]?.id || 'essentials';
      }
    }

    // Row 0: Compact Slicer Engine Picker (Bambu Studio, OrcaSlicer, and custom forks)
    const enginesList = Array.isArray(schema.slicer_engines) ? schema.slicer_engines : [];
    const activeEngId = String(st?.slicer_engine || schema.slicer_engine?.id || 'bambu_studio');
    const activeEng = enginesList.find((e) => e.id === activeEngId) || schema.slicer_engine || null;
    let engineRowHtml = '';
    if (enginesList.length) {
      const engOptsHtml = enginesList.map((e) => {
        const ver = e.version ? ` (${e.version})` : '';
        return `<option value="${escHtml(e.id)}"${e.id === activeEngId ? ' selected' : ''}>${escHtml(`${e.name}${ver}`)}</option>`;
      }).join('');
      const badgeTxt = activeEng?.custom
        ? 'Fork'
        : (activeEng?.discovered ? 'Custom' : (activeEng?.family === 'orca' ? 'Orca' : ''));
      const badgeHtml = badgeTxt
        ? `<span class="ss-eng-badge${activeEng?.family === 'orca' ? ' orca' : ''}" title="${escHtml(activeEng?.notes || activeEng?.binary || '')}">${escHtml(badgeTxt)}</span>`
        : '';
      engineRowHtml = (
        `<div class="ss-engine-row">`
        + `<span class="ss-eng-lbl">Slicer</span>`
        + `<select id="ss-engine-sel" class="ss-select ss-engine-sel" aria-label="Slicer engine" title="${escHtml(activeEng?.notes || 'Choose slicer engine')}">${engOptsHtml}</select>`
        + badgeHtml
        + `</div>`
      );
    }

    // Row 1: Compact merged Top Bar — Base Process Preset + Universal Search on one line
    let presetSelHtml = '';
    if (Array.isArray(schema.presets) && schema.presets.length) {
      const curPreset = slicerState.preset_id || '';
      const hasCur = schema.presets.some((p) => p.id === curPreset);
      const opts = hasCur || !curPreset
        ? schema.presets
        : [{ id: curPreset, label: curPreset.replace(/\s*@BBL.*$/, '') }, ...schema.presets];
      presetSelHtml = (
        `<select id="ss-preset-sel" class="ss-select ss-preset-sel" aria-label="Base process preset" title="Base process preset">`
        + opts.map((p) => `<option value="${escHtml(p.id)}"${p.id === curPreset ? ' selected' : ''}>${escHtml(p.label)}</option>`).join('')
        + `</select>`
      );
    }
    const searchPlaceholder = modifiedOnly
      ? 'Filter modified…'
      : `Search all ${schema.field_count || 400} settings…`;
    const topBarHtml = (
      `<div class="ss-top-row">`
      + presetSelHtml
      + `<div class="ss-search-wrap${searchQuery ? ' has-query' : ''}${modifiedOnly ? ' mod-scope' : ''}">`
      + `<input id="ss-search-inp" type="search" class="ss-search-inp" placeholder="${escHtml(searchPlaceholder)}" value="${escHtml(searchQuery)}" />`
      + `<button type="button" id="ss-search-clear" class="ss-search-clear${searchQuery ? '' : ' hidden'}" aria-label="Clear search">×</button>`
      + `</div>`
      + `</div>`
    );

    // Row 2: Primary Scope Switcher (Project / Plate / Part) + Global Mod (N) — fixed geometry, never jumps
    const partLbl = sel?.name ? (sel.name.length > 12 ? `${sel.name.slice(0, 11)}…` : sel.name) : 'Part';
    const partDis = sel?.object_id == null ? ' disabled title="Select a part on the plate to edit Part overrides"' : '';
    const scopeRowHtml = (
      `<div class="ss-scope-row">`
      + `<div class="ss-scope-seg" role="tablist" aria-label="Settings scope">`
      + `<button type="button" class="ss-scope-btn${!modifiedOnly && scope === 'project' ? ' active' : ''}" data-scope="project">Project${projModCount ? ` <em>${projModCount}</em>` : ''}</button>`
      + `<button type="button" class="ss-scope-btn${!modifiedOnly && scope === 'plate' ? ' active' : ''}" data-scope="plate">Plate${plateModCount ? ` <em>${plateModCount}</em>` : ''}</button>`
      + `<button type="button" class="ss-scope-btn${!modifiedOnly && scope === 'object' ? ' active' : ''}" data-scope="object"${partDis}>${escHtml(partLbl)}${objModCount ? ` <em>${objModCount}</em>` : ''}</button>`
      + `</div>`
      + `<button type="button" id="ss-btn-mod" class="ss-chip${modifiedOnly ? ' active' : ''}" title="Show all modified settings across Project, Plates, and Parts">Mod (${globalModCount})</button>`
      + `</div>`
    );

    // Row 3: Horizontally scrollable Category Subtabs + Pinned right-side Adv / Dev tier pills
    let tabsBarHtml = '';
    if (!modifiedOnly && scope !== 'plate' && availTabs.length > 1) {
      const tierDimmed = activeTab === 'essentials';
      const advTitle = tierDimmed
        ? 'Visibility tiers apply to category tabs (Quality, Strength, Speed, etc.)'
        : 'Show Advanced slicer settings in this category';
      const devTitle = tierDimmed
        ? 'Visibility tiers apply to category tabs (Quality, Strength, Speed, etc.)'
        : 'Show Developer / experimental slicer settings (implies Advanced)';
      tabsBarHtml = (
        `<div class="ss-tabs-bar${q ? ' hidden' : ''}">`
        + `<div class="ss-cat-tabs" role="tablist" aria-label="Settings categories">`
        + availTabs.map((t) => `<button type="button" class="ss-cat-tab${t.id === activeTab ? ' active' : ''}" data-tab="${escHtml(t.id)}">${escHtml(t.label)}</button>`).join('')
        + `</div>`
        + `<div class="ss-adv-dock">`
        + `<button type="button" id="ss-btn-adv" class="ss-tier-pill ss-tier-adv${showAdvanced ? ' active' : ''}"${tierDimmed ? ' disabled' : ''} aria-pressed="${showAdvanced ? 'true' : 'false'}" title="${escHtml(advTitle)}">Adv</button>`
        + `<button type="button" id="ss-btn-dev" class="ss-tier-pill ss-tier-dev${showDeveloper ? ' active' : ''}"${tierDimmed ? ' disabled' : ''} aria-pressed="${showDeveloper ? 'true' : 'false'}" title="${escHtml(devTitle)}">Dev</button>`
        + `</div>`
        + `</div>`
      );
    }

    const scrollBodyHtml = buildScrollBodyHtml(curTarget, allScopeFields, q);
    const stale = slicerState.sliced === false;
    const cancelCount = pendingCancelCount();

    host.innerHTML = (
      `<div class="ss-sticky-top">`
      + engineRowHtml
      + topBarHtml
      + scopeRowHtml
      + tabsBarHtml
      + `</div>`
      + `<div id="ss-scroll-body" class="ss-scroll-body">${scrollBodyHtml}</div>`
      + `<div class="ss-footer">`
      + `<button type="button" id="ss-btn-cancel" class="mini ss-cancel-btn${cancelCount ? ' active' : ''}"${cancelCount ? '' : ' disabled'} title="Undo only the changes you made since the last slice">${cancelCount ? `Cancel (${cancelCount})` : 'Cancel'}</button>`
      + `<button type="button" id="ss-btn-reslice" class="mini ss-reslice-btn${stale ? ' stale' : ''}">${stale ? 'Re-slice Plate' : 'Sliced ✓'}</button>`
      + `</div>`
    );

    bindInnerEvents(host);
    if (pendingJumpKey || pendingJumpRowId) {
      const wantId = pendingJumpRowId;
      const wantKey = pendingJumpKey;
      pendingJumpRowId = null;
      pendingJumpKey = null;
      const bodyEl = host.querySelector('#ss-scroll-body');
      const targetRow = bodyEl && (
        (wantId && [...bodyEl.querySelectorAll('.ss-row[data-row-id]')].find((r) => r.dataset.rowId === wantId))
        || (wantKey && [...bodyEl.querySelectorAll('.ss-row[data-row-key]')].find((r) => r.dataset.rowKey === wantKey))
      );
      if (targetRow) {
        targetRow.scrollIntoView?.({ behavior: 'smooth', block: 'center' });
        targetRow.classList.add('ss-jump-highlight');
        setTimeout(() => targetRow.classList.remove('ss-jump-highlight'), 1800);
      }
      const nextTabs = host.querySelector('.ss-cat-tabs');
      nextTabs?.querySelector('.ss-cat-tab.active')?.scrollIntoView?.({ behavior: 'smooth', block: 'nearest', inline: 'nearest' });
    } else if (prevSnap) {
      restoreScrollState(host, prevSnap);
    }
  }

  async function jumpToSectionScope(targetScope, { plateNum = null, objectId = null } = {}) {
    modifiedOnly = false;
    searchQuery = '';
    revertedRows.clear();
    expandedHelpRows.clear();
    let needsRefresh = false;
    if (targetScope === 'plate') {
      scope = 'plate';
      if (plateNum != null && Number(plateNum) !== Number(slicerState?.plate_num)) {
        await onSelectPlate?.(Number(plateNum));
        needsRefresh = true;
      }
    } else if (targetScope === 'object' || targetScope === 'part') {
      if (objectId) {
        onFocusObject?.(objectId);
        needsRefresh = true;
      }
      scope = 'object';
    } else {
      scope = 'project';
    }
    if (needsRefresh) {
      await refresh();
    } else {
      render({ resetScroll: true });
    }
  }

  async function jumpToSettingInContext(key, target) {
    const f = fieldByKey.get(key);
    if (!f) return;
    const sc = target?.scope === 'part' ? 'object' : (target?.scope || 'project');
    modifiedOnly = false;
    searchQuery = '';
    revertedRows.clear();
    let needsRefresh = false;

    if (sc === 'plate') {
      scope = 'plate';
      if (target?.plate_num != null && Number(target.plate_num) !== Number(slicerState?.plate_num)) {
        await onSelectPlate?.(Number(target.plate_num));
        needsRefresh = true;
      }
    } else if (sc === 'object') {
      if (target?.object_id) {
        onFocusObject?.(target.object_id);
        needsRefresh = true;
      }
      scope = 'object';
    } else {
      scope = 'project';
    }

    if (scope !== 'plate') {
      activeTab = f.tab || 'essentials';
      if (f.tier === 'developer') {
        showAdvanced = true;
        showDeveloper = true;
      } else if (f.tier === 'advanced') {
        showAdvanced = true;
      }
    }
    pendingJumpKey = key;
    pendingJumpRowId = makeRowId({
      scope,
      plate_num: scope === 'plate' ? (target?.plate_num ?? slicerState?.plate_num ?? null) : null,
      object_id: scope === 'object' ? (target?.object_id ?? selectedObj()?.object_id ?? null) : null,
      part_id: null,
    }, key);

    if (needsRefresh) {
      await refresh();
    } else {
      render({ resetScroll: true });
    }
  }

  function toggleRowHelpAccordion(rowEl) {
    if (!rowEl) return;
    const rowId = rowEl.dataset.rowId;
    const key = rowEl.dataset.rowKey;
    const f = key ? fieldByKey.get(key) : null;
    if (!rowId || !f) return;
    const { target } = readRowTarget(rowEl);
    const lblBtn = rowEl.querySelector('.ss-lbl-btn');
    if (expandedHelpRows.has(rowId)) {
      expandedHelpRows.delete(rowId);
      rowEl.classList.remove('help-open');
      rowEl.querySelector('.ss-help-body')?.remove();
      lblBtn?.setAttribute('aria-expanded', 'false');
    } else {
      expandedHelpRows.add(rowId);
      rowEl.classList.add('help-open');
      const showJumpBtn = rowEl.dataset.rowCtx === '1';
      rowEl.insertAdjacentHTML('beforeend', renderHelpAccordionHtml(f, target, { showJumpBtn }));
      lblBtn?.setAttribute('aria-expanded', 'true');
    }
  }

  function bindInnerEvents(host) {
    host.querySelectorAll('.ss-scope-btn').forEach((btn) => {
      btn.onclick = () => {
        if (btn.disabled) return;
        scope = btn.dataset.scope || 'project';
        modifiedOnly = false;
        revertedRows.clear();
        render({ resetScroll: true });
      };
    });

    const sInp = host.querySelector('#ss-search-inp');
    const clearBtn = host.querySelector('#ss-search-clear');
    if (sInp) {
      sInp.addEventListener('input', () => {
        searchQuery = sInp.value;
        clearBtn?.classList.toggle('hidden', !searchQuery);
        clearTimeout(searchTimer);
        searchTimer = setTimeout(() => {
          searchTimer = null;
          updateSearchBodyOnly();
        }, 120);
      });
    }

    if (clearBtn) {
      clearBtn.onclick = () => {
        clearTimeout(searchTimer);
        searchTimer = null;
        searchQuery = '';
        if (sInp) {
          sInp.value = '';
          sInp.focus();
        }
        updateSearchBodyOnly();
      };
    }

    const modBtn = host.querySelector('#ss-btn-mod');
    if (modBtn) {
      modBtn.onclick = () => {
        modifiedOnly = !modifiedOnly;
        revertedRows.clear();
        render({ resetScroll: true });
      };
    }

    const advBtn = host.querySelector('#ss-btn-adv');
    if (advBtn) {
      advBtn.onclick = () => {
        if (advBtn.disabled) return;
        showAdvanced = !showAdvanced;
        if (!showAdvanced) showDeveloper = false;
        render();
      };
    }

    const devBtn = host.querySelector('#ss-btn-dev');
    if (devBtn) {
      devBtn.onclick = () => {
        if (devBtn.disabled) return;
        showDeveloper = !showDeveloper;
        if (showDeveloper) showAdvanced = true;
        render();
      };
    }

    const engSel = host.querySelector('#ss-engine-sel');
    if (engSel) {
      engSel.onchange = async () => {
        const nextEng = engSel.value;
        engSel.disabled = true;
        await writeQueue.runExclusive(async () => {
          batchPreModInfo.clear();
          const scrollSnap = captureScrollState(host);
          inFlightCommits += 1;
          try {
            const res = await apiPost('/api/slicer/engine', { engine_id: nextEng });
            if (res?.state) {
              recordHandledStateRev(res.state);
              suppressWorkspaceRefresh = true;
              try {
                onStateUpdated?.(res.state);
              } finally {
                suppressWorkspaceRefresh = false;
              }
            }
            pendingExternalForceSchema = false;
            pendingExternalRefresh = false;
            await refresh({ forceSchema: true, scrollSnap });
            const nm = res?.slicer_engine?.name || nextEng;
            const vr = res?.slicer_engine?.version ? ` ${res.slicer_engine.version}` : '';
            toast(`Slicer switched to ${nm}${vr}`, 1800);
          } catch (err) {
            toast(`Failed to switch slicer: ${err.message}`, 2400);
            await refresh({ forceSchema: true });
          } finally {
            inFlightCommits = Math.max(0, inFlightCommits - 1);
            flushPendingExternalRefresh();
          }
        });
      };
    }

    const pSel = host.querySelector('#ss-preset-sel');
    if (pSel) pSel.onchange = () => applyPreset(pSel.value, true);

    const tabsEl = host.querySelector('.ss-cat-tabs');
    if (tabsEl) {
      tabsEl.addEventListener('wheel', (e) => {
        if (Math.abs(e.deltaY) > Math.abs(e.deltaX) && tabsEl.scrollWidth > tabsEl.clientWidth) {
          e.preventDefault();
          tabsEl.scrollLeft += e.deltaY;
        }
      }, { passive: false });
    }

    host.querySelectorAll('.ss-cat-tab').forEach((btn) => {
      btn.onclick = () => {
        const prevLeft = host.querySelector('.ss-cat-tabs')?.scrollLeft || 0;
        activeTab = btn.dataset.tab || 'essentials';
        revertedRows.clear();
        render({ resetScroll: true });
        const nextTabs = $('settings-panel-host')?.querySelector('.ss-cat-tabs');
        if (nextTabs) {
          nextTabs.scrollLeft = prevLeft;
          const activeBtn = nextTabs.querySelector('.ss-cat-tab.active');
          activeBtn?.scrollIntoView?.({ behavior: 'smooth', block: 'nearest', inline: 'nearest' });
        }
      };
    });

    const cancelBtn = host.querySelector('#ss-btn-cancel');
    if (cancelBtn) cancelBtn.onclick = () => cancelSessionEdits();

    const resliceBtn = host.querySelector('#ss-btn-reslice');
    if (resliceBtn) {
      resliceBtn.onclick = () => {
        awaitingSliceComplete = true;
        onStartSlice?.(activePlateId());
      };
    }

    const body = host.querySelector('#ss-scroll-body');
    if (body) {
      body.addEventListener('click', (e) => {
        const lblBtn = e.target.closest('.ss-lbl-btn');
        if (lblBtn) {
          toggleRowHelpAccordion(lblBtn.closest('.ss-row'));
          return;
        }

        const jumpBtn = e.target.closest('[data-jump-key]');
        if (jumpBtn?.dataset.jumpKey) {
          const { target } = readRowTarget(jumpBtn);
          jumpToSettingInContext(jumpBtn.dataset.jumpKey, target);
          return;
        }

        const secJumpBtn = e.target.closest('.ss-sec-jump');
        if (secJumpBtn?.dataset.jumpSecScope) {
          jumpToSectionScope(secJumpBtn.dataset.jumpSecScope, {
            plateNum: secJumpBtn.dataset.jumpSecPlate ? Number(secJumpBtn.dataset.jumpSecPlate) : null,
            objectId: secJumpBtn.dataset.jumpSecOid || null,
          });
          return;
        }

        if (e.target.closest('[data-search-broaden]')) {
          modifiedOnly = false;
          revertedRows.clear();
          render({ resetScroll: true });
          return;
        }

        if (e.target.closest('[data-search-clear]')) {
          searchQuery = '';
          render({ resetScroll: true });
          return;
        }

        const ubtn = e.target.closest('.ss-undo-btn');
        if (ubtn?.dataset.undoRowId) {
          undoRevertedRow(ubtn.dataset.undoRowId);
          return;
        }

        const rbtn = e.target.closest('.ss-reset-btn');
        if (rbtn?.dataset.resetKey) {
          const { target, rowId } = readRowTarget(rbtn);
          commitPatch({ [rbtn.dataset.resetKey]: null }, {
            target,
            anchorRowId: rowId,
            successToast: 'Reset to default',
          });
          return;
        }

        const focusBtn = e.target.closest('[data-focus-oid]');
        if (focusBtn?.dataset.focusOid) {
          onFocusObject?.(focusBtn.dataset.focusOid);
          return;
        }

        const resetSecBtn = e.target.closest('.ss-sec-reset');
        if (resetSecBtn?.dataset.resetSecKeys) {
          const keys = resetSecBtn.dataset.resetSecKeys.split(',').filter(Boolean);
          const target = {
            scope: resetSecBtn.dataset.resetSecScope || 'project',
            plate_num: resetSecBtn.dataset.resetSecPlate ? Number(resetSecBtn.dataset.resetSecPlate) : null,
            object_id: resetSecBtn.dataset.resetSecOid || null,
            part_id: resetSecBtn.dataset.resetSecPid || null,
          };
          resetSection(
            target,
            keys,
            resetSecBtn.dataset.resetSecLabel || target.scope,
            resetSecBtn.dataset.resetSecFocus || null,
          );
          return;
        }

        const cbtn = e.target.closest('.ss-child-pill');
        if (cbtn?.dataset.childKey) {
          // Deep-link straight to Mod view prefiltered to this setting so all N overrides are visible together
          modifiedOnly = true;
          searchQuery = cbtn.dataset.childLabel || cbtn.dataset.childKey;
          revertedRows.clear();
          render({ resetScroll: true });
        }
      });

      bindFieldControlEvents(body, {
        getField: (k) => fieldByKey.get(k),
        getValue: (k, el) => {
          const { target } = readRowTarget(el);
          return getValueForTarget(k, target);
        },
        onCommit: (k, v, el) => {
          const { target, rowId } = readRowTarget(el);
          commitPatch({ [k]: v }, { target, anchorRowId: rowId });
        },
        onOpenCodeEditor: (f, v, el) => openCodeModal(f, v, el),
      });
    }
  }

  function bindEvents() {
    $('slicer-code-close')?.addEventListener('click', closeCodeModal);
    $('slicer-code-cancel')?.addEventListener('click', closeCodeModal);
    $('slicer-code-save')?.addEventListener('click', async () => {
      if (!codeModalField) return;
      const field = codeModalField;
      const key = field.key;
      const target = codeModalTarget;
      const rowId = codeModalRowId;
      const rawVal = $('slicer-code-text')?.value ?? '';
      const curVal = getValueForTarget(key, target);
      const val = preserveListShape(curVal, rawVal, field);
      closeCodeModal();
      await commitPatch({ [key]: val }, { target, anchorRowId: rowId, successToast: `Saved ${key}` });
    });
  }

  function setVisible(on) {
    visible = Boolean(on);
    if (!visible) {
      clearTimeout(searchTimer);
      searchTimer = null;
    } else {
      refresh();
    }
  }

  function onSelectionChanged() {
    if (!visible) return;
    const sel = selectedObj();
    if (scope === 'object' && sel?.object_id == null) scope = 'project';
    refresh();
  }

  function onWorkspaceStateChanged(forceSchema = false) {
    if (suppressWorkspaceRefresh) return;
    const st = getState();
    if (!visible) {
      syncSessionLifecycle();
      return;
    }
    if (inFlightCommits > 0) {
      if (forceSchema) pendingExternalForceSchema = true;
      if (!isDuplicateStateEcho(st)) pendingExternalRefresh = true;
      return;
    }
    if (!forceSchema && isDuplicateStateEcho(st)) return;
    recordHandledStateRev(st);
    refresh({ forceSchema });
  }

  return {
    bindEvents,
    setVisible,
    refresh,
    onSelectionChanged,
    onWorkspaceStateChanged,
    isCodeModalOpen: () => Boolean($('slicer-code-modal') && !$('slicer-code-modal').classList.contains('hidden')),
    closeCodeModal,
  };
}
