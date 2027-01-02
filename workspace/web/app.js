// Shared Workspace Controller — coordinates SSE two-way sync, Slice Explorer,
// Filament-first Assembly Color Studio (unified Swatch Picker popover for parts & groups),
// Shared Filament Catalog, My Spools, Live AMS, and Shared Pins.

import { AssemblyView } from './assembly_view.js';
import { createPlatesUI } from './plates_ui.js';
import { createPrintUI } from './print_ui.js';
import { createDashboardUI } from './dashboard_ui.js';
import { createHistoryUI } from './history_ui.js';
import { createOpenProjectUI } from './open_project_ui.js';
import { createProjectDetailsModal } from './project_details.js';
import { createSettingsUI } from './settings_ui.js';
import { createRemoteAccessUI } from './remote_access_ui.js';
import { installTouchScrollGuard } from './ui_motion.js';
import { createProgressBarManager } from './progress_bar.js';
import { initTelemetry, setTelemetryBreadcrumb } from './telemetry.js';
import {
  assemblyObjKey,
  createModeCoordinator,
  describeAssemblySelection,
  escHtml,
  expandAssemblySelectionIds,
  hashBufPose,
  safeCssColor,
  safeClassToken,
  showToast as toast,
} from './shared/utils.js';
import { apiGet, apiPost } from './shared/api.js';
import { printerAssetForModel, printerStatusMeta } from './shared/printer_ui_helpers.js';
import {
  CACHE_SCHEMA_VER,
  blobCache,
  buildPlateKey,
  buildPrintThumbSig,
  withVersionParam,
  cachedJson,
  cachedBuffer,
  loadCachedThumb,
  saveCachedThumb,
} from './blob_cache.js';
import { createFilamentStudio } from './filament_studio.js';
import { createAssemblyTools } from './assembly_tools.js';
import { createGcodeInspector } from './gcode_inspector.js';
import { createPinController } from './pin_controller.js';
import { createSubpartDrillController } from './subpart_drill.js';
import { createSseSyncController } from './sse_sync.js';
import { createNavStore, extractNavTarget, sameNavTarget } from './shared/nav_store.js';
import { saveUiNavState, clearUiNavState, loadUiNavState } from './shared/ui_nav_state.js';
import { bindHoldRepeat, createScrubbers } from './scrubbers.js';

const $ = (id) => document.getElementById(id);

let state = null;
let lastActivePrinterId = null;
let settingsUI = null;
let sidebarPrintersOverview = [];
let sliceMeta = null;
let asmMeta = null;
let printMeta = null;
let loadedAsmFile = null;
let loadedAsmKey = null;
let loadedAsmGeoKey = null;
let asmEditQueue = Promise.resolve();
let pendingAsmEditCount = 0;
let loadedPlateKey = null;
let multiSelectMode = false;
let activeCanvasMode = 'idle'; // 'idle' | 'multi_select' | 'subpart' | 'pose' | 'snap_face' | 'snap_point' | 'measure' | 'steps' | 'dup' | 'scale'

const canvasMode = createModeCoordinator({
  idle: 'idle',
  handlers: {
    multi_select: { exit: () => _exitMultiSelectMode() },
    subpart: { exit: () => subpartDrill?.exitSubPartDrill?.() },
    pose: { exit: () => asmTools?.closePoseDock?.({ revert: true }) },
    snap_face: { exit: () => asmTools?.closeSnapMode?.() },
    snap_point: { exit: () => asmTools?.closeSnapMode?.() },
    measure: { exit: () => asmTools?.closeMeasureMode?.() },
    steps: { exit: () => asmTools?.closeStepsMode?.() },
    dup: { exit: () => platesUI?.closeDupDock?.(true) },
    scale: { exit: () => platesUI?.closeScaleDock?.(true, { revert: true }) },
  },
});

function setCanvasMode(nextMode, payload) {
  activeCanvasMode = canvasMode.setMode(nextMode, payload);
  return activeCanvasMode;
}

function exitCanvasMode(expectedMode = null, opts = undefined) {
  activeCanvasMode = canvasMode.exitMode(expectedMode, opts);
  return activeCanvasMode;
}

function _exitMultiSelectMode() {
  if (!multiSelectMode) return;
  multiSelectMode = false;
  platesUI?.renderSelectionUI?.();
  renderContextChip();
}

function setMultiSelectMode(on) {
  const next = Boolean(on);
  if (multiSelectMode === next) return;
  if (next) {
    setCanvasMode('multi_select');
    multiSelectMode = true;
    filamentStudio?.closePopover?.();
    platesUI?.closeContextMenu?.();
    asmTools?.closeContextMenu?.();
    platesUI?.renderSelectionUI?.();
    renderContextChip();
  } else {
    multiSelectMode = false;
    exitCanvasMode('multi_select');
    platesUI?.renderSelectionUI?.();
    renderContextChip();
  }
}
let loadedPrintSig = null;
let loadedGeometrySig = null;
let inFlightPrintLoad = null; // { key, promise } to deduplicate concurrent SSE loaded + slice_progress(done)
let worldThumbs = { assembly: null, print: null };
let worldThumbSigs = { assembly: null, print: null };

let navStore = null;

function buildAsmKey(st) {
  if (!st || !st.has_assembly_world) return '';
  const pid = st.assembly_project_id || st.active_project_id || '';
  if (st.assembly_is_project && st.assembly_sig) return `${pid}|${st.assembly_sig}`;
  return `${pid}|${st.assembly_file || ''}|${st.assembly_sig || ''}`;
}

function buildAsmGeoKey(st) {
  if (!st || !st.has_assembly_world) return '';
  const pid = st.assembly_project_id || st.active_project_id || '';
  if (st.assembly_is_project && st.assembly_geo_sig) return `${pid}|${st.assembly_geo_sig}`;
  return `${pid}|${st.assembly_file || ''}|${st.assembly_geo_sig || st.assembly_sig || ''}`;
}

function enqueueAsmEdit(fn) {
  pendingAsmEditCount += 1;
  updateUndoRedoBtns();
  const run = async () => fn();
  const next = asmEditQueue.then(run, run).finally(() => {
    pendingAsmEditCount = Math.max(0, pendingAsmEditCount - 1);
    updateUndoRedoBtns();
  });
  asmEditQueue = next;
  return next;
}
let loadingProgressTimer = null;
let loadingHideSeq = 0;
let restorePollTimer = null;
const loadProgMgr = createProgressBarManager();
const APP_LOAD_KEY = 'app_load';
const APP_LOAD_STEPS = [
  { id: 'connect', timeoutMs: 8000 },
  { id: 'mesh', timeoutMs: 12000 },
  { id: 'slice', timeoutMs: 18000 },
  { id: 'build', timeoutMs: 8000 },
];
let pinController = null;
let subpartDrill = null;
let sseSync = null;
let undoStack = [];
let redoStack = [];
let mobDrawer = null; // 'left' | 'right' | null
let hudHidden = false;
let printHiddenParts = new Set();
let bgWorldPromise = null;
let bgWorldName = null;

function isMobileViewport() {
  return window.innerWidth <= 900;
}

function setHudHidden(hidden) {
  hudHidden = !!hidden;
  if (hudHidden) {
    if (mobDrawer) setMobDrawer(null);
    $('color-menu-pop')?.classList.add('hidden');
    $('btn-color-menu')?.classList.remove('active');
  }
  document.body.classList.toggle('hud-hidden', hudHidden);
}

function toggleHud() {
  if (mobDrawer) {
    setMobDrawer(null);
    return;
  }
  if (filamentStudio?.isPopoverOpen?.()) {
    filamentStudio.closePopover();
    return;
  }
  if (asmTools?.isPickModeActive?.()) return;
  const cmPop = $('color-menu-pop');
  if (cmPop && !cmPop.classList.contains('hidden')) {
    closeColorMenu();
    return;
  }
  setHudHidden(!hudHidden);
}

function showGesturePill(label) {
  const el = $('gesture-pill');
  if (!el) return;
  if (label) {
    el.textContent = label;
    el.classList.remove('hidden');
  } else {
    el.classList.add('hidden');
  }
}

let uiNavRestored = false;
let suppressUiNavWrites = false;
let historySlicerCtx = null;

function persistUiNav(nav) {
  if (suppressUiNavWrites) return;
  if (nav) {
    saveUiNavState(nav);
  } else {
    if (historySlicerCtx || historyUI?.isOpen?.() || dashboardUI?.isOpen?.() || printUI?.isDrawerOpen?.()) return;
    if (mobDrawer && isMobileViewport()) {
      saveUiNavState({ surface: 'mob-drawer', drawer: mobDrawer });
    } else {
      clearUiNavState();
    }
  }
}

function setMobDrawer(which) {
  const prev = mobDrawer;
  mobDrawer = which || null;
  if (mobDrawer && hudHidden) setHudHidden(false);
  $('left-panel').classList.toggle('mob-open', mobDrawer === 'left');
  $('right-panel').classList.toggle('mob-open', mobDrawer === 'right');
  $('mob-scrim').classList.toggle('hidden', !mobDrawer);
  $('btn-mob-left')?.classList.toggle('active', mobDrawer === 'left');
  $('btn-mob-right')?.classList.toggle('active', mobDrawer === 'right');
  if (prev && !mobDrawer) {
    setTimeout(syncViewportHeight, 220);
  } else if (mobDrawer) {
    setTimeout(syncViewportHeight, 60);
  }
  if (!historySlicerCtx && !historyUI?.isOpen?.() && !dashboardUI?.isOpen?.() && !printUI?.isDrawerOpen?.()) {
    if (mobDrawer && isMobileViewport()) persistUiNav({ surface: 'mob-drawer', drawer: mobDrawer });
    else if (prev && !mobDrawer) persistUiNav(null);
  }
}

function loadingStepFromHint(pctOrStage) {
  if (typeof pctOrStage === 'string') return pctOrStage;
  const n = Number(pctOrStage);
  if (Number.isNaN(n) || n < 12) return 'connect';
  if (n < 50) return 'mesh';
  if (n < 80) return 'slice';
  return 'build';
}

let workspaceBooted = false;

const canvasProgress = (() => {
  let owner = null;
  let onYield = null;
  const PRIORITY = { load: 1, slice: 2 };
  const els = () => ({
    card: $('canvas-progress'),
    title: $('cp-title'),
    sub: $('cp-sub'),
    fill: $('cp-fill'),
    pct: $('cp-pct'),
    acts: $('cp-acts'),
  });

  function claim(nextOwner, { title = null, sub = null, showActs = false, onRelease = null } = {}) {
    const refs = els();
    if (!refs.card) return null;
    const curPrio = PRIORITY[owner] || 0;
    const nextPrio = PRIORITY[nextOwner] || 0;
    if (owner && owner !== nextOwner && !refs.card.classList.contains('hidden') && nextPrio < curPrio) {
      return null;
    }
    const changed = (owner !== nextOwner) || refs.card.classList.contains('hidden');
    if (owner && owner !== nextOwner && typeof onYield === 'function') {
      const cb = onYield;
      onYield = null;
      cb();
    }
    owner = nextOwner;
    onYield = typeof onRelease === 'function' ? onRelease : null;
    refs.card.dataset.owner = nextOwner;
    refs.card.classList.remove('hidden');
    if (refs.acts) refs.acts.classList.toggle('hidden', !showActs);
    if (title != null && refs.title) refs.title.textContent = title;
    if (sub != null && refs.sub) refs.sub.textContent = sub;
    return { changed, ...refs };
  }

  function release(curOwner, { hide = true } = {}) {
    const { card, fill, pct } = els();
    if (owner !== curOwner) return false;
    owner = null;
    onYield = null;
    loadProgMgr.unbindElements(fill, pct);
    if (card) {
      if (hide) card.classList.add('hidden');
      delete card.dataset.owner;
    }
    return true;
  }

  function isOwner(checkOwner) {
    return owner === checkOwner;
  }

  function isVisible() {
    const { card } = els();
    return Boolean(card && !card.classList.contains('hidden'));
  }

  return { claim, release, isOwner, isVisible, els };
})();

function dismissLaunchCurtain() {
  workspaceBooted = true;
  $('loading-overlay')?.classList.add('hidden');
}

function showLoading(title, pct = null, sub = '') {
  $('empty-state')?.classList.add('hidden');
  if (!workspaceBooted) {
    const ov = $('loading-overlay');
    if (ov) {
      ov.classList.remove('hidden');
      const sp = $('loading-spin-label');
      if (sp && title != null) sp.textContent = title;
    }
    return;
  }
  const claimed = canvasProgress.claim('load', {
    title,
    sub,
    showActs: false,
    onRelease: () => {
      loadProgMgr.clear(APP_LOAD_KEY);
      loadingHideSeq += 1;
    },
  });
  if (!claimed) return;
  loadingHideSeq += 1;
  if (claimed.changed) {
    loadProgMgr.clear(APP_LOAD_KEY);
  }
  const ctrl = loadProgMgr.ensure(APP_LOAD_KEY, { steps: APP_LOAD_STEPS });
  if (pct != null) {
    ctrl.setActiveStep(loadingStepFromHint(pct));
  }
  loadProgMgr.bind(APP_LOAD_KEY, claimed.fill, claimed.pct);
  printUI?.updateAutoSlicePill?.();
}

function hideLoading({ immediate = false } = {}) {
  dismissLaunchCurtain();
  clearTimeout(loadingProgressTimer);
  loadingProgressTimer = null;
  if (!canvasProgress.isOwner('load')) return;
  const hideNow = () => {
    if (!canvasProgress.release('load')) return;
    loadProgMgr.clear(APP_LOAD_KEY);
    printUI?.updateAutoSlicePill?.();
  };
  if (immediate || !canvasProgress.isVisible()) {
    loadingHideSeq += 1;
    hideNow();
    return;
  }
  const myHideSeq = ++loadingHideSeq;
  loadProgMgr.complete(APP_LOAD_KEY, () => {
    if (myHideSeq !== loadingHideSeq) return;
    hideNow();
  });
}

let optimisticPlateCanUndo = false;

let saveRetryInFlight = false;
let lastShownRecoveryWarning = null;

function maybeShowRecoveryWarning(st) {
  const warn = st?.recovery_warning ? String(st.recovery_warning).trim() : '';
  if (!warn) {
    lastShownRecoveryWarning = null;
    return;
  }
  if (warn !== lastShownRecoveryWarning) {
    lastShownRecoveryWarning = warn;
    toast(warn, 6000);
  }
}

function renderSaveStatusBar() {
  const bar = $('save-error-bar');
  if (!bar) return;
  const ss = state?.save_status;
  const isErr = Boolean(ss && ss.state === 'error');
  bar.classList.toggle('hidden', !isErr);
  if (!isErr) return;
  const sub = $('save-error-sub');
  if (sub) {
    const detail = ss.error ? String(ss.error) : 'Disk write failed';
    sub.textContent = `${detail} — edits are kept safely in memory & journal.`;
  }
  $('btn-save-retry')?.classList.toggle('hidden', saveRetryInFlight);
  $('save-error-status')?.classList.toggle('hidden', !saveRetryInFlight);
}

function updateUndoRedoBtns() {
  const pill = $('canvas-top-right-hud');
  const u = $('btn-undo');
  const r = $('btn-redo');
  const inAsm = Boolean(state?.world === 'assembly' && state?.has_assembly_world);
  const inPrintModel = Boolean(state?.world === 'print' && state?.has_print_world && state?.plate_view === '3d_model');
  if (pill) pill.classList.toggle('hidden', !(inAsm || inPrintModel));
  if (inAsm) {
    if (platesUI?.isUndoRedoBusy?.()) {
      if (u) u.disabled = true;
      if (r) r.disabled = true;
    } else {
      const canSessionUndo = Boolean(state?.assembly_is_project && (state?.can_undo || pendingAsmEditCount > 0));
      const canSessionRedo = Boolean(state?.assembly_is_project && state?.can_redo);
      const canPoseUndo = Boolean(asmTools?.hasActivePosePreview?.());
      const canSubUndo = !state?.assembly_is_project && Boolean(subpartDrill?.hasUndo?.());
      if (u) u.disabled = !(canPoseUndo || canSubUndo || undoStack.length > 0 || canSessionUndo);
      if (r) r.disabled = !(redoStack.length > 0 || canSessionRedo);
    }
  } else if (inPrintModel) {
    if (platesUI?.isUndoRedoBusy?.()) {
      if (u) u.disabled = true;
      if (r) r.disabled = true;
    } else {
      const canPoseUndo = Boolean(asmTools?.hasActivePosePreview?.());
      if (u) u.disabled = !(canPoseUndo || state?.can_undo || optimisticPlateCanUndo);
      if (r) r.disabled = !state?.can_redo;
    }
  } else {
    if (u) u.disabled = true;
    if (r) r.disabled = true;
  }
}

function pushUndoSnapshot() {
  if (!state?.palette) return;
  undoStack.push(JSON.parse(JSON.stringify(state.palette)));
  if (undoStack.length > 50) undoStack.shift();
  redoStack = [];
  updateUndoRedoBtns();
}

function doUndo() {
  if (!undoStack.length || !state) return;
  redoStack.push(JSON.parse(JSON.stringify(state.palette)));
  const prev = undoStack.pop();
  state.palette = prev;
  asmView.applyPalette(prev);
  filamentStudio.renderColorGroups();
  filamentStudio.renderPartList();
  filamentStudio.renderSelectedPartControls();
  updateUndoRedoBtns();
  pushState({ palette: prev });
  toast('Undid color change', 1500);
}

function doRedo() {
  if (!redoStack.length || !state) return;
  undoStack.push(JSON.parse(JSON.stringify(state.palette)));
  const next = redoStack.pop();
  state.palette = next;
  asmView.applyPalette(next);
  filamentStudio.renderColorGroups();
  filamentStudio.renderPartList();
  filamentStudio.renderSelectedPartControls();
  updateUndoRedoBtns();
  pushState({ palette: next });
  toast('Redid color change', 1500);
}

const asmView = new AssemblyView($('assembly-host'), {
  onRender: () => asmTools?.updateSnapRotHandle?.(),
  onCameraChange: (cam) => pushStateDebounced({ camera_assembly: cam }, 200),
  isSubPartMode: () => Boolean(subpartDrill?.isActive?.()),
  onDoubleTapPart: (cx, cy) => subpartDrill.enterSubPartAt(cx, cy, 'assembly'),
  onSubPartTap: (cx, cy) => subpartDrill.handleSubPartTap(cx, cy, 'assembly'),
  onGizmoDragStart: (axis) => asmTools?.handleGizmoDragStart?.(axis),
  onGizmoRotate: (axis, deg) => asmTools?.handleGizmoRotate?.(axis, deg),
  onGizmoZLift: (dz) => asmTools?.handleGizmoZLift?.(dz),
  onGizmoDragEnd: (axis) => asmTools?.handleGizmoDragEnd?.(axis),
  onGizmoDragCancel: (axis) => asmTools?.handleGizmoDragCancel?.(axis),
  onGizmoEmptyTap: () => asmTools?.commitPoseAndClose?.(),
  onSelectPart: (pid, additive = false) => {
    filamentStudio.closePopover();
    if (!pid) {
      subpartDrill.clearGroupDrillKey();
      asmView.selectParts([]);
    } else {
      // SSOT expansion: expands across sibling sub-parts of (object_id, instance_id) AND Rigid Groups
      // unless currently drilled into that individual member part!
      const groups = Array.isArray(state?.assembly_groups) ? state.assembly_groups : [];
      const hitPart = (asmMeta?.parts || []).find((p) => p.id === pid);
      const hitKey = assemblyObjKey(hitPart);
      if (subpartDrill.getGroupDrillKey() && hitKey !== subpartDrill.getGroupDrillKey()) {
        subpartDrill.clearGroupDrillKey();
      }
      const pickIds = (state?.assembly_is_project && asmMeta?.parts)
        ? expandAssemblySelectionIds([pid], asmMeta.parts, groups, { drilledObjKey: subpartDrill.getGroupDrillKey() })
        : [pid];
      if (additive) {
        subpartDrill.clearGroupDrillKey();
        const next = new Set(asmView.selectedIds);
        const allIn = pickIds.every((id) => next.has(id));
        for (const id of pickIds) { if (allIn) next.delete(id); else next.add(id); }
        asmView.selectParts([...next]);
      } else {
        asmView.selectParts(pickIds);
      }
    }
    filamentStudio.renderAll();
    renderPlateList();
    pushState({ selection: { part_id: asmView.selectedPartId } });
  },
  onHoldTapMultiSelect: (pid) => {
    if (!pid) return;
    filamentStudio.closePopover();
    subpartDrill.clearGroupDrillKey();
    const groups = Array.isArray(state?.assembly_groups) ? state.assembly_groups : [];
    const pickIds = (state?.assembly_is_project && asmMeta?.parts)
      ? expandAssemblySelectionIds([pid], asmMeta.parts, groups)
      : [pid];
    const next = new Set(asmView.selectedIds);
    const anyIn = pickIds.some((id) => next.has(id));
    for (const id of pickIds) { if (anyIn) next.delete(id); else next.add(id); }
    asmView.selectParts([...next]);
    filamentStudio.renderAll();
    asmTools?.syncHudToolButtons?.();
    renderPlateList();
    pushState({ selection: { part_id: asmView.selectedPartId } });
  },
  onPartsDiscovered: (parts) => {
    if (!state || state.assembly_is_project) return;
    const pal = { ...(state.palette || {}) };
    for (const p of parts) {
      if (!pal[p.id]) pal[p.id] = { name: p.name, hex: p.color_hex, finish: p.finish, filament: '', ams_slot: null };
    }
    state.palette = pal;
    filamentStudio.renderColorGroups();
    filamentStudio.renderPartList();
    pushState({ palette: pal });
  },
  onDropPin: (pin) => pinController.dropAndCreatePin(asmView, { ...pin, mode: 'assembly', camera: asmView.getCameraState() }),
  onPartTransformCommit: (transforms, rollbackFn) => {
    if (!state?.assembly_is_project || !Array.isArray(transforms) || !transforms.length) {
      if (typeof rollbackFn === 'function') rollbackFn();
      return;
    }
    enqueueAsmEdit(async () => {
      try {
        const d = await apiPost('/api/assembly/transform', {
          plate_id: state.active_plate_id || null,
          transforms,
        });
        if (d.state) {
          state = { ...(state || {}), ...d.state };
          loadedAsmKey = buildAsmKey(state);
          loadedAsmGeoKey = buildAsmGeoKey(state);
          advanceContiguousStateRev(d.state);
        }
        if (d.assembly_meta) {
          asmMeta = d.assembly_meta;
          asmView.syncPartMetadata(asmMeta);
        } else {
          for (const rec of asmView.partMeshes.values()) {
            if (rec?.mesh && rec.basePos) rec.basePos.copy(rec.mesh.position);
          }
        }
        renderSaveStatusBar();
        updateUndoRedoBtns();
      } catch (err) {
        if (typeof rollbackFn === 'function') rollbackFn();
        toast(`Assembly move failed: ${err.message}`, 2800);
      }
    });
  },
  onSelectPin: (pin, sx, sy) => pinController.openPinPopover({ ...pin, screenX: sx, screenY: sy }),
  onStartMovePin: (pin) => pinController.beginPinMoveFromView(pin),
  onMovePin: (pin, dropInfo, rollbackFn) => pinController.commitPinReposition(asmView, pin, dropInfo, rollbackFn),
  onCancelMovePin: (pin) => pinController.cancelPinMoveFromView(asmView, pin),
  onDoubleClickPin: (pin) => pinController.zoomIntoPin(pin),
  onToggleHud: () => toggleHud(),
  onGestureMode: (lbl) => showGesturePill(lbl),
  getVisibleInsets: () => visibleCanvasInsets('assembly'),
  isPickModeActive: () => Boolean(asmTools?.isPickModeActive?.()),
  isMeasureActive: () => Boolean(asmTools?.isMeasureOpen?.()),
  isMultiSelectMode: () => multiSelectMode,
  onSurfacePick: (cx, cy, isTouch) => Boolean(asmTools?.handleSurfacePick?.(cx, cy, isTouch)),
  onMeasureDragStart: (slot, cx, py, isTouch) => asmTools?.handleMeasureDragStart?.(slot, cx, py, isTouch),
  onMeasureDragMove: (slot, cx, py, isTouch) => asmTools?.handleMeasureDragMove?.(slot, cx, py, isTouch),
  onMeasureDragEnd: (slot, cx, py, isTouch, cancelled) => asmTools?.handleMeasureDragEnd?.(slot, cx, py, isTouch, cancelled),
}, { meshBaseUrl: '/api/assembly/mesh', buildPlateMode: false });

let platesUI = null;
let printUI = null;
let asmTools = null;

