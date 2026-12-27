// BamStudio Phase 1 — Direct-Action Left Plates Drawer & Direct Canvas Part Controls
import { openAccordion, closeAccordion, cancelPendingClose } from './ui_motion.js';
import { escHtml as escapeHtml, expandRigidObjectIds, safeCssColor, showToast } from './shared/utils.js';
import { apiPost } from './shared/api.js';
import { detectPlateViolationsClient } from './shared/plate_violations.js';
import { createPlateCanvasTools } from './plate_canvas_tools.js';

export function createPlatesUI(ctx) {
  const {
    $, getState, getPrintMeta, getAsmMeta, printView, asmView, toast, openFilePicker,
    onStateUpdated, onRequestSlice, onDropPinFromMenu, onCloseDrawer,
    onBeforePlateSwitch, onPlateSwitchFailed, onBeforePlateEdit, onUpdateUndoRedoBtns,
    onClickPin, onDblClickPin, onDeletePin, onClickLintFinding, onShowViolation3D, onSwitchToModel, getActivePinId,
    onTransformsIdle, onOpenColorPicker,
    onSwitchToAssembly, onSwitchToPrint, onAssemblyExplodeChange, onAssemblyToggleVisibility,
    onAssemblySelectParts, describePartFilament, onPrintSelectionChanged,
    isMultiSelectMode, onSetMultiSelectMode,
    onOpenRotateGizmo, isRotateGizmoOpen, isSubPartMode, onOpenProjectDetails,
    onCanvasModeChange, onCanvasModeExit,
  } = ctx;

  const packOpts = {
    engine: 'outline_2d',
    spacing_mm: 4,
    add_brim: false,
    auto_rotate: true,
    split_by_material: true,
    split_by_color: false,
  };

  let expandedPlateIds = new Set();
  const expandedAsmProjectIds = new Set();
  const expandedMultiPartKeys = new Set();
  let selectMode = false;
  let plateSelectMode = false;
  let selectedPlateIds = new Set();
  let lastActivePlateId = null;
  let pendingPlateId = null;
  let desiredPlateId = null;
  let desiredShowLoading = false;
  let selectInFlight = false;
  const thumbImgCache = new Map(); // thumbUrl -> decoded HTMLImageElement (prevents flash on re-render)
  const partThumbImgCache = new Map(); // partThumbUrl -> decoded HTMLImageElement (LRU capped)
  const plateCardCache = new Map(); // plateId -> reconciled card entry (keeps CSS accordion & chevron transitions smooth)
  const projectGroupCache = new Map(); // projectId -> reconciled project folder container
  const collapsedProjectIds = new Set(); // projectId -> collapsed state
  let openProjectMenuId = null;
  const platePartsCache = new Map(); // plateId -> { sig, objs } (instant revisit preview while server switches active plate)
  const liveViolationsByPlate = new Map(); // plateId -> { sig, list } (0ms live client-checked blocking violations)
  const SKEL_WIDTHS = [62, 48, 74, 54, 68, 44, 58, 70];
  let dragPayload = null;
  let plateOpBusy = false;
  let busyPlateId = null;
  let undoRedoBusy = false;
  let canvasTools = null;

  // Serialized FIFO plate transform queue + monotonic epoch guard:
  // prevents out-of-order server responses from snapping parts back or flashing stale errors,
  // while 60-FPS client-side polygon clipping gives instant 0ms collision feedback during drags/rotates!
  let transformEpoch = 0;
  let pendingTransformCount = 0;
  let transformQueue = Promise.resolve();
  let checkingTimer = null;

  function clearCheckingTimer() {
    if (checkingTimer) {
      clearTimeout(checkingTimer);
      checkingTimer = null;
    }
  }

  function violationListSig(list) {
    if (!Array.isArray(list) || !list.length) return '';
    return list.map((v) => `${v.kind || ''}:${v.part_id || ''}:${v.object_id ?? ''}:${v.detail || ''}`).join('|');
  }

  function recordLiveViolations(blocking) {
    const pid = activePlateId();
    if (!pid) return;
    const nextSig = violationListSig(blocking);
    const prev = liveViolationsByPlate.get(pid);
    if (!prev || prev.sig !== nextSig) {
      liveViolationsByPlate.set(pid, { sig: nextSig, list: blocking });
      renderPlatesDrawer();
    }
  }

  function syncPlateViolations(violations, opts = { focus: false }) {
    const blocking = (Array.isArray(violations) ? violations : []).filter((v) => v && v.blocking !== false);
    canvasTools?.syncViolations(blocking, opts);
    recordLiveViolations(blocking);
    return blocking;
  }

  function evaluateLiveViolations({ clearCli = false } = {}) {
    const st = getState();
    if (!st || st.world !== 'print' || st.plate_view !== '3d_model') return [];
    const meta = getPrintMeta();
    const liveParts = printView.getLivePartsForViolationCheck?.() || [];
    const viols = detectPlateViolationsClient(liveParts, {
      bedMm: st.bed_mm ?? meta?.bed_mm ?? [256, 256],
      excludeMm: st.exclude_mm ?? meta?.exclude_mm ?? [0, 0, 18, 28],
      maxZMm: st.max_z_mm ?? meta?.max_z_mm ?? null,
      printerModel: st.selected_printer_model || meta?.printer_model || '',
      primeTower: meta?.prime_tower || null,
    });
    if (!clearCli) {
      const existing = canvasTools?.getActiveViolations?.() || [];
      const seen = new Set(viols.map((v) => v.id));
      for (const ev of existing) {
        if (String(ev?.id || '').startsWith('viol_cli_') && !seen.has(ev.id)) {
          viols.push(ev);
          seen.add(ev.id);
        }
      }
    }
    return syncPlateViolations(viols, { focus: false });
  }

  function enqueuePlateTransform(transforms, { rollbackFn = null, errPrefix = 'Move failed', successToast = null } = {}) {
    const pid = activePlateId();
    const myEpoch = ++transformEpoch;
    pendingTransformCount += 1;

    // Immediate 0ms client-side violation update so stale pre-move & CLI errors vanish instantly!
    evaluateLiveViolations({ clearCli: true });

    // Show a subtle "Checking layout…" indicator only if server verification takes >220ms
    clearCheckingTimer();
    checkingTimer = setTimeout(() => {
      checkingTimer = null;
      if (pendingTransformCount > 0) {
        canvasTools?.setViolationChecking?.(true);
      }
    }, 220);

    const runStep = async () => {
      let res = null;
      try {
        res = await apiPost('/api/plates/transform', {
          plate_id: pid,
          transforms,
        });
      } catch (err) {
        if (typeof rollbackFn === 'function') rollbackFn();
        toast(`${errPrefix}: ${err.message}`, 2800);
        return;
      }
      const isLatest = (myEpoch === transformEpoch);
      if (res.state) {
        try {
          await onStateUpdated(res.state);
        } catch (err) {
          toast(`Saved move; refresh failed: ${err.message}`, 2800);
        }
      }
      if (isLatest && !printView.isInteractingWithParts?.()) {
        syncPlateViolations(res.violations, { focus: false });
      }
      if (successToast && isLatest) {
        toast(successToast, 2000);
      }
    };

    const next = transformQueue.then(runStep, runStep).finally(() => {
      pendingTransformCount = Math.max(0, pendingTransformCount - 1);
      if (pendingTransformCount === 0) {
        clearCheckingTimer();
        canvasTools?.setViolationChecking?.(false);
        if (!printView.isInteractingWithParts?.()) {
          onTransformsIdle?.();
        }
      }
    });
    transformQueue = next;
    if (onBeforePlateEdit) onBeforePlateEdit(next);
    return next;
  }

  async function runUndoRedo(kind, { plateId = null, waitBefore = null } = {}) {
    if (undoRedoBusy) return;
    undoRedoBusy = true;
    const isUndo = kind === 'undo';
    const btn = $(isUndo ? 'btn-undo' : 'btn-redo');
    const otherBtn = $(isUndo ? 'btn-redo' : 'btn-undo');
    const origHtml = btn ? btn.innerHTML : null;
    if (btn) {
      btn.innerHTML = '<span class="pd-mini-spin"></span>';
      btn.disabled = true;
    }
    if (otherBtn) otherBtn.disabled = true;
    try {
      if (waitBefore) {
        try { await waitBefore; } catch (_) {}
      }
      const res = await apiPost(isUndo ? '/api/plates/undo' : '/api/plates/redo', {
        plate_id: plateId || activePlateId(),
      });
      if (res.state) await onStateUpdated(res.state, { silent: true });
      if (Array.isArray(res.violations)) syncPlateViolations(res.violations);
    } catch (e) {
      toast(`${isUndo ? 'Undo' : 'Redo'} failed: ${e.message}`, 2400);
    } finally {
      if (btn && origHtml !== null) btn.innerHTML = origHtml;
      undoRedoBusy = false;
      onUpdateUndoRedoBtns?.();
    }
  }

  function doPlateUndo(waitBefore = null) {
    return runUndoRedo('undo', { waitBefore });
  }

  function doPlateRedo(waitBefore = null) {
    return runUndoRedo('redo', { waitBefore });
  }

  function activePlateId() {
    return pendingPlateId || getState()?.active_plate_id || null;
  }

  function requestPlateSwitch(targetId, { expand = false, showUi = false } = {}) {
    if (!targetId || plateOpBusy) return;
    pendingPlateId = targetId;
    selectMode = false;
    if (expand) expandedPlateIds.add(targetId);
    // Immediate 0ms visual feedback in Left Panel without waiting for 3D canvas catch-up!
    renderPlatesDrawer();
    if (showUi) {
      const pl = (getState()?.plates || []).find((p) => p.id === targetId);
      const lbl = pl?.name && !/^plate\s+\d+$/i.test(pl.name) ? `Loading ${pl.name}…` : `Loading Plate ${pl?.plate_num || ''}…`;
      onBeforePlateSwitch?.(targetId, lbl.trim());
    }
    desiredPlateId = targetId;
    desiredShowLoading = Boolean(showUi);
    flushPlateSelect();
  }

  async function flushPlateSelect() {
    if (selectInFlight) return;
    selectInFlight = true;
    try {
      while (desiredPlateId) {
        const targetId = desiredPlateId;
        const showUi = desiredShowLoading;
        desiredPlateId = null;
        desiredShowLoading = false;
        const curSt = getState();
        const curMeta = getPrintMeta();
        if (curSt?.active_plate_id === targetId && curMeta?.plate_id === targetId) {
          if (pendingPlateId === targetId) pendingPlateId = null;
          if (showUi) onPlateSwitchFailed?.();
          if (curSt?.world !== 'print') onSwitchToPrint?.();
          renderPlatesDrawer();
          continue;
        }
        try {
          const r = await apiPost('/api/plates/select', { plate_id: targetId });
          if (r.state && r.state.world !== 'print') {
            r.state.world = 'print';
            onSwitchToPrint?.();
          }
          if (desiredPlateId && desiredPlateId !== targetId) {
            // User already tapped a newer plate — skip heavy 3D canvas load for this superseded one!
            continue;
          }
          if (pendingPlateId === targetId) pendingPlateId = null;
          if (r.state) {
            // Picker tap: drive the loading bar cleanly to completion; drawer chevron expand: stay non-blocking!
            onStateUpdated(r.state, showUi ? { silent: false, nonBlocking: false } : { silent: true, nonBlocking: true });
          } else if (showUi) {
            onPlateSwitchFailed?.();
          }
        } catch (err) {
          if (pendingPlateId === targetId) pendingPlateId = null;
          if (showUi) onPlateSwitchFailed?.();
          toast(`Switch plate failed: ${err.message}`, 2600);
          renderPlatesDrawer();
        }
      }
    } finally {
      selectInFlight = false;
      if (desiredPlateId) flushPlateSelect();
    }
  }

  function showUndoToast(msg, targetPlateId = null) {
    const pinnedPlateId = targetPlateId || activePlateId();
    showToast(msg, {
      ms: 5200,
      undoLabel: 'Undo',
      onUndo: () => runUndoRedo('undo', { plateId: pinnedPlateId }),
    });
  }

  const SVG_EYE = `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7-10-7-10-7z"/><circle cx="12" cy="12" r="3"/></svg>`;
  const SVG_EYE_OFF = `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94"/><path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19"/><line x1="1" y1="1" x2="23" y2="23"/></svg>`;
  const SVG_CHEVRON = `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"/></svg>`;
  const SVG_GRIP = `<svg width="14" height="18" viewBox="0 0 14 18" fill="currentColor" aria-hidden="true"><circle cx="4.5" cy="4" r="1.4"/><circle cx="9.5" cy="4" r="1.4"/><circle cx="4.5" cy="9" r="1.4"/><circle cx="9.5" cy="9" r="1.4"/><circle cx="4.5" cy="14" r="1.4"/><circle cx="9.5" cy="14" r="1.4"/></svg>`;
  const SVG_PLATE_PH = `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="18" height="18" rx="2"/><line x1="3" y1="9" x2="21" y2="9"/><line x1="9" y1="21" x2="9" y2="9"/></svg>`;

  function showBusyOverlay(msg) {
    const ov = $('plate-busy-overlay');
    const lbl = $('plate-busy-label');
    if (lbl) lbl.textContent = msg || 'Working…';
    if (ov) ov.classList.remove('hidden');
    $('toast')?.classList.add('hidden');
  }

  function hideBusyOverlay() {
    $('plate-busy-overlay')?.classList.add('hidden');
  }

  async function withPlateBusy(msg, fn, targetPlateId = null) {
    if (plateOpBusy) return null;
    plateOpBusy = true;
    busyPlateId = targetPlateId;
    showBusyOverlay(msg);
    renderPlatesDrawer();
    try {
      return await fn();
    } finally {
      plateOpBusy = false;
      busyPlateId = null;
      hideBusyOverlay();
      renderPlatesDrawer();
    }
  }

  function groupPlateObjects(parts, { byInstance = false } = {}) {
    // Group multi-color sub-meshes sharing the same 3MF `object_id` (and `instance_id` in Assembly)
    // into one rigid object row while keeping `subparts` intact for split-swatch expansion.
    const byKey = new Map();
    const out = [];
    for (const p of (parts || [])) {
      const oid = p.object_id != null && String(p.object_id) !== '' ? String(p.object_id) : '';
      const iid = p.instance_id != null ? String(p.instance_id) : '0';
      const key = oid ? (byInstance ? `${oid}:${iid}` : oid) : p.id;
      let g = byKey.get(key);
      if (!g) {
        g = {
          key,
          id: p.id,
          object_id: oid,
          instance_id: p.instance_id ?? 0,
          plate_num: p.plate_num ?? null,
          part_ids: [p.id],
          subparts: [p],
          name: p.name,
          colors: [p.color_hex || '#60708a'],
          hidden: Boolean(p.hidden),
          parked: Boolean(p.parked),
        };
        byKey.set(key, g);
        out.push(g);
      } else {
        g.part_ids.push(p.id);
        g.subparts.push(p);
        const c = p.color_hex || '#60708a';
        if (!g.colors.includes(c)) g.colors.push(c);
        g.hidden = g.hidden && Boolean(p.hidden);
        g.parked = g.parked || Boolean(p.parked);
      }
    }
    return out;
  }

  function expandObjectIds(pid) {
    if (!pid) return [];
    const ids = Array.isArray(pid) ? pid : [pid];
    return expandRigidObjectIds(ids, getPrintMeta()?.parts || []);
  }

  function getSelectedObjects(idList = null) {
    const idSet = new Set(idList || printView.selectedIds);
    const parts = getPrintMeta()?.parts || [];
    return groupPlateObjects(parts).filter((o) => o.part_ids.some((id) => idSet.has(id)));
  }

  function swatchStyleForColors(colors) {
    if (!colors || colors.length <= 1) {
      return `background:${safeCssColor(colors && colors[0], '#60708a')}`;
    }
    const cols = colors.slice(0, 4).map((c) => safeCssColor(c, '#60708a'));
    const step = 100 / cols.length;
    const stops = cols.map((c, i) => `${c} ${Math.round(i * step)}% ${Math.round((i + 1) * step)}%`).join(', ');
    return `background:linear-gradient(135deg, ${stops})`;
  }

  // ==================== DIRECT-ACTION LEFT PLATES DRAWER ====================

  async function createEmptyPlate(forPlateId = null) {
    await withPlateBusy('Creating plate…', async () => {
      try {
        const body = forPlateId ? { plate_id: forPlateId } : {};
        const res = await apiPost('/api/plates/create', body);
        if (res.state) await onStateUpdated(res.state, { silent: true });
        toast(`Created Plate ${res.plate_num}`, 1600);
      } catch (e) {
        toast(e.message, 2500);
      }
    });
  }

  async function closeProject(projectId, projectName) {
    openProjectMenuId = null;
    await withPlateBusy(`Closing ${projectName || 'project'}…`, async () => {
      try {
        const res = await apiPost('/api/projects/close', { project_id: projectId });
        collapsedProjectIds.delete(projectId);
        if (res.state) await onStateUpdated(res.state, { forceReload: true });
        toast(`Closed ${projectName || 'project'}`, 1800);
      } catch (e) {
        toast(`Close failed: ${e.message}`, 2800);
      }
    });
  }

  async function revertProject(projectId, projectName) {
    openProjectMenuId = null;
    await withPlateBusy(`Reverting ${projectName || 'project'}…`, async () => {
      try {
        const res = await apiPost('/api/projects/revert', { project_id: projectId });
        if (res.state) await onStateUpdated(res.state, { forceReload: true });
        toast(`Reverted ${projectName || 'project'} to original`, 2000);
      } catch (e) {
        toast(`Revert failed: ${e.message}`, 2800);
      }
    });
  }

  async function renameProject(projectId, curName) {
    openProjectMenuId = null;
    renderPlatesDrawer();
    const next = window.prompt('Rename project:', curName || '');
    if (next == null) return;
    const clean = next.trim();
    if (!clean || clean === curName) return;
    try {
      const res = await apiPost('/api/projects/rename', { project_id: projectId, name: clean });
      if (res.state) await onStateUpdated(res.state, { silent: true });
      toast(`Renamed to ${clean}`, 1600);
    } catch (e) {
      toast(`Rename failed: ${e.message}`, 2600);
    }
  }

  async function executePlateDrop(payload, targetPlate, targetDisplayName) {
    if (!payload || !targetPlate || plateOpBusy) return;
    const isNewTarget = targetPlate.id === '__new__';
    const label = isNewTarget
      ? 'Moving to new plate…'
      : (payload.type === 'plate'
        ? `Consolidating onto ${targetDisplayName}…`
        : `Moving to ${targetDisplayName}…`);
    await withPlateBusy(label, async () => {
      try {
        if (isNewTarget && payload.type === 'part') {
          const res = await apiPost('/api/plates/move-parts', {
            plate_id: payload.sourcePlateId,
            part_ids: payload.partIds,
            target_plate_id: 'new',
          });
          selectMode = false;
          printView.selectParts([]);
          if (res.state) await onStateUpdated(res.state, { silent: true });
          showUndoToast(`Moved to Plate ${res.target_plate_num}`, payload.sourcePlateId);
        } else if (payload.type === 'plate' && payload.plateId !== targetPlate.id) {
          const res = await apiPost('/api/plates/merge', {
            plate_id: targetPlate.id,
            source_plate_id: payload.plateId,
            target_plate_id: targetPlate.id,
            ...packOpts,
          });
          if (res.state) await onStateUpdated(res.state, { silent: true });
          showUndoToast(`Consolidated onto ${targetDisplayName}`, targetPlate.id);
        } else if (payload.type === 'part' && payload.sourcePlateId !== targetPlate.id) {
          const res = await apiPost('/api/plates/move-parts', {
            plate_id: payload.sourcePlateId,
            part_ids: payload.partIds,
            target_plate_id: targetPlate.id,
          });
          if (res.state) await onStateUpdated(res.state, { silent: true });
          showUndoToast(`Moved to ${targetDisplayName}`, targetPlate.id);
        }
      } catch (err) {
        toast(`Plate action failed: ${err.message}`, 3000);
      }
    }, isNewTarget ? null : targetPlate.id);
  }

  function startPointerDrag(e, sourceEl, payload, listEl) {
    if (plateOpBusy) return;
    if (e.button && e.button !== 0) return;
    e.preventDefault();
    e.stopPropagation();
    const rect = sourceEl.getBoundingClientRect();
    const offsetX = e.clientX - rect.left;
    const offsetY = e.clientY - rect.top;

    // Clone source card/row at 1:1 full size so dragging never shrinks the preview!
    const ghost = sourceEl.cloneNode(true);
    ghost.classList.add('pl-drag-ghost');
    ghost.classList.remove('dragging', 'drop-target');
    ghost.style.width = `${rect.width}px`;
    ghost.style.minHeight = `${rect.height}px`;
    ghost.style.left = `${rect.left}px`;
    ghost.style.top = `${rect.top}px`;
    document.body.appendChild(ghost);
    sourceEl.classList.add('dragging');
    dragPayload = payload;

    let activeDropCard = null;
    const srcPlateId = payload.type === 'plate' ? payload.plateId : payload.sourcePlateId;

    const findDropCard = (cx, cy) => {
      const sel = payload.type === 'part' ? '.pl-card:not(.pl-asm-card), .pl-new-card' : '.pl-card:not(.pl-asm-card)';
      const cards = listEl.querySelectorAll(sel);
      for (const c of cards) {
        if (c.dataset.plateId === srcPlateId) continue;
        const r = c.getBoundingClientRect();
        if (cx >= r.left - 16 && cx <= r.right + 16 && cy >= r.top && cy <= r.bottom) {
          return c;
        }
      }
      return null;
    };

    const onMove = (ev) => {
      ev.preventDefault();
      ghost.style.left = `${ev.clientX - offsetX}px`;
      ghost.style.top = `${ev.clientY - offsetY}px`;
      const hit = findDropCard(ev.clientX, ev.clientY);
      if (hit !== activeDropCard) {
        if (activeDropCard) activeDropCard.classList.remove('drop-target');
        activeDropCard = hit;
        if (activeDropCard) activeDropCard.classList.add('drop-target');
      }
    };

    const cleanup = (ev, cancelled) => {
      window.removeEventListener('pointermove', onMove, true);
      window.removeEventListener('pointerup', onUp, true);
      window.removeEventListener('pointercancel', onCancel, true);
      ghost.remove();
      sourceEl.classList.remove('dragging');
      if (activeDropCard) activeDropCard.classList.remove('drop-target');
      const targetId = !cancelled && activeDropCard ? activeDropCard.dataset.plateId : null;
      const targetName = !cancelled && activeDropCard ? (activeDropCard.dataset.plateLabel || 'Plate') : '';
      const plPayload = dragPayload;
      dragPayload = null;
      if (targetId && plPayload) {
        if (targetId === '__new__' && plPayload.type === 'part') {
          executePlateDrop(plPayload, { id: '__new__' }, 'New Plate');
        } else {
          const targetPlate = (getState()?.plates || []).find((x) => x.id === targetId);
          if (targetPlate) executePlateDrop(plPayload, targetPlate, targetName);
        }
      }
    };
    const onUp = (ev) => cleanup(ev, false);
    const onCancel = (ev) => cleanup(ev, true);

    window.addEventListener('pointermove', onMove, { capture: true, passive: false });
    window.addEventListener('pointerup', onUp, true);
    window.addEventListener('pointercancel', onCancel, true);
  }

  function enterPlateSelectMode() {
    plateSelectMode = true;
    selectedPlateIds.clear();
    // Mutually exclusive with Part Select mode: close expanded accordions and clear part selection
    selectMode = false;
    expandedPlateIds.clear();
    if (printView.selectedIds.size > 0) {
      printView.selectParts([]);
      canvasTools?.renderSelectionUI();
      if (ctx.renderContextChip) ctx.renderContextChip();
    }
    renderPlatesDrawer();
  }

  function exitPlateSelectMode() {
    plateSelectMode = false;
    selectedPlateIds.clear();
    renderPlatesDrawer();
  }

  function renderPlatesDrawer() {
    const st = getState();
    const list = $('plate-list');
    const badge = $('plate-list-badge');
    const bulkEl = $('plates-bulk-bar');
    if (!list || !st) return;

    const plates = st.plates || [];
    const projects = (st.projects && st.projects.length)
      ? st.projects
      : (plates.length ? [{
          id: plates[0].project_id || 'default',
          name: plates[0].project_name || 'Project',
          plate_ids: plates.map((p) => p.id),
          plate_count: plates.length,
          pin_count: 0,
          lint_count: 0,
          lint_status: 'unsliced',
          lint_severity: 'unsliced',
          lint_findings: [],
          has_working_edits: false,
          can_revert: false,
        }] : []);
    const plateIdSet = new Set(plates.map((p) => p.id));
    const projectIdSet = new Set(projects.map((p) => p.id));
    for (const pid of [...selectedPlateIds]) {
      if (!plateIdSet.has(pid)) selectedPlateIds.delete(pid);
    }
    if (plates.length === 0 && plateSelectMode) {
      plateSelectMode = false;
      selectedPlateIds.clear();
    }

    if (badge) badge.textContent = String(projects.length);
    if (pendingPlateId && !plateIdSet.has(pendingPlateId)) pendingPlateId = null;
    if (pendingPlateId && st.active_plate_id === pendingPlateId && !desiredPlateId) {
      pendingPlateId = null;
    }
    const effectiveActiveId = pendingPlateId || st.active_plate_id || null;
    if (lastActivePlateId !== effectiveActiveId) {
      selectMode = false;
      lastActivePlateId = effectiveActiveId;
    }

    // Header buttons for Plate Select mode
    const btnPlSelMode = $('btn-plates-select-mode');
    const btnPlSelAll = $('btn-plates-select-all');
    const btnAddPlate = $('btn-add-plate');
    const btnGear = $('btn-plates-gear');
    const allPlatesSelected = plates.length > 0 && plates.every((p) => selectedPlateIds.has(p.id));
    if (btnPlSelMode) {
      btnPlSelMode.classList.toggle('hidden', plates.length === 0);
      btnPlSelMode.textContent = plateSelectMode ? 'Done' : 'Select';
      btnPlSelMode.classList.toggle('primary', plateSelectMode);
    }
    if (btnPlSelAll) {
      btnPlSelAll.classList.toggle('hidden', !plateSelectMode || plates.length === 0);
      btnPlSelAll.textContent = allPlatesSelected ? 'Deselect All' : 'Select All';
    }
    if (btnAddPlate) btnAddPlate.classList.toggle('hidden', plateSelectMode);
    if (btnGear) btnGear.classList.toggle('hidden', plateSelectMode || plates.length === 0);

    const meta = getPrintMeta();
    const activeParts = (meta?.parts || []);
    const activeObjs = groupPlateObjects(activeParts);
    const activePl = plates.find((p) => p.id === effectiveActiveId);
    const activeMetaMatches = Boolean(
      activePl && meta
      && (!meta.plate_id || meta.plate_id === activePl.id)
      && (meta.plate_num == null || activePl.plate_num == null || Number(meta.plate_num) === Number(activePl.plate_num))
    );
    if (activeMetaMatches) {
      platePartsCache.set(activePl.id, { sig: activePl.thumb_sig || '', objs: activeObjs });
    }

    const allPins = (st.pins || []).filter((p) => p.mode === 'print' || p.mode === 'slice');
    const allAsmPins = (st.pins || []).filter((p) => p.mode === 'assembly');
    const activePinId = getActivePinId ? getActivePinId() : null;
    const pinsByPlateId = new Map();
    for (const pin of allPins) {
      let targetPid = pin.plate_id || null;
      if (!targetPid && pin.project_id) {
        const ownerProj = projects.find((pr) => pr.id === pin.project_id);
        targetPid = ownerProj?.plate_ids?.[0] || null;
      }
      if (!targetPid) targetPid = plates[0]?.id || null;
      if (!targetPid) continue;
      if (!pinsByPlateId.has(targetPid)) pinsByPlateId.set(targetPid, []);
      pinsByPlateId.get(targetPid).push(pin);
    }
    const asmPinsByProjId = new Map();
    for (const pin of allAsmPins) {
      const targetProjId = pin.project_id || st.assembly_project_id || projects[0]?.id || null;
      if (!targetProjId) continue;
      if (!asmPinsByProjId.has(targetProjId)) asmPinsByProjId.set(targetProjId, []);
      asmPinsByProjId.get(targetProjId).push(pin);
    }
    const findingsByPlateId = new Map();
    for (const pl of plates) {
      if (Array.isArray(pl.lint_findings) && pl.lint_findings.length) {
        findingsByPlateId.set(pl.id, pl.lint_findings);
      }
    }
    for (const proj of projects) {
      for (const f of (proj.lint_findings || [])) {
        const pid = f.plate_id || proj.plate_ids?.[0];
        if (!pid) continue;
        if (!findingsByPlateId.has(pid)) findingsByPlateId.set(pid, []);
        const arr = findingsByPlateId.get(pid);
        if (!arr.some((x) => x.id && x.id === f.id)) arr.push(f);
      }
    }
    const violationsForPlate = (pl) => {
      if (pl.id === effectiveActiveId && liveViolationsByPlate.has(pl.id)) {
        return liveViolationsByPlate.get(pl.id).list || [];
      }
      return Array.isArray(pl.violations) ? pl.violations.filter((v) => v && v.blocking !== false) : [];
    };

    const normPartName = (s) => String(s || '')
      .trim()
      .toLowerCase()
      .replace(/\.(stl|3mf|obj|step|stp)$/i, '')
      .replace(/_id_\d+.*$/i, '')
      .replace(/\s+/g, ' ');

    const matchViolationToObj = (v, objs) => {
      if (!v || !objs.length) return null;
      if (v.part_id) {
        const hit = objs.find((o) => o.part_ids.includes(v.part_id));
        if (hit) return hit;
      }
      if (v.object_id != null && String(v.object_id) !== '') {
        const oid = String(v.object_id);
        const hit = objs.find((o) => o.object_id === oid);
        if (hit) return hit;
      }
      if (v.part_name) {
        const vn = normPartName(v.part_name);
        const hit = objs.find((o) => normPartName(o.name) === vn);
        if (hit) return hit;
      }
      return null;
    };

    const matchPinToObj = (pin, objs) => {
      if (!pin || !objs.length) return null;
      if (pin.part_id) {
        const hit = objs.find((o) => o.part_ids.includes(pin.part_id));
        if (hit) return hit;
      }
      if (pin.object_id != null && String(pin.object_id) !== '') {
        const oid = String(pin.object_id);
        const hit = objs.find((o) => o.object_id === oid);
        if (hit) return hit;
      }
      if (pin.part_name) {
        const pn = normPartName(pin.part_name);
        const hit = objs.find((o) => normPartName(o.name) === pn);
        if (hit) return hit;
      }
      return null;
    };

    const matchFindingToObj = (f, objs) => {
      if (!f || !f.object || !objs.length) return null;
      const fn = normPartName(f.object);
      if (!fn) return null;
      const exact = objs.find((o) => normPartName(o.name) === fn);
      if (exact) return exact;
      const partial = objs.filter((o) => {
        const on = normPartName(o.name);
        return on && (fn.includes(on) || on.includes(fn));
      });
      return partial.length === 1 ? partial[0] : null;
    };

    const createViolationEl = (v, { compact = false } = {}) => {
      const el = document.createElement('button');
      el.type = 'button';
      el.className = 'pl-nested-item viol' + (compact ? ' compact' : '');
      const kindLbl = v.kind === 'prime_tower_collision' ? 'Prime tower'
        : (v.kind === 'cutter_zone' ? 'Cutter zone' : 'Off plate');
      const title = compact ? kindLbl : `${v.part_name || 'Part'} · ${kindLbl}`;
      el.innerHTML = `
        <span class="pl-ni-ico err" aria-hidden="true">!</span>
        <span class="pl-ni-body">
          <span class="pl-ni-title">${escapeHtml(title)}</span>
          <span class="pl-ni-sub">${escapeHtml(v.detail || 'Outside build plate')}</span>
        </span>
      `;
      el.onclick = (e) => {
        e.stopPropagation();
        if (onShowViolation3D) onShowViolation3D(v);
        else {
          canvasTools?.showViolationOn3D(v, { focus: true });
          onCloseDrawer?.();
        }
      };
      return el;
    };

    const createPinEl = (pin, { compact = false } = {}) => {
      const el = document.createElement('div');
      el.className = `pl-nested-item pin ${pin.author || 'human'}` + (compact ? ' compact' : '');
      if (activePinId && activePinId === pin.id) el.classList.add('active-pin');
      const targetPv = (pin.plate_view === '3d_sliced' || pin.mode === 'slice' || pin.layer != null) ? '3d_sliced' : '3d_model';
      const viewTag = targetPv === '3d_sliced' ? (pin.layer != null ? `L${pin.layer}` : 'Sliced') : 'Model';
      const loc = `${viewTag} (${pin.x}, ${pin.y}${targetPv === '3d_sliced' ? '' : `, ${pin.z}`})`;
      const heading = pin.note || pin.title || (!compact ? (pin.part_name || pin.part_id) : '') || loc;
      const subText = pin.note && pin.title && pin.title !== pin.note ? `${pin.title} · ${loc}` : loc;
      el.innerHTML = `
        <span class="pl-ni-ico pin" aria-hidden="true">📍</span>
        <span class="pl-ni-body">
          <span class="pl-ni-title" title="${escapeHtml(heading)}">${escapeHtml(heading)}</span>
          <span class="pl-ni-sub">${escapeHtml(subText)}</span>
        </span>
        <button class="pin-del" title="Remove pin" type="button">×</button>
      `;
      el.onclick = (e) => {
        if (e.target.closest('.pin-del')) return;
        e.stopPropagation();
        if (onClickPin) onClickPin(pin);
      };
      el.ondblclick = (e) => {
        if (e.target.closest('.pin-del')) return;
        e.stopPropagation();
        if (onDblClickPin) onDblClickPin(pin);
      };
      el.querySelector('.pin-del').onclick = (e) => {
        e.stopPropagation();
        if (onDeletePin) onDeletePin(pin);
      };
      return el;
    };

    const createFindingEl = (f, { compact = false } = {}) => {
      const sev = String(f.severity || 'info').toLowerCase() === 'warning' ? 'warn' : String(f.severity || 'info').toLowerCase();
      const el = document.createElement('button');
      el.type = 'button';
      el.className = `pl-nested-item lint ${sev}` + (compact ? ' compact' : '');
      if (st?.selection?.finding_id === f.id) el.classList.add('selected');
      const heading = f.title || String(f.category || 'Lint').replace(/_/g, ' ');
      const objPrefix = (!compact && f.object) ? `${f.object} · ` : '';
      const layMeta = f.layer != null ? `L${f.layer}${f.z != null ? ` (${f.z}mm)` : ''}` : '';
      el.innerHTML = `
        <span class="pl-ni-ico ${sev}" aria-hidden="true">${sev === 'error' ? '!' : '⚠'}</span>
        <span class="pl-ni-body">
          <span class="pl-ni-title">${escapeHtml(objPrefix + heading)}${layMeta ? ` <span class="pl-ni-meta">${escapeHtml(layMeta)}</span>` : ''}</span>
          <span class="pl-ni-sub">${escapeHtml(f.summary || f.hint || '')}</span>
        </span>
      `;
      el.onclick = (e) => {
        e.stopPropagation();
        if (onClickLintFinding) onClickLintFinding(f);
      };
      return el;
    };

    const appendPlateLevelAnnotations = (plist, pl, { viols = [], pins = [], findings = [] } = {}) => {
      const hasProcessingLint = pl.lint_status === 'processing' && findings.length === 0;
      if (!viols.length && !pins.length && !findings.length && !hasProcessingLint) return;
      const box = document.createElement('div');
      box.className = 'pl-plate-notes';
      if (viols.length) {
        const hdr = document.createElement('div');
        hdr.className = 'pl-notes-hdr err';
        hdr.textContent = `Plate Errors (${viols.length})`;
        box.appendChild(hdr);
        for (const v of viols) box.appendChild(createViolationEl(v));
      }
      if (pins.length) {
        const hdr = document.createElement('div');
        hdr.className = 'pl-notes-hdr pin';
        hdr.textContent = `Plate Pins (${pins.length})`;
        box.appendChild(hdr);
        for (const pin of pins) box.appendChild(createPinEl(pin));
      }
      if (findings.length || hasProcessingLint) {
        const hdr = document.createElement('div');
        hdr.className = 'pl-notes-hdr lint';
        hdr.textContent = hasProcessingLint ? 'Lint Checks' : `Plate Lint (${findings.length})`;
        box.appendChild(hdr);
        if (hasProcessingLint) {
          const sp = document.createElement('div');
          sp.className = 'pl-notes-spin';
          sp.innerHTML = '<span class="pd-mini-spin"></span><span>Analyzing slice…</span>';
          box.appendChild(sp);
        } else {
          for (const f of findings) box.appendChild(createFindingEl(f));
        }
      }
      plist.appendChild(box);
    };

    const activeThumbUrls = new Set();
    const activePartThumbUrls = new Set();
    const inPrintWorld = st.world === 'print';
    const inAsmWorld = st.world === 'assembly';

    const buildPartThumbUrl = (scope, partIds, revSig, plateId = null) => {
      if (!partIds || !partIds.length) return '';
      const q = new URLSearchParams();
      q.set('scope', scope);
      if (plateId) q.set('plate_id', plateId);
      q.set('ids', partIds.join(','));
      if (revSig) q.set('v', revSig);
      return `/api/parts/thumb?${q.toString()}`;
    };

    const makePartThumbEl = (url, small = false) => {
      const box = document.createElement('span');
      box.className = 'pl-part-thumb' + (small ? ' sm' : '');
      if (!url) return box;
      activePartThumbUrls.add(url);
      let img = partThumbImgCache.get(url);
      if (!img) {
        img = document.createElement('img');
        img.alt = '';
        img.loading = 'lazy';
        img.decoding = 'async';
        img.src = url;
        partThumbImgCache.set(url, img);
      }
      // Clone if already attached elsewhere in DOM, otherwise reuse cached decoded node
      const node = img.parentNode ? img.cloneNode(true) : img;
      box.appendChild(node);
      return box;
    };

    const renderSubpartsList = (parentEl, obj, {
      scope, plateId = null, revBase = '', isSubSel, isSubHidden, onSelectSub, onToggleHideSub, onPickSubColor,
    }) => {
      const subWrap = document.createElement('div');
      subWrap.className = 'pl-subparts-list';
      for (const sp of (obj.subparts || [])) {
        const spSel = isSubSel(sp);
        const spHid = isSubHidden(sp);
        const spHex = sp.color_hex || '#60708a';
        const spInfo = describePartFilament ? describePartFilament(sp.id, scope === 'assembly' ? 'assembly' : 'print') : null;
        const spLabel = (sp.name && sp.name !== obj.name)
          ? sp.name
          : (spInfo?.colorName || spInfo?.label || sp.name || sp.id);
        const subRow = document.createElement('div');
        subRow.className = 'pl-subpart-row' + (spSel ? ' checked' : '') + (spHid ? ' is-hidden' : '');
        const spUrl = buildPartThumbUrl(scope, [sp.id], `${revBase}:${spHex}`, plateId);
        subRow.appendChild(makePartThumbEl(spUrl, true));
        const swBtn = document.createElement('button');
        swBtn.type = 'button';
        swBtn.className = 'pl-sw pl-sw-btn sm';
        swBtn.style.cssText = swatchStyleForColors([spHex]);
        swBtn.title = `Change filament (${spInfo?.label || spLabel})`;
        swBtn.setAttribute('aria-label', `Change filament for ${spLabel}`);
        swBtn.onclick = (e) => {
          e.stopPropagation();
          onPickSubColor(sp, swBtn, spLabel);
        };
        subRow.appendChild(swBtn);

        const nm = document.createElement('span');
        nm.className = 'pl-part-nm';
        nm.textContent = spLabel + (spHid ? ' (hidden)' : '');
        nm.title = spInfo?.label ? `${spLabel} — ${spInfo.label}` : spLabel;
        subRow.appendChild(nm);

        const eyeBtn = document.createElement('button');
        eyeBtn.type = 'button';
        eyeBtn.className = `pl-sq-sm pl-part-hide ${spHid ? 'is-off' : ''}`;
        eyeBtn.title = spHid ? 'Show sub-part' : 'Hide sub-part';
        eyeBtn.setAttribute('aria-label', spHid ? 'Show sub-part' : 'Hide sub-part');
        eyeBtn.innerHTML = spHid ? SVG_EYE_OFF : SVG_EYE;
        eyeBtn.onclick = (e) => {
          e.stopPropagation();
          onToggleHideSub(sp, e.altKey);
        };
        subRow.appendChild(eyeBtn);

        subRow.onclick = (e) => {
          if (e.target.closest('.pl-sw-btn') || e.target.closest('.pl-part-hide')) return;
          e.stopPropagation();
          onSelectSub(sp, e);
        };
        subWrap.appendChild(subRow);
      }
      parentEl.appendChild(subWrap);
    };

    const buildPartsContent = (plist, pl, mode, { animateReveal = false, cachedObjs = null } = {}) => {
      plist.innerHTML = '';
      const plViols = violationsForPlate(pl);
      const plPins = pinsByPlateId.get(pl.id) || [];
      const plFindings = findingsByPlateId.get(pl.id) || [];

      if (mode === 'empty') {
        const bar = document.createElement('div');
        bar.className = 'pl-parts-bar';
        bar.innerHTML = '<span>0 parts</span>';
        plist.appendChild(bar);
        appendPlateLevelAnnotations(plist, pl, { viols: plViols, pins: plPins, findings: plFindings });
        return;
      }

      if (mode === 'skeleton') {
        const expected = Math.max(1, Number(pl.object_count) || 1);
        const visibleSkels = Math.min(expected, 12);
        const bar = document.createElement('div');
        bar.className = 'pl-parts-bar';
        bar.innerHTML = `<span>${expected} part${expected === 1 ? '' : 's'}</span><span class="pl-skel-pill" aria-hidden="true"></span>`;
        plist.appendChild(bar);
        for (let i = 0; i < visibleSkels; i += 1) {
          const sk = document.createElement('div');
          sk.className = 'pl-skel-row';
          sk.style.setProperty('--skel-i', String(i));
          const w = SKEL_WIDTHS[i % SKEL_WIDTHS.length];
          sk.innerHTML = `
            <span class="pl-skel-sw"></span>
            <span class="pl-skel-bar" style="width:${w}%"></span>
            <span class="pl-skel-ico"></span>
            <span class="pl-skel-grip"></span>
          `;
          plist.appendChild(sk);
        }
        if (expected > visibleSkels) {
          const more = document.createElement('div');
          more.className = 'pl-skel-more';
          more.textContent = `+${expected - visibleSkels} more…`;
          plist.appendChild(more);
        }
        appendPlateLevelAnnotations(plist, pl, { viols: plViols, pins: plPins, findings: plFindings });
        return;
      }

      const partitionItems = (objs) => {
        const byPart = new Map(objs.map((o) => [o.key, { viols: [], pins: [], findings: [] }]));
        const plateOnly = { viols: [], pins: [], findings: [] };
        for (const v of plViols) {
          const hit = matchViolationToObj(v, objs);
          if (hit) byPart.get(hit.key).viols.push(v);
          else plateOnly.viols.push(v);
        }
        for (const pin of plPins) {
          const hit = matchPinToObj(pin, objs);
          if (hit) byPart.get(hit.key).pins.push(pin);
          else plateOnly.pins.push(pin);
        }
        for (const f of plFindings) {
          const hit = matchFindingToObj(f, objs);
          if (hit) byPart.get(hit.key).findings.push(f);
          else plateOnly.findings.push(f);
        }
        return { byPart, plateOnly };
      };

      const renderPartChildren = (parentEl, bucket) => {
        if (!bucket || (!bucket.viols.length && !bucket.pins.length && !bucket.findings.length)) return;
        const sub = document.createElement('div');
        sub.className = 'pl-part-children';
        for (const v of bucket.viols) sub.appendChild(createViolationEl(v, { compact: true }));
        for (const pin of bucket.pins) sub.appendChild(createPinEl(pin, { compact: true }));
        for (const f of bucket.findings) sub.appendChild(createFindingEl(f, { compact: true }));
        parentEl.appendChild(sub);
      };

      if (mode === 'cached' && cachedObjs) {
        const { byPart, plateOnly } = partitionItems(cachedObjs);
        const bar = document.createElement('div');
        bar.className = 'pl-parts-bar';
        bar.innerHTML = `<span>${cachedObjs.length} part${cachedObjs.length === 1 ? '' : 's'}</span><span class="pl-skel-pill" aria-hidden="true"></span>`;
        plist.appendChild(bar);
        for (const obj of cachedObjs) {
          const block = document.createElement('div');
          block.className = 'pl-part-block';
          const row = document.createElement('div');
          row.className = 'pl-preview-row' + (obj.hidden ? ' is-hidden' : '');
          row.innerHTML = `
            <span class="pl-sw" style="${swatchStyleForColors(obj.colors)}"></span>
            <span class="pl-part-nm">${escapeHtml(obj.name)}${obj.hidden ? ' (hidden)' : ''}${obj.parked ? ' (parked)' : ''}</span>
            <span class="pl-sq-sm pl-part-hide ${obj.hidden ? 'is-off' : ''}" aria-hidden="true">${obj.hidden ? SVG_EYE_OFF : SVG_EYE}</span>
            <span class="pl-grip" aria-hidden="true">${SVG_GRIP}</span>
          `;
          block.appendChild(row);
          renderPartChildren(block, byPart.get(obj.key));
          plist.appendChild(block);
        }
        appendPlateLevelAnnotations(plist, pl, plateOnly);
        return;
      }

      const { byPart, plateOnly } = partitionItems(activeObjs);
      const bar = document.createElement('div');
      bar.className = 'pl-parts-bar';
      const isObjSel = (o) => o.part_ids.some((id) => printView.selectedIds.has(id));
      const allSelected = activeObjs.length > 0 && activeObjs.every(isObjSel);

      if (selectMode) {
        const selAllBtn = document.createElement('button');
        selAllBtn.className = 'pl-link-pill';
        selAllBtn.textContent = allSelected ? 'Deselect All' : 'Select All';
        selAllBtn.onclick = () => {
          if (allSelected) printView.selectParts([]);
          else printView.selectParts(activeParts.map((p) => p.id));
          renderPlatesDrawer();
          canvasTools?.renderSelectionUI();
          if (onPrintSelectionChanged) onPrintSelectionChanged();
          else if (ctx.renderContextChip) ctx.renderContextChip();
        };
        const doneBtn = document.createElement('button');
        doneBtn.className = 'pl-link-pill primary';
        doneBtn.textContent = 'Done';
        doneBtn.onclick = () => {
          selectMode = false;
          renderPlatesDrawer();
        };
        bar.appendChild(selAllBtn);
        bar.appendChild(doneBtn);
      } else {
        bar.innerHTML = `<span>${activeObjs.length} part${activeObjs.length === 1 ? '' : 's'}</span>`;
        if (activeObjs.length > 0) {
          const enterSelBtn = document.createElement('button');
          enterSelBtn.className = 'pl-link-pill';
          enterSelBtn.id = 'btn-pl-select-mode';
          enterSelBtn.textContent = 'Select';
          enterSelBtn.onclick = () => {
            plateSelectMode = false;
            selectedPlateIds.clear();
            selectMode = true;
            renderPlatesDrawer();
          };
          bar.appendChild(enterSelBtn);
        }
      }
      plist.appendChild(bar);

      const plThumbRev = `${st.geometry_sig || ''}:${pl.thumb_sig || ''}`;
      activeObjs.forEach((obj, objIdx) => {
        const isSel = isObjSel(obj);
        const bucket = byPart.get(obj.key);
        const hasErr = Boolean(bucket?.viols?.length);
        const hasSubparts = Array.isArray(obj.subparts) && obj.subparts.length > 1;
        const multiKey = `plate:${pl.id}:${obj.key}`;
        const isMultiOpen = hasSubparts && expandedMultiPartKeys.has(multiKey);
        const block = document.createElement('div');
        block.className = 'pl-part-block' + (hasErr ? ' has-err' : '');
        const row = document.createElement('div');
        row.className = 'pl-part-row'
          + (isSel ? ' checked' : '')
          + (obj.hidden ? ' is-hidden' : '')
          + (hasErr ? ' has-err' : '')
          + (animateReveal ? ' ui-reveal' : '');
        if (animateReveal) row.style.setProperty('--reveal-i', String(Math.min(objIdx, 6)));

        row.innerHTML = `
          ${selectMode ? `<span class="pl-chk ${isSel ? 'on' : ''}">${isSel ? '✓' : ''}</span>` : ''}
          ${hasSubparts ? `<button type="button" class="pl-sub-exp ${isMultiOpen ? 'open' : ''}" title="${isMultiOpen ? 'Collapse color sub-parts' : 'Expand color sub-parts'}" aria-label="Toggle color sub-parts">${SVG_CHEVRON}</button>` : ''}
          <span class="pl-part-thumb-slot"></span>
          <button type="button" class="pl-sw pl-sw-btn" style="${swatchStyleForColors(obj.colors)}" title="Change filament / color" aria-label="Change filament for ${escapeHtml(obj.name)}"></button>
          <span class="pl-part-nm">${escapeHtml(obj.name)}${obj.hidden ? ' (hidden)' : ''}${obj.parked ? ' (parked)' : ''}</span>
          <button class="pl-sq-sm pl-part-hide ${obj.hidden ? 'is-off' : ''}" title="${obj.hidden ? 'Show part' : 'Hide part'}" aria-label="${obj.hidden ? 'Show part' : 'Hide part'}">${obj.hidden ? SVG_EYE_OFF : SVG_EYE}</button>
          <span class="pl-grip" title="Drag part onto another plate" aria-label="Drag part">${SVG_GRIP}</span>
        `;
        const thumbSlot = row.querySelector('.pl-part-thumb-slot');
        const objThumbUrl = buildPartThumbUrl('plate', obj.part_ids, `${plThumbRev}:${obj.colors.join(',')}`, pl.id);
        thumbSlot.replaceWith(makePartThumbEl(objThumbUrl));

        const swBtn = row.querySelector('.pl-sw-btn');
        swBtn.onclick = (e) => {
          e.stopPropagation();
          onOpenColorPicker?.([...obj.part_ids], swBtn, { world: 'print', label: obj.name });
        };
        const subExpBtn = row.querySelector('.pl-sub-exp');
        if (subExpBtn) {
          subExpBtn.onclick = (e) => {
            e.stopPropagation();
            if (expandedMultiPartKeys.has(multiKey)) expandedMultiPartKeys.delete(multiKey);
            else expandedMultiPartKeys.add(multiKey);
            renderPlatesDrawer();
          };
        }
        row.querySelector('.pl-grip').addEventListener('pointerdown', (e) => {
          const dragIds = isSel && printView.selectedIds.size > 0
            ? [...printView.selectedIds]
            : [...obj.part_ids];
          startPointerDrag(e, row, { type: 'part', sourcePlateId: pl.id, partIds: dragIds }, list);
        });
        row.onclick = (e) => {
          if (dragPayload || e.target.closest('.pl-part-hide') || e.target.closest('.pl-grip') || e.target.closest('.pl-sw-btn') || e.target.closest('.pl-sub-exp')) return;
          if (selectMode) {
            const next = new Set(printView.selectedIds);
            if (isSel) obj.part_ids.forEach((id) => next.delete(id));
            else obj.part_ids.forEach((id) => next.add(id));
            printView.selectParts([...next]);
          } else {
            // Single-tap selects & frames this object and closes the mobile drawer like a picker
            const onlyThisSelected = isSel && activeObjs.filter(isObjSel).length === 1;
            if (onlyThisSelected) {
              printView.selectParts([]);
            } else {
              printView.selectParts([...obj.part_ids]);
              printView.frameSelection(true);
            }
            onCloseDrawer?.();
          }
          renderPlatesDrawer();
          canvasTools?.renderSelectionUI();
          if (onPrintSelectionChanged) onPrintSelectionChanged();
          else if (ctx.renderContextChip) ctx.renderContextChip();
        };
        const togglePlatePartIdsVisibility = async (targetIds, nextHidden) => {
          const idSet = new Set(targetIds);
          activeParts.forEach((x) => { if (idSet.has(x.id)) x.hidden = nextHidden; });
          printView.setHiddenParts(activeParts.filter((x) => x.hidden).map((x) => x.id));
          renderPlatesDrawer();
          try {
            const res = await apiPost('/api/plates/parts/visibility', {
              plate_id: pl.id, part_ids: [...targetIds], hidden: nextHidden,
            });
            if (res.state) await onStateUpdated(res.state, { silent: true });
          } catch (err) {
            activeParts.forEach((x) => { if (idSet.has(x.id)) x.hidden = !nextHidden; });
            printView.setHiddenParts(activeParts.filter((x) => x.hidden).map((x) => x.id));
            renderPlatesDrawer();
            toast(err.message, 2500);
          }
        };
        row.querySelector('.pl-part-hide').onclick = (e) => {
          e.stopPropagation();
          togglePlatePartIdsVisibility(obj.part_ids, !obj.hidden);
        };
        block.appendChild(row);
        if (isMultiOpen) {
          renderSubpartsList(block, obj, {
            scope: 'plate',
            plateId: pl.id,
            revBase: plThumbRev,
            isSubSel: (sp) => printView.selectedIds.has(sp.id),
            isSubHidden: (sp) => Boolean(sp.hidden),
            onSelectSub: (sp) => {
              const onlyThis = printView.selectedIds.size === 1 && printView.selectedIds.has(sp.id);
              printView.selectParts(onlyThis ? [] : [sp.id]);
              if (!onlyThis) printView.frameSelection(true);
              onCloseDrawer?.();
              renderPlatesDrawer();
              canvasTools?.renderSelectionUI();
              if (onPrintSelectionChanged) onPrintSelectionChanged();
              else if (ctx.renderContextChip) ctx.renderContextChip();
            },
            onToggleHideSub: (sp) => togglePlatePartIdsVisibility([sp.id], !sp.hidden),
            onPickSubColor: (sp, btn, lbl) => onOpenColorPicker?.([sp.id], btn, { world: 'print', label: lbl }),
          });
        }
        renderPartChildren(block, bucket);
        plist.appendChild(block);
      });

      appendPlateLevelAnnotations(plist, pl, plateOnly);
    };

    const getOrCreateCard = (pl) => {
      let entry = plateCardCache.get(pl.id);
      if (entry) return entry;

      const card = document.createElement('div');
      card.className = 'pl-card';
      card.dataset.plateId = pl.id;

      const main = document.createElement('div');
      main.className = 'pl-card-main';
      main.innerHTML = `
        <span class="pl-grip" title="Drag onto another plate to consolidate" aria-label="Drag plate">${SVG_GRIP}</span>
        <div class="pl-thumb-box"></div>
        <div class="pl-info">
          <div class="pl-title"></div>
          <div class="pl-meta"></div>
        </div>
        <button class="pl-sq-btn pl-exp-btn" title="Show parts" aria-label="Expand parts">${SVG_CHEVRON}</button>
      `;
      card.appendChild(main);

      entry = {
        id: pl.id,
        pl,
        isAct: false,
        card,
        main,
        gripEl: main.querySelector('.pl-grip'),
        chkEl: null,
        thumbBox: main.querySelector('.pl-thumb-box'),
        thumbUrl: null,
        titleEl: main.querySelector('.pl-title'),
        metaEl: main.querySelector('.pl-meta'),
        metaHtml: '',
        expBtn: main.querySelector('.pl-exp-btn'),
        partsWrap: null,
        partsList: null,
        partsMode: null,
        skelCount: 0,
        closeTimer: null,
      };

      entry.gripEl.addEventListener('pointerdown', (e) => {
        if (plateSelectMode) return;
        startPointerDrag(e, entry.card, { type: 'plate', plateId: entry.id }, list);
      });

      const selectPlate = () => {
        if (plateSelectMode || dragPayload) return;
        const curInPrint = getState()?.world === 'print';
        const switching = !entry.isAct || !curInPrint;
        onCloseDrawer?.();
        if (!entry.isAct) {
          requestPlateSwitch(entry.id, { expand: false, showUi: true });
        } else if (switching) {
          onSwitchToPrint?.();
        }
      };
      main.onclick = () => {
        if (!plateSelectMode) return;
        if (selectedPlateIds.has(entry.id)) selectedPlateIds.delete(entry.id);
        else selectedPlateIds.add(entry.id);
        renderPlatesDrawer();
      };
      main.querySelector('.pl-info').onclick = selectPlate;
      entry.thumbBox.onclick = selectPlate;
      entry.expBtn.onclick = (e) => {
        e.stopPropagation();
        if (plateSelectMode) return;
        const curInPrint = getState()?.world === 'print';
        if (!entry.isAct) {
          requestPlateSwitch(entry.id, { expand: true });
          return;
        }
        if (!curInPrint) {
          expandedPlateIds.add(entry.id);
          onSwitchToPrint?.();
          return;
        }
        if (expandedPlateIds.has(entry.id)) expandedPlateIds.delete(entry.id);
        else expandedPlateIds.add(entry.id);
        renderPlatesDrawer();
      };

      plateCardCache.set(pl.id, entry);
      return entry;
    };

    // Prune deleted plates from caches
    for (const pid of [...plateCardCache.keys()]) {
      if (!plateIdSet.has(pid)) {
        const old = plateCardCache.get(pid);
        if (old?.closeTimer) clearTimeout(old.closeTimer);
        if (old?.card?.parentNode) old.card.remove();
        plateCardCache.delete(pid);
        platePartsCache.delete(pid);
      }
    }

    // Reconcile every plate card in place (stored in plateCardCache)
    const cardsByPlateId = new Map();
    plates.forEach((pl, idx) => {
      const isAct = pl.id === effectiveActiveId;
      const isExp = !plateSelectMode && expandedPlateIds.has(pl.id);
      const isPlateSel = plateSelectMode && selectedPlateIds.has(pl.id);
      const isBusy = busyPlateId === pl.id;
      const displayName = `Plate ${pl.plate_num || (idx + 1)}`;
      const subName = pl.name && !/^plate\s+\d+$/i.test(pl.name) ? ` · ${pl.name}` : '';
      const metaMatches = Boolean(
        meta
        && (!meta.plate_id || meta.plate_id === pl.id)
        && (meta.plate_num == null || pl.plate_num == null || Number(meta.plate_num) === Number(pl.plate_num))
      );
      const partCount = (isAct && metaMatches) ? activeObjs.length : (pl.object_count ?? '?');
      const weightLabel = (pl.has_gcode && pl.weight_g) ? ` · ${pl.weight_g}g` : '';

      const entry = getOrCreateCard(pl);
      entry.pl = pl;
      entry.isAct = isAct;

      const card = entry.card;
      const isCardSelected = isAct && inPrintWorld && !plateSelectMode;
      card.className = 'pl-card'
        + (isCardSelected ? ' active' : '')
        + (isPlateSel ? ' checked' : '')
        + (isExp && isAct && inPrintWorld ? ' expanded' : '')
        + (isBusy ? ' is-busy' : '');
      card.dataset.plateLabel = displayName;

      entry.gripEl.classList.toggle('hidden', plateSelectMode);
      if (plateSelectMode) {
        if (!entry.chkEl) {
          entry.chkEl = document.createElement('span');
          entry.chkEl.className = 'pl-chk';
          entry.main.insertBefore(entry.chkEl, entry.thumbBox);
        }
        entry.chkEl.classList.toggle('on', isPlateSel);
        entry.chkEl.textContent = isPlateSel ? '✓' : '';
      } else if (entry.chkEl) {
        entry.chkEl.remove();
        entry.chkEl = null;
      }

      const fullTitle = displayName + subName;
      if (entry.titleEl.textContent !== fullTitle) entry.titleEl.textContent = fullTitle;

      const sqJob = st.slice_queue?.by_plate?.[pl.id] || null;
      const plViols = violationsForPlate(pl);
      const plPins = pinsByPlateId.get(pl.id) || [];
      const plFindings = findingsByPlateId.get(pl.id) || [];
      const plBadges = [];
      if (plViols.length > 0) {
        plBadges.push(`<span class="pl-mini-pill err" data-pl-badge="err" title="${plViols.length} layout error${plViols.length === 1 ? '' : 's'}">!${plViols.length}</span>`);
      }
      if (plPins.length > 0) {
        plBadges.push(`<span class="pl-mini-pill pin" data-pl-badge="pin" title="${plPins.length} pin${plPins.length === 1 ? '' : 's'}">📍${plPins.length}</span>`);
      }
      if (pl.lint_status === 'processing') {
        plBadges.push(`<span class="pl-mini-pill proc" title="Checking slice…"><span class="pd-mini-spin"></span></span>`);
      } else if (plFindings.length > 0) {
        const pSev = pl.lint_severity === 'error' ? 'err' : (pl.lint_severity === 'warn' ? 'warn' : 'info');
        plBadges.push(`<span class="pl-mini-pill lint ${pSev}" data-pl-badge="lint" title="${plFindings.length} lint finding${plFindings.length === 1 ? '' : 's'}">⚠${plFindings.length}</span>`);
      }
      const plBadgeHtml = plBadges.length ? `<span class="pl-card-pills">${plBadges.join('')}</span>` : '';
      const nextMetaHtml = (isBusy
        ? `<span class="pd-mini-spin"></span><span>Consolidating…</span>`
        : (sqJob?.state === 'running'
          ? `<span class="pd-mini-spin"></span><span>Slicing…</span>`
          : (sqJob?.state === 'queued'
            ? `<span class="pl-dot warn"></span><span>Queued (#${sqJob.position || 1})</span>`
            : `<span class="pl-dot ${plViols.length > 0 ? 'err' : (pl.has_gcode ? 'ok' : 'warn')}"></span><span>${partCount} part${partCount === 1 ? '' : 's'}${weightLabel}</span>`)))
        + plBadgeHtml;
      if (entry.metaHtml !== nextMetaHtml) {
        entry.metaEl.innerHTML = nextMetaHtml;
        entry.metaHtml = nextMetaHtml;
        entry.metaEl.querySelectorAll('[data-pl-badge]').forEach((b) => {
          b.onclick = (e) => {
            e.stopPropagation();
            if (plateSelectMode) return;
            if (!entry.isAct) {
              requestPlateSwitch(entry.id, { expand: true });
            } else {
              expandedPlateIds.add(entry.id);
              renderPlatesDrawer();
            }
          };
        });
      }

      entry.expBtn.classList.toggle('hidden', plateSelectMode);
      const expOpen = isExp && isAct && inPrintWorld;
      entry.expBtn.classList.toggle('open', expOpen);
      entry.expBtn.title = expOpen ? 'Hide parts' : 'Show parts';

      if (pl.has_thumb) {
        const thumbUrl = `/api/plates/${encodeURIComponent(pl.id)}/thumb?v=${encodeURIComponent(pl.thumb_sig || '1')}`;
        activeThumbUrls.add(thumbUrl);
        if (entry.thumbUrl !== thumbUrl) {
          let img = thumbImgCache.get(thumbUrl);
          if (!img) {
            img = document.createElement('img');
            img.alt = '';
            img.loading = 'lazy';
            img.decoding = 'async';
            img.src = thumbUrl;
            thumbImgCache.set(thumbUrl, img);
          }
          entry.thumbUrl = thumbUrl;
          entry.thumbBox.style.setProperty('--thumb-i', String(idx % 8));
          entry.thumbBox.innerHTML = '';
          entry.thumbBox.appendChild(img);
          if (img.complete && img.naturalWidth > 0) {
            entry.thumbBox.classList.remove('is-loading');
          } else {
            entry.thumbBox.classList.add('is-loading');
            const onDone = () => {
              if (entry.thumbUrl !== thumbUrl) return;
              entry.thumbBox.classList.remove('is-loading');
            };
            const onErr = () => {
              if (entry.thumbUrl !== thumbUrl) return;
              entry.thumbBox.classList.remove('is-loading');
              entry.thumbBox.innerHTML = `<span class="pl-thumb-ph">${SVG_PLATE_PH}</span>`;
            };
            img.addEventListener('load', onDone, { once: true });
            img.addEventListener('error', onErr, { once: true });
          }
        }
      } else if (entry.thumbUrl !== '__ph__') {
        entry.thumbBox.classList.remove('is-loading');
        entry.thumbBox.innerHTML = `<span class="pl-thumb-ph">${SVG_PLATE_PH}</span>`;
        entry.thumbUrl = '__ph__';
      }

      // Smoothly animated expandable Parts Drawer via universal .ui-acc controller
      if (expOpen) {
        if (entry.partsWrap) cancelPendingClose(entry.partsWrap);
        const cached = platePartsCache.get(pl.id);
        const hasValidCache = Boolean(cached && cached.sig === (pl.thumb_sig || ''));
        const serverPreview = Array.isArray(pl.preview_parts) && pl.preview_parts.length > 0 ? pl.preview_parts : null;
        const previewObjs = hasValidCache ? cached.objs : serverPreview;
        const expectedCount = Number(pl.object_count) || (previewObjs ? previewObjs.length : 0);
        let nextMode = 'real';
        if (!metaMatches) {
          if (expectedCount === 0) nextMode = 'empty';
          else if (previewObjs) nextMode = 'cached';
          else nextMode = 'skeleton';
        }

        if (!entry.partsWrap) {
          const wrap = document.createElement('div');
          wrap.className = 'ui-acc pl-parts-wrap';
          const inner = document.createElement('div');
          inner.className = 'ui-acc-inner pl-parts-inner';
          const plist = document.createElement('div');
          plist.className = 'pl-parts-list';
          inner.appendChild(plist);
          wrap.appendChild(inner);
          entry.partsWrap = wrap;
          entry.partsList = plist;
          entry.partsMode = nextMode;
          entry.skelCount = expectedCount;
          buildPartsContent(plist, pl, nextMode, {
            animateReveal: false,
            cachedObjs: previewObjs,
          });
          card.appendChild(wrap);
          openAccordion(wrap);
        } else {
          openAccordion(entry.partsWrap);
          const annotSig = `${violationListSig(plViols)}|${plPins.map((x) => `${x.id}:${x.note || ''}:${activePinId === x.id}`).join(',')}|${plFindings.length}:${pl.lint_status || ''}:${st?.selection?.finding_id || ''}`;
          const stayOnSameSkeleton = (
            nextMode === 'skeleton'
            && entry.partsMode === 'skeleton'
            && entry.skelCount === expectedCount
            && entry.annotSig === annotSig
          );
          if (!stayOnSameSkeleton) {
            const animateReveal = (entry.partsMode === 'skeleton' && nextMode === 'real');
            entry.partsMode = nextMode;
            entry.skelCount = expectedCount;
            entry.annotSig = annotSig;
            buildPartsContent(entry.partsList, pl, nextMode, {
              animateReveal,
              cachedObjs: previewObjs,
            });
          }
        }
      } else if (entry.partsWrap) {
        const closingWrap = entry.partsWrap;
        closeAccordion(closingWrap, {
          immediate: plateSelectMode,
          onClosed: () => {
            if (entry.partsWrap === closingWrap) {
              closingWrap.remove();
              entry.partsWrap = null;
              entry.partsList = null;
              entry.partsMode = null;
            }
          },
        });
      }

      cardsByPlateId.set(pl.id, card);
    });

    // Prune closed projects from projectGroupCache
    for (const projId of [...projectGroupCache.keys()]) {
      if (!projectIdSet.has(projId)) {
        const old = projectGroupCache.get(projId);
        if (old?.root?.parentNode) old.root.remove();
        projectGroupCache.delete(projId);
      }
    }

    const plateById = new Map(plates.map((p) => [p.id, p]));
    const asmMeta = getAsmMeta ? getAsmMeta() : null;
    const asmParts = asmMeta?.parts || [];
    const asmObjs = groupPlateObjects(asmParts, { byInstance: true });
    const asmHiddenSet = new Set(st.hidden_parts || []);

    const buildAsmPartsContent = (plist, proj, projAsmPins) => {
      plist.innerHTML = '';
      const hasLoadedAsm = Boolean(
        asmMeta && asmParts.length > 0
        && (!st.assembly_project_id || st.assembly_project_id === proj.id)
      );
      if (!hasLoadedAsm) {
        const expected = Math.max(1, Number(proj.total_object_count) || 1);
        const visibleSkels = Math.min(expected, 10);
        const bar = document.createElement('div');
        bar.className = 'pl-parts-bar';
        bar.innerHTML = `<span>${expected} part${expected === 1 ? '' : 's'}</span><span class="pl-skel-pill" aria-hidden="true"></span>`;
        plist.appendChild(bar);
        for (let i = 0; i < visibleSkels; i += 1) {
          const sk = document.createElement('div');
          sk.className = 'pl-skel-row';
          sk.style.setProperty('--skel-i', String(i));
          sk.innerHTML = `<span class="pl-skel-sw"></span><span class="pl-skel-bar" style="width:${SKEL_WIDTHS[i % SKEL_WIDTHS.length]}%"></span><span class="pl-skel-ico"></span>`;
          plist.appendChild(sk);
        }
        return;
      }

      const allIds = asmParts.map((p) => p.id);
      const allHidden = allIds.length > 0 && allIds.every((id) => asmHiddenSet.has(id));
      const bar = document.createElement('div');
      bar.className = 'pl-parts-bar';
      bar.innerHTML = `<span>${asmObjs.length} part${asmObjs.length === 1 ? '' : 's'}</span>`;
      const visAllBtn = document.createElement('button');
      visAllBtn.type = 'button';
      visAllBtn.className = 'pl-link-pill';
      visAllBtn.textContent = allHidden ? 'Show All' : 'Hide All';
      visAllBtn.onclick = (e) => {
        e.stopPropagation();
        onAssemblyToggleVisibility?.(allIds, false);
      };
      bar.appendChild(visAllBtn);
      plist.appendChild(bar);

      const asmThumbRev = `${st.assembly_sig || proj.assembly_thumb_sig || ''}`;
      const byPart = new Map(asmObjs.map((o) => [o.key, []]));
      const asmOnlyPins = [];
      for (const pin of (projAsmPins || [])) {
        const hit = matchPinToObj(pin, asmObjs);
        if (hit) byPart.get(hit.key).push(pin);
        else asmOnlyPins.push(pin);
      }

      for (const obj of asmObjs) {
        const isSel = Boolean(asmView && obj.part_ids.some((id) => asmView.selectedIds.has(id)));
        const isHid = obj.part_ids.every((id) => asmHiddenSet.has(id));
        const hasSubparts = Array.isArray(obj.subparts) && obj.subparts.length > 1;
        const multiKey = `asm:${proj.id}:${obj.key}`;
        const isMultiOpen = hasSubparts && expandedMultiPartKeys.has(multiKey);
        const block = document.createElement('div');
        block.className = 'pl-part-block';
        const row = document.createElement('div');
        row.className = 'pl-part-row' + (isSel ? ' checked' : '') + (isHid ? ' is-hidden' : '');
        const pTag = obj.plate_num != null ? `<span class="part-plate-tag" title="Printed on Plate ${obj.plate_num}">P${obj.plate_num}</span>` : '';
        row.innerHTML = `
          ${hasSubparts ? `<button type="button" class="pl-sub-exp ${isMultiOpen ? 'open' : ''}" title="${isMultiOpen ? 'Collapse color sub-parts' : 'Expand color sub-parts'}" aria-label="Toggle color sub-parts">${SVG_CHEVRON}</button>` : ''}
          <span class="pl-part-thumb-slot"></span>
          <button type="button" class="pl-sw pl-sw-btn" style="${swatchStyleForColors(obj.colors)}" title="Change filament / color" aria-label="Change filament for ${escapeHtml(obj.name)}"></button>
          <span class="pl-part-nm">${escapeHtml(obj.name)}${isHid ? ' (hidden)' : ''}</span>
          ${pTag}
          <button type="button" class="pl-sq-sm pl-part-hide ${isHid ? 'is-off' : ''}" title="${isHid ? 'Show part (Option-click: solo)' : 'Hide part (Option-click: solo)'}" aria-label="${isHid ? 'Show part' : 'Hide part'}">${isHid ? SVG_EYE_OFF : SVG_EYE}</button>
        `;
        const thumbSlot = row.querySelector('.pl-part-thumb-slot');
        const objThumbUrl = buildPartThumbUrl('assembly', obj.part_ids, `${asmThumbRev}:${obj.colors.join(',')}`);
        thumbSlot.replaceWith(makePartThumbEl(objThumbUrl));

        const swBtn = row.querySelector('.pl-sw-btn');
        swBtn.onclick = (e) => {
          e.stopPropagation();
          onOpenColorPicker?.([...obj.part_ids], swBtn, { world: 'assembly', label: obj.name });
        };
        const subExpBtn = row.querySelector('.pl-sub-exp');
        if (subExpBtn) {
          subExpBtn.onclick = (e) => {
            e.stopPropagation();
            if (expandedMultiPartKeys.has(multiKey)) expandedMultiPartKeys.delete(multiKey);
            else expandedMultiPartKeys.add(multiKey);
            renderPlatesDrawer();
          };
        }
        row.querySelector('.pl-part-hide').onclick = (e) => {
          e.stopPropagation();
          onAssemblyToggleVisibility?.([...obj.part_ids], e.altKey);
        };
        row.onclick = (e) => {
          if (e.target.closest('.pl-sw-btn') || e.target.closest('.pl-part-hide') || e.target.closest('.pl-sub-exp')) return;
          const additive = e.metaKey || e.ctrlKey || e.shiftKey;
          if (additive && asmView) {
            const next = new Set(asmView.selectedIds);
            const allIn = obj.part_ids.every((id) => next.has(id));
            obj.part_ids.forEach((id) => { if (allIn) next.delete(id); else next.add(id); });
            onAssemblySelectParts?.([...next], { frame: false, closeDrawer: false });
          } else {
            const onlyThis = Boolean(asmView && obj.part_ids.every((id) => asmView.selectedIds.has(id)) && asmView.selectedIds.size === obj.part_ids.length);
            onAssemblySelectParts?.(onlyThis ? [] : [...obj.part_ids], { frame: !onlyThis, closeDrawer: true });
          }
        };
        block.appendChild(row);
        if (isMultiOpen) {
          renderSubpartsList(block, obj, {
            scope: 'assembly',
            revBase: asmThumbRev,
            isSubSel: (sp) => Boolean(asmView && asmView.selectedIds.has(sp.id)),
            isSubHidden: (sp) => asmHiddenSet.has(sp.id),
            onSelectSub: (sp, ev) => {
              const additive = ev?.metaKey || ev?.ctrlKey || ev?.shiftKey;
              if (additive && asmView) {
                const next = new Set(asmView.selectedIds);
                if (next.has(sp.id)) next.delete(sp.id); else next.add(sp.id);
                onAssemblySelectParts?.([...next], { frame: false, closeDrawer: false });
              } else {
                const onlyThis = Boolean(asmView && asmView.selectedIds.size === 1 && asmView.selectedIds.has(sp.id));
                onAssemblySelectParts?.(onlyThis ? [] : [sp.id], { frame: !onlyThis, closeDrawer: true });
              }
            },
            onToggleHideSub: (sp, solo) => onAssemblyToggleVisibility?.([sp.id], solo),
            onPickSubColor: (sp, btn, lbl) => onOpenColorPicker?.([sp.id], btn, { world: 'assembly', label: lbl }),
          });
        }
        const partPins = byPart.get(obj.key) || [];
        if (partPins.length) {
          const sub = document.createElement('div');
          sub.className = 'pl-part-children';
          for (const pin of partPins) sub.appendChild(createPinEl(pin, { compact: true }));
          block.appendChild(sub);
        }
        plist.appendChild(block);
      }

      if (asmOnlyPins.length) {
        const box = document.createElement('div');
        box.className = 'pl-plate-notes';
        const hdr = document.createElement('div');
        hdr.className = 'pl-notes-hdr pin';
        hdr.textContent = `Assembly Pins (${asmOnlyPins.length})`;
        box.appendChild(hdr);
        for (const pin of asmOnlyPins) box.appendChild(createPinEl(pin));
        plist.appendChild(box);
      }
    };

    const getOrCreateProjectGroup = (proj) => {
      let g = projectGroupCache.get(proj.id);
      if (g) return g;
      const root = document.createElement('div');
      root.className = 'proj-group';
      root.dataset.projectId = proj.id;
      root.innerHTML = `
        <div class="proj-head">
          <button class="proj-toggle" type="button" aria-label="Toggle project">
            <span class="proj-chev">${SVG_CHEVRON}</span>
            <span class="proj-title"></span>
          </button>
          <div class="proj-badges"></div>
          <button class="proj-menu-btn" type="button" title="Project actions" aria-label="Project actions">⋯</button>
          <div class="proj-menu hidden"></div>
        </div>
        <div class="proj-body">
          <div class="proj-plates"></div>
        </div>
      `;
      const asmCard = document.createElement('div');
      asmCard.className = 'pl-card pl-asm-card';
      asmCard.dataset.projectId = proj.id;
      asmCard.innerHTML = `
        <div class="pl-card-main">
          <div class="pl-thumb-box pl-asm-thumb"></div>
          <div class="pl-info">
            <div class="pl-title">Assembly</div>
            <div class="pl-meta"></div>
          </div>
          <button class="pl-sq-btn pl-exp-btn" type="button" title="Show assembly parts" aria-label="Expand assembly parts">${SVG_CHEVRON}</button>
        </div>
        <div class="pl-asm-explode hidden">
          <label class="pl-explode-row">
            <span>Explode</span>
            <input type="range" class="pl-explode-range" min="0" max="100" value="0" />
            <span class="pl-explode-val">0%</span>
          </label>
        </div>
      `;
      const newCard = document.createElement('div');
      newCard.className = 'pl-new-card proj-new-plate';
      newCard.dataset.plateId = '__new__';
      newCard.dataset.plateLabel = 'New Plate';
      newCard.innerHTML = `
        <div class="pl-card-main">
          <div class="pl-thumb-box pl-new-thumb" aria-hidden="true">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>
          </div>
          <div class="pl-info">
            <div class="pl-title">New Plate</div>
            <div class="pl-meta"><span>Tap to add · Drop parts here</span></div>
          </div>
        </div>
      `;
      g = {
        id: proj.id,
        proj,
        root,
        toggleBtn: root.querySelector('.proj-toggle'),
        chevEl: root.querySelector('.proj-chev'),
        titleEl: root.querySelector('.proj-title'),
        badgesEl: root.querySelector('.proj-badges'),
        menuBtn: root.querySelector('.proj-menu-btn'),
        menuEl: root.querySelector('.proj-menu'),
        bodyEl: root.querySelector('.proj-body'),
        platesBox: root.querySelector('.proj-plates'),
        asmCard,
        asmThumbBox: asmCard.querySelector('.pl-asm-thumb'),
        asmThumbUrl: null,
        asmMetaEl: asmCard.querySelector('.pl-meta'),
        asmMetaHtml: '',
        asmExpBtn: asmCard.querySelector('.pl-exp-btn'),
        asmExplodeBox: asmCard.querySelector('.pl-asm-explode'),
        asmExplodeInput: asmCard.querySelector('.pl-explode-range'),
        asmExplodeVal: asmCard.querySelector('.pl-explode-val'),
        asmPartsWrap: null,
        asmPartsList: null,
        newCard,
      };
      const selectAsm = () => {
        if (plateSelectMode || dragPayload) return;
        onCloseDrawer?.();
        onSwitchToAssembly?.(g.id, { expand: false });
      };
      asmCard.querySelector('.pl-info').onclick = selectAsm;
      g.asmThumbBox.onclick = selectAsm;
      g.asmExpBtn.onclick = (e) => {
        e.stopPropagation();
        if (plateSelectMode) return;
        const curSt = getState();
        const isActAsm = curSt?.world === 'assembly' && (curSt.assembly_project_id === g.id || (!curSt.assembly_project_id && g.proj?.plate_ids?.includes(curSt.active_plate_id)));
        if (!isActAsm) {
          expandedAsmProjectIds.add(g.id);
          onSwitchToAssembly?.(g.id, { expand: true });
          return;
        }
        if (expandedAsmProjectIds.has(g.id)) expandedAsmProjectIds.delete(g.id);
        else expandedAsmProjectIds.add(g.id);
        renderPlatesDrawer();
      };
      g.asmExplodeInput.oninput = () => {
        const pct = Number(g.asmExplodeInput.value) || 0;
        g.asmExplodeVal.textContent = `${pct}%`;
        onAssemblyExplodeChange?.(pct / 100);
      };
      g.toggleBtn.onclick = () => {
        if (collapsedProjectIds.has(g.id)) collapsedProjectIds.delete(g.id);
        else collapsedProjectIds.add(g.id);
        renderPlatesDrawer();
      };
      g.menuBtn.onclick = (e) => {
        e.stopPropagation();
        openProjectMenuId = openProjectMenuId === g.id ? null : g.id;
        renderPlatesDrawer();
      };
      newCard.onclick = () => createEmptyPlate(g.proj?.plate_ids?.[0] || null);
      projectGroupCache.set(proj.id, g);
      return g;
    };

    const desiredNodes = [];
    if (projects.length === 0) {
      let emptyEl = list.querySelector('.proj-empty');
      if (!emptyEl) {
        emptyEl = document.createElement('div');
        emptyEl.className = 'proj-empty';
        emptyEl.innerHTML = `
          <div class="proj-empty-txt">No open projects</div>
          <button class="proj-empty-btn" type="button">+ Open Project</button>
        `;
        emptyEl.querySelector('.proj-empty-btn').onclick = () => openFilePicker();
      }
      desiredNodes.push(emptyEl);
    } else {
      for (const proj of projects) {
        const g = getOrCreateProjectGroup(proj);
        g.proj = proj;
        const projPlateIds = proj.plate_ids || [];
        const projPlateIdSet = new Set(projPlateIds);
        const isActiveProject = Boolean(effectiveActiveId && projPlateIdSet.has(effectiveActiveId));
        const isCollapsed = collapsedProjectIds.has(proj.id) && !plateSelectMode;
        const menuOpen = openProjectMenuId === proj.id;

        g.root.className = 'proj-group'
          + (isActiveProject ? ' active' : '')
          + (isCollapsed ? ' collapsed' : '')
          + (menuOpen ? ' menu-open' : '');
        if (g.titleEl.textContent !== proj.name) g.titleEl.textContent = proj.name;
        g.titleEl.title = proj.source_file || proj.name;
        g.chevEl.classList.toggle('open', !isCollapsed);

        // Project header summary badges (errors, pins, lint live inside each plate & part below!)
        const projPlates = projPlateIds.map((pid) => plateById.get(pid)).filter(Boolean);
        const projAsmPins = asmPinsByProjId.get(proj.id) || [];
        const projViolCount = projPlates.reduce((acc, pl) => acc + violationsForPlate(pl).length, 0);
        const projPinCount = projAsmPins.length + projPlates.reduce((acc, pl) => acc + (pinsByPlateId.get(pl.id)?.length || 0), 0);
        const projFindings = proj.lint_findings || [];
        const lintStatus = proj.lint_status || 'unsliced';
        const lintCount = proj.lint_count ?? projFindings.length;
        const lintSev = proj.lint_severity || 'clean';

        const badgeParts = [];
        badgeParts.push(`<span class="proj-pill pl" title="${projPlateIds.length} plate${projPlateIds.length === 1 ? '' : 's'}">${projPlateIds.length}p</span>`);
        if (projViolCount > 0) {
          badgeParts.push(`<button class="proj-pill lint err" data-proj-jump="err" type="button" title="${projViolCount} layout error${projViolCount === 1 ? '' : 's'}">!${projViolCount}</button>`);
        }
        if (projPinCount > 0) {
          badgeParts.push(`<button class="proj-pill pin" data-proj-jump="pins" type="button" title="${projPinCount} pin${projPinCount === 1 ? '' : 's'}">📍${projPinCount}</button>`);
        }
        if (lintStatus === 'processing') {
          badgeParts.push(`<span class="proj-pill lint proc" title="Running lint checks…"><span class="pd-mini-spin"></span></span>`);
        } else if (lintCount > 0) {
          const sevCls = lintSev === 'error' ? 'err' : (lintSev === 'warn' ? 'warn' : 'info');
          badgeParts.push(`<button class="proj-pill lint ${sevCls}" data-proj-jump="lint" type="button" title="${lintCount} lint finding${lintCount === 1 ? '' : 's'}">⚠${lintCount}</button>`);
        } else if (lintStatus === 'ready') {
          badgeParts.push(`<span class="proj-pill lint ok" title="Clean slice — no lint findings">✓</span>`);
        }
        g.badgesEl.innerHTML = badgeParts.join('');
        const jumpToPlateWith = (predicate) => {
          collapsedProjectIds.delete(proj.id);
          const target = projPlates.find(predicate) || projPlates[0];
          if (!target) { renderPlatesDrawer(); return; }
          if (target.id !== effectiveActiveId) {
            requestPlateSwitch(target.id, { expand: true });
          } else {
            expandedPlateIds.add(target.id);
            renderPlatesDrawer();
          }
        };
        g.badgesEl.querySelector('[data-proj-jump="err"]')?.addEventListener('click', (e) => {
          e.stopPropagation();
          jumpToPlateWith((pl) => violationsForPlate(pl).length > 0);
        });
        g.badgesEl.querySelector('[data-proj-jump="pins"]')?.addEventListener('click', (e) => {
          e.stopPropagation();
          jumpToPlateWith((pl) => (pinsByPlateId.get(pl.id)?.length || 0) > 0);
        });
        g.badgesEl.querySelector('[data-proj-jump="lint"]')?.addEventListener('click', (e) => {
          e.stopPropagation();
          jumpToPlateWith((pl) => (findingsByPlateId.get(pl.id)?.length || 0) > 0);
        });

        // Project ⋯ dropdown menu
        g.menuEl.classList.toggle('hidden', !menuOpen);
        if (menuOpen) {
          g.menuEl.innerHTML = `
            <button class="proj-menu-item" data-pact="details" type="button">Project Details…</button>
            <button class="proj-menu-item" data-pact="newplate" type="button">+ New Plate</button>
            <button class="proj-menu-item" data-pact="rename" type="button">Rename Project…</button>
            ${proj.can_revert ? '<button class="proj-menu-item" data-pact="revert" type="button">Revert to Original</button>' : ''}
            <button class="proj-menu-item danger" data-pact="close" type="button">Close Project</button>
          `;
          g.menuEl.querySelectorAll('.proj-menu-item').forEach((btn) => {
            btn.onclick = (e) => {
              e.stopPropagation();
              const act = btn.dataset.pact;
              if (act === 'details') { openProjectMenuId = null; renderPlatesDrawer(); onOpenProjectDetails?.(proj.id); }
              else if (act === 'newplate') { openProjectMenuId = null; createEmptyPlate(projPlateIds[0] || null); }
              else if (act === 'rename') renameProject(proj.id, proj.name);
              else if (act === 'revert') revertProject(proj.id, proj.name);
              else if (act === 'close') closeProject(proj.id, proj.name);
            };
          });
        }

        g.bodyEl.classList.toggle('hidden', isCollapsed);
        if (!isCollapsed) {
          // Reconcile project-level Assembly card (with hidden-until-selected Explode slider)
          const isAsmSelected = isActiveProject && inAsmWorld && !plateSelectMode;
          const isAsmExp = isAsmSelected && expandedAsmProjectIds.has(proj.id);
          g.asmCard.className = 'pl-card pl-asm-card'
            + (isAsmSelected ? ' active' : '')
            + (isAsmExp ? ' expanded' : '');
          g.asmExpBtn.classList.toggle('hidden', plateSelectMode);
          g.asmExpBtn.classList.toggle('open', isAsmExp);

          const asmThumbSig = proj.assembly_thumb_sig || (isActiveProject ? st.assembly_sig : '') || '';
          const asmThumbUrl = `/api/assembly/thumb?project_id=${encodeURIComponent(proj.id)}${asmThumbSig ? `&v=${encodeURIComponent(asmThumbSig)}` : ''}`;
          activeThumbUrls.add(asmThumbUrl);
          if (g.asmThumbUrl !== asmThumbUrl) {
            g.asmThumbUrl = asmThumbUrl;
            let img = thumbImgCache.get(asmThumbUrl);
            if (!img) {
              img = document.createElement('img');
              img.alt = '';
              img.loading = 'lazy';
              img.decoding = 'async';
              img.src = asmThumbUrl;
              thumbImgCache.set(asmThumbUrl, img);
            }
            const loaded = img.complete && img.naturalWidth > 0;
            g.asmThumbBox.classList.toggle('is-loading', !loaded);
            if (!loaded) {
              img.onload = () => {
                if (g.asmThumbUrl === asmThumbUrl) g.asmThumbBox.classList.remove('is-loading');
              };
              img.onerror = () => {
                if (g.asmThumbUrl === asmThumbUrl) g.asmThumbBox.classList.remove('is-loading');
              };
            }
            g.asmThumbBox.replaceChildren(img);
          }

          const asmPartCount = (isActiveProject && asmMeta && asmObjs.length)
            ? asmObjs.length
            : (proj.total_object_count ?? projPlates.reduce((a, p) => a + (Number(p.object_count) || 0), 0));
          const asmPinPill = projAsmPins.length > 0
            ? `<span class="pl-card-pills"><span class="pl-mini-pill pin" title="${projAsmPins.length} assembly pin${projAsmPins.length === 1 ? '' : 's'}">📍${projAsmPins.length}</span></span>`
            : '';
          const nextAsmMetaHtml = `<span class="pl-dot asm"></span><span>${asmPartCount} part${asmPartCount === 1 ? '' : 's'}</span>${asmPinPill}`;
          if (g.asmMetaHtml !== nextAsmMetaHtml) {
            g.asmMetaEl.innerHTML = nextAsmMetaHtml;
            g.asmMetaHtml = nextAsmMetaHtml;
          }

          // Project-level Explode slider: hidden until this project's Assembly is selected!
          g.asmExplodeBox.classList.toggle('hidden', !isAsmSelected);
          if (isAsmSelected && document.activeElement !== g.asmExplodeInput) {
            const pct = Math.round((Number(st.explode) || 0) * 100);
            g.asmExplodeInput.value = String(pct);
            g.asmExplodeVal.textContent = `${pct}%`;
          }

          if (isAsmExp) {
            if (!g.asmPartsWrap) {
              const wrap = document.createElement('div');
              wrap.className = 'pl-parts-wrap ui-acc';
              const inner = document.createElement('div');
              inner.className = 'ui-acc-inner';
              const plist = document.createElement('div');
              plist.className = 'pl-parts-list';
              inner.appendChild(plist);
              wrap.appendChild(inner);
              g.asmCard.appendChild(wrap);
              g.asmPartsWrap = wrap;
              g.asmPartsList = plist;
              buildAsmPartsContent(plist, proj, projAsmPins);
              openAccordion(wrap);
            } else {
              openAccordion(g.asmPartsWrap);
              buildAsmPartsContent(g.asmPartsList, proj, projAsmPins);
            }
          } else if (g.asmPartsWrap) {
            const closingWrap = g.asmPartsWrap;
            closeAccordion(closingWrap, {
              immediate: plateSelectMode,
              onClosed: () => {
                if (g.asmPartsWrap === closingWrap) {
                  closingWrap.remove();
                  g.asmPartsWrap = null;
                  g.asmPartsList = null;
                }
              },
            });
          }

          // Reconcile this project's cards in place: Assembly first, then Plates, then + New Plate
          const projNodes = [];
          if (!plateSelectMode) projNodes.push(g.asmCard);
          for (const pid of projPlateIds) {
            const c = cardsByPlateId.get(pid);
            if (c) projNodes.push(c);
          }
          if (!plateSelectMode && isActiveProject) {
            projNodes.push(g.newCard);
          }
          const pSet = new Set(projNodes);
          for (const ch of [...g.platesBox.children]) {
            if (!pSet.has(ch)) ch.remove();
          }
          projNodes.forEach((node, i) => {
            const cur = g.platesBox.children[i];
            if (cur !== node) g.platesBox.insertBefore(node, cur || null);
          });
        }
        desiredNodes.push(g.root);
      }
    }

    for (const url of [...thumbImgCache.keys()]) {
      if (!activeThumbUrls.has(url)) thumbImgCache.delete(url);
    }
    if (partThumbImgCache.size > 160) {
      for (const url of [...partThumbImgCache.keys()]) {
        if (!activePartThumbUrls.has(url)) partThumbImgCache.delete(url);
      }
    }

    // Reconcile #plate-list children in place without detaching already-ordered nodes
    const desiredSet = new Set(desiredNodes);
    for (const child of [...list.children]) {
      if (!desiredSet.has(child)) child.remove();
    }
    desiredNodes.forEach((node, i) => {
      const cur = list.children[i];
      if (cur !== node) list.insertBefore(node, cur || null);
    });

    // Floating / Sticky Selected-Items Toolbar (mutually exclusive: Plates OR Parts, Print world only)
    if (bulkEl) {
      const inPrint = st.world === 'print';
      const partsActs = $('pbb-parts-acts');
      const platesActs = $('pbb-plates-acts');
      const lbl = bulkEl.querySelector('#plates-bulk-count');
      if (inPrint && plateSelectMode && selectedPlateIds.size > 0) {
        const n = selectedPlateIds.size;
        bulkEl.classList.remove('hidden');
        if (partsActs) partsActs.classList.add('hidden');
        if (platesActs) platesActs.classList.remove('hidden');
        if (lbl) lbl.textContent = `${n} plate${n === 1 ? '' : 's'} selected`;
        const consBtn = $('btn-bulk-plates-consolidate');
        if (consBtn) consBtn.textContent = n >= 2 ? 'Consolidate' : 'Pack Plate';
      } else if (inPrint && !plateSelectMode) {
        const selObjCount = activeObjs.filter((o) => o.part_ids.some((id) => printView.selectedIds.has(id))).length;
        const showPartsBulk = selObjCount > 0 && (selectMode || selObjCount > 1);
        bulkEl.classList.toggle('hidden', !showPartsBulk);
        if (partsActs) partsActs.classList.toggle('hidden', !showPartsBulk);
        if (platesActs) platesActs.classList.add('hidden');
        if (showPartsBulk && lbl) {
          lbl.textContent = `${selObjCount} part${selObjCount === 1 ? '' : 's'} selected`;
        }
      } else {
        bulkEl.classList.add('hidden');
      }
    }
  }

  async function runConsolidate(overrideOpts = {}) {
    return withPlateBusy('Consolidating plates…', async () => {
      try {
        const body = {
          ...packOpts,
          ...overrideOpts,
        };
        if (overrideOpts.part_ids === undefined && selectMode && printView.selectedIds.size > 0) {
          body.part_ids = [...printView.selectedIds];
        }
        if (!body.part_ids) delete body.part_ids;
        const res = await apiPost('/api/plates/consolidate', body);
        selectMode = false;
        printView.selectParts([]);
        if (res.state) await onStateUpdated(res.state, { silent: true });
        const util = res.utilization_pct ? ` (${res.utilization_pct}%)` : '';
        showUndoToast(`✓ Consolidated ${res.plates_before} → ${res.plates_after} plate${res.plates_after === 1 ? '' : 's'}${util}`);
        return res;
      } catch (e) {
        toast(`Consolidate failed: ${e.message}`, 3200);
        return null;
      }
    }, activePlateId());
  }

  function initPlatesToolbar() {
    const btnGear = $('btn-plates-gear');
    const gearPop = $('plates-gear-pop');
    if (btnGear && gearPop) {
      btnGear.onclick = (e) => {
        e.stopPropagation();
        gearPop.classList.toggle('hidden');
        renderGearPopover();
      };
      document.addEventListener('pointerdown', (e) => {
        if (!gearPop.classList.contains('hidden') && !gearPop.contains(e.target) && e.target !== btnGear) {
          gearPop.classList.add('hidden');
        }
      });
    }

    // Plate Select mode header buttons
    const btnPlSelMode = $('btn-plates-select-mode');
    const btnPlSelAll = $('btn-plates-select-all');
    if (btnPlSelMode) {
      btnPlSelMode.onclick = () => {
        if (plateSelectMode) exitPlateSelectMode();
        else enterPlateSelectMode();
      };
    }
    if (btnPlSelAll) {
      btnPlSelAll.onclick = () => {
        const plates = getState()?.plates || [];
        const allSel = plates.length > 0 && plates.every((p) => selectedPlateIds.has(p.id));
        if (allSel) selectedPlateIds.clear();
        else plates.forEach((p) => selectedPlateIds.add(p.id));
        renderPlatesDrawer();
      };
    }

    // Bulk bar actions (shared floating bar for Parts OR Plates)
    const bulkPlate = $('btn-bulk-to-plate');
    const bulkHide = $('btn-bulk-hide');
    const bulkDel = $('btn-bulk-del');
    const bulkPack = $('btn-bulk-pack');
    const bulkClear = $('btn-bulk-clear');
    const bulkPlatesCons = $('btn-bulk-plates-consolidate');
    const bulkPlatesDel = $('btn-bulk-plates-del');

    if (bulkClear) {
      bulkClear.onclick = () => {
        if (plateSelectMode) {
          exitPlateSelectMode();
        } else {
          selectMode = false;
          printView.selectParts([]);
          renderPlatesDrawer();
          canvasTools?.renderSelectionUI();
          if (onPrintSelectionChanged) onPrintSelectionChanged();
          else if (ctx.renderContextChip) ctx.renderContextChip();
        }
      };
    }
    if (bulkPlatesCons) {
      bulkPlatesCons.onclick = async () => {
        const pids = [...selectedPlateIds];
        if (!pids.length) return;
        const anchorId = pids.includes(activePlateId()) ? activePlateId() : pids[0];
        plateSelectMode = false;
        selectedPlateIds.clear();
        await runConsolidate({ plate_id: anchorId, plate_ids: pids, part_ids: null });
      };
    }
    if (bulkPlatesDel) {
      bulkPlatesDel.onclick = async () => {
        const pids = [...selectedPlateIds];
        if (!pids.length) return;
        await withPlateBusy(`Removing ${pids.length} plate${pids.length === 1 ? '' : 's'}…`, async () => {
          try {
            const res = await apiPost('/api/plates/delete-bulk', { plate_ids: pids });
            plateSelectMode = false;
            selectedPlateIds.clear();
            if (res.state) await onStateUpdated(res.state, { silent: true });
            const n = res.deleted ?? pids.length;
            toast(`Removed ${n} plate${n === 1 ? '' : 's'}`, 2200);
          } catch (err) {
            toast(`Delete failed: ${err.message}`, 3000);
          }
        });
      };
    }
    if (bulkPlate) {
      bulkPlate.onclick = async () => {
        const pid = activePlateId();
        const ids = [...printView.selectedIds];
        if (!ids.length || !pid) return;
        await withPlateBusy('Moving parts…', async () => {
          try {
            const res = await apiPost('/api/plates/move-parts', {
              plate_id: pid, part_ids: ids, target_plate_id: 'new',
            });
            selectMode = false;
            printView.selectParts([]);
            if (res.state) await onStateUpdated(res.state, { silent: true });
            showUndoToast(`Moved to Plate ${res.target_plate_num}`, pid);
          } catch (err) { toast(`Move failed: ${err.message}`, 2800); }
        });
      };
    }
    if (bulkHide) {
      bulkHide.onclick = async () => {
        const pid = activePlateId();
        const ids = [...printView.selectedIds];
        if (!ids.length || !pid) return;
        await withPlateBusy('Hiding parts…', async () => {
          try {
            const res = await apiPost('/api/plates/parts/visibility', {
              plate_id: pid, part_ids: ids, hidden: true,
            });
            if (res.state) await onStateUpdated(res.state, { silent: true });
          } catch (err) { toast(`Hide failed: ${err.message}`, 2800); }
        });
      };
    }
    if (bulkDel) {
      bulkDel.onclick = async () => {
        const pid = activePlateId();
        const ids = [...printView.selectedIds];
        if (!ids.length || !pid) return;
        await withPlateBusy('Deleting parts…', async () => {
          try {
            const res = await apiPost('/api/plates/parts/delete', {
              plate_id: pid, part_ids: ids,
            });
            selectMode = false;
            printView.selectParts([]);
            if (res.state) await onStateUpdated(res.state, { silent: true });
            showUndoToast(`Deleted ${res.deleted} part(s)`, pid);
          } catch (err) { toast(`Delete failed: ${err.message}`, 2800); }
        });
      };
    }
    if (bulkPack) bulkPack.onclick = () => runConsolidate();
  }

  function renderGearPopover() {
    const pop = $('plates-gear-pop');
    if (!pop) return;
    pop.innerHTML = `
      <div class="pg-head"><strong>Consolidate Settings</strong><button class="pg-x" id="pg-close">×</button></div>
      <div class="pg-row">
        <div><strong>Packer</strong><small>True 2D outline centered</small></div>
        <div class="pg-chips">
          <button class="pg-chip ${packOpts.engine === 'outline_2d' ? 'on' : ''}" data-eng="outline_2d">Tight 2D</button>
          <button class="pg-chip ${packOpts.engine === 'bambu_cli' ? 'on' : ''}" data-eng="bambu_cli">Bambu CLI</button>
        </div>
      </div>
      <div class="pg-row">
        <strong>Spacing</strong>
        <div class="pg-chips">
          ${[2, 4, 6].map((mm) => `<button class="pg-chip ${packOpts.spacing_mm === mm ? 'on' : ''}" data-sp="${mm}">${mm}mm</button>`).join('')}
          <button class="pg-chip ${packOpts.add_brim ? 'on' : ''}" id="pg-brim">+Brim</button>
        </div>
      </div>
      <div class="pg-row">
        <strong>Auto-Rotate</strong>
        <button class="pg-tog ${packOpts.auto_rotate ? 'on' : ''}" id="pg-rot" aria-label="Auto-rotate"></button>
      </div>
      <div class="pg-row">
        <div><strong>Split by Material</strong><small>Keeps ASA/ABS apart from PLA</small></div>
        <button class="pg-tog ${packOpts.split_by_material ? 'on' : ''}" id="pg-mat" aria-label="Split by material"></button>
      </div>
      <div class="pg-row">
        <div><strong>Split by Color</strong><small>Groups solid single-color parts</small></div>
        <button class="pg-tog ${packOpts.split_by_color ? 'on' : ''}" id="pg-col" aria-label="Split by color"></button>
      </div>
    `;
    pop.querySelector('#pg-close').onclick = () => pop.classList.add('hidden');
    pop.querySelectorAll('[data-eng]').forEach((b) => { b.onclick = () => { packOpts.engine = b.dataset.eng; renderGearPopover(); }; });
    pop.querySelectorAll('[data-sp]').forEach((b) => { b.onclick = () => { packOpts.spacing_mm = Number(b.dataset.sp); renderGearPopover(); }; });
    pop.querySelector('#pg-brim').onclick = () => { packOpts.add_brim = !packOpts.add_brim; renderGearPopover(); };
    pop.querySelector('#pg-rot').onclick = () => { packOpts.auto_rotate = !packOpts.auto_rotate; renderGearPopover(); };
    pop.querySelector('#pg-mat').onclick = () => { packOpts.split_by_material = !packOpts.split_by_material; renderGearPopover(); };
    pop.querySelector('#pg-col').onclick = () => { packOpts.split_by_color = !packOpts.split_by_color; renderGearPopover(); };
  }

  // Capture-phase outside tap dismisses project dropdown menus
  document.addEventListener('pointerdown', (e) => {
    if (openProjectMenuId && !e.target.closest('.proj-menu') && !e.target.closest('.proj-menu-btn')) {
      openProjectMenuId = null;
      renderPlatesDrawer();
    }
  }, true);

  canvasTools = createPlateCanvasTools({
    $,
    getState,
    getPrintMeta,
    printView,
    toast,
    onStateUpdated,
    onRequestSlice,
    onDropPinFromMenu,
    onOpenColorPicker,
    onBeforePlateEdit,
    renderContextChip: () => ctx.renderContextChip?.(),
    packOpts,
    activePlateId,
    expandObjectIds,
    getSelectedObjects,
    withPlateBusy,
    showUndoToast,
    runConsolidate,
    renderPlatesDrawer,
    setSelectMode: (val) => { selectMode = Boolean(val); },
    enqueuePlateTransform,
    evaluateLiveViolations,
    onViolationsSynced: recordLiveViolations,
    onSwitchToModel,
    isMultiSelectMode,
    onSetMultiSelectMode,
    onOpenRotateGizmo,
    isRotateGizmoOpen,
    isSubPartMode,
    onCanvasModeChange,
    onCanvasModeExit,
  });

  initPlatesToolbar();

  return {
    renderPlatesDrawer,
    renderSelectionUI: canvasTools.renderSelectionUI,
    openContextMenu: canvasTools.openContextMenu,
    closeContextMenu: canvasTools.closeContextMenu,
    openDupDock: canvasTools.openDupDock,
    closeDupDock: canvasTools.closeDupDock,
    isDupDockOpen: canvasTools.isDupDockOpen,
    openScaleDock: canvasTools.openScaleDock,
    closeScaleDock: canvasTools.closeScaleDock,
    isScaleDockOpen: canvasTools.isScaleDockOpen,
    hasActiveViolation: canvasTools.hasActiveViolation,
    expandObjectIds,
    getSelectedObjects,
    runConsolidate,
    showViolationOn3D: canvasTools.showViolationOn3D,
    clearViolation: canvasTools.clearViolation,
    syncViolations: syncPlateViolations,
    evaluateLiveViolations,
    hasPendingTransforms: () => pendingTransformCount > 0,
    doPlateUndo,
    doPlateRedo,
    isUndoRedoBusy: () => undoRedoBusy,
    handleHoldTapMultiSelect(partId) {
      canvasTools.closeContextMenu();
      const groupIds = expandObjectIds(partId);
      const next = new Set(printView.selectedIds);
      const anySelected = groupIds.some((id) => next.has(id));
      if (anySelected) groupIds.forEach((id) => next.delete(id));
      else groupIds.forEach((id) => next.add(id));
      printView.selectParts([...next]);
      if (getSelectedObjects([...next]).length > 1) selectMode = true;
      renderPlatesDrawer();
      canvasTools.renderSelectionUI();
      if (onPrintSelectionChanged) onPrintSelectionChanged();
      else if (ctx.renderContextChip) ctx.renderContextChip();
    },
    handlePartTransformCommit(transforms, rollbackFn) {
      return enqueuePlateTransform(transforms, { rollbackFn, errPrefix: 'Move failed' });
    },
    selectPlateById(pid) {
      onCloseDrawer?.();
      requestPlateSwitch(pid, { expand: false, showUi: true });
    },
    setPendingPlateId(pid) {
      if (!pid || pendingPlateId === pid) return;
      pendingPlateId = pid;
      renderPlatesDrawer();
    },
    clearPendingPlateId(pid = null) {
      if (!pendingPlateId) return;
      if (pid && pendingPlateId !== pid) return;
      pendingPlateId = null;
      renderPlatesDrawer();
    },
    getDesiredPlateId() {
      return desiredPlateId || null;
    },
    updateZHandlePosition: canvasTools.updateZHandlePosition,
    resetTransientTools: canvasTools.resetTransientTools,
  };
}
