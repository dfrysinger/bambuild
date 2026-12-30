// SSE Sync Controller — manages SSE connection/reconnect lifecycle, monotonic state-rev
// fencing, debounced state pushes, remote agent focus navigation, and canvas snapshot capture.

import { apiGet, apiPost } from './shared/api.js';
import { isNewerServerSnapshot } from './shared/nav_store.js';
import { acceptRevision } from './shared/utils.js';

export function createSseSyncController({
  $,
  getState,
  getNavTarget,
  getPlateSwitchPending,
  getSliceMeta,
  setSliceMeta,
  getAsmMeta,
  getPrintMeta,
  asmView,
  printView,
  active3DView,
  getScrubbers,
  getFilamentStudio,
  getPlatesUI,
  getPrintUI,
  getProjectDetailsUI,
  getDashboardUI,
  getHistoryUI,
  setHudHidden,
  closePinPopover,
  openPinPopover,
  setRightPanelTab,
  isMobileViewport,
  setMobDrawer,
  setPlateView,
  setSliceColorMode,
  updateSliceLegend,
  renderFindingList,
  setSeamsVisible,
  onLoaded,
  onRemoteState,
  onSupersedeSse = null,
}) {
  const stateRevTracker = { bootId: null, rev: -1 };
  let suppressPushDepth = 0;
  let pushTimer = null;
  let pendingPushPatch = {};
  let lastAppliedFocusSeq = 0;

  const isPushSuppressed = () => suppressPushDepth > 0;

  function beginSuppressPush() {
    suppressPushDepth += 1;
  }

  function endSuppressPush() {
    suppressPushDepth = Math.max(0, suppressPushDepth - 1);
  }

  function cancelPendingPushState() {
    clearTimeout(pushTimer);
    pushTimer = null;
    pendingPushPatch = {};
  }

  function pushStateDebounced(patch, delay = 140) {
    if (isPushSuppressed() || getPlateSwitchPending()) return;
    pendingPushPatch = { ...pendingPushPatch, ...patch };
    clearTimeout(pushTimer);
    pushTimer = setTimeout(() => {
      const merged = pendingPushPatch;
      pendingPushPatch = {};
      pushState(merged);
    }, delay);
  }

  function isFreshPartialState(st) {
    if (!st || typeof st !== 'object') return false;
    if (st.server_boot_id && stateRevTracker.retiredBoots?.has(st.server_boot_id)) return false;
    if (st.server_boot_id && stateRevTracker.bootId && st.server_boot_id !== stateRevTracker.bootId) return false;
    if (typeof st.state_rev === 'number' && st.state_rev < stateRevTracker.rev) return false;
    return true;
  }

  function acceptFullStateRevision(st) {
    const prevBootId = stateRevTracker.bootId;
    if (!acceptRevision(stateRevTracker, st.server_boot_id, st.state_rev)) {
      return { accepted: false, bootChanged: false };
    }
    const bootChanged = Boolean(prevBootId && stateRevTracker.bootId && prevBootId !== stateRevTracker.bootId);
    return { accepted: true, bootChanged };
  }

  function advanceContiguousStateRev(st) {
    // Only advance stateRevTracker on a contiguous rev + 1 for the same bootId while idle
    // so partial HTTP responses never jump across a revision gap or leapfrog a pending navigation.
    if (getPlateSwitchPending()) return;
    if (
      st
      && typeof st.state_rev === 'number'
      && (!stateRevTracker.bootId || st.server_boot_id === stateRevTracker.bootId)
      && st.state_rev === stateRevTracker.rev + 1
    ) {
      acceptRevision(stateRevTracker, st.server_boot_id, st.state_rev);
    }
  }

  async function pushState(patch) {
    if (isPushSuppressed() || getPlateSwitchPending()) return;
    try {
      const state = getState();
      const nav = getNavTarget ? getNavTarget() : null;
      const body = { ...patch, source: 'browser' };
      const scopePlateId = nav?.plateId ?? state?.active_plate_id ?? null;
      const scopeProjectId = nav?.projectId ?? state?.active_project_id ?? state?.assembly_project_id ?? null;
      const scopeWorld = nav?.world ?? state?.world ?? null;
      if (scopePlateId && !body.for_plate_id) {
        body.for_plate_id = scopePlateId;
      }
      if (scopeProjectId && !body.for_project_id) {
        body.for_project_id = scopeProjectId;
      }
      if (scopeWorld && !body.for_world) {
        body.for_world = scopeWorld;
      }
      const d = await apiPost('/api/state', body);
      advanceContiguousStateRev(d?.state);
    } catch (_) {}
  }

  function shouldApplyFocus(focus) {
    return Boolean(focus?.seq && focus.seq !== lastAppliedFocusSeq);
  }

  async function applyRemoteFocus(focus, st) {
    if (!focus) return;
    if (focus.seq) lastAppliedFocusSeq = focus.seq;
    const state = getState();
    const sliceMeta = getSliceMeta();
    const asmMeta = getAsmMeta();
    const scrubbers = getScrubbers();
    const filamentStudio = getFilamentStudio();
    if (typeof focus.hud_visible === 'boolean') {
      setHudHidden(!focus.hud_visible);
    }
    if (focus.panel) {
      const pnl = String(focus.panel).toLowerCase();
      if (pnl === 'none' || pnl === 'close') {
        getProjectDetailsUI()?.close?.();
        getDashboardUI()?.close?.();
        getHistoryUI()?.close?.();
        getPrintUI()?.closeDrawer?.();
        closePinPopover();
      } else if (pnl === 'project_details') {
        getProjectDetailsUI()?.open?.(st?.assembly_project_id || null);
      } else if (pnl === 'printer_dashboard') {
        getDashboardUI()?.open?.(focus.printer_id || st?.selected_printer_id || null);
      } else if (pnl === 'history') {
        getHistoryUI()?.open?.();
      } else if (pnl === 'print_dialog') {
        getPrintUI()?.openDrawer?.();
      } else if (pnl === 'settings') {
        setRightPanelTab('settings');
        if (isMobileViewport()) setMobDrawer('right');
      } else if (pnl === 'filaments') {
        setRightPanelTab('filaments');
        if (isMobileViewport()) setMobDrawer('right');
      }
    }
    if (focus.view_preset) {
      const presetDirs = {
        iso: [0.75, 0.58, 0.85],
        iso_front: [0.75, 0.58, 0.85],
        iso_back: [-0.75, 0.58, -0.85],
        iso_left: [-0.85, 0.58, 0.75],
        iso_right: [0.85, 0.58, -0.75],
        front: [0, 0.12, 1],
        back: [0, 0.12, -1],
        right: [1, 0.12, 0],
        left: [-1, 0.12, 0],
        top: [0, 1, 0.01],
        bottom: [0, -1, 0.01],
      };
      const dir = presetDirs[String(focus.view_preset).toLowerCase()];
      if (dir) active3DView().snapView(dir, true, true);
    }
    if (focus.camera_3d && (focus.camera_3d.pos || focus.camera_3d.target)) {
      active3DView().setCameraState(focus.camera_3d);
    }
    if (focus.pin_id && Array.isArray(state?.pins)) {
      const pin = state.pins.find((p) => p.id === focus.pin_id);
      if (pin) {
        if (pin.x != null && pin.y != null) {
          active3DView().focusCadPoint(pin.x, pin.y, pin.z ?? 0, focus.radius || 22, null, true);
        }
        const proj = active3DView().projectPinToClient?.(pin);
        openPinPopover({ ...pin, screenX: proj?.x, screenY: proj?.y });
        return;
      }
    }
    if (focus.finding_id && sliceMeta?.lint?.findings) {
      const f = sliceMeta.lint.findings.find((x) => x.id === focus.finding_id);
      if (f) {
        if (state?.selection) state.selection.finding_id = f.id;
        const idx = sliceMeta.layers.indexOf(f.layer);
        if (state.plate_view === '3d_model') await setPlateView('3d_sliced', false);
        if (idx >= 0) await scrubbers.setActiveLayerIndex(idx, { sync: false, immediateRaw: true });
        const cm3d = st?.color_mode || (f.category === 'SPEED_JUMP' ? 'speed' : (f.category === 'SEAM_GAP' ? 'seam' : 'feature'));
        setSliceColorMode(cm3d, false);
        printView.setHighlightedFinding(f);
        scrubbers.paintProgMinimap();
        updateSliceLegend();
        if (f.bbox) printView.focusCadBbox(f.bbox, f.z || 0, true);
        renderFindingList();
        return;
      }
    }
    if ((focus.part_id || focus.part_name) && asmMeta) {
      const targetName = (focus.part_name || '').toLowerCase();
      const part = focus.part_id
        ? (asmMeta.parts || []).find((p) => p.id === focus.part_id)
        : (asmMeta.parts || []).find((p) => (p.name || '').toLowerCase() === targetName)
          || (asmMeta.parts || []).find((p) => (p.name || '').toLowerCase().includes(targetName));
      if (part) {
        asmView.selectParts([part.id]);
        filamentStudio.renderColorGroups();
        filamentStudio.renderPartList();
        filamentStudio.renderSelectedPartControls();
        asmView.frameSelection(true);
        return;
      }
    }
    if (state?.world === 'print' && printView.slice3d) {
      if (focus.layer != null && sliceMeta) {
        const idx = sliceMeta.layers.indexOf(focus.layer);
        if (idx >= 0) await scrubbers.setActiveLayerIndex(idx, { sync: false, prog: focus.seg ?? undefined, avoidClipping: false });
      }
      if (focus.seg != null) {
        scrubbers.setLayerProgression(focus.seg);
        printView.focusSliceMove(scrubbers.getActiveLayerIdx(), focus.seg, focus.radius || 14, true);
        return;
      }
      if (focus.seam) {
        setSeamsVisible(true);
        printView.focusSliceSeam(scrubbers.getActiveLayerIdx(), focus.seam_index || 0, focus.radius || 12, true);
        return;
      }
      if (Array.isArray(focus.bbox) && focus.bbox.length === 4) {
        const lay = scrubbers.getLayerList()[scrubbers.getActiveLayerIdx()];
        printView.focusCadBbox(focus.bbox, focus.z ?? lay?.z ?? 0, true);
        return;
      }
    }
    if (Array.isArray(focus.point) && focus.point.length >= 2) {
      const lay = scrubbers.getLayerList()[scrubbers.getActiveLayerIdx()];
      const zVal = focus.point[2] ?? focus.z ?? lay?.z ?? 0;
      active3DView().focusCadPoint(focus.point[0], focus.point[1], zVal, focus.radius || 14, focus.view_dir || null, true);
    }
  }

  async function handleCaptureRequest(req) {
    if (!getState()) return;
    const blob = await active3DView().capturePngBlob();
    if (!blob) return;
    await fetch(`/api/snapshot?id=${encodeURIComponent(req.id)}`, {
      method: 'POST',
      headers: { 'Content-Type': 'image/png', 'X-Capture-Id': req.id },
      body: blob,
    });
  }

  function connectSSE() {
    const dot = $('sync-dot');
    let offlineTimer = null;
    let curState = 'reconnecting';
    let es = null;
    let reconnectTimer = null;
    let reconnectDelayMs = 1000;
    let sseEventChain = Promise.resolve();
    let pendingSseState = null; // latest-wins coalesced { kind: 'loaded' | 'state', payload }
    let sseDraining = false;

    const scheduleSsePayload = (kind, payload) => {
      // Latest-wins coalescing: if a newer 'loaded'/'state' arrives while a slow handleLoaded(A)
      // is running, supersede any queued stale payload and signal immediate abort of superseded loads.
      const retired = stateRevTracker.retiredBoots || null;
      if (payload?.server_boot_id && retired && retired.has(payload.server_boot_id)) {
        return;
      }
      if (pendingSseState) {
        const prev = pendingSseState.payload;
        const sameEpochAndRev = (
          (payload?.server_boot_id || null) === (prev?.server_boot_id || null)
          && (typeof payload?.state_rev === 'number' ? payload.state_rev : -1)
            === (typeof prev?.state_rev === 'number' ? prev.state_rev : -1)
        );
        if (!sameEpochAndRev && !isNewerServerSnapshot(payload, prev, retired)) {
          return;
        }
      }
      const nextKind = (pendingSseState?.kind === 'loaded' && kind === 'state') ? 'loaded' : kind;
      pendingSseState = { kind: nextKind, payload };
      if (sseDraining && typeof onSupersedeSse === 'function') {
        try { onSupersedeSse(payload); } catch (_) {}
      }
      if (sseDraining) return;
      sseDraining = true;
      sseEventChain = sseEventChain.then(async () => {
        try {
          while (pendingSseState) {
            const next = pendingSseState;
            pendingSseState = null;
            try {
              if (next.kind === 'loaded') await onLoaded(next.payload);
              else await onRemoteState(next.payload);
            } catch (err) {
              console.warn('SSE event handler failed:', err);
            }
          }
        } finally {
          sseDraining = false;
        }
      });
    };

    const setSyncState = (next) => {
      curState = next;
      if (!dot) return;
      dot.classList.remove('online', 'reconnecting', 'offline');
      dot.classList.add(next);
      if (next === 'online') {
        clearTimeout(offlineTimer);
        offlineTimer = null;
        dot.title = 'Connected';
      } else if (next === 'reconnecting') {
        dot.title = 'Reconnecting…';
        if (!offlineTimer) {
          offlineTimer = setTimeout(() => {
            offlineTimer = null;
            if (curState === 'reconnecting') setSyncState('offline');
          }, 6000);
        }
      } else {
        dot.title = 'Disconnected — retrying…';
      }
    };

    const scheduleReconnect = () => {
      if (reconnectTimer) return;
      const delay = reconnectDelayMs;
      reconnectDelayMs = Math.min(reconnectDelayMs * 2, 15000);
      reconnectTimer = setTimeout(() => {
        reconnectTimer = null;
        openStream();
      }, delay);
    };

    const openStream = () => {
      if (es) {
        try { es.close(); } catch (_) {}
        es = null;
      }
      setSyncState('reconnecting');
      const curEs = new EventSource('/api/events');
      es = curEs;
      curEs.onopen = () => {
        if (es !== curEs) return;
        reconnectDelayMs = 1000;
        setSyncState('online');
      };
      curEs.onerror = () => {
        if (es !== curEs) return;
        if (curState === 'online') setSyncState('reconnecting');
        if (curEs.readyState === EventSource.CLOSED) {
          try { curEs.close(); } catch (_) {}
          es = null;
          scheduleReconnect();
        }
      };
      const safeParseSse = (raw) => {
        try { return JSON.parse(raw); } catch (_) { return null; }
      };
      curEs.addEventListener('loaded', (e) => {
        if (es !== curEs) return;
        setSyncState('online');
        const payload = safeParseSse(e.data);
        if (payload) scheduleSsePayload('loaded', payload);
      });
      curEs.addEventListener('state', (e) => {
        if (es !== curEs) return;
        setSyncState('online');
        const payload = safeParseSse(e.data);
        if (payload) scheduleSsePayload('state', payload);
      });
      curEs.addEventListener('capture_request', (e) => {
        if (es !== curEs) return;
        const payload = safeParseSse(e.data);
        if (payload) handleCaptureRequest(payload);
      });
      curEs.addEventListener('slice_progress', (e) => {
        if (es !== curEs) return;
        const payload = safeParseSse(e.data);
        if (payload) getPrintUI()?.onSliceProgressEvent(payload);
      });
      curEs.addEventListener('slice_queue', (e) => {
        if (es !== curEs) return;
        const sq = safeParseSse(e.data);
        if (!sq) return;
        const printUI = getPrintUI();
        const accepted = printUI ? printUI.onSliceQueueEvent(sq) !== false : true;
        if (!accepted) return;
        const state = getState();
        if (state) state.slice_queue = sq;
        getPlatesUI()?.renderPlatesDrawer();
      });
      curEs.addEventListener('lint_ready', async (e) => {
        if (es !== curEs) return;
        try {
          const info = JSON.parse(e.data || '{}');
          const targetPid = info.plate_id || getState()?.active_plate_id || '';
          try {
            const fresh = await apiGet('/api/state');
            // Read-only staleness check: do NOT advance stateRevTracker here, since we only copy
            // projects/plates and must not drop a full SSE loaded/state event queued in sseQueue.
            const sameBoot = !fresh.server_boot_id || !stateRevTracker.bootId || fresh.server_boot_id === stateRevTracker.bootId;
            const isFresh = !sameBoot || typeof fresh.state_rev !== 'number' || fresh.state_rev >= stateRevTracker.rev;
            const state = getState();
            if (state && fresh.projects && isFresh) {
              state.projects = fresh.projects;
              state.plates = fresh.plates || state.plates;
              getPlatesUI()?.renderPlatesDrawer();
            }
          } catch (_) {}
          if (info.plate_id && getState()?.active_plate_id && info.plate_id !== getState().active_plate_id) return;
          const pq = targetPid ? `?plate_id=${encodeURIComponent(targetPid)}` : '';
          try {
            const nextMeta = await apiGet(`/api/slice/meta${pq}`);
            if (targetPid && getState()?.active_plate_id && targetPid !== getState().active_plate_id) return;
            setSliceMeta(nextMeta);
            if (nextMeta.prime_tower !== undefined) {
              const printMeta = getPrintMeta();
              if (printMeta) printMeta.prime_tower = nextMeta.prime_tower;
              printView.setPrimeTower?.(nextMeta.prime_tower);
            }
            renderFindingList();
          } catch (_) {}
          getPrintUI()?.onLintReady?.();
        } catch (_) {}
      });
      curEs.addEventListener('print_job', (e) => {
        if (es !== curEs) return;
        getPrintUI()?.onPrintJobEvent(JSON.parse(e.data));
      });
    };

    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState !== 'visible') return;
      if (!es || es.readyState === EventSource.CLOSED) {
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
        reconnectDelayMs = 1000;
        openStream();
      } else if (es.readyState !== EventSource.OPEN) {
        setSyncState('reconnecting');
      }
    });

    openStream();
  }

  return {
    isPushSuppressed,
    beginSuppressPush,
    endSuppressPush,
    cancelPendingPushState,
    pushStateDebounced,
    pushState,
    isFreshPartialState,
    acceptFullStateRevision,
    advanceContiguousStateRev,
    shouldApplyFocus,
    applyRemoteFocus,
    handleCaptureRequest,
    connectSSE,
  };
}