const printView = new AssemblyView($('print-host'), {
  onRender: () => platesUI?.updateZHandlePosition?.(),
  onCameraChange: (cam) => {
    pushStateDebounced({ camera_print: cam }, 200);
    scrubbers.scheduleRegionPatchFetch();
  },
  onSelectPart: (pid, additive = false) => {
    platesUI?.closeContextMenu();
    const groupIds = pid ? (platesUI?.expandObjectIds ? platesUI.expandObjectIds(pid) : [pid]) : [];
    if (!pid) {
      printView.selectParts([]);
    } else if (additive) {
      const next = new Set(printView.selectedIds);
      const anySelected = groupIds.some((id) => next.has(id));
      if (anySelected) groupIds.forEach((id) => next.delete(id));
      else groupIds.forEach((id) => next.add(id));
      printView.selectParts([...next]);
    } else {
      printView.selectParts(groupIds);
    }
    platesUI?.renderPlatesDrawer();
    platesUI?.renderSelectionUI();
    filamentStudio.renderColorGroups();
    filamentStudio.renderSelectedPartControls();
    syncMeshViewUi();
  },
  onPartDragLive: () => platesUI?.evaluateLiveViolations?.(),
  onPartTransformCommit: (transforms, rollbackFn) => platesUI?.handlePartTransformCommit(transforms, rollbackFn),
  onPartContextMenu: (pid, x, y) => platesUI?.openContextMenu(pid, x, y),
  onHoldTapMultiSelect: (pid) => platesUI?.handleHoldTapMultiSelect(pid),
  onPartsDiscovered: () => {},
  onDropPin: (pin) => {
    const pv = state?.plate_view === '3d_sliced' ? '3d_sliced' : '3d_model';
    const curLay = pv === '3d_sliced' ? scrubbers.getLayerList()[scrubbers.getActiveLayerIdx()]?.layer ?? null : null;
    const curSeg = pv === '3d_sliced' ? (scrubbers.getActiveLayerProg() < scrubbers.getActiveLayerSegMax() ? scrubbers.getActiveLayerProg() : null) : null;
    pinController.dropAndCreatePin(printView, {
      ...pin,
      mode: 'print',
      plate_view: pv,
      layer: pv === '3d_sliced' ? (pin.layer ?? curLay) : null,
      seg_in_layer: pv === '3d_sliced' ? (pin.seg_in_layer ?? curSeg) : null,
      camera: printView.getCameraState(),
    });
  },
  onSelectPin: (pin, sx, sy) => pinController.openPinPopover({ ...pin, screenX: sx, screenY: sy }),
  onStartMovePin: (pin) => pinController.beginPinMoveFromView(pin),
  onMovePin: (pin, dropInfo, rollbackFn) => pinController.commitPinReposition(printView, pin, dropInfo, rollbackFn),
  onCancelMovePin: (pin) => pinController.cancelPinMoveFromView(printView, pin),
  onDoubleClickPin: (pin) => pinController.zoomIntoPin(pin),
  onToggleHud: () => toggleHud(),
  onGestureMode: (lbl) => showGesturePill(lbl),
  getVisibleInsets: () => visibleCanvasInsets('print'),
  isPickModeActive: () => Boolean(asmTools?.isPickModeActive?.()),
  isMeasureActive: () => Boolean(asmTools?.isMeasureOpen?.()),
  isMultiSelectMode: () => multiSelectMode,
  isSubPartMode: () => Boolean(subpartDrill?.isActive?.()),
  onDoubleTapPart: (cx, cy) => subpartDrill.enterSubPartAt(cx, cy, 'print'),
  onSubPartTap: (cx, cy) => subpartDrill.handleSubPartTap(cx, cy, 'print'),
  onGizmoDragStart: (axis) => asmTools?.handleGizmoDragStart?.(axis),
  onGizmoRotate: (axis, deg) => asmTools?.handleGizmoRotate?.(axis, deg),
  onGizmoZLift: (dz) => asmTools?.handleGizmoZLift?.(dz),
  onGizmoDragEnd: (axis) => asmTools?.handleGizmoDragEnd?.(axis),
  onGizmoDragCancel: (axis) => asmTools?.handleGizmoDragCancel?.(axis),
  onGizmoEmptyTap: () => asmTools?.commitPoseAndClose?.(),
  onSurfacePick: (cx, cy, isTouch) => Boolean(asmTools?.handleSurfacePick?.(cx, cy, isTouch)),
  onMeasureDragStart: (slot, cx, py, isTouch) => asmTools?.handleMeasureDragStart?.(slot, cx, py, isTouch),
  onMeasureDragMove: (slot, cx, py, isTouch) => asmTools?.handleMeasureDragMove?.(slot, cx, py, isTouch),
  onMeasureDragEnd: (slot, cx, py, isTouch, cancelled) => asmTools?.handleMeasureDragEnd?.(slot, cx, py, isTouch, cancelled),
  canTouchJumpSlice: () => !hudHidden && scrubbers.getActiveLayerSegMax() > 0,
  onPickSliceMove: async (mv) => {
    if (mv.layerIdx !== scrubbers.getActiveLayerIdx()) {
      await scrubbers.setActiveLayerIndex(mv.layerIdx, { prog: mv.segInLayer });
    } else {
      scrubbers.setLayerProgression(mv.segInLayer);
    }
    toast(`L${mv.layer} · move ${mv.segInLayer}/${scrubbers.getActiveLayerSegMax()}`, 1200);
  },
}, { meshBaseUrl: '/api/print/mesh', buildPlateMode: true });

let deferredCamPushTimer = null;
let lastLoadedRevKey = '';
let supersededSseLoadCard = false;

navStore = createNavStore({
  onTargetChanged: (prev, next) => {
    sseSync?.cancelPendingPushState?.();
    if (deferredCamPushTimer) {
      clearTimeout(deferredCamPushTimer);
      deferredCamPushTimer = null;
    }
    if (!workspaceBooted) return;
    const structuralChange = (
      prev.world !== next.world
      || prev.projectId !== next.projectId
      || prev.plateId !== next.plateId
    );
    if (structuralChange) {
      if (canvasProgress.isOwner('load')) {
        supersededSseLoadCard = true;
      }
      navStore.abortLoads();
      asmView.cancelLoad();
      printView.cancelLoad();
    }
    resetTransientCanvasUI({
      clearPrintSel: structuralChange || prev.plateView !== next.plateView,
      clearAsmSel: structuralChange,
    });
  },
});

sseSync = createSseSyncController({
  $,
  getState: () => state,
  getNavTarget: () => navStore.getCommitted(),
  getPlateSwitchPending: () => navStore.isPending(),
  getSliceMeta: () => sliceMeta,
  setSliceMeta: (next) => { sliceMeta = next; },
  getAsmMeta: () => asmMeta,
  getPrintMeta: () => printMeta,
  asmView,
  printView,
  active3DView,
  getScrubbers: () => scrubbers,
  getFilamentStudio: () => filamentStudio,
  getPlatesUI: () => platesUI,
  getPrintUI: () => printUI,
  getProjectDetailsUI: () => projectDetailsUI,
  getDashboardUI: () => dashboardUI,
  getHistoryUI: () => historyUI,
  setHudHidden,
  closePinPopover: (opts) => closePinPopover(opts),
  openPinPopover: (pin) => openPinPopover(pin),
  setRightPanelTab,
  isMobileViewport,
  setMobDrawer,
  setPlateView,
  setSliceColorMode,
  updateSliceLegend,
  renderFindingList,
  setSeamsVisible,
  onLoaded: (payload) => handleLoaded(payload),
  onRemoteState: (payload) => applyRemoteState(payload),
  onSupersedeSse: (payload) => {
    if (!payload || navStore.isPending()) return;
    if (!navStore.shouldAcceptServerState(payload)) return;
    const sameBoot = !payload.server_boot_id || !state?.server_boot_id || payload.server_boot_id === state.server_boot_id;
    if (sameBoot && typeof payload.state_rev === 'number' && typeof state?.state_rev === 'number' && payload.state_rev < state.state_rev) {
      return;
    }
    const nextTarget = extractNavTarget(payload);
    const curEff = navStore.effectiveTarget();
    const structuralChange = (
      curEff.world !== nextTarget.world
      || curEff.projectId !== nextTarget.projectId
      || curEff.plateId !== nextTarget.plateId
    );
    if (structuralChange) {
      if (canvasProgress.isOwner('load')) {
        supersededSseLoadCard = true;
      }
      navStore.abortLoads();
      asmView.cancelLoad();
      printView.cancelLoad();
    }
  },
});
const {
  cancelPendingPushState,
  pushStateDebounced,
  pushState,
  isFreshPartialState,
  advanceContiguousStateRev,
} = sseSync;

subpartDrill = createSubpartDrillController({
  getState: () => state,
  setState: (next) => { state = next; },
  getAsmMeta: () => asmMeta,
  getPrintMeta: () => printMeta,
  asmView,
  printView,
  getFilamentStudio: () => filamentStudio,
  getPlatesUI: () => platesUI,
  getAsmTools: () => asmTools,
  setCanvasMode,
  exitCanvasMode,
  enqueueAsmEdit,
  advanceContiguousStateRev,
  renderContextChip,
  renderPlateList,
  renderSaveStatusBar,
  updateUndoRedoBtns,
});

const filamentStudio = createFilamentStudio({
  $,
  toast,
  asmView,
  printView,
  getState: () => state,
  getAsmMeta: () => asmMeta,
  getPrintMeta: () => printMeta,
  isMobileViewport,
  setMobDrawer,
  pushState,
  pushUndoSnapshot,
  renderContextChip,
  onPrintSelectionChanged: () => {
    platesUI?.renderPlatesDrawer();
    platesUI?.renderSelectionUI();
  },
  onAmsUpdated: (prId) => {
    printUI?.invalidatePrinterCache?.(prId || state?.selected_printer_id || null);
    if (printUI?.isDrawerOpen?.()) printUI.refreshContext?.().catch(() => {});
    if (dashboardUI?.isOpen?.()) dashboardUI.refresh?.();
    renderPlateList();
  },
  onAssemblyThumbUpdated: (thumb) => {
    worldThumbs.assembly = thumb;
    worldThumbSigs.assembly = state?.assembly_sig || null;
    if (state?.assembly_sig) saveCachedThumb('assembly', state.assembly_sig, thumb);
    updateWorldPip();
  },
  onApplyProjectColor: async ({ targets, hex, finish, material, filament, colorName }) => {
    renderPlateList();
    try {
      const d = await apiPost('/api/plates/parts/color', {
        plate_id: state?.active_plate_id || null,
        targets,
        hex,
        finish,
        material,
        filament,
      });
      if (d.state) {
        state = { ...(state || {}), ...d.state };
        if (state.world === 'assembly') loadedAsmKey = buildAsmKey(state);
        if (state.print_sig) loadedPrintSig = state.print_sig;
        advanceContiguousStateRev(d.state);
        platesUI?.renderPlatesDrawer?.();
        renderContextChip();
        renderSaveStatusBar();
        updateUndoRedoBtns();
        printUI?.updateTopbarPrintBtn?.();
      }
      if (colorName) toast(`Color set to ${colorName}`, 1400);
    } catch (err) {
      toast(`Color update failed: ${err.message}`, 2800);
    }
  },
});

const scrubbers = createScrubbers({
  $,
  printView,
  isMobileViewport,
  getState: () => state,
  getSliceMeta: () => sliceMeta,
  getBelowModeId: () => BELOW_MODES[belowModeIdx]?.id || 'solid',
  isGcodeOpen: () => gcodeInspector.isOpen(),
  isHistorySlicerActive: () => Boolean(historySlicerCtx),
  onLoadGcodeForActiveLayer: () => gcodeInspector.loadForActiveLayer(),
  onHighlightGcodeForSeg: (segVal, scrollIntoView) => gcodeInspector.highlightForSeg(segVal, scrollIntoView),
  onClearActiveGcodeLine: () => gcodeInspector.clearActiveLine(),
  buildTransitionTrailForItem: (item) => gcodeInspector.buildTransitionTrailForItem(item),
  renderContextChip,
  pushStateDebounced,
  onCycleBelowMode: () => {
    const next = BELOW_MODES[(belowModeIdx + 1) % BELOW_MODES.length];
    setBelowLayerMode(next.id, true, true);
  },
});

const gcodeInspector = createGcodeInspector({
  $,
  toast,
  printView,
  bindHoldRepeat,
  getState: () => state,
  getSliceMeta: () => sliceMeta,
  getLoadedPlateKey: () => loadedPlateKey,
  getFilData: () => filamentStudio.getFilData(),
  getLayerList: () => scrubbers.getLayerList(),
  getActiveLayerIdx: () => scrubbers.getActiveLayerIdx(),
  getActiveLayerProg: () => scrubbers.getActiveLayerProg(),
  setLayerProgression: (segVal, opts) => scrubbers.setLayerProgression(segVal, opts),
  setActiveLayerIndex: (idx, opts) => scrubbers.setActiveLayerIndex(idx, opts),
  pushState,
  syncViewportHeight,
  paintProgMinimap: () => scrubbers.paintProgMinimap(),
});

function active3DView() {
  return state?.world === 'print' ? printView : asmView;
}

function resetTransientCanvasUI({ clearPrintSel = false, clearAsmSel = false } = {}) {
  filamentStudio?.closePopover?.();
  closePinPopover({ skipRender: true });
  closeColorMenu();
  exitCanvasMode();
  multiSelectMode = false;
  subpartDrill?.clearGroupDrillKey?.();
  subpartDrill?.exitSubPartDrill?.();
  printView.cancelActiveInput?.();
  asmView.cancelActiveInput?.();
  asmTools?.closeAllModes?.();
  platesUI?.resetTransientTools?.();
  printView.hideTransformGizmo?.();
  asmView.hideTransformGizmo?.();
  if (clearPrintSel) {
    printView.setSubRegionHighlight?.(null);
    printView.selectParts?.([]);
  }
  if (clearAsmSel) {
    asmView.setSubRegionHighlight?.(null);
    asmView.selectParts?.([]);
  }
  $('sel-float-chip')?.classList.add('hidden');
  asmTools?.updateSnapRotHandle?.();
  platesUI?.updateZHandlePosition?.();
  settingsUI?.onSelectionChanged?.();
}

function resetPrintPlateContext({ keepViewMode = false } = {}) {
  cancelPendingPushState();
  scrubbers.resetContext();
  gcodeInspector.resetLayerData();
  printMeta = null;
  sliceMeta = null;
  printHiddenParts.clear();
  printView.clearSlice3D?.({ keepViewMode });
  printView.clearModel?.();
  printView.clearShadowMap?.();
  printView.setPins([]);
  printView.setNozzlePose?.(null);
  printView.setHighlightedFinding?.(null);
  printView.clearViolationHighlight?.();
  printView.selectParts?.([]);
}

function enterPlateTransition(targetPv, {
  clearPlateContext = false,
  keepViewMode = false,
  plateLoading = false,
  showCard = false,
  title = '',
  pct = 10,
  sub = '',
} = {}) {
  const nextPv = (targetPv === '3d_model') ? '3d_model' : '3d_sliced';
  const leavingAsm = Boolean(state && state.world !== 'print');
  // Atomic pre-transition cleanup: clear all transient handles/docks/modes/popovers across worlds & plates,
  // clear 3D pins, clear WebGL ground shadow map, and guard Print button while loading.
  resetTransientCanvasUI({
    clearPrintSel: clearPlateContext || nextPv === '3d_sliced',
    clearAsmSel: leavingAsm,
  });
  printView.setPins([]);
  if (clearPlateContext) {
    resetPrintPlateContext({ keepViewMode });
  } else if (nextPv !== '3d_model' || printView.partMeshes.size === 0) {
    printView.clearShadowMap?.();
  }
  if (nextPv === '3d_model' && gcodeInspector.isOpen()) {
    gcodeInspector.setOpen(false, false);
  }
  if (plateLoading) {
    printUI?.setPlateLoading?.(true);
  }
  if (state) {
    if (state.world !== 'print') {
      state.world = 'print';
      $('assembly-host')?.classList.add('hidden');
      $('print-host')?.classList.remove('hidden');
      $('top-plate-mode')?.classList.remove('hidden');
      setMobDrawer(null);
    }
    state.plate_view = nextPv;
    state.mode = 'assembly';
  }
  const inPrint = state?.world === 'print';
  $('print-host')?.classList.toggle('hidden', !inPrint);
  $('top-plate-mode')?.classList.toggle('hidden', !inPrint);
  $('btn-hud-backdrop')?.classList.remove('hidden');
  $('viewcube-scene')?.classList.remove('hidden');
  const vc = $('viewcube');
  asmView.viewCubeEl = state?.world === 'assembly' ? vc : null;
  printView.viewCubeEl = inPrint ? vc : null;
  if (inPrint) {
    printView.setView3DMode(nextPv === '3d_sliced' ? 'sliced' : 'model');
    printView.resize();
  }
  updatePlateViewControls();
  if (state?.plate_view !== '3d_model' && asmTools?.isMeasureOpen?.()) {
    asmTools.closeMeasureMode();
  }
  asmTools?.syncHudToolButtons?.();
  syncMeshViewUi();
  if (!clearPlateContext && !plateLoading) {
    renderPins();
  }
  platesUI?.renderSelectionUI();
  renderContextChip();
  if (showCard) {
    showLoading(title || 'Loading…', pct, sub);
  }
}

let preFramedBboxKey = null;

function bboxKeyOf(plateId, bbox) {
  if (!plateId || !Array.isArray(bbox) || bbox.length < 6) return null;
  return `${plateId}:${bbox.slice(0, 6).map((v) => Math.round(Number(v) * 2)).join(',')}`;
}

function beginPlateSwitchTransition(pid, { label = '', preferredView = null } = {}) {
  const targetPl = (state?.plates || []).find((p) => p.id === pid);
  const savedPv = preferredView || targetPl?.plate_view;
  const targetPv = savedPv === '3d_model'
    ? '3d_model'
    : ((savedPv === '3d_sliced' || targetPl?.has_gcode) ? '3d_sliced' : '3d_model');
  loadedPlateKey = null;
  preFramedBboxKey = null;
  platesUI?.clearViolation?.();
  if (state) {
    state.has_slice = Boolean(targetPl?.has_gcode || targetPv === '3d_sliced');
  }
  setSliceColorMode(targetPl?.color_mode || 'feature', false);
  setBelowLayerMode(targetPl?.below_mode === 'single' ? 'single' : 'solid', false, false);
  setSeamsVisible(typeof targetPl?.show_seams === 'boolean' ? targetPl.show_seams : true, false);
  if (targetPl?.bed_type) {
    printView.setBedType?.(targetPl.bed_type);
  }
  const autoLbl = label || (
    targetPl?.name && !/^plate\s+\d+$/i.test(targetPl.name)
      ? `Loading ${targetPl.name}…`
      : `Loading Plate ${targetPl?.plate_num || ''}…`
  );
  enterPlateTransition(targetPv, {
    clearPlateContext: true,
    keepViewMode: targetPv === '3d_sliced',
    plateLoading: true,
    showCard: true,
    title: autoLbl.trim(),
    pct: 10,
    sub: 'Preparing plate',
  });
  // Frame camera AFTER enterPlateTransition unhides & resizes #print-host so aspect ratio is exact on frame 1!
  if (targetPl?.camera_print?.pos) {
    printView.setCameraState(targetPl.camera_print);
  } else if (targetPl?.bbox) {
    if (printView.fitCameraToWorldBbox?.(targetPl.bbox, 'iso', false)) {
      preFramedBboxKey = bboxKeyOf(pid, targetPl.bbox);
    }
  } else {
    printView.fitBuildPlate?.('iso', false);
  }
  printLoadCamSeq = printView.getUserCameraSeq?.() ?? 0;
}

function beginAssemblySwitchTransition(targetProjId = null) {
  preFramedBboxKey = null;
  const effProjId = targetProjId || state?.active_project_id || null;
  const targetProj = (state?.projects || []).find((p) => p.id === effProjId) || null;
  if (state?.world === 'print' && printMeta && loadedPlateKey) {
    const t = printView.captureThumbDataUrl();
    if (t) {
      const pThumbSig = buildPrintThumbSig(state);
      worldThumbs.print = t;
      worldThumbSigs.print = pThumbSig;
      if (pThumbSig) saveCachedThumb('print', pThumbSig, t);
    }
  }
  const loadedProjId = asmMeta?.project_id || null;
  const alreadyMountedSameProject = Boolean(
    effProjId && loadedAsmKey && asmMeta && loadedProjId === effProjId && asmView.partMeshes.size > 0
  );
  const switchingAsmProject = !alreadyMountedSameProject;

  resetTransientCanvasUI({
    clearPrintSel: true,
    clearAsmSel: switchingAsmProject,
  });
  setMobDrawer(null);
  platesUI?.clearViolation?.();

  if (switchingAsmProject) {
    asmView.clearModel();
    asmView.selectParts([]);
    asmMeta = null;
    loadedAsmFile = null;
    loadedAsmKey = null;
    loadedAsmGeoKey = null;
  }

  // Flip canvas host & chrome immediately on frame 1 so the previous project's build plate
  // or previous project's assembly NEVER ghosts behind "Loading Assembly…"!
  // NOTE: Do NOT mutate `state.world` here — `state` holds the committed server snapshot so
  // SSE `"state"` / `handleLoaded` still detects `st.world !== state.world` and runs full `switchWorld()`.
  $('print-host')?.classList.add('hidden');
  $('top-plate-mode')?.classList.add('hidden');
  $('plates-bulk-bar')?.classList.add('hidden');
  $('plate-view-switcher')?.classList.add('hidden');
  $('slice-v-rail')?.classList.add('hidden');
  $('slice-prog-bar')?.classList.add('hidden');
  $('slice-legend')?.classList.add('hidden');
  $('gcode-panel')?.classList.add('hidden');
  $('stage')?.classList.remove('gcode-open', 'slicer-rails-active');
  $('empty-state')?.classList.add('hidden');
  $('assembly-host')?.classList.remove('hidden');
  $('canvas-top-left-hud')?.classList.remove('hidden');
  $('canvas-hud')?.classList.remove('hidden');
  $('btn-hud-backdrop')?.classList.remove('hidden');
  $('viewcube-scene')?.classList.remove('hidden');
  asmView.viewCubeEl = $('viewcube');
  printView.viewCubeEl = null;
  if (targetProj?.name) {
    $('file-label').textContent = `${targetProj.name} · Assembly`;
  }
  asmView.resize();
  printUI?.updateAutoSlicePill?.();
  if (switchingAsmProject) {
    loadProgMgr.clear(APP_LOAD_KEY);
    const lbl = targetProj?.name ? `Loading ${targetProj.name}…` : 'Loading Assembly…';
    showLoading(lbl, 10, 'Building assembled model');
    return true;
  }
  return false;
}

function beginNavigationTransition(partial, { prevWorld, prevProjId, prevPlateId } = {}) {
  const eff = navStore.effectiveTarget();
  const wantWorld = partial?.world ?? eff.world ?? 'print';
  const wantProjId = partial?.projectId ?? eff.projectId ?? null;
  const wantPlateId = partial?.plateId ?? eff.plateId ?? null;
  if (wantWorld === 'assembly') {
    const changing = (prevWorld !== 'assembly')
      || Boolean(wantProjId && wantProjId !== prevProjId)
      || Boolean(wantProjId && (!loadedAsmKey || asmMeta?.project_id !== wantProjId));
    if (changing) {
      return beginAssemblySwitchTransition(wantProjId);
    }
    return false;
  }
  const targetPlateId = wantPlateId || prevPlateId;
  const loadedPlateId = loadedPlateKey ? loadedPlateKey.split('|')[0] : null;
  const switchingPlate = Boolean(targetPlateId && targetPlateId !== prevPlateId);
  const needPlateReload = Boolean(switchingPlate || !loadedPlateKey || (targetPlateId && loadedPlateId !== targetPlateId));
  if (prevWorld !== 'print' || switchingPlate) {
    if (needPlateReload) {
      beginPlateSwitchTransition(targetPlateId, { preferredView: partial?.plateView || null });
      return true;
    }
    // Same plate already loaded in printView: flip DOM host & header immediately on frame 1 without
    // mutating committed `state.world`, so SSE `"state"` / `handleLoaded` still runs full `switchWorld('print')`.
    resetTransientCanvasUI({ clearPrintSel: false, clearAsmSel: true });
    setMobDrawer(null);
    $('empty-state')?.classList.add('hidden');
    $('assembly-host')?.classList.add('hidden');
    $('print-host')?.classList.remove('hidden');
    $('top-plate-mode')?.classList.remove('hidden');
    const targetPl = (state?.plates || []).find((p) => p.id === targetPlateId);
    const fname = state?.print_file ? state.print_file.split('/').pop() : '';
    if (targetPl) {
      $('file-label').textContent = `P${targetPl.plate_num}: ${targetPl.name} · ${fname}`;
    }
    printView.resize();
    return false;
  }
  return false;
}

let fgLoadDepth = 0;

function abortPlateSwitchTransition() {
  printUI?.setPlateLoading?.(false);
  updatePlateViewControls();
  hideLoading();
}

let activeNavShowedCard = false;
let activeNavTransitionTarget = null;

async function navigateTo(partial, { showUi = true, nonBlocking = false } = {}) {
  if (historySlicerCtx) {
    // User explicitly navigated to a live plate/world from the sidebar: exit History Slicer cleanly first
    historySlicerCtx = null;
    $('history-slicer-banner')?.classList.add('hidden');
    sseSync.endSuppressPush();
    scrubbers.resetContext?.();
    printView.clearSlice3D?.({ keepViewMode: false });
    loadedPlateKey = null;
    loadedSliceCacheKey = null;
    persistUiNav(null);
  }
  const prevStateSnap = state ? {
    world: state.world,
    plate_view: state.plate_view,
    has_slice: state.has_slice,
  } : null;
  const prevEffBeforeReq = navStore.effectiveTarget();
  const prevWorldBeforeReq = prevEffBeforeReq.world || state?.world || 'print';
  const prevProjBeforeReq = prevEffBeforeReq.projectId || state?.active_project_id || null;
  const prevPlateBeforeReq = prevEffBeforeReq.plateId || state?.active_plate_id || null;
  const { token, coalesced } = navStore.request(partial || {}, { showUi, nonBlocking });
  if (!coalesced) {
    activeNavShowedCard = false;
    activeNavTransitionTarget = null;
  }
  renderPlateList();
  updatePlateViewControls();
  if (showUi) {
    const nextEffAfterReq = navStore.effectiveTarget();
    const startedCard = beginNavigationTransition(partial || {}, {
      prevWorld: prevWorldBeforeReq,
      prevProjId: prevProjBeforeReq,
      prevPlateId: prevPlateBeforeReq,
    });
    if (startedCard) activeNavShowedCard = true;
    activeNavTransitionTarget = nextEffAfterReq;
    renderPlateList();
  }
  if (coalesced) return true;

  let curToken = token;
  let curPartial = partial || {};
  let curShowUi = Boolean(showUi);
  let curNonBlocking = Boolean(nonBlocking);
  while (true) {
    const body = {};
    if (curPartial.plateId) body.plate_id = curPartial.plateId;
    if (curPartial.projectId) body.project_id = curPartial.projectId;
    if (curPartial.world) body.world = curPartial.world;
    if (curPartial.plateView) body.plate_view = curPartial.plateView;
    let ok = false;
    let nextState = null;
    let err = null;
    try {
      const r = await apiPost('/api/plates/select', body);
      ok = Boolean(r?.state);
      nextState = r?.state || null;
      if (!ok) err = new Error('Navigation returned no state');
    } catch (e) {
      ok = false;
      err = e;
    }
    const prevEffBeforeSettle = navStore.effectiveTarget();
    const res = navStore.settleRequest(curToken, { ok, state: nextState, error: err });
    if (res.action === 'dispatch_queued') {
      const nextEff = navStore.effectiveTarget();
      curToken = res.token;
      curPartial = res.partial || {};
      curShowUi = Boolean(res.opts?.showUi ?? true);
      curNonBlocking = Boolean(res.opts?.nonBlocking);
      renderPlateList();
      updatePlateViewControls();
      const alreadyStarted = Boolean(
        activeNavTransitionTarget && sameNavTarget(activeNavTransitionTarget, nextEff)
      );
      if (curShowUi && !alreadyStarted) {
        const queuedCard = beginNavigationTransition(curPartial, {
          prevWorld: prevEffBeforeSettle.world || state?.world || 'print',
          prevProjId: prevEffBeforeSettle.projectId || state?.active_project_id || null,
          prevPlateId: prevEffBeforeSettle.plateId || state?.active_plate_id || null,
        });
        if (queuedCard) activeNavShowedCard = true;
        activeNavTransitionTarget = nextEff;
        renderPlateList();
      }
      continue;
    }
    if (res.action === 'commit' && res.state) {
      const hadNavCard = activeNavShowedCard;
      if (!navStore.isPending()) {
        activeNavShowedCard = false;
        activeNavTransitionTarget = null;
      }
      const accepted = await handleLoaded(res.state, {
        silent: !curShowUi,
        nonBlocking: curNonBlocking,
        forceAcceptSettled: true,
        hadNavCard,
      });
      if (accepted === false && state) {
        // Revision tracker rejected an older settled snapshot; re-sync navStore to the live rendered state!
        navStore.commitServerState(state);
        renderPlateList();
        updatePlateViewControls();
      }
      if (hadNavCard && !navStore.isPending() && fgLoadDepth === 0) {
        hideLoading();
      }
      return true;
    }
    if (res.action === 'revert') {
      activeNavShowedCard = false;
      activeNavTransitionTarget = null;
      if (state && prevStateSnap) {
        state.world = prevStateSnap.world;
        state.plate_view = prevStateSnap.plate_view;
        state.has_slice = prevStateSnap.has_slice;
      }
      abortPlateSwitchTransition();
      if (state) {
        if ((state.world === 'print' && !loadedPlateKey) || (state.world === 'assembly' && !loadedAsmKey)) {
          // Frame-1 transition cleared the previous world before POST failed; reload committed target cleanly!
          await handleLoaded(state, { silent: true, forceAcceptSettled: true, alreadyAcceptedRev: true });
        } else {
          await switchWorld(state.world || 'print', false, { skipLoad: true });
        }
      }
      renderPlateList();
      if (res.error) toast(`Switch failed: ${res.error.message || res.error}`, 2600);
      return false;
    }
    // 'ignored': a matching SSE event already committed this navigation; do NOT hide the loading
    // card prematurely if SSE's handleLoaded() is still actively loading the target assembly/plate!
    const hadNavCard = activeNavShowedCard;
    if (!navStore.isPending()) {
      activeNavShowedCard = false;
      activeNavTransitionTarget = null;
    }
    if (hadNavCard && !navStore.isPending() && fgLoadDepth === 0) {
      hideLoading();
    }
    return true;
  }
}

let pendingPlateEditPromise = null;

function trackPlateEdit(editPromise) {
  // Optimistically invalidate the stale pre-edit 3D slice immediately so tapping Sliced right after
  // dragging or rotating never reveals the old pre-move slice while /api/plates/transform is saving!
  sliceMeta = null;
  loadedSliceCacheKey = null;
  gcodeInspector.resetLayerData();
  printView.setNozzlePose?.(null);
  printView.clearSlice3D?.({ keepViewMode: false });
  if (state) {
    state.has_slice = false;
    state.slice_cache_key = '';
    const actPl = (state.plates || []).find((p) => p.id === state.active_plate_id);
    if (actPl) actPl.has_gcode = false;
  }
  renderFindingList();
  updatePlateViewControls();
  optimisticPlateCanUndo = true;
  updateUndoRedoBtns();
  const tracked = Promise.resolve(editPromise).finally(() => {
    if (pendingPlateEditPromise === tracked) {
      pendingPlateEditPromise = null;
    }
    updateUndoRedoBtns();
  });
  pendingPlateEditPromise = tracked;
  return tracked;
}

async function ensurePrintPlateActive(plateId, { preferredView = null } = {}) {
  if (plateId) {
    const exists = (state?.plates || []).some((p) => p.id === plateId);
    if (!exists) return false;
  }
  const needNav = Boolean(
    (plateId && plateId !== state?.active_plate_id)
    || (state?.world !== 'print' && state?.has_print_world)
    || (preferredView && state?.plate_view !== preferredView)
  );
  if (needNav) {
    const ok = await navigateTo(
      { plateId: plateId || state?.active_plate_id || undefined, world: 'print', plateView: preferredView || undefined },
      { showUi: true },
    );
    if (!ok) return false;
  }
  if (inFlightPrintLoad?.promise) {
    await inFlightPrintLoad.promise;
  }
  return !plateId || state?.active_plate_id === plateId;
}

pinController = createPinController({
  $,
  getState: () => state,
  setState: (next) => { state = next; },
  asmView,
  printView,
  active3DView,
  getScrubbers: () => scrubbers,
  getFilamentStudio: () => filamentStudio,
  getPlatesUI: () => platesUI,
  getHudHidden: () => hudHidden,
  setHudHidden,
  isMobileViewport,
  setMobDrawer,
  ensurePrintPlateActive,
  setPlateView,
  switchWorld: (w, sync = true) => (sync ? navigateTo({ world: w }, { showUi: true }) : switchWorld(w, false)),
  isFreshPartialState,
  advanceContiguousStateRev,
  isPrintCanvasReady: (curPv) => {
    const viewHasGeometry = curPv === '3d_sliced' ? Boolean(printView.slice3d) : (printView.partMeshes.size > 0);
    return Boolean(
      viewHasGeometry && !navStore.isPending() && !inFlightPrintLoad && loadedPlateKey &&
      (!state?.active_plate_id || loadedPlateKey.split('|')[0] === state.active_plate_id)
    );
  },
});
const closePinPopover = (opts) => pinController.closePinPopover(opts);
const openPinPopover = (pin) => pinController.openPinPopover(pin);
const renderPins = () => pinController.renderPins();

function renderContextChip() {
  syncMeshViewUi();
  const chip = $('sel-float-chip');
  if (!chip || !state) return;
  const swBtn = $('btn-chip-swatch');
  const swatch = $('chip-swatch');
  const primBtn = $('btn-chip-filament');
  const dot = $('chip-dot');
  const nameEl = $('chip-name');
  const sep = $('chip-sep');
  const multiBtn = $('btn-chip-multi');
  const dupBtn = $('btn-chip-dup');
  const moreBtn = $('btn-chip-more');
  const actBtn = $('btn-chip-hide');
  const clearBtn = $('btn-chip-clear');

  const showChip = ({
    swatchBtnBg = null, onSwatch = null,
    dotBg = null, label = '', onFocus = null, focusTitle = '',
    multi = null,
    onDup = null, onMore = null,
    act = null, onClear = null,
  }) => {
    chip.classList.remove('hidden');
    chip.classList.toggle('is-multi-select', Boolean(multi?.active));
    if (swatchBtnBg && onSwatch) {
      swatch.style.background = swatchBtnBg;
      swBtn.onclick = onSwatch;
      swBtn.classList.remove('hidden');
    } else {
      swBtn.onclick = null;
      swBtn.classList.add('hidden');
    }
    if (dotBg) {
      dot.style.background = dotBg;
      dot.classList.remove('hidden');
    } else {
      dot.classList.add('hidden');
    }
    primBtn.classList.toggle('static', !onFocus);
    primBtn.onclick = onFocus || null;
    primBtn.title = onFocus ? (focusTitle || `Tap to focus on ${label}`) : label;
    nameEl.textContent = label;
    sep.classList.toggle('hidden', !act && !onClear && !onDup && !onMore && !multi);
    if (multiBtn) {
      if (multi) {
        multiBtn.textContent = multi.active ? 'Done' : '+ Select';
        multiBtn.title = multi.active ? 'Finish multi-selecting parts' : 'Tap additional parts to multi-select (one-handed)';
        multiBtn.classList.toggle('primary', Boolean(multi.active));
        multiBtn.onclick = multi.onClick;
        multiBtn.classList.remove('hidden');
      } else {
        multiBtn.onclick = null;
        multiBtn.classList.add('hidden');
      }
    }
    if (dupBtn) {
      dupBtn.onclick = onDup || null;
      dupBtn.classList.toggle('hidden', !onDup);
    }
    if (moreBtn) {
      moreBtn.onclick = onMore || null;
      moreBtn.classList.toggle('hidden', !onMore);
    }
    if (act) {
      actBtn.textContent = act.label;
      actBtn.title = act.title || act.label;
      actBtn.onclick = act.onClick;
      actBtn.classList.remove('hidden');
    } else {
      actBtn.classList.add('hidden');
    }
    if (onClear) {
      clearBtn.onclick = onClear;
      clearBtn.classList.remove('hidden');
    } else {
      clearBtn.classList.add('hidden');
    }
  };

  // 1. Assembly View: [Swatch (pick color)] [Part Name (tap to Frame!)] | ⋯ | Hide / Show | ×
  if (state.world === 'assembly') {
    if (asmTools?.isPoseDockOpen?.() || asmTools?.isSnapModeOpen?.() || asmTools?.isStepsOpen?.()) {
      chip.classList.add('hidden');
      return;
    }
    const subChip = subpartDrill.getChipConfig('assembly', swBtn);
    if (subChip) {
      showChip(subChip);
      return;
    }
    const ids = [...asmView.selectedIds];
    if (ids.length > 0 || multiSelectMode) {
      if (ids.length === 0 && multiSelectMode) {
        showChip({
          label: 'Tap parts to select',
          multi: { active: true, onClick: () => setMultiSelectMode(false) },
        });
        return;
      }
      const first = filamentStudio.describePartFilament(ids[0]);
      const allSame = ids.every((id) => filamentStudio.describePartFilament(id).key === first.key);
      const part0 = (asmMeta?.parts || []).find((p) => p.id === ids[0]);
      const hiddenSet = new Set(state.hidden_parts || []);
      const allHidden = ids.every((id) => hiddenSet.has(id));
      const asmGroups = Array.isArray(state.assembly_groups) ? state.assembly_groups : [];
      const selDesc = describeAssemblySelection(ids, asmMeta?.parts || [], asmGroups);
      const activeGroup = selDesc.activeGroup;
      const baseTitle = activeGroup
        ? `${activeGroup.name} (${activeGroup.members.length})`
        : (selDesc.objKeys.length > 1 ? `${selDesc.objKeys.length} parts` : (part0?.name || ids[0]));
      const titleText = multiSelectMode
        ? `${selDesc.objKeys.length === 1 ? baseTitle : `${selDesc.objKeys.length} selected`} · Tap parts`
        : (allHidden ? `${baseTitle} (hidden)` : baseTitle);
      const swatchBg = allSame ? first.hex : 'linear-gradient(135deg,#888,#3da5ff)';
      let primaryAct = null;
      if (!multiSelectMode && allHidden) {
        primaryAct = {
          label: 'Show',
          title: 'Show hidden part (H)',
          onClick: () => {
            const nextHidden = new Set(state.hidden_parts || []);
            for (const id of ids) nextHidden.delete(id);
            state.hidden_parts = [...nextHidden];
            asmView.setHiddenParts(state.hidden_parts);
            filamentStudio.renderColorGroups();
            filamentStudio.renderPartList();
            filamentStudio.renderSelectedPartControls();
            renderPlateList();
            pushState({ hidden_parts: state.hidden_parts });
          },
        };
      } else if (state?.assembly_is_project && selDesc.canGroup) {
        primaryAct = {
          label: 'Group',
          title: `Group ${selDesc.objKeys.length} selected parts so they move & hinge together`,
          onClick: () => {
            setMultiSelectMode(false);
            asmTools?.groupSelectedParts?.(ids);
          },
        };
      } else if (!multiSelectMode && ids.length === 1 && (asmView.getPartHiddenTriCount?.(ids[0]) || 0) > 0) {
        primaryAct = {
          label: 'Restore',
          title: 'Restore hidden shells/tabs on this part',
          onClick: () => subpartDrill.restorePartSubRegions(ids[0]),
        };
      }
      showChip({
        swatchBtnBg: multiSelectMode ? null : swatchBg,
        onSwatch: multiSelectMode ? null : () => filamentStudio.openPopover(swBtn, {
          anchorKey: 'selection',
          targetIds: ids,
          title: ids.length > 1 ? `Filament for ${baseTitle}` : `Filament for ${part0?.name || ids[0]}`,
          excludeKey: allSame ? first.key : null,
        }),
        label: titleText,
        onFocus: (allHidden || multiSelectMode) ? null : () => asmView.frameSelection(true),
        focusTitle: allHidden ? `${baseTitle} is hidden` : `Tap to frame ${baseTitle} (F)`,
        multi: { active: multiSelectMode, onClick: () => setMultiSelectMode(!multiSelectMode) },
        onMore: multiSelectMode ? null : () => asmTools?.openContextMenu?.(ids[0]),
        act: primaryAct,
        onClear: () => {
          setMultiSelectMode(false);
          subpartDrill.clearGroupDrillKey();
          filamentStudio.closePopover();
          asmView.selectParts([]);
          filamentStudio.renderColorGroups();
          filamentStudio.renderPartList();
          filamentStudio.renderSelectedPartControls();
          renderPlateList();
          pushState({ selection: { part_id: null } });
        },
      });
      return;
    }
    const hidCount = (state.hidden_parts || []).length;
    if (hidCount > 0) {
      showChip({
        label: `${hidCount} hidden`,
        act: {
          label: 'Show All',
          title: 'Unhide all parts (Shift+H)',
          onClick: () => {
            state.hidden_parts = [];
            asmView.setHiddenParts([]);
            filamentStudio.renderPartList();
            filamentStudio.renderSelectedPartControls();
            pushState({ hidden_parts: [] });
          },
        },
      });
      return;
    }
    chip.classList.add('hidden');
    return;
  }

  // 2. Print World -> 3D Model View: slim [Dot · Part Name | + | ⋯ | ×] (hidden when Duplicate/Rotate bar or multi-select bar is open)
  if (state.world === 'print' && state.plate_view === '3d_model') {
    if (asmTools?.isPoseDockOpen?.()) {
      chip.classList.add('hidden');
      return;
    }
    const subChip = subpartDrill.getChipConfig('print', swBtn);
    if (subChip) {
      showChip(subChip);
      return;
    }
    const ids = [...printView.selectedIds];
    const selObjs = platesUI?.getSelectedObjects ? platesUI.getSelectedObjects(ids) : [];
    if (platesUI?.isDupDockOpen() || platesUI?.isScaleDockOpen() || platesUI?.hasActiveViolation() || selObjs.length > 1 || (selObjs.length === 0 && ids.length > 1)) {
      chip.classList.add('hidden');
      return;
    }
    if (selObjs.length === 0 && ids.length === 0 && multiSelectMode) {
      showChip({
        label: 'Tap parts to select',
        multi: { active: true, onClick: () => setMultiSelectMode(false) },
      });
      return;
    }
    if (selObjs.length === 1 || ids.length === 1) {
      const obj0 = selObjs[0];
      const part0 = (printMeta?.parts || []).find((p) => p.id === (obj0?.id || ids[0]));
      const objIds = obj0 ? [...obj0.part_ids] : [ids[0]];
      const isHid = Boolean(obj0?.hidden ?? part0?.hidden) || objIds.every((id) => printHiddenParts.has(id));
      const baseTitle = obj0?.name || part0?.name || ids[0];
      const titleText = multiSelectMode ? `${baseTitle} · Tap parts` : (isHid ? `${baseTitle} (hidden)` : baseTitle);
      const firstPrintFil = filamentStudio.describePartFilament(objIds[0], 'print');
      const allSamePrint = objIds.every((id) => filamentStudio.describePartFilament(id, 'print').key === firstPrintFil.key);
      const printSwBg = allSamePrint ? ((obj0?.colors && obj0.colors[0]) || part0?.color_hex || firstPrintFil.hex) : 'linear-gradient(135deg,#888,#3da5ff)';
      showChip({
        swatchBtnBg: multiSelectMode ? null : printSwBg,
        onSwatch: multiSelectMode ? null : () => filamentStudio.openPopover(swBtn, {
          world: 'print',
          anchorKey: 'print-selection',
          targetIds: objIds,
          title: `Filament for ${baseTitle}`,
          excludeKey: allSamePrint ? firstPrintFil.key : null,
        }),
        label: titleText,
        onFocus: (isHid || multiSelectMode) ? null : () => printView.frameSelection(true),
        focusTitle: isHid ? `${baseTitle} is hidden` : `Tap to frame ${baseTitle} (F)`,
        multi: { active: multiSelectMode, onClick: () => setMultiSelectMode(!multiSelectMode) },
        onDup: multiSelectMode ? null : () => platesUI?.openDupDock(objIds),
        onMore: multiSelectMode ? null : () => platesUI?.openContextMenu(objIds[0], 0, 0),
        onClear: () => {
          setMultiSelectMode(false);
          filamentStudio.closePopover();
          printView.selectParts([]);
          platesUI?.renderSelectionUI();
          filamentStudio.renderColorGroups();
          filamentStudio.renderSelectedPartControls();
          renderContextChip();
        },
      });
      return;
    }
    chip.classList.add('hidden');
    return;
  }

  // 3. Print World -> 3D Sliced View: [Dot · Label (tap to Focus!)] | × (clean, spacious, zero redundant buttons!)
  if (state.world === 'print' && state.plate_view !== '3d_model' && printView.slice3d) {
    const f = printView.highlightedFinding;
    if (f) {
      const sevCol = f.severity === 'error' ? '#ff3344' : (f.severity === 'warn' ? '#e59a28' : '#3da5ff');
      showChip({
        dotBg: sevCol,
        label: `${f.id} · ${f.category} L${f.layer}`,
        onFocus: () => { if (f.bbox) printView.focusCadBbox(f.bbox, f.z || 0, true); },
        focusTitle: 'Tap to focus on finding',
        onClear: () => clearFindingHighlight(true),
      });
      return;
    }
    const segMax = scrubbers.getActiveLayerSegMax();
    const segProg = scrubbers.getActiveLayerProg();
    const layIdx = scrubbers.getActiveLayerIdx();
    if (segMax > 0 && segProg < segMax) {
      const mv = printView.getSliceMoveInfo(layIdx, Math.max(1, segProg));
      showChip({
        dotBg: mv?.hex || '#3da5ff',
        label: mv ? `${mv.feature} · ${segProg}/${segMax}` : `Move ${segProg}/${segMax}`,
        onFocus: () => printView.focusSliceMove(layIdx, Math.max(1, segProg), 14, true),
        focusTitle: 'Tap to focus on nozzle position',
        onClear: () => scrubbers.setLayerProgression(segMax),
      });
      return;
    }
  }

  chip.classList.add('hidden');
}

function renderPlateList() {
  const list = $('plate-list');
  const plates = state?.plates || [];
  $('plate-list-badge').textContent = String(plates.length);
  if (!plates.length) {
    list.innerHTML = '<div class="muted" style="padding:6px">Drop a .gcode.3mf or multi-plate .3mf here to add print plates.</div>';
    return;
  }
  platesUI?.renderPlatesDrawer();
}

function clearFindingHighlight(sync = true) {
  if (state?.selection) state.selection.finding_id = null;
  printView.setHighlightedFinding(null);
  if (state?.world === 'print' && printView.slice3d) scrubbers.paintProgMinimap();
  renderFindingList();
  renderContextChip();
  if (sync) pushState({ selection: { finding_id: null } });
}

async function focusLintFinding(f, { sync = true } = {}) {
  if (!f) return;
  // Resolve full finding record from sliceMeta when invoked from Print Drawer summary
  const allFindings = sliceMeta?.lint?.findings || [];
  let resolved = f;
  if (allFindings.length) {
    const match = allFindings.find((x) => (
      (f.finding_id != null && x.id === f.finding_id)
      || (x.id === f.id)
      || (x.layer === f.layer && x.category === (f.category || f.kind) && (!f.detail || x.summary === f.detail))
    ));
    if (match) resolved = match;
  }
  const findingId = resolved.id || f.id;
  if (state?.selection && findingId) state.selection.finding_id = findingId;
  if (printView.slice3d) {
    if (state.plate_view === '3d_model') await setPlateView('3d_sliced', sync);
    const layers = sliceMeta?.layers || [];
    const targetLayer = resolved.layer ?? f.layer;
    const idx = targetLayer != null ? layers.indexOf(targetLayer) : -1;
    if (idx >= 0) await scrubbers.setActiveLayerIndex(idx, { sync: false, immediateRaw: true });
    const cat = resolved.category || f.category || f.kind || '';
    const cm3d = cat === 'SPEED_JUMP' ? 'speed' : (cat === 'SEAM_GAP' ? 'seam' : 'feature');
    setSliceColorMode(cm3d, false);
    printView.setHighlightedFinding(resolved);
    scrubbers.paintProgMinimap();
    updateSliceLegend();
    const bbox = resolved.bbox || f.bbox;
    const zVal = resolved.z ?? f.z ?? (printView.slice3d?.hdr?.layers?.[scrubbers.getActiveLayerIdx()]?.z ?? 0);
    if (bbox) printView.focusCadBbox(bbox, zVal, true);
    if (sync && targetLayer != null) {
      pushState({ layer: targetLayer, color_mode: cm3d, selection: { finding_id: findingId } });
    }
  }
  renderFindingList();
  renderContextChip();
}

function renderFindingList() {
  const list = $('finding-list');
  const lintStatus = sliceMeta?.lint?.status || 'ready';
  const findings = sliceMeta?.lint?.findings || [];
  $('finding-badge').textContent = lintStatus === 'processing' ? '…' : String(findings.length);
  list.innerHTML = '';
  if (!sliceMeta) {
    list.innerHTML = '<div class="muted" style="padding:6px">Slice this plate to run lint checks.</div>';
    return;
  }
  if (lintStatus === 'processing') {
    list.innerHTML = '<div class="muted" style="padding:8px 6px;display:flex;align-items:center;gap:8px"><span class="pd-mini-spin"></span><span>Processing lint analysis…</span></div>';
    return;
  }
  if (!findings.length) {
    list.innerHTML = '<div class="muted" style="padding:6px">No lint findings — clean slice!</div>';
    return;
  }
  for (const f of findings) {
    const el = document.createElement('div');
    el.className = `finding-card ${safeClassToken(f.severity)}`;
    if (state?.selection?.finding_id === f.id) el.classList.add('selected');
    const heading = f.title || String(f.category || 'Lint').replace(/_/g, ' ');
    const objTag = f.object ? `${f.object} · ` : '';
    const hintHtml = f.hint ? `<div class="finding-hint">${escHtml(f.hint)}</div>` : '';
    el.innerHTML = `<div class="finding-meta">${escHtml(objTag)}${escHtml(heading)} · L${escHtml(f.layer)} (z=${escHtml(f.z)}mm)</div><div>${escHtml(f.summary)}</div>${hintHtml}`;
    el.onclick = async () => {
      if (isMobileViewport()) setMobDrawer(null);
      if (state?.selection?.finding_id === f.id) {
        clearFindingHighlight(true);
        return;
      }
      await focusLintFinding(f, { sync: true });
    };
    list.appendChild(el);
  }
}

async function activateLintFindingFromSidebar(f) {
  if (!f) return;
  if (isMobileViewport()) setMobDrawer(null);
  if (f.plate_id && state?.active_plate_id !== f.plate_id) {
    const ok = await ensurePrintPlateActive(f.plate_id, { preferredView: '3d_sliced' });
    if (!ok) return;
  }
  if (state?.selection?.finding_id === f.id) {
    clearFindingHighlight(true);
    return;
  }
  await focusLintFinding(f, { sync: true });
}

function visibleCanvasInsets(worldKind = 'print') {
  const isMob = window.innerWidth <= 900 || (window.matchMedia('(pointer: coarse)').matches && window.innerHeight <= 520);
  const isMobLandscape = isMob && window.innerWidth > window.innerHeight && window.innerHeight <= 520;
  const tbRect = !hudHidden ? $('topbar')?.getBoundingClientRect() : null;
  const hostEl = worldKind === 'assembly' ? $('assembly-host') : $('print-host');
  const layRect = $('layout')?.getBoundingClientRect();
  const layoutTop = layRect ? layRect.top : 0;
  const layoutH = layRect ? layRect.height : window.innerHeight;
  const layoutBottom = layRect ? layRect.bottom : window.innerHeight;
  const hostRect = hostEl?.getBoundingClientRect();
  const hostTop = hostRect ? hostRect.top : 0;
  const hostH = hostRect ? hostRect.height : layoutH;
  const extraBottom = Math.max(0, Math.round((hostTop + hostH) - layoutBottom));
  const isBottomBar = Boolean(tbRect && tbRect.top > layoutTop + layoutH * 0.5);
  const topBarBottom = tbRect && !isBottomBar ? Math.round(tbRect.bottom) : Math.round(layoutTop);
  const barBottomPad = tbRect && isBottomBar ? Math.max(0, Math.round(layoutBottom - tbRect.top) + 8) : 0;
  const top = Math.max(12, Math.round(topBarBottom - hostTop) + (hudHidden ? 16 : 14));
  if (worldKind === 'assembly') {
    return { left: 16, right: 16, top, bottom: (hudHidden ? 16 : (isMob ? 56 : 24)) + barBottomPad + extraBottom };
  }
  const hasRails = !hudHidden && $('stage')?.classList.contains('slicer-rails-active');
  let right = hasRails ? 48 : 16;
  let bottom = (hasRails ? (isMob ? 74 : 56) : (hudHidden ? 16 : (isMob ? 52 : 24))) + barBottomPad + extraBottom;
  const left = 14;
  if (gcodeInspector.isOpen() && !$('gcode-panel')?.classList.contains('hidden')) {
    const gp = $('gcode-panel');
    if (isMob && !isMobLandscape) {
      const gh = gp ? gp.getBoundingClientRect().height : layoutH * 0.40;
      bottom = Math.round(gh + (hasRails ? 74 : 50)) + barBottomPad + extraBottom;
    } else {
      const gw = gp ? gp.getBoundingClientRect().width : 330;
      right = Math.round(gw + (hasRails ? 50 : 16));
    }
  }
  return { left, right, top, bottom };
}

function updateWorldPip() {
  // Portal removed — Assembly & Plates live together in the unified left panel.
}

const BELOW_MODES = [
  { id: 'solid',  icon: '■', label: 'All layers' },
  { id: 'single', icon: '━', label: 'Single layer only' },
];
let belowModeIdx = 0; // Default: All layers (dual-handle range)

const COLOR_VIEW_LABELS = {
  feature: 'Feature',
  filament: 'Filament',
  speed: 'Speed',
  flow: 'Flow',
  temp: 'Temp',
  fan: 'Fan',
  height: 'Height',
  width: 'Width',
  seam: 'Seam',
};
let activeColorMode = 'feature';

function closeColorMenu() {
  $('color-menu-pop')?.classList.add('hidden');
  $('btn-color-menu')?.classList.remove('active');
}

function setSeamsVisible(show, sync = false) {
  const on = !!show;
  const chk = $('chk-3d-seams');
  if (chk) chk.checked = on;
  $('seam-active-dot')?.classList.toggle('hidden', !on);
  printView.setShowSeams3D(on);
  if (printView.slice3d) {
    scrubbers.paintProgMinimap();
    renderContextChip();
  }
  if (sync) pushState({ show_seams: on });
}

function setNozzlePathVisible(show, sync = false) {
  const on = !!show;
  const chk = $('chk-3d-path');
  if (chk) chk.checked = on;
  printView.setShowNozzlePath3D(on);
  if (sync) pushState({ show_nozzle_path: on });
}

function setSliceColorMode(cm, sync = true) {
  const next = COLOR_VIEW_LABELS[cm] ? cm : 'feature';
  activeColorMode = next;
  const lbl = $('color-menu-label');
  if (lbl) lbl.textContent = COLOR_VIEW_LABELS[next];
  document.querySelectorAll('#color-menu-pop .cmenu-opt').forEach((b) => {
    b.classList.toggle('active', b.dataset.cm === next);
  });
  if (printView.slice3d) {
    printView.setSlice3DColorMode(next);
    scrubbers.paintProgMinimap();
    if (next === 'seam') setSeamsVisible(true, false);
    updateSliceLegend();
  }
  if (sync) pushState({ color_mode: next });
}

function updateSliceLegend() {
  const el = $('slice-legend');
  const show = state?.world === 'print' && printView.slice3d && state?.plate_view !== '3d_model';
  if (!show) { el.classList.add('hidden'); return; }
  const cm = printView.slice3d.colorMode || 'feature';
  const hdr = printView.slice3d.hdr;
  if (cm === 'speed') {
    const [lo, hi] = hdr.speed_range || [10, 200];
    el.innerHTML = `<span class="mono">${lo.toFixed(0)}</span><span class="legend-bar"></span><span class="mono">${hi.toFixed(0)} mm/s</span>`;
    el.classList.remove('hidden');
  } else if (cm === 'flow') {
    const [lo, hi] = hdr.flow_range || [1, 18];
    el.innerHTML = `<span class="mono">${lo.toFixed(1)}</span><span class="legend-bar"></span><span class="mono">${hi.toFixed(1)} mm³/s</span>`;
    el.classList.remove('hidden');
  } else if (cm === 'temp') {
    const [lo, hi] = hdr.temp_range || [190, 230];
    el.innerHTML = (hi - lo < 0.5)
      ? `<span class="mono">Constant ${lo.toFixed(0)} °C</span>`
      : `<span class="mono">${lo.toFixed(0)} °C</span><span class="legend-bar"></span><span class="mono">${hi.toFixed(0)} °C</span>`;
    el.classList.remove('hidden');
  } else if (cm === 'fan') {
    const [lo, hi] = hdr.fan_range || [0, 100];
    el.innerHTML = `<span class="mono">Fan ${lo.toFixed(0)}%</span><span class="legend-bar"></span><span class="mono">${hi.toFixed(0)}%</span>`;
    el.classList.remove('hidden');
  } else if (cm === 'height') {
    const [lo, hi] = hdr.height_range || [0.08, 0.24];
    el.innerHTML = `<span class="mono">${lo.toFixed(2)} mm</span><span class="legend-bar"></span><span class="mono">${hi.toFixed(2)} mm</span>`;
    el.classList.remove('hidden');
  } else if (cm === 'width') {
    const [lo, hi] = hdr.width_range || [0.35, 0.55];
    el.innerHTML = `<span class="mono">${lo.toFixed(2)} mm</span><span class="legend-bar"></span><span class="mono">${hi.toFixed(2)} mm</span>`;
    el.classList.remove('hidden');
  } else if (cm === 'seam') {
    el.innerHTML = `<span><i class="legend-dot" style="background:#d6dce6"></i>Z-Seam</span><span>Scarf Start</span><span class="legend-bar scarf-grad"></span><span>End</span>`;
    el.classList.remove('hidden');
  } else {
    el.classList.add('hidden');
  }
}

function setBelowLayerMode(modeId, announce = false, sync = false) {
  const normId = modeId === 'single' ? 'single' : 'solid';
  const idx = BELOW_MODES.findIndex((m) => m.id === normId);
  belowModeIdx = idx >= 0 ? idx : 0;
  const m = BELOW_MODES[belowModeIdx];
  printView.setBelowLayerMode(m.id);
  const btn = $('btn-below-mode');
  if (btn) {
    btn.textContent = m.icon;
    btn.title = `Layer view: ${m.label} (click or press L to toggle)`;
    btn.classList.toggle('active', m.id === 'single');
  }
  scrubbers.updateLayerReadouts();
  scrubbers.renderVLayerTrack();
  scrubbers.scheduleRegionPatchFetch(140);
  if (sync) pushState({ below_mode: m.id });
  if (announce) toast(`Layer view: ${m.label}`, 1300);
}

function resetSlicerRailDisplay() {
  const vn = $('v-layer-num');
  const vz = $('v-layer-z');
  if (vn) vn.textContent = '—';
  if (vz) vz.textContent = '…';
  const mm = $('prog-minimap');
  if (mm && mm.getContext) {
    const ctx = mm.getContext('2d');
    if (ctx) ctx.clearRect(0, 0, mm.width, mm.height);
  }
  $('slice-legend')?.classList.add('hidden');
  $('v-layer-badge')?.classList.add('hidden');
  $('v-layer-tether')?.classList.add('hidden');
}

function syncRightPanelVisibility() {
  const eff = navStore.effectiveTarget();
  const effWorld = eff?.world || state?.world || 'print';
  const inAsm = effWorld === 'assembly' && !!state?.has_assembly_world;
  const inPrint = effWorld === 'print' && !!state?.has_print_world;
  const showRight = inAsm || inPrint;
  $('right-panel')?.classList.toggle('hidden', !showRight);
  $('btn-mob-right')?.classList.toggle('hidden', !showRight);
  if (!showRight && mobDrawer === 'right') setMobDrawer(null);
}

function setRightPanelTab(tab) {
  const next = tab === 'settings' ? 'settings' : 'filaments';
  $('rp-tab-filaments')?.classList.toggle('active', next === 'filaments');
  $('rp-tab-settings')?.classList.toggle('active', next === 'settings');
  $('rp-filaments-pane')?.classList.toggle('hidden', next !== 'filaments');
  $('rp-settings-pane')?.classList.toggle('hidden', next !== 'settings');
  settingsUI?.setVisible?.(next === 'settings');
}

function updatePlateViewControls() {
  const eff = navStore.effectiveTarget();
  const effWorld = eff?.world || state?.world || 'print';
  const inPrint = effWorld === 'print' && Boolean(state?.has_print_world);
  const hasMesh = !!printMeta;
  const hasSlice = !!printView.slice3d;
  $('top-plate-mode')?.classList.toggle('hidden', !inPrint);
  const pv = ((eff?.plateView || state?.plate_view) === '3d_sliced') ? '3d_sliced' : '3d_model';
  document.querySelectorAll('#top-plate-mode [data-pview]').forEach((btn) => {
    const m = btn.dataset.pview;
    btn.disabled = navStore.isPending() || (m === '3d_model' && !hasMesh) || (m === '3d_sliced' && !hasSlice && !hasMesh);
    btn.classList.toggle('active', pv === m);
  });
  printUI?.updateTopbarPrintBtn();
  updateUndoRedoBtns();
  const railsPending = Boolean(inPrint && pv === '3d_sliced' && !hasSlice);
  const showSlicerRails = Boolean(inPrint && pv === '3d_sliced');
  $('plate-view-switcher').classList.toggle('hidden', !showSlicerRails);
  $('plate-view-switcher').classList.toggle('is-pending', railsPending);
  if (!showSlicerRails || railsPending) closeColorMenu();
  $('slice-v-rail').classList.toggle('hidden', !showSlicerRails);
  $('slice-v-rail').classList.toggle('is-pending', railsPending);
  $('slice-prog-bar').classList.toggle('hidden', !showSlicerRails);
  $('slice-prog-bar').classList.toggle('is-pending', railsPending);
  $('stage').classList.toggle('slicer-rails-active', showSlicerRails);
  $('btn-below-mode').classList.toggle('hidden', !showSlicerRails);
  if (railsPending) resetSlicerRailDisplay();
  else updateSliceLegend();
  // Show G-code drawer only in sliced views (close cleanly when switching to Model view or while loading!)
  const showGcode = showSlicerRails && !railsPending && gcodeInspector.isOpen();
  if (pv === '3d_sliced' && activeCanvasMode === 'multi_select') setMultiSelectMode(false);
  $('gcode-panel').classList.toggle('hidden', !showGcode);
  $('stage').classList.toggle('gcode-open', showGcode);
  $('btn-gcode-toggle').classList.toggle('active', showGcode);
  syncRightPanelVisibility();
}

let viewNavSeq = 0;

async function bumpToModelOnBlockingViolations(violations, { sync = true, focus = false, toastPrefix = 'Switched to Model' } = {}) {
  const blocking = (Array.isArray(violations) ? violations : []).filter((v) => v && v.blocking !== false);
  if (!blocking.length) return false;
  if (state?.world === 'print' && state?.plate_view === '3d_sliced') {
    printUI?.finishSlice3DLoad?.(state.active_plate_id);
    hideLoading({ immediate: true });
    await setPlateView('3d_model', sync);
    platesUI?.syncViolations?.(blocking, { focus });
    const first = blocking[0];
    toast(`${toastPrefix}: ${first.title || first.part_name} (${first.detail || 'layout error'})`, 3600);
    return true;
  }
  return false;
}

async function refreshActivePlateViolations(plateId = null) {
  const pid = plateId || state?.active_plate_id;
  if (!pid || state?.world !== 'print') return;
  if (printView.isInteractingWithParts?.() || platesUI?.hasPendingTransforms?.()) return;
  try {
    const vd = await apiGet(`/api/plates/violations?plate_id=${encodeURIComponent(pid)}`);
    if (state?.active_plate_id !== pid || state?.world !== 'print') return;
    if (printView.isInteractingWithParts?.() || platesUI?.hasPendingTransforms?.()) return;
    const viols = vd.violations || [];
    if (state.plate_view === '3d_sliced' && !state.has_slice) {
      const bumped = await bumpToModelOnBlockingViolations(viols, { sync: true, focus: false });
      if (bumped) return;
    }
    platesUI?.syncViolations?.(viols);
  } catch (_) {}
}

async function setPlateView(pv, sync = true) {
  if (!state || historySlicerCtx) return;
  const nextPv = (pv === '3d_model') ? '3d_model' : '3d_sliced';
  const myNavSeq = ++viewNavSeq;
  navStore.setLocalPlateView(nextPv);

  // Golden navigation rule: switch immediately to the target view's skeleton on frame 1 (zero wait),
  // keeping Model / Sliced / Print clickable while on-canvas progress runs asynchronously!
  if (nextPv === '3d_sliced') {
    const activeAlreadySlicing = Boolean(printUI?.isPlateSlicing?.(state.active_plate_id));
    if (activeAlreadySlicing) {
      // Plate is already slicing or loading 3D toolpaths: NEVER spawn a competing APP_LOAD_KEY progress bar!
      // Release any in-flight CAD load owner without flicker and hand #canvas-progress directly to slice:<plateId>.
      loadProgMgr.clear(APP_LOAD_KEY);
      canvasProgress.release('load', { hide: false });
      enterPlateTransition('3d_sliced', { showCard: false });
      printUI?.updateAutoSlicePill?.();
      if (sync) pushState({ plate_view: '3d_sliced' });
      return;
    }
    const needWork = Boolean(!printView.slice3d && printMeta);
    const activePl = (state.plates || []).find((p) => p.id === state.active_plate_id);
    const plName = activePl?.name && !/^plate\s+\d+$/i.test(activePl.name)
      ? activePl.name
      : `Plate ${activePl?.plate_num || state.plate || 1}`;
    const cardTitle = pendingPlateEditPromise
      ? `Saving ${plName}…`
      : (state.has_slice ? 'Loading Sliced Toolpaths…' : `Slicing ${plName}…`);
    const cardSub = pendingPlateEditPromise
      ? 'Applying layout changes'
      : (state.has_slice ? 'Reading 3D layers' : 'Checking plate layout');

    const showLoadCardForSliced = Boolean(needWork && (state.has_slice || pendingPlateEditPromise));
    enterPlateTransition('3d_sliced', {
      showCard: showLoadCardForSliced,
      title: cardTitle,
      pct: 12,
      sub: cardSub,
    });
    if (!showLoadCardForSliced) {
      printUI?.updateAutoSlicePill?.();
    }

    if (!needWork) {
      const curPl = (state.plates || []).find((p) => p.id === state.active_plate_id);
      if (!state.has_slice && Array.isArray(curPl?.violations) && curPl.violations.some((v) => v && v.blocking !== false)) {
        const bumped = await bumpToModelOnBlockingViolations(curPl.violations, { sync, focus: true, toastPrefix: 'Can’t view sliced' });
        if (bumped) return;
      }
      if (printView.slice3d) {
        printView.setSlice3DLayerIndex(scrubbers.getActiveLayerIdx(), scrubbers.getActiveLayerProg());
        scrubbers.updateLayerReadouts();
        scrubbers.updateProgReadout();
      }
      hideLoading({ immediate: true });
      platesUI?.renderSelectionUI?.();
      refreshActivePlateViolations(state.active_plate_id);
      if (sync) pushState({ plate_view: '3d_sliced' });
      return;
    }

    if (pendingPlateEditPromise) {
      try { await pendingPlateEditPromise; } catch (_) {}
      if (historySlicerCtx || myNavSeq !== viewNavSeq || state?.plate_view !== '3d_sliced') return;
    }

    if (state.has_slice) {
      // Slicing completed for this layout & printer — stay in Sliced view so the user can
      // inspect actual brims/supports/beads, and surface any remaining errors in #violation-bar.
      const pk = buildPlateKey(state, true);
      await loadPrintWorld(state, pk, { showUi: true, forceSlice: true });
      if (myNavSeq !== viewNavSeq || state?.plate_view !== '3d_sliced') return;
      hideLoading();
      if (printView.slice3d) {
        printView.setSlice3DLayerIndex(scrubbers.getActiveLayerIdx(), scrubbers.getActiveLayerProg());
        scrubbers.updateLayerReadouts();
        scrubbers.updateProgReadout();
      }
      updatePlateViewControls();
      renderPins();
      refreshActivePlateViolations(state.active_plate_id);
      if (sync) pushState({ plate_view: '3d_sliced' });
      return;
    }

    // Run pre-flight layout violation check without starting an APP_LOAD_KEY bar (slice:<pid>
    // takes over immediately after so there is never a 14% -> 0% backward jump on slice start).
    try {
      const q = state.active_plate_id ? `?plate_id=${encodeURIComponent(state.active_plate_id)}` : '';
      const vd = await apiGet(`/api/plates/violations${q}`);
      if (myNavSeq !== viewNavSeq || state?.plate_view !== '3d_sliced') return;
      const blocking = (vd.violations || []).filter((v) => v && v.blocking !== false);
      if (blocking.length > 0) {
        hideLoading({ immediate: true });
        await setPlateView('3d_model', sync);
        platesUI?.showViolationOn3D(blocking[0]);
        toast(`Can’t slice: ${blocking[0].title || blocking[0].part_name} (${blocking[0].detail || 'layout error'})`, 3600);
        return;
      }
    } catch (_) {
      if (myNavSeq !== viewNavSeq || state?.plate_view !== '3d_sliced') return;
    }

    // Layout is valid — release loadProgMgr and hand #canvas-progress cleanly to foreground slicing!
    loadProgMgr.clear(APP_LOAD_KEY);
    canvasProgress.release('load', { hide: false });
    printUI?.autoSliceForSlicedTab();
    if (sync) pushState({ plate_view: '3d_sliced' });
    return;
  }

  // Switching to Model view: instant frame-1 navigation; hydrate deferred CAD mesh on-canvas if needed!
  // Never kill an active slice track here — updateAutoSlicePill() smoothly hands the single track to #autoslice-pill!
  const needMeshHydrate = Boolean(printMeta && printView.partMeshes.size === 0 && (printMeta.parts || []).length > 0);
  const activePl = (state.plates || []).find((p) => p.id === state.active_plate_id);
  const plTitle = activePl?.name ? `Loading ${activePl.name}…` : 'Loading Print Plate…';
  if (!needMeshHydrate) {
    hideLoading({ immediate: true });
  }
  enterPlateTransition('3d_model', {
    showCard: needMeshHydrate,
    title: plTitle,
    pct: 18,
    sub: 'Loading 3D model mesh',
  });
  printUI?.updateAutoSlicePill?.();
  if (sync) pushState({ plate_view: '3d_model' });

  if (needMeshHydrate) {
    const pk = buildPlateKey(state);
    await loadPrintWorld(state, pk, { showUi: true, forceMesh: true });
    if (myNavSeq !== viewNavSeq || state?.plate_view !== '3d_model') return;
    hideLoading();
    renderPins();
    platesUI?.renderSelectionUI();
  } else {
    refreshActivePlateViolations(state.active_plate_id);
  }
}

async function switchWorld(world, sync = true, { skipLoad = false } = {}) {
  if (!state) return;
  if (state.world === 'assembly' && world === 'print' && asmMeta && loadedAsmKey === buildAsmKey(state)) {
    const t = asmView.captureThumbDataUrl();
    if (t) {
      worldThumbs.assembly = t;
      worldThumbSigs.assembly = state.assembly_sig || null;
      saveCachedThumb('assembly', state.assembly_sig, t);
    }
  } else if (state.world === 'print' && world === 'assembly') {
    const t = printView.captureThumbDataUrl();
    if (t) {
      const pThumbSig = buildPrintThumbSig(state);
      worldThumbs.print = t;
      worldThumbSigs.print = pThumbSig;
      if (pThumbSig) saveCachedThumb('print', pThumbSig, t);
    }
  }

  const worldChanged = state.world !== world;
  if (worldChanged) {
    resetTransientCanvasUI({
      clearPrintSel: world === 'assembly',
      clearAsmSel: world === 'print',
    });
    setMobDrawer(null);
  } else {
    filamentStudio.closePopover();
    closePinPopover();
    closeColorMenu();
  }
  state.world = world;
  const inAsm = world === 'assembly';
  const inPrint = world === 'print';

  // Golden Rule: navigation flips the target canvas & chrome IMMEDIATELY on frame 1,
  // showing a clean skeleton + canvas loading indicator while meshes stream in!
  const targetAsmKey = buildAsmKey(state);
  const targetAsmGeoKey = buildAsmGeoKey(state);
  const needAsmGeoReload = !skipLoad && inAsm && state.has_assembly_world && targetAsmGeoKey !== loadedAsmGeoKey;
  const needAsmLoad = !skipLoad && inAsm && state.has_assembly_world && targetAsmKey !== loadedAsmKey;
  const targetPlateKey = buildPlateKey(state);
  const needPrintLoad = !skipLoad && inPrint && state.has_print_world && targetPlateKey !== loadedPlateKey;
  if (needAsmGeoReload) {
    asmView.clearModel();
    asmView.selectParts([]);
  }

  $('top-plate-mode')?.classList.toggle('hidden', !inPrint);
  updateUndoRedoBtns();
  const useUnifiedSidebar = !!state.has_print_world;
  $('assembly-sidebar').classList.toggle('hidden', !inAsm || useUnifiedSidebar);
  $('print-sidebar').classList.toggle('hidden', !useUnifiedSidebar);
  $('global-pins-section')?.classList.toggle('hidden', useUnifiedSidebar || !inAsm);
  syncRightPanelVisibility();
  $('assembly-host').classList.toggle('hidden', !inAsm);

  const hasContent = inAsm ? !!state.has_assembly_world : !!state.has_print_world;
  $('canvas-top-left-hud').classList.toggle('hidden', !hasContent);
  $('canvas-hud').classList.toggle('hidden', !hasContent);
  $('empty-state').classList.toggle('hidden', hasContent);

  if (inAsm) {
    printView.cancelTransientMotion?.();
    gcodeInspector?.invalidateStepNav?.();
    $('plates-bulk-bar')?.classList.add('hidden');
    $('print-host').classList.add('hidden');
    $('plate-view-switcher').classList.add('hidden');
    $('slice-v-rail').classList.add('hidden');
    $('slice-prog-bar').classList.add('hidden');
    $('slice-legend').classList.add('hidden');
    $('gcode-panel').classList.add('hidden');
    $('stage').classList.remove('gcode-open');
    $('stage').classList.remove('slicer-rails-active');
    $('btn-hud-backdrop').classList.remove('hidden');
    $('viewcube-scene').classList.remove('hidden');
    asmView.viewCubeEl = $('viewcube');
    printView.viewCubeEl = null;
    state.mode = 'assembly';
    const asmLabel = state.assembly_project_name || (state.assembly_file ? state.assembly_file.split('/').pop() : 'No assembly loaded');
    $('file-label').textContent = state.assembly_is_project ? `${asmLabel} · Assembly` : asmLabel;
    $('file-label').title = state.assembly_is_project ? 'Tap to view Project Details' : (state.assembly_file || '');
    $('file-label').classList.toggle('clickable', Boolean(state.assembly_is_project));
    asmView.resize();
  } else {
    const activePl = (state.plates || []).find((p) => p.id === state.active_plate_id);
    const fname = state.print_file ? state.print_file.split('/').pop() : '';
    $('file-label').textContent = activePl ? `P${activePl.plate_num}: ${activePl.name} · ${fname}` : (fname || 'No print plates loaded');
    $('file-label').title = activePl ? 'Tap to view Project Details' : (state.print_file || '');
    $('file-label').classList.toggle('clickable', Boolean(activePl));
    if (!(pendingPlateEditPromise && state.plate_view === '3d_sliced')) {
      await setPlateView(state.plate_view || (printView.slice3d ? '3d_sliced' : '3d_model'), false);
    }
  }
  filamentStudio.renderColorGroups();
  filamentStudio.renderSelectedPartControls();
  updateWorldPip();
  if (state?.slice_queue) printUI?.onSliceQueueEvent(state.slice_queue);
  printUI?.updateTopbarPrintBtn();
  updateUndoRedoBtns();
  platesUI?.renderSelectionUI();
  renderPlateList();
  asmTools?.syncHudToolButtons?.();
  syncMeshViewUi();
  if (sync) pushState({ world, plate_view: state.plate_view });

  if (!skipLoad) {
    if (bgWorldPromise && bgWorldName === world) {
      showLoading(world === 'assembly' ? 'Finishing Assembly…' : 'Finishing Print Plate…', 75, 'Almost ready');
      try { await bgWorldPromise; } catch (_) {}
      hideLoading();
      renderPlateList();
    } else if (needAsmLoad) {
      if (needAsmGeoReload) showLoading('Loading Assembly…', 10, 'Building assembled model');
      try {
        await loadAssemblyWorld(state, { showUi: needAsmGeoReload });
      } finally {
        if (needAsmGeoReload) hideLoading();
      }
      updateWorldPip();
      renderPlateList();
      renderPins();
    } else if (needPrintLoad) {
      showLoading('Loading Print Plate…', 10, 'Restoring workspace');
      try {
        await loadPrintWorld(state, targetPlateKey, { showUi: true });
        renderPlateList();
      } finally {
        hideLoading();
      }
      updateWorldPip();
    }
  }
}

async function loadAssemblyWorld(st, { showUi = true, preloadedMeta = null } = {}) {
  const { gen: myGen, signal: loadSig } = navStore.beginLoad('assembly');
  const targetProjId = st.assembly_project_id || st.active_project_id || null;
  const projQuery = targetProjId ? `?project_id=${encodeURIComponent(targetProjId)}` : '';
  const sig = st.assembly_sig || '';
  const geoSig = st.assembly_geo_sig || sig;
  const targetKey = buildAsmKey(st);
  const targetGeoKey = buildAsmGeoKey(st);
  const sameGeo = Boolean(asmMeta && loadedAsmGeoKey && targetGeoKey === loadedAsmGeoKey && asmView.partMeshes.size > 0);
  const metaKey = sig ? `asm_meta:${CACHE_SCHEMA_VER}:${targetProjId || 'none'}:${sig}` : '';
  const data = preloadedMeta || await cachedJson(metaKey, `/api/assembly/meta${projQuery}`, sig, loadSig);
  if (!navStore.isCurrentLoad(myGen)) return false;
  if (!data || (targetProjId && data.project_id && data.project_id !== targetProjId)) {
    if (targetProjId && asmMeta?.project_id && asmMeta.project_id !== targetProjId) {
      asmView.clearModel();
      asmView.selectParts([]);
      asmMeta = null;
      loadedAsmFile = null;
      loadedAsmKey = null;
      loadedAsmGeoKey = null;
    }
    return false;
  }

  // Fast 0ms in-place pose & color sync when geometry is unchanged (drag, 3D pose, snap, color, Undo/Redo)!
  if (sameGeo && Array.isArray(data.parts) && data.parts.length === asmView.partMeshes.size
      && data.parts.every((p) => asmView.partMeshes.has(p.id))) {
    asmMeta = data;
    loadedAsmFile = st.assembly_file;
    loadedAsmKey = targetKey;
    loadedAsmGeoKey = targetGeoKey;
    asmView.syncPartMetadata(asmMeta);
    subpartDrill.applySavedHiddenSubRegions({ resetUndo: false });
    asmView.setHiddenParts(Array.isArray(st.hidden_parts) ? st.hidden_parts : []);
    const expVal = typeof st.explode === 'number' ? st.explode : 0;
    if ($('explode-slider')) $('explode-slider').value = String(Math.round(expVal * 100));
    if ($('explode-val')) $('explode-val').textContent = `${Math.round(expVal * 100)}%`;
    asmView.setExplode(expVal);
    filamentStudio.renderColorGroups();
    filamentStudio.renderPartList();
    filamentStudio.renderSelectedPartControls();
    asmTools?.syncHudToolButtons?.();
    renderPlateList();
    updateUndoRedoBtns();
    return true;
  }

  resetTransientCanvasUI({ clearAsmSel: true });
  undoStack = [];
  redoStack = [];
  updateUndoRedoBtns();
  loadedAsmFile = null;
  loadedAsmKey = null;
  loadedAsmGeoKey = null;
  const partBufHash = new Map();
  for (const p of (data.parts || [])) {
    if (Array.isArray(p.buf_mat) && p.buf_mat.length >= 12) {
      let h = 2166136261;
      for (let i = 0; i < 12; i += 1) {
        const s = String(Math.round(Number(p.buf_mat[i] || 0) * 10000));
        for (let k = 0; k < s.length; k += 1) {
          h = Math.imul(h ^ s.charCodeAt(k), 16777619);
        }
        h = Math.imul(h ^ 44, 16777619);
      }
      partBufHash.set(p.id, (h >>> 0).toString(36));
    }
  }
  const fetchPart = (pid) => {
    const bh = partBufHash.get(pid) || '';
    const vTag = geoSig ? (bh ? `${geoSig}:${bh}` : geoSig) : bh;
    const pk = vTag ? `asm_mesh:${CACHE_SCHEMA_VER}:${targetProjId || 'none'}:${vTag}:${pid}` : '';
    return cachedBuffer(pk, `/api/assembly/mesh/${encodeURIComponent(pid)}${projQuery}`, vTag, loadSig);
  };
  const asmLoadLabel = st.assembly_project_name ? `Loading ${st.assembly_project_name}…` : 'Loading Assembly…';
  await asmView.loadAssembly(data, st.assembly_is_project ? null : st.palette, (done, total) => {
    if (!navStore.isCurrentLoad(myGen)) return;
    if (showUi) showLoading(asmLoadLabel, 10 + (done / total) * 84, `${done} / ${total} parts`);
  }, fetchPart);
  if (!navStore.isCurrentLoad(myGen)) return false;
  asmMeta = data;
  loadedAsmFile = st.assembly_file;
  loadedAsmKey = targetKey;
  loadedAsmGeoKey = targetGeoKey;
  subpartDrill.applySavedHiddenSubRegions();
  asmView.setHiddenParts(Array.isArray(st.hidden_parts) ? st.hidden_parts : []);
  const expVal = typeof st.explode === 'number' ? st.explode : 0;
  if ($('explode-slider')) $('explode-slider').value = String(Math.round(expVal * 100));
  if ($('explode-val')) $('explode-val').textContent = `${Math.round(expVal * 100)}%`;
  asmView.setExplode(expVal);
  const savedAsmCam = st.camera_assembly?.pos ? st.camera_assembly : (st.world === 'assembly' && st.camera_3d?.pos ? st.camera_3d : null);
  if (savedAsmCam) asmView.setCameraState(savedAsmCam);
  const preThumb = asmView.captureThumbDataUrl(true);
  if (preThumb) {
    worldThumbs.assembly = preThumb;
    worldThumbSigs.assembly = sig || null;
    saveCachedThumb('assembly', sig, preThumb);
  }
  filamentStudio.renderColorGroups();
  filamentStudio.renderPartList();
  filamentStudio.renderSelectedPartControls();
  asmTools?.syncHudToolButtons?.();
  syncMeshViewUi();
  renderPlateList();
  return true;
}

let loadedSliceCacheKey = null;
let deferredSyncMeta = null;
let printLoadCamSeq = null;

function flushDeferredSyncMeta() {
  if (!deferredSyncMeta) return;
  if (printView.isInteractingWithParts?.() || platesUI?.hasPendingTransforms?.()) return;
  const entry = deferredSyncMeta;
  deferredSyncMeta = null;
  const pm = entry?.pm || entry;
  if (entry?.ver != null && state?.version != null && entry.ver < state.version) return;
  if (pm.plate_id && state?.active_plate_id && pm.plate_id !== state.active_plate_id) return;
  if (printView.partMeshes.size > 0 && (pm.parts || []).every((p) => printView.partMeshes.has(p.id))) {
    printView.syncPartMetadata(pm);
  }
}

async function loadPrintWorld(st, plateKey, { showUi = true, forceMesh = false, forceSlice = false, background = false } = {}) {
  if (historySlicerCtx) return false;
  // Deduplicate concurrent foreground loads ONLY if the existing in-flight load is still current and not a background warm-up!
  const dedupKey = `${plateKey}|m${forceMesh ? 1 : 0}|s${forceSlice ? 1 : 0}`;
  if (
    inFlightPrintLoad
    && inFlightPrintLoad.key === dedupKey
    && !inFlightPrintLoad.background
    && navStore.isCurrentLoad(inFlightPrintLoad.gen)
  ) {
    return inFlightPrintLoad.promise;
  }
  const prevPidBeforeLoad = loadedPlateKey ? loadedPlateKey.split('|')[0] : null;
  const baseCamSeq = (printLoadCamSeq !== null) ? printLoadCamSeq : (printView.getUserCameraSeq?.() ?? 0);
  printLoadCamSeq = null;
  const userMovedCam = () => (printView.getUserCameraSeq?.() ?? 0) !== baseCamSeq;
  const { gen: myGen, signal: loadSig } = navStore.beginLoad('print', { background });
  const runPromise = (async () => {
    const prevPlateId = loadedPlateKey ? loadedPlateKey.split('|')[0] : null;
    const samePlateReload = Boolean(prevPlateId && prevPlateId === st.active_plate_id && printMeta);
    const sig = st.print_sig || '';
    const geoSig = st.geometry_sig || sig;
    const prTag = st.selected_printer_id || '';
    const bedTag = Array.isArray(st.bed_mm) && st.bed_mm.length >= 2
      ? `${Math.round(Number(st.bed_mm[0]) || 0)}x${Math.round(Number(st.bed_mm[1]) || 0)}`
      : '';
    const baseSliceSig = st.slice_cache_key || `${sig}:${st.slice_version || 0}`;
    const sliceSig = baseSliceSig ? `${baseSliceSig}:${prTag}:${bedTag}` : '';
    const wantSlicedTab = Boolean(st.has_slice && (forceSlice || st.plate_view === '3d_sliced'));
    const wantMeshNow = Boolean(forceMesh || !wantSlicedTab || st.plate_view === '3d_model');
    const wantSliceNow = Boolean(st.has_slice && (forceSlice || st.plate_view !== '3d_model'));
    const reuseMesh = Boolean(samePlateReload && sig && sig === loadedPrintSig && printMeta && printView.partMeshes.size > 0);
    const reuseSlice = Boolean(samePlateReload && sliceSig && sliceSig === loadedSliceCacheKey && printView.slice3d);
    const preservedCam = samePlateReload ? printView.getCameraState() : null;
    const preservedSel = samePlateReload ? [...printView.selectedIds] : [];
    if (!samePlateReload) loadedPlateKey = null;

    if (!reuseSlice) {
      sliceMeta = null;
      loadedSliceCacheKey = null;
      gcodeInspector.resetLayerData();
      if (!samePlateReload) gcodeInspector.clearCache();
      printView.setNozzlePose(null);
      // Keep current view3dMode ('sliced' stays empty plate, zero Model pop-in!) when reloading a slice on the same plate!
      printView.clearSlice3D({ keepViewMode: Boolean(samePlateReload && printView.view3dMode === 'sliced') });
      renderFindingList();
      if (!samePlateReload) updatePlateViewControls();
    }
    const activePl = (st.plates || []).find((p) => p.id === st.active_plate_id);
    const plTitle = activePl?.name ? `Loading ${activePl.name}…` : 'Loading Print Plate…';
    const plQuery = st.active_plate_id ? `?plate_id=${encodeURIComponent(st.active_plate_id)}` : '';

    // Always fetch tiny print_meta JSON when plate or print_sig changed so updated part poses/bboxes/visibility
    // are never stale after drags/rotations/undo/redo, while avoiding blanking the canvas on same-plate edits!
    let pm = (samePlateReload && sig && sig === loadedPrintSig) ? printMeta : null;
    if (!pm) {
      if (!samePlateReload) {
        resetTransientCanvasUI({ clearPrintSel: true });
        deferredSyncMeta = null;
        printMeta = null;
        loadedPrintSig = null;
        loadedGeometrySig = null;
        printHiddenParts.clear();
        // Immediately clear previous plate's 3D model and pins so an earlier heavy plate never lingers or races with this one
        printView.clearModel?.();
        printView.setPins([]);
      } else {
        printHiddenParts.clear();
      }
      if (showUi && !samePlateReload) showLoading(plTitle, 14, wantSlicedTab ? 'Fetching plate info' : 'Fetching plate geometry');
      const pmVer = sig ? `${sig}:${sliceSig || 'noslice'}` : '';
      const pmKey = pmVer ? `print_meta:${CACHE_SCHEMA_VER}:${pmVer}` : '';
      pm = await cachedJson(pmKey, `/api/print/meta${plQuery}`, pmVer, loadSig);
      if (!navStore.isCurrentLoad(myGen)) return false;
      const badPlateId = Boolean(pm && st.active_plate_id && pm.plate_id && pm.plate_id !== st.active_plate_id);
      const badPlateNum = Boolean(pm && st.plate != null && pm.plate_num != null && Number(pm.plate_num) !== Number(st.plate));
      if (badPlateId || badPlateNum) {
        // Guard against any previously cached mismatched entry: fetch fresh directly for this plate_id
        try {
          const fr = await fetch(withVersionParam(`/api/print/meta${plQuery}`, `${sig}_fix`), loadSig ? { signal: loadSig } : undefined);
          pm = fr.ok ? await fr.json() : null;
          if (pm && pmKey && pm.plate_id === st.active_plate_id) blobCache.set(pmKey, pm);
        } catch (_) { pm = null; }
        if (!navStore.isCurrentLoad(myGen)) return false;
      }
      if (historySlicerCtx) return false;
      if (pm) {
        if (Array.isArray(st.bed_mm) && st.bed_mm.length >= 2) pm.bed_mm = st.bed_mm;
        if (Array.isArray(st.exclude_mm)) {
          pm.exclude_mm = st.exclude_mm.length >= 4 ? st.exclude_mm : (st.exclude_mm.length === 0 ? [0, 0, 0, 0] : pm.exclude_mm);
        }
        if (st.max_z_mm != null) pm.max_z_mm = st.max_z_mm;
        if (st.selected_printer_model) pm.printer_model = st.selected_printer_model;
        if (st.plate_family) pm.plate_family = st.plate_family;
        if (st.prime_tower !== undefined) pm.prime_tower = st.prime_tower;
        printMeta = pm;
        if (pm.bed_type) printView.setBedType?.(pm.bed_type);
        if (pm.bed_mm || pm.exclude_mm || pm.plate_family) {
          printView.setBedDimensions?.(pm.bed_mm, pm.exclude_mm, pm.plate_family);
        }
        platesUI?.renderPlatesDrawer();
        const hiddenFromMeta = (pm.parts || []).filter((p) => p.hidden).map((p) => p.id);
        for (const hid of hiddenFromMeta) printHiddenParts.add(hid);
      }
    }

    const canSyncLayoutOnly = Boolean(
      samePlateReload && !forceMesh && !reuseMesh && geoSig && geoSig === loadedGeometrySig
      && pm && printView.partMeshes.size > 0
      && (pm.parts || []).length === printView.partMeshes.size
      && (pm.parts || []).every((p) => printView.partMeshes.has(p.id))
    );
    const targetSavedCam = preservedCam || (st.camera_print?.pos ? st.camera_print : (st.world === 'print' && st.camera_3d?.pos ? st.camera_3d : null));
    let preFittedToMetaBbox = false;
    if (targetSavedCam && !userMovedCam() && (!samePlateReload || (!reuseMesh && !canSyncLayoutOnly && wantMeshNow))) {
      preFramedBboxKey = null;
      printView.setCameraState(targetSavedCam);
    } else if (!targetSavedCam && !userMovedCam() && (!samePlateReload || (!reuseMesh && !canSyncLayoutOnly && wantMeshNow)) && pm?.bbox) {
      // Frame exact final camera position BEFORE downloading part meshes so parts materialize in place with ZERO jump!
      const curBboxKey = bboxKeyOf(st.active_plate_id, pm.bbox);
      const alreadyFramedSameBbox = Boolean(curBboxKey && preFramedBboxKey === curBboxKey);
      preFramedBboxKey = null;
      if (alreadyFramedSameBbox) {
        preFittedToMetaBbox = true;
      } else {
        preFittedToMetaBbox = Boolean(printView.fitCameraToWorldBbox?.(pm.bbox, 'iso', workspaceBooted));
      }
    }

    let showedMeshReloadBar = false;
    if (canSyncLayoutOnly) {
      // Geometry is immutable (geometry_sig unchanged): deterministically sync absolute poses & visibility
      // from 2 KB metadata in <1 ms instead of re-downloading 30+ MB of unchanged triangles!
      // Guard: NEVER snap GPU meshes back to an earlier server snapshot while a drag/rotate/scale
      // gesture is active or newer transforms are still queued in-flight!
      if (printView.isInteractingWithParts?.() || platesUI?.hasPendingTransforms?.()) {
        deferredSyncMeta = { pm, ver: st.version ?? null };
      } else {
        deferredSyncMeta = null;
        printView.syncPartMetadata(pm);
      }
      loadedPrintSig = sig || null;
      loadedGeometrySig = geoSig || null;
    } else if (wantMeshNow && !reuseMesh && pm) {
      const displayBar = Boolean(showUi || samePlateReload);
      if (displayBar) {
        showedMeshReloadBar = true;
        showLoading(plTitle, 20, 'Loading 3D model mesh');
      }
      const hiddenFromMeta = (pm.parts || []).filter((p) => p.hidden).map((p) => p.id);
      const printBufHash = new Map();
      for (const p of (pm.parts || [])) {
        const bh = hashBufPose(p.buf_pose);
        if (bh) printBufHash.set(p.id, bh);
      }
      const fetchPart = (pid) => {
        const bh = printBufHash.get(pid) || '';
        const vTag = sig ? (bh ? `${sig}:${bh}` : sig) : bh;
        const pk = vTag ? `print_mesh:${CACHE_SCHEMA_VER}:${vTag}:${pid}` : '';
        return cachedBuffer(pk, `/api/print/mesh/${encodeURIComponent(pid)}${plQuery}`, vTag, loadSig);
      };
      try {
        await printView.loadAssembly(printMeta, null, (done, total) => {
          if (!navStore.isCurrentLoad(myGen)) return;
          if (displayBar) {
            const span = wantSliceNow ? 30 : 74;
            showLoading(plTitle, 20 + (done / total) * span, total > 1 ? `Plate mesh ${done} / ${total}` : 'Loading plate mesh');
          }
        }, fetchPart, { skipFit: Boolean(targetSavedCam || userMovedCam() || preFittedToMetaBbox) });
      } finally {
        if (showedMeshReloadBar && !showUi && !wantSliceNow) hideLoading();
      }
      if (!navStore.isCurrentLoad(myGen)) return false;
      loadedPrintSig = sig || null;
      loadedGeometrySig = geoSig || null;
      if (hiddenFromMeta.length) printView.setHiddenParts(hiddenFromMeta);
      if (preservedSel.length) {
        const validIds = new Set((pm.parts || []).map((p) => p.id));
        printView.selectParts(preservedSel.filter((id) => validIds.has(id)));
      }
    }

    if (wantSliceNow && !reuseSlice) {
      gcodeInspector.resetLayerData();
      if (showUi) showLoading('Loading Sliced Toolpaths…', wantMeshNow ? 56 : 24, 'Reading 3D layers');
      const smKey = sliceSig ? `slice_meta:${CACHE_SCHEMA_VER}:${sliceSig}` : '';
      const s3Key = sliceSig ? `slice_3d_v5:${CACHE_SCHEMA_VER}:${sliceSig}` : '';
      let [smData, ab] = await Promise.all([
        cachedJson(smKey, `/api/slice/meta${plQuery}`, sliceSig, loadSig),
        cachedBuffer(s3Key, `/api/slice/3d${plQuery}`, sliceSig, loadSig),
      ]);
      if (!navStore.isCurrentLoad(myGen) || historySlicerCtx) return false;
      const badSliceId = Boolean(smData && st.active_plate_id && smData.plate_id && smData.plate_id !== st.active_plate_id);
      const badSliceNum = Boolean(smData && st.plate != null && smData.plate != null && Number(smData.plate) !== Number(st.plate));
      if (badSliceId || badSliceNum) {
        try {
          const fr = await fetch(withVersionParam(`/api/slice/meta${plQuery}`, `${sliceSig}_fix`), loadSig ? { signal: loadSig } : undefined);
          smData = fr.ok ? await fr.json() : null;
          if (smData && smKey && smData.plate_id === st.active_plate_id) blobCache.set(smKey, smData);
        } catch (_) { smData = null; }
        if (!navStore.isCurrentLoad(myGen) || historySlicerCtx) return false;
      }
      if (smData) {
        sliceMeta = smData;
        if (smData.bed_type) printView.setBedType?.(smData.bed_type);
        if (smData.prime_tower !== undefined) {
          if (printMeta) printMeta.prime_tower = smData.prime_tower;
          printView.setPrimeTower?.(smData.prime_tower);
        }
      }
      if (ab) {
        if (showUi) showLoading('Building 3D Layers…', 84, 'Generating filament beads');
        setTelemetryBreadcrumb({ plate_id: st.active_plate_id || '', phase: 'building_slice_3d' });
        scrubbers.resetRawCache(sliceSig || plateKey || '');
        const hdr = printView.loadSlice3D(ab, { skipFit: Boolean(targetSavedCam || userMovedCam()) });
        loadedSliceCacheKey = sliceSig || null;
        const maxIdx = Math.max(0, (hdr.layers?.length || 1) - 1);
        const savedIdx = st.layer != null ? hdr.layers.findIndex((l) => l.layer === st.layer) : -1;
        const nextLayIdx = savedIdx >= 0 ? savedIdx : maxIdx;
        const curLay = hdr.layers?.[nextLayIdx];
        const nextSegMax = curLay?.count || 0;
        const nextSegProg = (st.seg_in_layer != null && st.seg_in_layer >= 0 && st.seg_in_layer <= nextSegMax)
          ? st.seg_in_layer : nextSegMax;
        scrubbers.initForSlice({ layerIdx: nextLayIdx, minLayerIdx: 0, segMax: nextSegMax, segProg: nextSegProg });
        setSeamsVisible(typeof st.show_seams === 'boolean' ? st.show_seams : true, false);
        setSliceColorMode(st.color_mode || 'feature', false);
        setBelowLayerMode(st.below_mode === 'single' ? 'single' : 'solid', false, false);
        printView.setSlice3DMinLayerIndex(0, { avoidClipping: false });
        printView.setSlice3DLayerIndex(nextLayIdx, nextSegProg, { avoidClipping: false });
        if (hdr.simplified && curLay) {
          scrubbers.scheduleRawActiveLayerFetch(curLay, true);
        }
        scrubbers.resetProgZoom();
        scrubbers.resetVLayerZoom();
        scrubbers.updateLayerReadouts();
        scrubbers.renderVLayerTrack();
        requestAnimationFrame(() => { scrubbers.paintProgMinimap(); scrubbers.renderProgTrack(); });
        if (typeof st.gcode_open === 'boolean') gcodeInspector.setOpen(st.gcode_open, false);
        else if (gcodeInspector.isOpen()) gcodeInspector.loadForActiveLayer();
      }
    }
    if (!navStore.isCurrentLoad(myGen) || historySlicerCtx) return false;
    loadedPlateKey = plateKey;
    printUI?.setPlateLoading?.(false);
    updatePlateViewControls();
    if (!samePlateReload || (!reuseMesh && wantMeshNow)) {
      if (!userMovedCam()) {
        const savedPrintCam = preservedCam || (st.camera_print?.pos ? st.camera_print : (st.world === 'print' && st.camera_3d?.pos ? st.camera_3d : null));
        if (savedPrintCam) {
          printView.setCameraState(savedPrintCam);
        } else if (!preFittedToMetaBbox) {
          printView.fitCamera('iso', false);
        }
      } else {
        // User orbited/panned/zoomed while loading: keep their live camera and persist it once suppressPushDepth clears
        const liveCam = printView.getCameraState();
        if (liveCam?.pos) {
          if (deferredCamPushTimer) clearTimeout(deferredCamPushTimer);
          const scopedPid = st.active_plate_id || null;
          deferredCamPushTimer = setTimeout(() => {
            deferredCamPushTimer = null;
            if (!navStore.isCurrentLoad(myGen) || state?.active_plate_id !== scopedPid || state?.world !== 'print') return;
            pushStateDebounced({ camera_print: liveCam }, 150);
          }, 80);
        }
      }
      if (wantMeshNow) {
        const prePrintThumb = printView.captureThumbDataUrl(true);
        if (prePrintThumb) {
          const pThumbSig = buildPrintThumbSig(st);
          worldThumbs.print = prePrintThumb;
          worldThumbSigs.print = pThumbSig;
          if (pThumbSig) saveCachedThumb('print', pThumbSig, prePrintThumb);
        }
      }
    }
    renderFindingList();
    platesUI?.renderPlatesDrawer();
    platesUI?.renderSelectionUI();
    filamentStudio.renderColorGroups();
    filamentStudio.renderSelectedPartControls();
    syncMeshViewUi();
    if (wantSliceNow && printView.slice3d) {
      printUI?.finishSlice3DLoad?.(st.active_plate_id);
    }
    if (!canSyncLayoutOnly && st.active_plate_id) {
      const actPl = (st.plates || []).find((p) => p.id === st.active_plate_id);
      if (Array.isArray(actPl?.violations) && actPl.violations.length > 0) {
        if (st.plate_view === '3d_sliced' && !st.has_slice) {
          bumpToModelOnBlockingViolations(actPl.violations, { sync: true, focus: false });
        } else {
          platesUI?.syncViolations?.(actPl.violations, { focus: false });
        }
      }
      refreshActivePlateViolations(st.active_plate_id);
    }
    return true;
  })();
  if (!background) {
    inFlightPrintLoad = {
      key: dedupKey,
      promise: runPromise,
      samePlate: Boolean(prevPidBeforeLoad && prevPidBeforeLoad === st.active_plate_id),
      gen: myGen,
      background: false,
    };
  }
  printUI?.updateTopbarPrintBtn();
  updateUndoRedoBtns();
  try {
    return await runPromise;
  } finally {
    if (inFlightPrintLoad?.promise === runPromise) inFlightPrintLoad = null;
    printUI?.updateTopbarPrintBtn();
  updateUndoRedoBtns();
  }
}

function onActivePrinterChanged(st) {
  if (!st?.selected_printer_id) return false;
  const prevId = lastActivePrinterId;
  lastActivePrinterId = st.selected_printer_id;
  if (!prevId || prevId === st.selected_printer_id) return false;
  filamentStudio.closeAmsEditor?.();
  filamentStudio.loadFilaments(st.selected_printer_id).catch(() => {});
  if (st.bed_mm || st.exclude_mm || st.plate_family) {
    printView.setBedDimensions?.(st.bed_mm, st.exclude_mm, st.plate_family);
    if (printMeta) {
      if (Array.isArray(st.bed_mm) && st.bed_mm.length >= 2) printMeta.bed_mm = st.bed_mm;
      if (Array.isArray(st.exclude_mm)) {
        printMeta.exclude_mm = st.exclude_mm.length >= 4 ? st.exclude_mm : (st.exclude_mm.length === 0 ? [0, 0, 0, 0] : printMeta.exclude_mm);
      }
      if (st.max_z_mm != null) printMeta.max_z_mm = st.max_z_mm;
      if (st.selected_printer_model) printMeta.printer_model = st.selected_printer_model;
      if (st.plate_family) printMeta.plate_family = st.plate_family;
    }
  }
  if (st.prime_tower !== undefined) {
    if (printMeta) printMeta.prime_tower = st.prime_tower;
    printView.setPrimeTower?.(st.prime_tower);
  }
  const matchedPr = (Array.isArray(sidebarPrintersOverview) ? sidebarPrintersOverview : [])
    .find((p) => p && p.id === st.selected_printer_id) || null;
  printUI?.onActivePrinterChanged?.({
    id: st.selected_printer_id,
    model: st.selected_printer_model,
    bed_mm: st.bed_mm,
    max_z_mm: st.max_z_mm,
    exclude_mm: st.exclude_mm,
    plate_family: st.plate_family,
    capabilities: matchedPr?.capabilities || null,
  });
  renderSidebarPrinters();
  refreshSidebarPrinters();
  return true;
}

async function handleLoaded(st, { silent = false, nonBlocking = false, forceAcceptSettled = false, alreadyAcceptedRev = false, hadNavCard = false } = {}) {
  if (!st) return false;
  if (!forceAcceptSettled && !navStore.shouldAcceptServerState(st)) {
    renderPlateList();
    return false;
  }
  const revKey = (st.server_boot_id && typeof st.state_rev === 'number')
    ? `${st.server_boot_id}:${st.state_rev}`
    : '';
  if (!alreadyAcceptedRev) {
    if (revKey && revKey === lastLoadedRevKey && state && workspaceBooted) {
      return true;
    }
    const rev = sseSync.acceptFullStateRevision(st);
    if (!rev.accepted) return false;
  }
  if (revKey) lastLoadedRevKey = revKey;
  if (st?.restoring) {
    state = st;
    showLoading('Restoring Workspace…', 18, 'Loading previous plates');
    clearTimeout(restorePollTimer);
    restorePollTimer = setTimeout(async () => {
      restorePollTimer = null;
      if (!state?.restoring) return;
      try {
        const fresh = await apiGet('/api/state');
        handleLoaded(fresh);
      } catch (_) {}
    }, 2000);
    return true;
  }
  clearTimeout(restorePollTimer);
  restorePollTimer = null;
  const hadNavPending = navStore.isPending();
  navStore.commitServerState(st);
  if (historySlicerCtx) {
    // Defer live canvas/world mutations while user is inspecting a historical recording in Standard Slicer View
    state = st;
    renderSidebarPrinters();
    renderPlateList();
    if (!workspaceBooted) dismissLaunchCurtain();
    return true;
  }
  // Never flash the full-screen loading overlay over an open drawer or during same-plate edits (e.g. eye toggle, drag-merge, slice finish)!
  const samePlate = Boolean(loadedPlateKey && st?.active_plate_id === loadedPlateKey.split('|')[0]);
  const wasWaitingSliced = Boolean(samePlate && state?.world === 'print' && state?.plate_view === '3d_sliced' && !printView.slice3d);
  if (wasWaitingSliced && pendingPlateEditPromise && !st?.has_slice) {
    // Preserve Sliced tab only while a local plate edit is still saving before slicing finishes
    st = { ...st, plate_view: '3d_sliced' };
  }
  const drawerOpen = Boolean(printUI?.isDrawerOpen() || mobDrawer === 'left' || mobDrawer === 'right');
  const hideOverlay = Boolean(!hadNavPending && (silent || samePlate || wasWaitingSliced || drawerOpen));
  if (wasWaitingSliced && st?.has_slice) {
    // Keep the centered slicer progress card seamlessly running through step 2 ('load_3d')!
    printUI?.beginSlice3DLoad?.(st.active_plate_id);
  }
  sseSync.beginSuppressPush();
  let suppressReleased = false;
  const releaseSuppress = () => {
    if (!suppressReleased) {
      suppressReleased = true;
      sseSync.endSuppressPush();
    }
  };
  try {
    filamentStudio.closePopover();
    closeColorMenu();
    const prevPrinterId = state?.selected_printer_id;
    state = st;
    const printerChanged = onActivePrinterChanged(st) || (Boolean(prevPrinterId) && prevPrinterId !== st.selected_printer_id);
    if (!printerChanged) renderSidebarPrinters();
    optimisticPlateCanUndo = false;
    updateUndoRedoBtns();
    renderSaveStatusBar();
    maybeShowRecoveryWarning(st);
    closePinPopover({ skipRender: true });
    // Refresh Left Panel IMMEDIATELY on state arrival so panel UI never lags behind heavy 3D canvas loading!
    renderPlateList();
    settingsUI?.onWorkspaceStateChanged?.(printerChanged);
    if (printerChanged && st.world === 'print') {
      if (st.plate_view === '3d_model' && printView.partMeshes.size > 0) {
        platesUI?.evaluateLiveViolations?.({ clearCli: true });
      }
      refreshActivePlateViolations(st.active_plate_id);
    }

    const asmKey = buildAsmKey(st);
    const needAsm = st.has_assembly_world && asmKey !== loadedAsmKey;
    const plateKey = buildPlateKey(st);
    const needSliceHydrate = Boolean(st.has_slice && st.plate_view === '3d_sliced' && !printView.slice3d);
    const needPrint = st.has_print_world && (plateKey !== loadedPlateKey || needSliceHydrate);
    const targetWorld = st.world || (st.has_assembly_world ? 'assembly' : 'print');

    // Keep portal thumbnails strictly scoped to the current project's assembly_sig & printer-scoped print thumb sig
    if (st.assembly_sig !== worldThumbSigs.assembly) {
      worldThumbSigs.assembly = st.assembly_sig || null;
      worldThumbs.assembly = st.assembly_sig ? (loadCachedThumb('assembly', st.assembly_sig) || null) : null;
    }
    const nextPrintThumbSig = buildPrintThumbSig(st);
    if (nextPrintThumbSig !== worldThumbSigs.print) {
      worldThumbSigs.print = nextPrintThumbSig;
      worldThumbs.print = nextPrintThumbSig ? (loadCachedThumb('print', nextPrintThumbSig) || null) : null;
    }

    if (!st.has_assembly_world) {
      asmMeta = null;
      loadedAsmFile = null;
      loadedAsmKey = null;
      loadedAsmGeoKey = null;
    }
    if (!st.has_print_world) {
      loadedPlateKey = null;
      loadedPrintSig = null;
      loadedGeometrySig = null;
      sliceMeta = null;
      printMeta = null;
      printView.clearModel();
      printView.clearSlice3D();
      printView.selectParts([]);
      renderFindingList();
      renderContextChip();
    }

    // Fast boot: as soon as initial state metadata arrives, mount the workspace chrome & live 3D build plate
    // in the last known world/perspective and dismiss the launch curtain — heavy 3D meshes & layers load in-canvas!
    if (!workspaceBooted && (st.has_print_world || st.has_assembly_world)) {
      if (st.bed_mm || st.exclude_mm || st.plate_family) {
        printView.setBedDimensions?.(st.bed_mm, st.exclude_mm, st.plate_family);
      }
      if (st.bed_type) printView.setBedType?.(st.bed_type);
      if (st.prime_tower !== undefined) {
        if (printMeta) printMeta.prime_tower = st.prime_tower;
        printView.setPrimeTower?.(st.prime_tower);
      }
      const activeBootPl = (st.plates || []).find((p) => p.id === st.active_plate_id) || null;
      const bootCam = targetWorld === 'print'
        ? (st.camera_print?.pos ? st.camera_print : (activeBootPl?.camera_print?.pos ? activeBootPl.camera_print : (st.camera_3d?.pos ? st.camera_3d : null)))
        : (st.camera_assembly?.pos ? st.camera_assembly : null);
      // Mount world & resize renderer FIRST so camera.aspect matches the true viewport BEFORE framing & revealing canvas!
      await switchWorld(targetWorld, false, { skipLoad: true });
      if (targetWorld === 'print') {
        preFramedBboxKey = null;
        if (bootCam) {
          printView.setCameraState(bootCam);
        } else if (activeBootPl?.bbox) {
          if (printView.fitCameraToWorldBbox?.(activeBootPl.bbox, 'iso', false)) {
            preFramedBboxKey = bboxKeyOf(st.active_plate_id, activeBootPl.bbox);
          }
        } else {
          printView.fitBuildPlate?.('iso', false);
        }
        printLoadCamSeq = printView.getUserCameraSeq?.() ?? 0;
      } else if (targetWorld === 'assembly' && bootCam) {
        asmView.setCameraState(bootCam);
      }
      dismissLaunchCurtain();
    } else if (!workspaceBooted && !st.restoring) {
      await switchWorld(targetWorld, false, { skipLoad: true });
      dismissLaunchCurtain();
    } else if (targetWorld === 'print') {
      if (st.bed_mm || st.exclude_mm || st.plate_family) {
        printView.setBedDimensions?.(st.bed_mm, st.exclude_mm, st.plate_family);
      }
      if (st.bed_type) printView.setBedType?.(st.bed_type);
      if (st.prime_tower !== undefined) {
        if (printMeta) printMeta.prime_tower = st.prime_tower;
        printView.setPrimeTower?.(st.prime_tower);
      }
    }

    // Priority loading: load the ACTIVE world first so the canvas becomes interactive immediately,
    // then warm the inactive world quietly in the background!
    const loadPrintFirst = targetWorld === 'print' && needPrint;
    const loadAsmFirst = targetWorld === 'assembly' && needAsm;

    const isTargetStillCurrent = () => {
      const cur = navStore.effectiveTarget();
      if (cur.world !== targetWorld) return false;
      if (targetWorld === 'assembly') {
        const wantProj = st.assembly_project_id || st.active_project_id || null;
        return !wantProj || !cur.projectId || cur.projectId === wantProj;
      }
      return !st.active_plate_id || !cur.plateId || cur.plateId === st.active_plate_id;
    };

    // Decoupled background catch-up: when switching plates from the Left Panel (nonBlocking or drawer open),
    // let the 3D canvas catch up independently while Left Panel stays 100% responsive!
    if ((nonBlocking || mobDrawer === 'left') && loadPrintFirst) {
      if (supersededSseLoadCard) {
        supersededSseLoadCard = false;
        hideLoading();
      }
      releaseSuppress();
      loadPrintWorld(st, plateKey, { showUi: false })
        .then(async (stillLatest) => {
          if (!stillLatest || historySlicerCtx || !isTargetStillCurrent()) return;
          sseSync.beginSuppressPush();
          try {
            renderPlateList();
            await switchWorld(targetWorld, false, { skipLoad: true });
            renderPins();
          } finally {
            sseSync.endSuppressPush();
          }
        })
        .catch((err) => { console.warn('loadPrintWorld failed:', err); })
        .finally(() => {
          if (wasWaitingSliced && st?.has_slice) {
            printUI?.finishSlice3DLoad?.(st.active_plate_id);
          }
        });
      return true;
    }

    let loadOk = true;
    fgLoadDepth += 1;
    try {
      if (loadPrintFirst) {
        if (!hideOverlay) showLoading('Loading Print Plate…', 8, 'Restoring workspace');
        loadOk = await loadPrintWorld(st, plateKey, { showUi: !hideOverlay });
      } else if (loadAsmFirst) {
        const fastAsmSync = Boolean(asmMeta && loadedAsmGeoKey && buildAsmGeoKey(st) === loadedAsmGeoKey && asmView.partMeshes.size > 0);
        const asmLbl = st.assembly_project_name ? `Loading ${st.assembly_project_name}…` : 'Loading Assembly…';
        if (!hideOverlay && !fastAsmSync) showLoading(asmLbl, 8, 'Building assembled model');
        loadOk = await loadAssemblyWorld(st, { showUi: !hideOverlay && !fastAsmSync });
      } else if (targetWorld === 'print' && needPrint) {
        if (!hideOverlay) showLoading('Loading Print Plate…', 8, 'Restoring workspace');
        loadOk = await loadPrintWorld(st, plateKey, { showUi: !hideOverlay });
      } else if (targetWorld === 'assembly' && needAsm) {
        const fastAsmSync = Boolean(asmMeta && loadedAsmGeoKey && buildAsmGeoKey(st) === loadedAsmGeoKey && asmView.partMeshes.size > 0);
        const asmLbl = st.assembly_project_name ? `Loading ${st.assembly_project_name}…` : 'Loading Assembly…';
        if (!hideOverlay && !fastAsmSync) showLoading(asmLbl, 8, 'Building assembled model');
        loadOk = await loadAssemblyWorld(st, { showUi: !hideOverlay && !fastAsmSync });
      }

      if (loadOk === false || !isTargetStillCurrent()) {
        return false;
      }

      renderPlateList();
      await switchWorld(targetWorld, false, { skipLoad: true });
      if (!isTargetStillCurrent()) {
        return false;
      }
      renderPins();
    } finally {
      fgLoadDepth = Math.max(0, fgLoadDepth - 1);
      if (wasWaitingSliced && st?.has_slice) {
        printUI?.finishSlice3DLoad?.(st.active_plate_id);
      }
      if (!navStore.isPending()) {
        printUI?.setPlateLoading?.(false);
        updatePlateViewControls();
      }
      if (loadOk !== false && isTargetStillCurrent() && fgLoadDepth === 0 && (!hideOverlay || hadNavPending || hadNavCard || supersededSseLoadCard)) {
        supersededSseLoadCard = false;
        hideLoading();
      }
      releaseSuppress();
    }

    // Background print warming on desktop ONLY if this target is still current, and NEVER invalidating foreground loadGen!
    const isMob = window.innerWidth <= 900;
    if (!isMob && loadOk !== false && isTargetStillCurrent() && loadAsmFirst && needPrint) {
      bgWorldName = 'print';
      bgWorldPromise = loadPrintWorld(st, plateKey, { showUi: false, background: true })
        .then((okBg) => { if (okBg && isTargetStillCurrent()) { updateWorldPip(); renderPlateList(); } })
        .catch(() => {})
        .finally(() => { bgWorldPromise = null; bgWorldName = null; });
    }
  } finally {
    releaseSuppress();
  }

  // Keep IndexedDB tidy in the background (retains current assembly, active plate, and active slice)
  blobCache.prune([st.assembly_sig, st.print_sig, st.slice_cache_key]).catch(() => {});

  if (sseSync.shouldApplyFocus(st.focus)) {
    await sseSync.applyRemoteFocus(st.focus, st);
  }
  if (!uiNavRestored) {
    queueMicrotask(() => { restoreSavedUiNavState().catch(() => {}); });
  }
  return true;
}

async function applyRemoteState(st) {
  if (!st) return;
  if (!navStore.shouldAcceptServerState(st)) {
    renderPlateList();
    return;
  }
  const rev = sseSync.acceptFullStateRevision(st);
  if (!rev.accepted) return;
  const hadNavPendingRemote = navStore.isPending();
  navStore.commitServerState(st);
  if (historySlicerCtx) {
    state = st;
    renderSidebarPrinters();
    renderPlateList();
    return;
  }
  const plateKey = buildPlateKey(st);
  const asmKey = buildAsmKey(st);
  const asmGeoKey = buildAsmGeoKey(st);
  const needAsmGeoReload = Boolean(st.world === 'assembly' && st.has_assembly_world && asmGeoKey !== loadedAsmGeoKey);
  const needAsmMetaSync = Boolean(!needAsmGeoReload && st.world === 'assembly' && st.has_assembly_world && asmKey !== loadedAsmKey);
  if (!state || needAsmGeoReload || (st.world === 'print' && plateKey !== loadedPlateKey)) {
    await handleLoaded(st, { forceAcceptSettled: true, alreadyAcceptedRev: true });
    return;
  }
  if (needAsmMetaSync && pendingAsmEditCount === 0 && !asmView.isInteractingWithParts?.()) {
    loadAssemblyWorld(st, { showUi: false }).catch(() => {});
  }
  sseSync.beginSuppressPush();
  try {
    const prevWorld = state.world;
    const prevPv = state.plate_view;
    const prevSliceQueue = state?.slice_queue;
    const prevPrinterId = state?.selected_printer_id;
    const prevBedKey = JSON.stringify([state?.bed_mm, state?.exclude_mm, state?.max_z_mm]);
    state = st;
    const printerChanged = onActivePrinterChanged(st);
    if (!printerChanged) renderSidebarPrinters();
    settingsUI?.onWorkspaceStateChanged?.(printerChanged || prevPrinterId !== st.selected_printer_id);
    if (st.bed_mm || st.exclude_mm || st.plate_family) {
      printView.setBedDimensions?.(st.bed_mm, st.exclude_mm, st.plate_family);
      if (printMeta) {
        if (Array.isArray(st.bed_mm) && st.bed_mm.length >= 2) printMeta.bed_mm = st.bed_mm;
        if (Array.isArray(st.exclude_mm)) {
          printMeta.exclude_mm = st.exclude_mm.length >= 4 ? st.exclude_mm : (st.exclude_mm.length === 0 ? [0, 0, 0, 0] : printMeta.exclude_mm);
        }
        if (st.max_z_mm != null) printMeta.max_z_mm = st.max_z_mm;
        if (st.selected_printer_model) printMeta.printer_model = st.selected_printer_model;
        if (st.plate_family) printMeta.plate_family = st.plate_family;
      }
    }
    if (st.prime_tower !== undefined) {
      if (printMeta) printMeta.prime_tower = st.prime_tower;
      printView.setPrimeTower?.(st.prime_tower);
    }
    const nextBedKey = JSON.stringify([st?.bed_mm, st?.exclude_mm, st?.max_z_mm]);
    if ((printerChanged || prevPrinterId !== st.selected_printer_id || prevBedKey !== nextBedKey) && state.world === 'print') {
      const actPl = (st.plates || []).find((p) => p.id === st.active_plate_id);
      if (state.plate_view === '3d_model' && printView.partMeshes.size > 0) {
        platesUI?.evaluateLiveViolations?.({ clearCli: true });
      } else if (state.plate_view === '3d_sliced' && !st.has_slice && Array.isArray(actPl?.violations) && actPl.violations.some((v) => v && v.blocking !== false)) {
        bumpToModelOnBlockingViolations(actPl.violations, { sync: true, focus: false });
      }
      refreshActivePlateViolations(state.active_plate_id);
      if (!printerChanged) refreshSidebarPrinters();
    }
    if (st.slice_queue && printUI) {
      const accepted = printUI.onSliceQueueEvent(st.slice_queue) !== false;
      if (!accepted && prevSliceQueue) {
        state = { ...state, slice_queue: prevSliceQueue };
      }
    }
    updateUndoRedoBtns();
    renderSaveStatusBar();
    maybeShowRecoveryWarning(st);
    renderPlateList();
    if (st.world !== prevWorld) {
      await switchWorld(st.world, false);
      if (hadNavPendingRemote) hideLoading();
    } else if (st.world === 'print' && st.plate_view !== prevPv) {
      await setPlateView(st.plate_view, false);
      if (hadNavPendingRemote) hideLoading();
    } else if (hadNavPendingRemote) {
      hideLoading();
    }
    if (state.world === 'print' && printView.slice3d) {
      if (st.layer != null && sliceMeta) {
        const idx = sliceMeta.layers.indexOf(st.layer);
        if (idx >= 0 && (idx !== scrubbers.getActiveLayerIdx() || (st.seg_in_layer != null && st.seg_in_layer !== scrubbers.getActiveLayerProg()))) {
          await scrubbers.setActiveLayerIndex(idx, { sync: false, prog: st.seg_in_layer ?? undefined, avoidClipping: false });
        }
      } else if (st.seg_in_layer != null && st.seg_in_layer !== scrubbers.getActiveLayerProg()) {
        scrubbers.setLayerProgression(st.seg_in_layer);
      }
      if (st.color_mode && activeColorMode !== st.color_mode) {
        setSliceColorMode(st.color_mode, false);
      }
      if (typeof st.show_seams === 'boolean' && $('chk-3d-seams').checked !== st.show_seams) {
        setSeamsVisible(st.show_seams);
      }
      if (typeof st.show_nozzle_path === 'boolean' && $('chk-3d-path') && $('chk-3d-path').checked !== st.show_nozzle_path) {
        setNozzlePathVisible(st.show_nozzle_path);
      }
      if (st.below_mode) {
        const normBelow = st.below_mode === 'single' ? 'single' : 'solid';
        if (BELOW_MODES[belowModeIdx]?.id !== normBelow) {
          setBelowLayerMode(normBelow, false);
        }
      }
      if (typeof st.gcode_open === 'boolean' && gcodeInspector.isOpen() !== st.gcode_open) {
        gcodeInspector.setOpen(st.gcode_open);
      }
      if (st.camera_3d?.pos && !st.focus?.seq) {
        printView.setCameraState(st.camera_3d);
      }
      if (st.selection?.finding_id && sliceMeta?.lint?.findings) {
        const f = sliceMeta.lint.findings.find((x) => x.id === st.selection.finding_id);
        if (f && printView.highlightedFinding?.id !== f.id) {
          printView.setHighlightedFinding(f);
          scrubbers.paintProgMinimap();
        }
      } else if (!st.selection?.finding_id && printView.highlightedFinding) {
        printView.setHighlightedFinding(null);
        scrubbers.paintProgMinimap();
      }
      renderFindingList();
    }
    if (asmMeta && state.world === 'assembly') {
      if (!st.assembly_is_project) asmView.applyPalette(st.palette);
      asmView.setHiddenParts(st.hidden_parts);
      if (typeof st.explode === 'number') {
        $('explode-slider').value = String(Math.round(st.explode * 100));
        $('explode-val').textContent = `${Math.round(st.explode * 100)}%`;
        asmView.setExplode(st.explode);
      }
      if (st.camera_3d?.pos && !st.focus?.seq) asmView.setCameraState(st.camera_3d);
      if (st.selection?.part_id !== undefined) asmView.selectPart(st.selection.part_id);
      filamentStudio.renderColorGroups();
      filamentStudio.renderPartList();
      filamentStudio.renderSelectedPartControls();
      renderPlateList();
    }
    if (sseSync.shouldApplyFocus(st.focus)) {
      await sseSync.applyRemoteFocus(st.focus, st);
    }
    renderPins();
    updateWorldPip();
    if (st.note) toast(`Agent: ${st.note}`, 3200);
  } finally {
    sseSync.endSuppressPush();
  }
}

// --- UI Event Bindings ---

$('btn-mob-left').onclick = () => setMobDrawer(mobDrawer === 'left' ? null : 'left');
$('btn-mob-right').onclick = () => setMobDrawer(mobDrawer === 'right' ? null : 'right');
$('mob-scrim').onclick = () => setMobDrawer(null);

// Unified mobile Safari / iOS PWA touch-scroll isolation: prevent drags inside HUD drawers,
// overlays, scrims, and floating bars from leaking into the WebGL canvas or document scroll
// even when drawer content does not overflow, while preserving native scrolling when it does.
// Single universal UI overlay scroll, wheel, and pinch shield across all panels,
// menus, popovers, toolbars, drawers, modals, and scrims (never leaks into 3D canvas).
installTouchScrollGuard(document);
async function triggerUndo(isRedo = false) {
  if (!isRedo && asmTools?.hasActivePosePreview?.()) {
    asmTools.cancelPosePreview();
    return;
  }
  if (state?.world === 'print') {
    if (isRedo) await platesUI?.doPlateRedo?.(pendingPlateEditPromise);
    else await platesUI?.doPlateUndo?.(pendingPlateEditPromise);
    return;
  }
  if (!isRedo && !state?.assembly_is_project && subpartDrill.hasUndo()) {
    subpartDrill.undoHiddenSubRegion();
    return;
  }
  if (isRedo ? redoStack.length > 0 : undoStack.length > 0) {
    if (isRedo) doRedo();
    else doUndo();
    return;
  }
  if (state?.assembly_is_project) {
    if (pendingAsmEditCount > 0) {
      try { await asmEditQueue; } catch (_) {}
    }
    if (isRedo ? state?.can_redo : state?.can_undo) {
      if (isRedo) await platesUI?.doPlateRedo?.(asmEditQueue);
      else await platesUI?.doPlateUndo?.(asmEditQueue);
    }
  }
}
$('btn-undo').onclick = () => { triggerUndo(false); };
$('btn-redo').onclick = () => { triggerUndo(true); };
$('btn-save-retry')?.addEventListener('click', async () => {
  if (saveRetryInFlight) return;
  saveRetryInFlight = true;
  renderSaveStatusBar();
  try {
    const r = await fetch('/api/plates/flush', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ plate_id: state?.save_status?.plate_id || state?.active_plate_id || null }),
    });
    const d = await r.json().catch(() => ({}));
    if (isFreshPartialState(d.state)) {
      if ('save_status' in d.state) {
        state = { ...(state || {}), save_status: d.state.save_status };
      }
      advanceContiguousStateRev(d.state);
    }
    if (!r.ok || d.ok === false) {
      toast(`Save still failing: ${d.error || `HTTP ${r.status}`}`, 3200);
    } else {
      toast('Saved', 1600);
    }
  } catch (err) {
    toast(`Retry failed: ${err.message}`, 3000);
  } finally {
    saveRetryInFlight = false;
    renderSaveStatusBar();
  }
});

// Top Bar Model/Sliced toggle + Floating 2D/3D Toggle + Color/Seams Menu + Vertical Layer Precision Scrubber
document.querySelectorAll('#top-plate-mode [data-pview]').forEach((btn) => {
  btn.onclick = async () => {
    if (btn.disabled) return;
    if (historySlicerCtx) await exitHistorySlicerIfNeeded();
    setPlateView(btn.dataset.pview, true);
  };
});
$('btn-color-menu').onclick = (e) => {
  e.stopPropagation();
  const pop = $('color-menu-pop');
  const btn = $('btn-color-menu');
  const open = pop.classList.contains('hidden');
  pop.classList.toggle('hidden', !open);
  btn.classList.toggle('active', open);
  if (open) {
    const br = btn.getBoundingClientRect();
    const pw = pop.offsetWidth || 196;
    const cx = Math.max(pw * 0.5 + 8, Math.min(window.innerWidth - pw * 0.5 - 8, br.left + br.width * 0.5));
    pop.style.left = `${Math.round(cx)}px`;
    if (br.top > window.innerHeight * 0.5) {
      pop.style.top = 'auto';
      pop.style.bottom = `${Math.round(window.innerHeight - br.top + 8)}px`;
    } else {
      pop.style.bottom = 'auto';
      pop.style.top = `${Math.round(br.bottom + 8)}px`;
    }
  }
};
document.querySelectorAll('#color-menu-pop .cmenu-opt').forEach((btn) => {
  btn.onclick = () => {
    setSliceColorMode(btn.dataset.cm, true);
    closeColorMenu();
  };
});

scrubbers.bindEvents();
gcodeInspector.bindEvents();

$('chk-3d-seams').onchange = () => {
  setSeamsVisible($('chk-3d-seams').checked, true);
};
if ($('chk-3d-path')) {
  $('chk-3d-path').onchange = () => {
    setNozzlePathVisible($('chk-3d-path').checked, true);
  };
}

pinController.bindEvents();

// Unified File Upload helper (shared by Drag-and-Drop AND Mobile/Desktop File Picker!)
async function uploadModelFile(file) {
  if (!file) return;
  const isPrintWorld = state?.world === 'print';
  const looksSliced = file.name.toLowerCase().endsWith('.gcode.3mf');
  const headers = {
    'Content-Type': 'application/octet-stream',
    'X-Filename': encodeURIComponent(file.name),
  };
  if (isPrintWorld || looksSliced || file.name.toLowerCase().endsWith('.3mf')) {
    headers['X-World'] = 'print';
    if ((state?.plates?.length || 0) > 0) headers['X-Append-Plate'] = '1';
  }
  setMobDrawer(null);
  showLoading(`Uploading ${file.name}…`, 18, `${(file.size / 1048576).toFixed(1)} MB`);
  try {
    const r = await fetch('/api/upload', { method: 'POST', headers, body: file });
    const d = await r.json();
    if (!r.ok) {
      hideLoading();
      toast(`Load error: ${d.error}`, 3500);
    } else {
      toast(headers['X-Append-Plate'] ? `Added plate: ${file.name}` : `Opened ${file.name}`, 1800);
    }
  } catch (err) {
    hideLoading();
    toast(`Upload failed: ${err.message}`, 3500);
  }
}

const filePickerInput = $('file-picker-input');
let openProjectUI = null;
$('btn-empty-open')?.addEventListener('click', () => openProjectUI ? openProjectUI.open() : filePickerInput?.click());
$('btn-add-plate')?.addEventListener('click', () => openProjectUI ? openProjectUI.open() : filePickerInput?.click());
filePickerInput?.addEventListener('change', async () => {
  const f = filePickerInput.files?.[0];
  filePickerInput.value = '';
  if (f) await uploadModelFile(f);
});

// Full-Window Drag-and-Drop File Loader (.3mf, .gcode.3mf, .stl, .obj, .glb)
let dropDepth = 0;
const dropOverlay = $('drop-overlay');
const isFileDrag = (e) => Array.from(e.dataTransfer?.types || []).includes('Files');

window.addEventListener('dragenter', (e) => {
  if (!isFileDrag(e)) return;
  e.preventDefault();
  dropDepth += 1;
  dropOverlay.classList.remove('hidden');
});
window.addEventListener('dragover', (e) => {
  if (!isFileDrag(e)) return;
  e.preventDefault();
  e.dataTransfer.dropEffect = 'copy';
});
window.addEventListener('dragleave', (e) => {
  if (!isFileDrag(e)) return;
  dropDepth = Math.max(0, dropDepth - 1);
  if (dropDepth === 0) dropOverlay.classList.add('hidden');
});
window.addEventListener('drop', async (e) => {
  if (!isFileDrag(e)) return;
  e.preventDefault();
  dropDepth = 0;
  dropOverlay.classList.add('hidden');
  const file = e.dataTransfer?.files?.[0];
  if (file) await uploadModelFile(file);
});

$('explode-slider').oninput = () => {
  const frac = (+$('explode-slider').value) / 100;
  $('explode-val').textContent = `${$('explode-slider').value}%`;
  asmView.setExplode(frac);
  pushStateDebounced({ explode: frac });
};

// Interactive 3D ViewCube (faces + 8 corners; single-click rotates, double-click fits, drag orbits)
asmView.viewCubeEl = $('viewcube');
let vcDrag = null;
let vcLastClick = { t: 0, dir: '' };
const vcScene = $('viewcube-scene');

// Highlight all 3 corner patches sharing the same 3D corner direction on hover
vcScene.addEventListener('mouseover', (e) => {
  const c = e.target.closest('.vc-c');
  document.querySelectorAll('#viewcube .vc-hot').forEach((el) => el.classList.remove('vc-hot'));
  if (c && c.dataset.dir) {
    document.querySelectorAll(`#viewcube .vc-c[data-dir="${c.dataset.dir}"]`).forEach((el) => el.classList.add('vc-hot'));
  }
});
vcScene.addEventListener('mouseleave', () => {
  document.querySelectorAll('#viewcube .vc-hot').forEach((el) => el.classList.remove('vc-hot'));
});

vcScene.addEventListener('pointerdown', (e) => {
  if (e.button !== 0) return;
  const hitEl = e.target.closest('.vc-c') || e.target.closest('.vc-face');
  vcDrag = { x: e.clientX, y: e.clientY, moved: false, dirStr: hitEl?.dataset.dir || null };
  vcScene.setPointerCapture(e.pointerId);
});
vcScene.addEventListener('pointermove', (e) => {
  if (!vcDrag) return;
  const dx = e.clientX - vcDrag.x, dy = e.clientY - vcDrag.y;
  if (!vcDrag.moved && Math.hypot(dx, dy) < 3) return;
  vcDrag.moved = true;
  vcDrag.x = e.clientX; vcDrag.y = e.clientY;
  active3DView().orbitByDelta(dx * 2.2, dy * 2.2);
});
vcScene.addEventListener('pointerup', (e) => {
  if (!vcDrag) return;
  const { moved, dirStr } = vcDrag;
  vcDrag = null;
  active3DView()._hidePivotDot();
  try { vcScene.releasePointerCapture(e.pointerId); } catch (_) {}
  if (!moved && dirStr) {
    const now = performance.now();
    const isDbl = (now - vcLastClick.t) < 340 && vcLastClick.dir === dirStr;
    vcLastClick = { t: isDbl ? 0 : now, dir: dirStr };
    const dir = dirStr.split(',').map(Number);
    active3DView().snapView(dir, isDbl, true);
  }
});

const BACKDROP_CYCLE = [
  { id: 'studio', icon: '◐', label: 'Studio Neutral', hex: '#343a46' },
  { id: 'light',  icon: '☀', label: 'Light Desk',     hex: '#d8dde6' },
  { id: 'dark',   icon: '☾', label: 'Dark',           hex: '#161920' },
];
let backdropIdx = 0;
function syncRootBackdropColor(b) {
  document.documentElement.style.backgroundColor = b.hex;
  document.body.style.backgroundColor = b.hex;
  document.body.classList.toggle('backdrop-light', b.id === 'light');
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute('content', b.hex);
}
syncRootBackdropColor(BACKDROP_CYCLE[0]);
$('btn-hud-backdrop').onclick = () => {
  backdropIdx = (backdropIdx + 1) % BACKDROP_CYCLE.length;
  const b = BACKDROP_CYCLE[backdropIdx];
  asmView.setBackdrop(b.id);
  printView.setBackdrop(b.id);
  syncRootBackdropColor(b);
  $('btn-hud-backdrop').textContent = b.icon;
  $('btn-hud-backdrop').title = `Backdrop: ${b.label} (click to cycle)`;
  toast(`Backdrop: ${b.label}`, 1200);
};

// ==================== CANVAS TOOLS COLLAPSIBLE TRAY + MESH VIEW ====================
let canvasToolsOpen = false;
let meshDisplayMode = 'solid'; // 'solid' | 'wireframe' | 'health'

function setCanvasToolsOpen(open) {
  canvasToolsOpen = Boolean(open);
  const tray = $('canvas-tools-tray');
  const toggle = $('btn-hud-tools');
  if (tray) tray.classList.toggle('hidden', !canvasToolsOpen);
  if (toggle) {
    toggle.classList.toggle('expanded', canvasToolsOpen);
    toggle.setAttribute('aria-expanded', String(canvasToolsOpen));
  }
  if (!canvasToolsOpen) closeMeshViewMenu();
}

function syncCanvasToolsIndicator() {
  const dot = $('hud-tools-dot');
  const toggle = $('btn-hud-tools');
  const anyActive = Boolean(
    meshDisplayMode !== 'solid'
    || asmTools?.isMeasureOpen?.()
    || asmTools?.isStepsOpen?.()
  );
  if (dot) dot.classList.toggle('hidden', !anyActive);
  if (toggle) toggle.classList.toggle('active', anyActive && !canvasToolsOpen);
}

$('btn-hud-tools')?.addEventListener('click', (e) => {
  e.stopPropagation();
  setCanvasToolsOpen(!canvasToolsOpen);
  syncCanvasToolsIndicator();
});

function fmtTriCount(n) {
  const v = Math.max(0, Math.round(Number(n) || 0));
  if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(2)}M`;
  if (v >= 10_000) return `${(v / 1_000).toFixed(1)}k`;
  if (v >= 1_000) return `${(v / 1_000).toFixed(2)}k`;
  return String(v);
}

function closeMeshViewMenu() {
  $('mesh-view-pop')?.classList.add('hidden');
}

function syncMeshViewUi() {
  const inAsm = Boolean(state?.world === 'assembly' && state?.has_assembly_world);
  const inPrintModel = Boolean(state?.world === 'print' && state?.has_print_world && state?.plate_view === '3d_model');
  const canShow = inAsm || inPrintModel;
  const btn = $('btn-hud-mesh');
  if (btn) {
    btn.classList.toggle('hidden', !canShow);
    btn.classList.toggle('active', canShow && meshDisplayMode !== 'solid');
    const lbl = meshDisplayMode === 'wireframe' ? 'Wireframe' : (meshDisplayMode === 'health' ? 'Mesh Health' : 'Solid');
    btn.title = `Mesh View: ${lbl}`;
  }
  if (!canShow) closeMeshViewMenu();
  document.querySelectorAll('#mesh-view-pop [data-mv]').forEach((opt) => {
    const isAct = opt.dataset.mv === meshDisplayMode;
    opt.classList.toggle('active', isAct);
    opt.setAttribute('aria-checked', String(isAct));
  });
  const pill = $('mesh-stats-pill');
  if (!pill) return;
  if (!canShow || meshDisplayMode === 'solid') {
    pill.classList.add('hidden');
    syncCanvasToolsIndicator();
    return;
  }
  const view = inAsm ? asmView : printView;
  const stats = view?.getMeshDisplayStats?.();
  if (!stats || !stats.partCount) {
    pill.classList.add('hidden');
    syncCanvasToolsIndicator();
    return;
  }
  const triStr = `${fmtTriCount(stats.totalTris)} tris`;
  const scope = stats.scopeLabel ? `<span class="ms-scope">${escHtml(stats.scopeLabel)}</span>` : '';
  const isWire = meshDisplayMode === 'wireframe';
  const openTot = (stats.openEdges || 0) + (stats.nonManifoldEdges || 0);
  pill.classList.toggle('is-health', !isWire);
  pill.innerHTML = `
    <div class="mv-bar-head">
      <div class="mv-seg" role="group" aria-label="Mesh display mode">
        <button type="button" class="mv-seg-btn ${isWire ? 'active' : ''}" data-mv-quick="wireframe" aria-pressed="${isWire}">Wire</button>
        <button type="button" class="mv-seg-btn ${!isWire ? 'active' : ''}" data-mv-quick="health" aria-pressed="${!isWire}">Health</button>
      </div>
      <div class="mv-bar-summary">
        <strong class="mono">${triStr}</strong>${scope ? `<span class="ms-sep" aria-hidden="true">·</span>${scope}` : ''}
      </div>
      <button type="button" class="chip-close-btn" data-mv-quick="solid" aria-label="Exit ${isWire ? 'wireframe' : 'mesh health'}">×</button>
    </div>
    ${!isWire ? `
    <div class="mv-bar-metrics">
      <span class="ms-tag" title="Tiny triangles &lt; 0.15 mm² (dense tessellation that can cause choppy curved walls)"><i class="ms-dot amber"></i>${stats.microFacetPct}% micro</span>
      <span class="ms-tag" title="Needle / high-aspect-ratio triangles (&gt; 12:1)"><i class="ms-dot magenta"></i>${fmtTriCount(stats.sliverCount)} slivers</span>
      <span class="ms-tag" title="Subtle 0.5°–8° ripples between adjacent faces that fracture flat walls"><i class="ms-dot cyan"></i>${fmtTriCount(stats.microCreaseEdges)} creases</span>
      <span class="ms-tag ${openTot > 0 ? 'warn' : ''}" title="Open boundary or non-manifold edges"><i class="ms-dot red"></i>${fmtTriCount(openTot)} open</span>
    </div>` : ''}
  `;
  pill.classList.remove('hidden');
  syncCanvasToolsIndicator();
}

function setMeshDisplayMode(nextMode, { announce = true } = {}) {
  const mode = (nextMode === 'wireframe' || nextMode === 'health') ? nextMode : 'solid';
  meshDisplayMode = mode;
  asmView.setMeshDisplayMode(mode);
  printView.setMeshDisplayMode(mode);
  closeMeshViewMenu();
  setCanvasToolsOpen(false);
  syncMeshViewUi();
  // Only toast when returning to Solid (for Wireframe / Mesh Health the bottom toolbar itself confirms the mode)
  if (announce && mode === 'solid') {
    toast('Mesh View: Solid', 1100);
  }
}

$('btn-hud-mesh')?.addEventListener('click', (e) => {
  e.stopPropagation();
  const pop = $('mesh-view-pop');
  if (!pop) return;
  const opening = pop.classList.contains('hidden');
  $('color-menu-pop')?.classList.add('hidden');
  pop.classList.toggle('hidden', !opening);
  if (opening) {
    const r = $('btn-hud-mesh').getBoundingClientRect();
    const popW = pop.offsetWidth || 214;
    const left = Math.min(window.innerWidth - popW - 10, Math.round(r.right + 8));
    const top = Math.min(window.innerHeight - 160, Math.max(12, Math.round(r.top)));
    pop.style.left = `${Math.max(10, left)}px`;
    pop.style.top = `${top}px`;
    pop.style.transform = 'none';
  }
});

document.querySelectorAll('#mesh-view-pop [data-mv]').forEach((btn) => {
  btn.addEventListener('click', (e) => {
    e.stopPropagation();
    setMeshDisplayMode(btn.dataset.mv);
  });
});

$('mesh-stats-pill')?.addEventListener('click', (e) => {
  const q = e.target?.closest?.('[data-mv-quick]')?.dataset?.mvQuick;
  if (q) setMeshDisplayMode(q, { announce: false });
});

document.addEventListener('pointerdown', (e) => {
  const pop = $('mesh-view-pop');
  const hud = $('canvas-top-left-hud');
  if (pop && !pop.classList.contains('hidden')) {
    if (!pop.contains(e.target) && !$('btn-hud-mesh')?.contains(e.target)) {
      closeMeshViewMenu();
    }
  }
  if (canvasToolsOpen && hud && !hud.contains(e.target) && (!pop || !pop.contains(e.target))) {
    setCanvasToolsOpen(false);
    syncCanvasToolsIndicator();
  }
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    closeMeshViewMenu();
    if (canvasToolsOpen) {
      setCanvasToolsOpen(false);
      syncCanvasToolsIndicator();
    }
  }
});

filamentStudio.bindEvents();
asmTools = createAssemblyTools({
  $,
  getState: () => state,
  getAsmMeta: () => asmMeta,
  getPrintMeta: () => printMeta,
  asmView,
  printView,
  toast,
  onStateUpdated: (nextSt) => handleLoaded(nextSt, { silent: true }),
  onReloadAssembly: async (nextSt, preloadedMeta = null) => {
    state = { ...(state || {}), ...nextSt };
    advanceContiguousStateRev(nextSt);
    await loadAssemblyWorld(state, { showUi: false, preloadedMeta });
    updateUndoRedoBtns();
    renderSaveStatusBar();
    updateWorldPip();
  },
  onCommitPrintTransform: (payload) => platesUI?.handlePartTransformCommit?.(payload),
  onRenderPrintSelectionUI: () => platesUI?.renderSelectionUI?.(),
  enqueueAsmEdit,
  onSnapChanged: () => updateUndoRedoBtns(),
  getDrilledObjKey: () => subpartDrill.getGroupDrillKey(),
  isMultiSelectMode: () => multiSelectMode,
  isSubPartMode: () => subpartDrill.isActive(),
  onCanvasModeChange: (mode) => setCanvasMode(mode),
  onCanvasModeExit: (mode) => exitCanvasMode(mode),
  onHudToolStateChange: ({ collapseTray = false } = {}) => {
    if (collapseTray) setCanvasToolsOpen(false);
    syncCanvasToolsIndicator();
  },
  onOpenColorPicker: (ids, anchorEl) => {
    const first = filamentStudio.describePartFilament(ids[0], 'assembly');
    const allSame = ids.every((id) => filamentStudio.describePartFilament(id, 'assembly').key === first.key);
    const p0 = (asmMeta?.parts || []).find((p) => p.id === ids[0]);
    filamentStudio.openPopover(anchorEl || $('btn-chip-swatch'), {
      world: 'assembly',
      anchorKey: 'selection',
      targetIds: ids,
      title: ids.length > 1 ? `Filament for ${ids.length} selected parts` : `Filament for ${p0?.name || ids[0]}`,
      excludeKey: allSame ? first.key : null,
    });
  },
  onJumpToPlate: async (plateNum, objectId) => {
    const curFile = state?.assembly_file;
    const match = (state?.plates || []).find((pl) => pl.plate_num === plateNum && (!curFile || pl.file === curFile))
      || (state?.plates || []).find((pl) => pl.plate_num === plateNum);
    if (!match) return;
    await navigateTo({ plateId: match.id, world: 'print' }, { showUi: true });
    if (objectId != null) {
      setTimeout(() => {
        const pHit = (printMeta?.parts || []).find((p) => String(p.object_id) === String(objectId));
        if (pHit) {
          printView.selectParts([pHit.id]);
          printView.frameSelection(true);
          renderContextChip();
        }
      }, 350);
    }
  },
  renderContextChip,
  onRenderAssemblyPanels: () => {
    filamentStudio.renderColorGroups();
    filamentStudio.renderPartList();
    filamentStudio.renderSelectedPartControls();
  },
});
asmTools.bindEvents();

// Capture-phase outside-tap dismissal for popovers (works identically on iOS touch & desktop mouse,
// and swallows the dismiss tap on the 3D canvas so tapping outside a dropdown never toggles the HUD!)
document.addEventListener('pointerdown', (e) => {
  const onCanvas = Boolean(e.target?.closest?.('#stage, canvas'));
  const cmPop = $('color-menu-pop');
  if (cmPop && !cmPop.classList.contains('hidden') && !cmPop.contains(e.target) && !e.target.closest('#btn-color-menu')) {
    closeColorMenu();
    if (onCanvas) {
      e.stopPropagation();
      e.preventDefault();
    }
    return;
  }
  const pop = $('fil-popover');
  if (pop && !pop.classList.contains('hidden')
      && !pop.contains(e.target)
      && !e.target.closest('.fil-group-swatch')
      && !e.target.closest('.part-swatch-btn')
      && !e.target.closest('#btn-sel-filament')
      && !e.target.closest('#btn-chip-swatch')
      && !e.target.closest('#btn-chip-filament')
      && !e.target.closest('#pbc-color')
      && !e.target.closest('#part-ctx-menu')
      && !e.target.closest('#asm-ctx-menu')) {
    filamentStudio.closePopover();
    if (onCanvas) {
      e.stopPropagation();
      e.preventDefault();
    }
    return;
  }
  const pp = $('pin-popover');
  if (pp && !pp.classList.contains('hidden') && !pp.contains(e.target) && !e.target.closest('.pin-row')) {
    const overPin = active3DView()._hitPinAtClient(e.clientX, e.clientY, (e.pointerType === 'touch' || isMobileViewport()) ? 30 : 24);
    if (!overPin) closePinPopover();
  }
}, true);

window.addEventListener('keydown', async (e) => {
  if (e.key === 'Enter' && asmTools?.hasActivePosePreview?.() && e.target.tagName !== 'INPUT') {
    e.preventDefault();
    asmTools.commitPoseAndClose();
    return;
  }
  if (e.key === 'Escape') {
    const cmPop = $('color-menu-pop');
    if (cmPop && !cmPop.classList.contains('hidden')) { closeColorMenu(); return; }
    if (historySlicerCtx) {
      e.preventDefault();
      e.stopImmediatePropagation();
      closeHistorySlicer({ returnToHistory: true });
      return;
    }
    if (settingsUI?.isCodeModalOpen?.()) { settingsUI.closeCodeModal(); return; }
    if (projectDetailsUI?.isLightboxOpen?.()) { projectDetailsUI.closeLightbox(); return; }
    if (projectDetailsUI?.isOpen?.()) { projectDetailsUI.close(); return; }
    if (openProjectUI?.isOpen()) { openProjectUI.close(); return; }
    if (printUI?.isDrawerOpen()) { printUI.closeDrawer(); return; }
    if (activeCanvasMode !== 'idle') {
      exitCanvasMode();
      return;
    }
    asmTools?.closeContextMenu?.();
    platesUI?.closeContextMenu();
    if (pinController.getPendingPin()) { closePinPopover(); return; }
    if (filamentStudio.isPopoverOpen()) { filamentStudio.closePopover(); return; }
    if (state?.world === 'print' && printView.highlightedFinding) {
      clearFindingHighlight(true);
      return;
    }
    if (state?.world === 'print' && printView.selectedIds.size > 0) {
      printView.selectParts([]);
      renderContextChip();
      return;
    }
    if (state?.world === 'assembly' && asmView.selectedIds.size > 0) {
      asmView.selectParts([]);
      filamentStudio.renderColorGroups();
      filamentStudio.renderPartList();
      filamentStudio.renderSelectedPartControls();
      pushState({ selection: { part_id: null } });
    }
    return;
  }
  if (e.target.tagName === 'INPUT' || e.target.tagName === 'SELECT' || e.target.tagName === 'TEXTAREA') return;
  if (e.key === 'Tab' && !e.metaKey && !e.ctrlKey && !e.altKey) {
    e.preventDefault();
    toggleHud();
    return;
  }
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'z') {
    e.preventDefault();
    await triggerUndo(e.shiftKey);
    return;
  }
  if (e.key.toLowerCase() === 'm' && !e.metaKey && !e.ctrlKey && !e.altKey) {
    if (state?.world === 'assembly' || (state?.world === 'print' && state?.plate_view === '3d_model')) {
      e.preventDefault();
      asmTools?.toggleMeasureMode?.();
      return;
    }
  }
  if (state?.mode === 'assembly' && (e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'a') {
    e.preventDefault();
    asmView.selectParts(filamentStudio.partsInActiveCategory().map((p) => p.id));
    filamentStudio.renderColorGroups();
    filamentStudio.renderPartList();
    filamentStudio.renderSelectedPartControls();
    pushState({ selection: { part_id: asmView.selectedPartId } });
    return;
  }
  if (state?.mode === 'assembly' && e.key.toLowerCase() === 'h' && !e.metaKey && !e.ctrlKey) {
    e.preventDefault();
    if (e.shiftKey || e.altKey) {
      // Shift+H / Option+H: unhide all parts
      state.hidden_parts = [];
      asmView.setHiddenParts([]);
      filamentStudio.renderPartList();
      filamentStudio.renderSelectedPartControls();
      pushState({ hidden_parts: [] });
      toast('All parts visible', 1200);
    } else if (asmView.selectedIds.size > 0) {
      // H: toggle hide/show on currently selected parts (keeping them selected so it's 1-tap/key reversible!)
      const hidden = new Set(state.hidden_parts || []);
      const ids = [...asmView.selectedIds];
      const allHidden = ids.every((id) => hidden.has(id));
      for (const id of ids) {
        if (allHidden) hidden.delete(id); else hidden.add(id);
      }
      state.hidden_parts = [...hidden];
      asmView.setHiddenParts(state.hidden_parts);
      filamentStudio.renderPartList();
      filamentStudio.renderSelectedPartControls();
      pushState({ hidden_parts: state.hidden_parts });
    }
    return;
  }
  if (e.key === 'f' || e.key === 'F') {
    e.preventDefault();
    active3DView().frameSelection(true);
    return;
  }
  if (!historySlicerCtx && state?.world === 'print' && printView.slice3d && printMeta && (e.key === 'v' || e.key === 'V') && !e.metaKey && !e.ctrlKey) {
    e.preventDefault();
    setPlateView(state.plate_view === '3d_model' ? '3d_sliced' : '3d_model', true);
    return;
  }
  if (!historySlicerCtx && state?.world === 'print' && sliceMeta && (e.key === 'g' || e.key === 'G') && !e.metaKey && !e.ctrlKey) {
    e.preventDefault();
    gcodeInspector.setOpen(!gcodeInspector.isOpen());
    return;
  }
  if (state?.world === 'print' && printView.slice3d && state.plate_view !== '3d_model'
      && (e.key === 'l' || e.key === 'L') && !e.metaKey && !e.ctrlKey) {
    e.preventDefault();
    const next = BELOW_MODES[(belowModeIdx + 1) % BELOW_MODES.length];
    setBelowLayerMode(next.id, true, true);
    return;
  }
  if (state?.world === 'print' && sliceMeta && state.plate_view !== '3d_model') {
    if (e.key === '[' || e.key === ']' || e.key === 'ArrowUp' || e.key === 'ArrowDown') {
      e.preventDefault();
      const delta = (e.key === ']' || e.key === 'ArrowUp') ? 1 : -1;
      await scrubbers.setActiveLayerIndex(scrubbers.getActiveLayerIdx() + delta);
      return;
    }
    if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
      e.preventDefault();
      scrubbers.stepByArrow(e.key === 'ArrowRight' ? 1 : -1, { isRepeat: e.repeat, isShift: e.shiftKey });
      return;
    }
  }
});

const SAFARI_TOP_BLEED = 68;
let safariScrollLockTimer = null;

function syncViewportHeight() {
  const root = document.documentElement;
  const isStandalone = window.navigator.standalone === true
    || window.matchMedia('(display-mode: standalone)').matches
    || window.matchMedia('(display-mode: fullscreen)').matches;
  root.classList.toggle('pwa-standalone', isStandalone);

  const isTouchPhone = window.innerWidth <= 900
    || (window.matchMedia('(pointer: coarse)').matches && Math.min(window.innerWidth, window.innerHeight) <= 520);

  if (!isTouchPhone) {
    root.style.removeProperty('--app-h');
    root.style.removeProperty('--canvas-h');
    root.style.removeProperty('--safari-top-bleed');
  } else {
    const isLand = window.innerWidth > window.innerHeight;
    const physH = isLand
      ? Math.min(window.screen.width, window.screen.height)
      : Math.max(window.screen.width, window.screen.height);

    // Clear inline overrides first so we measure what CSS (100dvh / 100lvh) naturally gives
    root.style.removeProperty('--app-h');
    root.style.removeProperty('--canvas-h');

    if (isStandalone) {
      root.style.removeProperty('--safari-top-bleed');
      // Bypass iOS WebKit standalone chin-gap bug (where 100% / 100dvh / 100lvh stop safe-area-top px short!)
      const layH = $('layout')?.getBoundingClientRect().height || window.innerHeight;
      if (physH > 200 && physH > layH + 1 && (physH - layH) <= 180) {
        root.style.setProperty('--app-h', `${physH}px`);
        root.style.setProperty('--canvas-h', `${physH}px`);
      }
    } else {
      // Mobile Safari: span full physical screen height (top behind Dynamic Island in portrait + bottom behind Liquid Glass!)
      const topBleed = isLand ? 0 : SAFARI_TOP_BLEED;
      root.style.setProperty('--safari-top-bleed', `${topBleed}px`);
      const targetH = physH > 200 ? physH : window.innerHeight + topBleed;
      root.style.setProperty('--canvas-h', `${targetH}px`);
      if (Math.abs(window.scrollY - topBleed) > 2) {
        window.scrollTo(0, topBleed);
      }
    }
  }
  asmView.resize();
  printView.resize();
  if (state?.world === 'print' && printView.slice3d) scrubbers.paintProgMinimap();
}

window.addEventListener('scroll', () => {
  if (document.documentElement.classList.contains('pwa-standalone')) return;
  if (window.innerWidth > 900) return;
  const topBleed = window.innerWidth > window.innerHeight ? 0 : SAFARI_TOP_BLEED;
  if (Math.abs(window.scrollY - topBleed) <= 2) return;
  clearTimeout(safariScrollLockTimer);
  safariScrollLockTimer = setTimeout(() => {
    if (!document.documentElement.classList.contains('pwa-standalone') && window.innerWidth <= 900) {
      const tb = window.innerWidth > window.innerHeight ? 0 : SAFARI_TOP_BLEED;
      window.scrollTo(0, tb);
    }
  }, 120);
}, { passive: true });

window.addEventListener('resize', () => {
  filamentStudio.closePopover();
  closePinPopover();
  syncViewportHeight();
});
window.addEventListener('orientationchange', () => setTimeout(syncViewportHeight, 120));
if (window.visualViewport) window.visualViewport.addEventListener('resize', syncViewportHeight);
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) setTimeout(syncViewportHeight, 80);
});
syncViewportHeight();
setTimeout(syncViewportHeight, 160);
setTimeout(syncViewportHeight, 520);

const projectDetailsUI = createProjectDetailsModal({ $, toast });
projectDetailsUI.bindEvents();
$('rp-tab-filaments')?.addEventListener('click', () => setRightPanelTab('filaments'));
$('rp-tab-settings')?.addEventListener('click', () => setRightPanelTab('settings'));

settingsUI = createSettingsUI({
  $,
  getState: () => state,
  getSelectedPartInfo: () => {
    const view = state?.world === 'assembly' ? asmView : printView;
    const meta = state?.world === 'assembly' ? asmMeta : printMeta;
    const selId = [...(view?.selectedIds || [])][0];
    if (!selId || !meta?.parts) return null;
    const p = meta.parts.find((x) => x.id === selId);
    if (!p) return null;
    return { id: p.id, object_id: p.object_id, name: p.name || `Object ${p.object_id}` };
  },
  apiGet,
  apiPost,
  toast,
  onStartSlice: async (plId) => {
    if (!plId) return;
    try {
      await apiPost('/api/slice/run', {
        plate_id: plId,
        printer_id: state?.selected_printer_id || undefined,
        priority: true,
      });
      toast('Re-slicing plate…', 1500);
    } catch (err) {
      toast(`Slice failed: ${err.message}`, 2400);
    }
  },
  onStateUpdated: (st) => {
    if (st) applyRemoteState(st);
  },
  onFocusObject: (oid) => {
    const view = state?.world === 'assembly' ? asmView : printView;
    const meta = state?.world === 'assembly' ? asmMeta : printMeta;
    const match = (meta?.parts || []).find((p) => String(p.object_id) === String(oid));
    if (match && view) {
      view.selectParts([match.id]);
      view.frameSelection(true);
    }
  },
  onSelectPlate: async (plateNum) => {
    const targetPl = (state?.plates || []).find((pl) => Number(pl.plate_num) === Number(plateNum));
    if (!targetPl || targetPl.id === state?.active_plate_id) return;
    await navigateTo({ plateId: targetPl.id, world: 'print' }, { showUi: true });
  },
});
settingsUI.bindEvents();
$('file-label')?.addEventListener('click', () => {
  if (state?.assembly_is_project || state?.active_plate_id) {
    projectDetailsUI.open(state?.assembly_project_id || null);
  }
});

// Open Project Modal (Recent, Host Computer Browser + Favorites, This Device Upload)
openProjectUI = createOpenProjectUI({
  $,
  toast,
  triggerDeviceFilePicker: () => filePickerInput?.click(),
  onProjectOpened: async (st) => {
    if (isMobileViewport()) setMobDrawer(null);
    loadedPlateKey = null;
    await handleLoaded(st, { silent: false });
  },
});

// Instantiate Phase 1 Plates & Unified Print Controllers
platesUI = createPlatesUI({
  $,
  getState: () => state,
  getEffectiveNav: () => navStore.effectiveTarget(),
  isNavPending: () => navStore.isPending(),
  onNavigate: (partial, opts) => navigateTo(partial, opts),
  getPrintMeta: () => printMeta,
  getAsmMeta: () => asmMeta,
  printView,
  asmView,
  toast,
  openFilePicker: () => openProjectUI ? openProjectUI.open() : $('file-picker-input')?.click(),
  onOpenProjectDetails: (pid) => {
    if (isMobileViewport()) setMobDrawer(null);
    projectDetailsUI.open(pid);
  },
  renderContextChip,
  onPrintSelectionChanged: () => {
    filamentStudio.renderColorGroups();
    filamentStudio.renderSelectedPartControls();
    syncMeshViewUi();
    settingsUI?.onSelectionChanged?.();
  },
  isMultiSelectMode: () => multiSelectMode,
  onSetMultiSelectMode: (val) => setMultiSelectMode(val),
  onOpenRotateGizmo: (ids) => asmTools?.openPoseDock?.(ids, 'print'),
  isRotateGizmoOpen: () => Boolean(asmTools?.isPoseDockOpen?.()),
  isSubPartMode: () => subpartDrill.isActive(),
  onCanvasModeChange: (mode) => setCanvasMode(mode),
  onCanvasModeExit: (mode) => exitCanvasMode(mode),
  onHudToolStateChange: ({ collapseTray = false } = {}) => {
    if (collapseTray) setCanvasToolsOpen(false);
    syncCanvasToolsIndicator();
  },
  describePartFilament: (pid, world) => filamentStudio.describePartFilament(pid, world),
  onOpenColorPicker: (ids, anchorEl, opts = {}) => {
    if (!ids || !ids.length) return;
    const targetWorld = opts.world || (state?.world === 'assembly' ? 'assembly' : 'print');
    const first = filamentStudio.describePartFilament(ids[0], targetWorld);
    const allSame = ids.every((id) => filamentStudio.describePartFilament(id, targetWorld).key === first.key);
    let title = opts.label ? `Filament for ${opts.label}` : '';
    if (!title) {
      const selObjs = targetWorld === 'print' && platesUI?.getSelectedObjects ? platesUI.getSelectedObjects(ids) : [];
      title = selObjs.length > 1
        ? `Filament for ${selObjs.length} selected parts`
        : `Filament for ${selObjs[0]?.name || 'selected part'}`;
    }
    filamentStudio.openPopover(anchorEl || $('btn-chip-swatch') || $('pbc-color'), {
      world: targetWorld,
      anchorKey: `${targetWorld}-${ids.join(',')}`,
      targetIds: ids,
      title,
      excludeKey: allSame ? first.key : null,
    });
  },
  onSwitchToAssembly: async (projId) => {
    if (!state) return;
    await navigateTo({ projectId: projId || undefined, world: 'assembly' }, { showUi: true });
  },
  onSwitchToPrint: () => navigateTo({ world: 'print' }, { showUi: true }),
  onAssemblyExplodeChange: (frac) => {
    if (!state) return;
    state.explode = frac;
    const pct = Math.round(frac * 100);
    if ($('explode-slider')) $('explode-slider').value = String(pct);
    if ($('explode-val')) $('explode-val').textContent = `${pct}%`;
    asmView.setExplode(frac);
    pushStateDebounced({ explode: frac });
  },
  onAssemblyToggleVisibility: (ids, solo = false) => {
    if (!state || !ids || !ids.length) return;
    const allIds = (asmMeta?.parts || []).map((p) => p.id);
    const hidden = new Set(state.hidden_parts || []);
    if (solo) {
      const keep = new Set(ids);
      const others = allIds.filter((id) => !keep.has(id));
      const alreadySolo = others.length > 0 && others.every((id) => hidden.has(id)) && ids.every((id) => !hidden.has(id));
      if (alreadySolo) {
        for (const id of allIds) hidden.delete(id);
      } else {
        for (const id of allIds) { if (keep.has(id)) hidden.delete(id); else hidden.add(id); }
      }
    } else {
      const allHid = ids.every((id) => hidden.has(id));
      for (const id of ids) { if (allHid) hidden.delete(id); else hidden.add(id); }
    }
    state.hidden_parts = [...hidden];
    asmView.setHiddenParts(state.hidden_parts);
    filamentStudio.renderPartList();
    renderPlateList();
    pushState({ hidden_parts: state.hidden_parts });
  },
  onAssemblySelectParts: (ids, { frame = false, closeDrawer = false } = {}) => {
    asmView.selectParts(ids || []);
    if (frame && ids?.length) asmView.frameSelection(true);
    filamentStudio.renderAll();
    asmTools?.syncHudToolButtons?.();
    renderPlateList();
    if (closeDrawer && isMobileViewport()) setMobDrawer(null);
    pushState({ selection: { part_id: asmView.selectedPartId } });
  },
  onClickPin: (pin) => pinController.activatePinFromSidebar(pin),
  onDblClickPin: (pin) => pinController.zoomIntoPin(pin),
  onDeletePin: async (pin) => {
    await pinController.deletePinById(pin.id, { skipFlush: true });
  },
  onClickLintFinding: (f) => activateLintFindingFromSidebar(f),
  onShowViolation3D: async (err) => {
    if (state?.plate_view !== '3d_model') await setPlateView('3d_model', true);
    platesUI?.showViolationOn3D(err, { focus: true });
    if (isMobileViewport()) setMobDrawer(null);
  },
  onSwitchToModel: async () => {
    if (state?.world === 'print' && state?.plate_view !== '3d_model') {
      await setPlateView('3d_model', true);
    }
  },
  getActivePinId: () => pinController.getActivePinId(),
  onStateUpdated: async (st, opts) => {
    if (opts?.forceReload) {
      loadedPlateKey = null;
    }
    const out = await handleLoaded(st, {
      silent: Boolean(opts?.silent),
      nonBlocking: Boolean(opts?.nonBlocking),
      forceAcceptSettled: Boolean(opts?.forceAcceptSettled),
    });
    const samePlate = !st?.active_plate_id || state?.active_plate_id === st.active_plate_id;
    if (Array.isArray(opts?.violations) && samePlate && isFreshPartialState(st)) {
      platesUI?.syncViolations?.(opts.violations);
    }
    return out;
  },
  onRequestSlice: () => printUI?.triggerSpeculativeSlice(),
  onCloseDrawer: () => { if (isMobileViewport()) setMobDrawer(null); },
  onBeforePlateEdit: (p) => trackPlateEdit(p),
  onTransformsIdle: () => flushDeferredSyncMeta(),
  onUpdateUndoRedoBtns: () => updateUndoRedoBtns(),
  onDropPinFromMenu: (pid, menuX, menuY) => {
    const pv = state?.plate_view === '3d_sliced' ? '3d_sliced' : '3d_model';
    const curLay = pv === '3d_sliced' ? (scrubbers.getLayerList()[scrubbers.getActiveLayerIdx()]?.layer ?? null) : null;
    const curSeg = pv === '3d_sliced' ? (scrubbers.getActiveLayerProg() < scrubbers.getActiveLayerSegMax() ? scrubbers.getActiveLayerProg() : null) : null;
    let picked = (menuX > 0 && menuY > 0) ? printView.pickPinAtClient(menuX, menuY, { animateDrop: true }) : null;
    if (!picked) {
      picked = printView.pickPinOnPart(pid, { animateDrop: true });
    }
    if (picked) {
      pinController.dropAndCreatePin(printView, {
        ...picked,
        mode: 'print',
        plate_id: state?.active_plate_id || null,
        plate_view: pv,
        layer: pv === '3d_sliced' ? (picked.layer ?? curLay) : null,
        seg_in_layer: pv === '3d_sliced' ? (picked.seg_in_layer ?? curSeg) : null,
        camera: printView.getCameraState(),
      });
      return;
    }
    const p = (printMeta?.parts || []).find((x) => x.id === pid);
    if (!p || !p.bbox) return;
    const ox = printView.originOffset?.cx ?? 128.0;
    const oy = printView.originOffset?.cy ?? 128.0;
    const cx = (p.bbox[0] + p.bbox[3]) * 0.5 - ox;
    const cy = (p.bbox[1] + p.bbox[4]) * 0.5 - oy;
    const cz = p.bbox[5];
    const draft = {
      mode: 'print',
      plate_id: state?.active_plate_id || null,
      plate_view: pv,
      layer: curLay,
      seg_in_layer: curSeg,
      x: Math.round(cx * 10) / 10,
      y: Math.round(cy * 10) / 10,
      z: Math.round(cz * 10) / 10,
      nx: 0, ny: 0, nz: 1,
      camera: printView.getCameraState(),
      part_id: p.id,
      part_name: p.name,
      title: p.name,
    };
    const anchor = printView.showPreviewPin(draft, { animateDrop: true });
    pinController.dropAndCreatePin(printView, {
      ...draft,
      screenX: anchor?.screenX,
      screenY: anchor?.screenY,
    });
  },
});

async function openHistoryInSlicer(ctx) {
  if (!ctx || !ctx.slice3dUrl) return;
  const entering = !historySlicerCtx;
  historySlicerCtx = { ...ctx };
  if (entering) sseSync.beginSuppressPush();
  navStore.abortLoads?.('print');
  scrubbers.resetContext?.();
  gcodeInspector.setOpen?.(false, false);
  printView.clearModel?.();
  $('top-plate-mode')?.classList.add('hidden');
  $('btn-top-print')?.classList.add('hidden');
  setMobDrawer(null);
  const ban = $('history-slicer-banner');
  const nameEl = $('hs-rec-name');
  const metaEl = $('hs-rec-meta');
  if (nameEl) nameEl.textContent = ctx.name || ctx.clipId || 'Recording';
  if (metaEl) {
    const layTxt = ctx.totalLayers ? `L${ctx.layerNum || 1} / ${ctx.totalLayers}` : `L${ctx.layerNum || 1}`;
    metaEl.textContent = `Standard Slicer View · ${layTxt}`;
  }
  if (ban) ban.classList.remove('hidden');
  persistUiNav({
    surface: 'history-slicer',
    printerId: ctx.printerId,
    clipId: ctx.clipId,
    filterPrinter: ctx.filterPrinter || '',
    filterKind: ctx.filterKind || '',
    t: ctx.resumeTime || 0,
    layerNum: ctx.layerNum || 1,
  });

  try {
    const res = await fetch(ctx.slice3dUrl, { cache: 'default' });
    if (!historySlicerCtx || historySlicerCtx.clipId !== ctx.clipId) return;
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const ab = await res.arrayBuffer();
    if (!historySlicerCtx || historySlicerCtx.clipId !== ctx.clipId) return;
    $('empty-state')?.classList.add('hidden');
    $('assembly-host')?.classList.add('hidden');
    $('print-host')?.classList.remove('hidden');
    $('top-plate-mode')?.classList.add('hidden');
    $('btn-top-print')?.classList.add('hidden');
    if (ctx.bedMm) printView.setBedDimensions?.(ctx.bedMm, null, ctx.plateFamily || null);
    if (ctx.bedType) printView.setBedType?.(ctx.bedType);
    scrubbers.resetRawCache(`hist:${ctx.printerId}/${ctx.clipId}`);
    const hdr = printView.loadSlice3D(ab, { skipFit: false });
    loadedSliceCacheKey = null;
    printView.setView3DMode('sliced');
    printView.resize();
    const layers = hdr?.layers || [];
    const maxIdx = Math.max(0, layers.length - 1);
    let targetIdx = maxIdx;
    if (ctx.layerNum > 0 && layers.length) {
      const found = layers.findIndex((l) => Number(l.layer) >= Number(ctx.layerNum));
      targetIdx = found >= 0 ? found : Math.min(maxIdx, Math.max(0, Number(ctx.layerNum) - 1));
    }
    const curLay = layers[targetIdx];
    const segMax = curLay?.count || 0;
    scrubbers.initForSlice({ layerIdx: targetIdx, minLayerIdx: 0, segMax, segProg: segMax });
    printView.setSlice3DMinLayerIndex(0, { avoidClipping: false });
    printView.setSlice3DLayerIndex(targetIdx, segMax, { avoidClipping: false });
    printView.fitCamera('iso', false);
    $('slice-v-rail')?.classList.remove('hidden');
    $('slice-prog-bar')?.classList.remove('hidden');
    $('plate-view-switcher')?.classList.remove('hidden');
    scrubbers.resetProgZoom();
    scrubbers.resetVLayerZoom();
    scrubbers.updateLayerReadouts();
    scrubbers.renderVLayerTrack();
    requestAnimationFrame(() => { scrubbers.paintProgMinimap(); scrubbers.renderProgTrack(); });
  } catch (e) {
    toast(`Could not open 3D slice: ${e.message}`, 3200);
    closeHistorySlicer({ returnToHistory: true });
  }
}

async function closeHistorySlicer({ returnToHistory = true } = {}) {
  const prev = historySlicerCtx;
  if (!prev) return;
  historySlicerCtx = null;
  $('history-slicer-banner')?.classList.add('hidden');
  sseSync.endSuppressPush();
  scrubbers.resetContext?.();
  printView.clearSlice3D?.({ keepViewMode: false });
  loadedPlateKey = null;
  loadedSliceCacheKey = null;
  if (state) {
    // Restore live workspace asynchronously so returning to History is instant and never stalls on large plates
    handleLoaded(state, { silent: true, nonBlocking: true, forceAcceptSettled: true, alreadyAcceptedRev: true }).catch(() => {});
  } else {
    $('slice-v-rail')?.classList.add('hidden');
    $('slice-prog-bar')?.classList.add('hidden');
    $('plate-view-switcher')?.classList.add('hidden');
    $('empty-state')?.classList.remove('hidden');
  }
  if (returnToHistory && prev.printerId && prev.clipId) {
    await historyUI.open({
      printerId: prev.printerId,
      clipId: prev.clipId,
      filterPrinter: prev.filterPrinter,
      filterKind: prev.filterKind,
      resumeTime: prev.resumeTime,
    });
  } else {
    persistUiNav(null);
  }
}

async function exitHistorySlicerIfNeeded() {
  if (historySlicerCtx) {
    await closeHistorySlicer({ returnToHistory: false });
  }
}

$('btn-hs-back')?.addEventListener('click', () => closeHistorySlicer({ returnToHistory: true }));
$('btn-hs-close')?.addEventListener('click', () => closeHistorySlicer({ returnToHistory: true }));

const historyUI = createHistoryUI({
  $,
  toast,
  onOpenDashboard: (prId) => dashboardUI.open(prId),
  onOpenInSlicer: (ctx) => openHistoryInSlicer(ctx),
  onNavStateChange: (nav) => persistUiNav(nav),
  onPrintersChanged: () => { refreshSidebarPrinters(); },
});
window.__bamHistory = historyUI;

const dashboardUI = createDashboardUI({
  $,
  toast,
  onOpenHistory: (opts) => historyUI.open(opts),
  onOpenPrintersList: (opts) => printUI?.openPrintersList?.(opts || { mode: 'dashboard' }),
  onOpenCloudLogin: () => {
    dashboardUI.close?.();
    printUI?.openCloudLoginModal?.();
  },
  onAddLanPrinter: () => {
    dashboardUI.close?.();
    printUI?.openPrintersList?.({ mode: 'select', openAddForm: true });
  },
  onStatusChange: () => { refreshSidebarPrinters(); },
  onAmsUpdated: (prId) => {
    printUI?.invalidatePrinterCache?.(prId || state?.selected_printer_id || null);
    if (printUI?.isDrawerOpen()) printUI.refreshContext?.().catch(() => {});
    filamentStudio?.loadFilaments?.(state?.selected_printer_id || null).catch(() => {});
  },
  onNavStateChange: (nav) => persistUiNav(nav),
  onClose: () => {
    if (printUI?.isDrawerOpen()) {
      persistUiNav({ surface: 'print' });
      printUI.refreshContext?.().catch(() => {});
    } else {
      persistUiNav(null);
    }
    refreshSidebarPrinters();
  },
});
window.__bamDashboard = dashboardUI;

function sidebarPrinterStatusMeta(p) {
  return printerStatusMeta(p);
}

function renderSidebarPrinters() {
  const listEl = $('sb-printers-list');
  if (!listEl) return;
  const prs = Array.isArray(sidebarPrintersOverview) ? sidebarPrintersOverview : [];
  if (prs.length === 0) {
    if (state?.selected_printer_id) {
      const model = state.selected_printer_model || '';
      const bed = Array.isArray(state.bed_mm) && state.bed_mm.length >= 2
        ? `${Math.round(Number(state.bed_mm[0]))}×${Math.round(Number(state.bed_mm[1]))}`
        : '';
      const sub = [model, bed].filter(Boolean).join(' · ');
      listEl.innerHTML = `<div class="sb-printer-picker">`
        + `<button type="button" class="sb-printer-pick-btn" id="btn-sb-printer-picker" title="Switch active printer">`
        + `<span class="sb-pr-left"><img class="sb-pr-avatar" src="${escHtml(printerAssetForModel(model))}" alt="" /><span class="db-status-dot off"></span><span class="sb-pr-stack"><span class="sb-pr-name">${escHtml(model || state.selected_printer_id)}</span>${sub ? `<span class="sb-pr-sub">${escHtml(sub)}</span>` : ''}</span></span>`
        + `<span class="sb-pr-right"><span class="sb-chev-dd" aria-hidden="true">▾</span></span>`
        + `</button>`
        + `<button type="button" class="sb-pr-dash-btn" id="btn-sb-printer-dash" title="Open Printer Dashboard" aria-label="Open Printer Dashboard">`
        + `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="7" height="9" rx="1.5"/><rect x="14" y="3" width="7" height="5" rx="1.5"/><rect x="14" y="12" width="7" height="9" rx="1.5"/><rect x="3" y="16" width="7" height="5" rx="1.5"/></svg>`
        + `</button>`
        + `</div>`;
      listEl.querySelector('#btn-sb-printer-picker').onclick = async () => {
        setMobDrawer(null);
        await exitHistorySlicerIfNeeded();
        printUI?.openPrintersList?.({ mode: 'select' });
      };
      listEl.querySelector('#btn-sb-printer-dash').onclick = async () => {
        setMobDrawer(null);
        await exitHistorySlicerIfNeeded();
        dashboardUI.open(state.selected_printer_id);
      };
      return;
    }
    listEl.innerHTML = '<button type="button" class="sb-add-pr-btn" id="btn-sb-add-printer">+ Connect Printer</button>';
    listEl.querySelector('#btn-sb-add-printer').onclick = async () => {
      setMobDrawer(null);
      await exitHistorySlicerIfNeeded();
      printUI?.openPrintersList?.({ mode: 'select' });
    };
    return;
  }

  const selId = state?.selected_printer_id || null;
  const activePr = (selId && prs.find((p) => p.id === selId)) || prs[0];
  const sm = sidebarPrinterStatusMeta(activePr);
  const safeName = escHtml(activePr.name || activePr.id);
  const safeCls = safeClassToken(sm.cls);
  const bed = Array.isArray(activePr.bed_mm) && activePr.bed_mm.length >= 2
    ? `${Math.round(Number(activePr.bed_mm[0]))}×${Math.round(Number(activePr.bed_mm[1]))}`
    : '';
  const modelBed = [activePr.model || '', bed].filter(Boolean).join(' · ');
  const subParts = [modelBed, sm.label].filter(Boolean).join(' · ');
  const countBadge = prs.length > 1
    ? `<span class="sb-pr-count" title="${prs.length} printers configured">${prs.length}</span>`
    : '';

  listEl.innerHTML = `<div class="sb-printer-picker">`
    + `<button type="button" class="sb-printer-pick-btn" id="btn-sb-printer-picker" title="Switch active printer (${safeName})">`
    + `<span class="sb-pr-left"><img class="sb-pr-avatar" src="${escHtml(printerAssetForModel(activePr.model))}" alt="" /><span class="db-status-dot ${safeCls}"></span><span class="sb-pr-stack"><span class="sb-pr-name">${safeName}</span>${subParts ? `<span class="sb-pr-sub">${escHtml(subParts)}</span>` : ''}</span></span>`
    + `<span class="sb-pr-right">${countBadge}<span class="sb-chev-dd" aria-hidden="true">▾</span></span>`
    + `</button>`
    + `<button type="button" class="sb-pr-dash-btn" id="btn-sb-printer-dash" data-dash-printer="${encodeURIComponent(activePr.id)}" title="Open ${safeName} Dashboard" aria-label="Open ${safeName} Dashboard">`
    + `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="7" height="9" rx="1.5"/><rect x="14" y="3" width="7" height="5" rx="1.5"/><rect x="14" y="12" width="7" height="9" rx="1.5"/><rect x="3" y="16" width="7" height="5" rx="1.5"/></svg>`
    + `</button>`
    + `</div>`;

  listEl.querySelector('#btn-sb-printer-picker').onclick = async () => {
    setMobDrawer(null);
    await exitHistorySlicerIfNeeded();
    printUI?.openPrintersList?.({ mode: 'select' });
  };
  listEl.querySelector('#btn-sb-printer-dash').onclick = async () => {
    setMobDrawer(null);
    await exitHistorySlicerIfNeeded();
    dashboardUI.open(activePr.id);
  };
}

async function refreshSidebarPrinters() {
  try {
    const data = await apiGet('/api/printers/overview');
    if (Array.isArray(data?.printers)) {
      sidebarPrintersOverview = data.printers;
      printUI?.setPrintersOverview?.(data.printers);
    }
    renderSidebarPrinters();
    const hb = $('sb-history-badge');
    if (hb) hb.textContent = String(data.history_count || 0);
  } catch (_) {}
}
$('btn-open-history')?.addEventListener('click', async () => {
  setMobDrawer(null);
  await exitHistorySlicerIfNeeded();
  historyUI.open();
});
$('btn-mob-left')?.addEventListener('click', () => {
  if (mobDrawer === 'left') refreshSidebarPrinters();
});
refreshSidebarPrinters();
setInterval(() => {
  if (!document.hidden) refreshSidebarPrinters();
}, 20000);

let remoteAccessUI = null;
printUI = createPrintUI({
  $,
  progMgr: loadProgMgr,
  canvasProgress,
  getState: () => state,
  getEffectiveNav: () => navStore.effectiveTarget(),
  isRemoteClient: () => remoteAccessUI?.isRemote?.() ?? null,
  onNavigate: (partial, opts) => navigateTo(partial, opts),
  isPlateLoading: () => Boolean(navStore.isPending() || !loadedPlateKey || (inFlightPrintLoad && !inFlightPrintLoad.samePlate)),
  toast,
  onOpenDashboard: (prId) => dashboardUI.open(prId),
  onPrintersChanged: () => { refreshSidebarPrinters(); },
  onAmsUpdated: (prId) => {
    filamentStudio?.loadFilaments?.(prId || state?.selected_printer_id || null).catch(() => {});
    if (dashboardUI?.isOpen?.()) dashboardUI.refresh?.();
  },
  onNavStateChange: (nav) => persistUiNav(nav),
  isHistorySlicerActive: () => Boolean(historySlicerCtx),
  onExitHistorySlicer: () => exitHistorySlicerIfNeeded(),
  onStateUpdated: async (st, opts) => {
    if (opts?.forceReload) {
      loadedPlateKey = null;
    }
    const out = await handleLoaded(st, {
      silent: Boolean(opts?.silent),
      nonBlocking: Boolean(opts?.nonBlocking),
      forceAcceptSettled: Boolean(opts?.forceAcceptSettled),
    });
    const samePlate = !st?.active_plate_id || state?.active_plate_id === st.active_plate_id;
    if (Array.isArray(opts?.violations) && samePlate && isFreshPartialState(st)) {
      platesUI?.syncViolations?.(opts.violations);
    }
    return out;
  },
  onShowViolation3D: async (err) => {
    if (state?.plate_view !== '3d_model') await setPlateView('3d_model', true);
    platesUI?.showViolationOn3D(err, { focus: true });
  },
  onShowLintFinding: async (finding) => {
    await focusLintFinding(finding, { sync: true });
  },
  onSplitByColor: async () => {
    await platesUI?.runConsolidate({ split_by_color: true, split_by_material: true });
  },
  onSelectPlate: (pid) => platesUI?.selectPlateById(pid),
  onSwitchToSliced: async () => {
    if (state?.world === 'print' && printView.slice3d) await setPlateView('3d_sliced', true);
  },
  onSwitchToModel: async () => {
    if (state?.world === 'print') await setPlateView('3d_model', true);
  },
  onOpenPlateEditRefresh: async ({ silent = false } = {}) => {
    try {
      const st = await apiGet('/api/state');
      const eff = navStore.effectiveTarget();
      const viewingThisSlicedPlate = Boolean(
        eff.world === 'print' && eff.plateId === st?.active_plate_id && eff.plateView === '3d_sliced'
      );
      const nextSt = (viewingThisSlicedPlate && st?.has_slice) ? { ...st, plate_view: '3d_sliced' } : st;
      // If SSE 'loaded' already started loading this exact plateKey, await it cleanly instead of double-loading!
      const pk = buildPlateKey(nextSt);
      if (inFlightPrintLoad && pk && inFlightPrintLoad.key.startsWith(`${pk}|`)) {
        await inFlightPrintLoad.promise;
      } else {
        await handleLoaded(nextSt, { silent: Boolean(silent || printUI.isDrawerOpen() || viewingThisSlicedPlate) });
      }
    } catch (_) {}
  },
});

async function restoreSavedUiNavState() {
  if (uiNavRestored) return;
  uiNavRestored = true;
  const saved = loadUiNavState();
  if (!saved || !saved.surface) return;
  suppressUiNavWrites = true;
  try {
    if (saved.surface === 'history') {
      await historyUI.open({
        printerId: saved.printerId || '',
        clipId: saved.clipId || null,
        filterPrinter: saved.filterPrinter !== undefined ? saved.filterPrinter : undefined,
        filterKind: saved.filterKind || '',
        resumeTime: saved.t || null,
      });
    } else if (saved.surface === 'history-slicer' && saved.printerId && saved.clipId) {
      try {
        const data = await apiGet(`/api/history/${encodeURIComponent(saved.printerId)}/${encodeURIComponent(saved.clipId)}`);
        const it = data?.item;
        if (it?.has_slice3d && it?.slice3d_url) {
          await openHistoryInSlicer({
            printerId: it.printer_id || saved.printerId,
            clipId: it.clip_id || saved.clipId,
            name: it.name || saved.clipId,
            slice3dUrl: it.slice3d_url,
            layerNum: saved.layerNum || it.layer_num || 1,
            totalLayers: it.total_layers || 0,
            bedType: it.bed_type || null,
            bedMm: it.bed_mm || null,
            plateFamily: it.plate_family || null,
            resumeTime: saved.t || 0,
            filterPrinter: saved.filterPrinter || '',
            filterKind: saved.filterKind || '',
          });
        } else {
          await historyUI.open({ printerId: saved.printerId, clipId: saved.clipId, resumeTime: saved.t || null });
        }
      } catch (_) {
        await historyUI.open();
      }
    } else if (saved.surface === 'dashboard') {
      const pid = saved.printerId || state?.selected_printer_id || '';
      if (pid) {
        await dashboardUI.open(pid, { heroMode: saved.heroMode || 'camera', maintOpen: Boolean(saved.maintOpen) });
      }
    } else if (saved.surface === 'print') {
      await printUI?.openDrawer?.({ speculative: false });
    } else if (saved.surface === 'printers') {
      await printUI?.openPrintersList?.({ mode: saved.mode || 'dashboard' });
    } else if (saved.surface === 'mob-drawer' && isMobileViewport() && (saved.drawer === 'left' || saved.drawer === 'right')) {
      setMobDrawer(saved.drawer);
    }
  } catch (_) {
    // Graceful fallback: never block workspace boot if a saved target no longer exists
  } finally {
    suppressUiNavWrites = false;
  }
}

// Boot
remoteAccessUI = createRemoteAccessUI({ $, toast });
remoteAccessUI.init();
initTelemetry();
if ('serviceWorker' in navigator) {
  navigator.serviceWorker.register('/sw.js').catch(() => {});
}
filamentStudio.loadFilaments();
sseSync.connectSSE();
// Fallback only if SSE initial state does not settle within 1.5s; normal boot restores right after handleLoaded
setTimeout(() => { if (!uiNavRestored) restoreSavedUiNavState().catch(() => {}); }, 1500);
