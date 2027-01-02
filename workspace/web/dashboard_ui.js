// Full-Screen Live Printing Dashboard — interactive Camera + Live-Tracking 3D Sliced/Model View,
// guarded controls, live temperatures, AMS status, built-in video recording & clips, optional
// sidecar sensors, and standalone auto power-off.

import { AssemblyView } from './assembly_view.js';
import { openSheet, closeSheet, chevronHtml } from './ui_motion.js';
import { cleanRecordingTitle, escHtml as esc, fmtBytes, fmtDateTime as fmtRelTime, fmtDuration, safeCssColor } from './shared/utils.js';
import { apiGet, apiPost } from './shared/api.js';
import {
  videoSummaryLabel,
  autoPowerSummaryLabel,
  renderVideoOptionPanel,
  renderAutoPowerOptionPanel,
  renderOptionsGridHtml,
  bindOptionsGridEvents,
} from './options_grid.js';
import {
  amsSpoolLabel,
  loadFilamentProfiles,
  createAmsEditState,
  renderAmsSlotEditorHtml,
  bindAmsSlotEditorEvents,
} from './ams_editor.js';
import {
  amsUnitLabel,
  amsUnitsForGroup,
  dashboardTempPresets,
  formatTempRibbonParts,
  formatTempTileSummary,
  groupAmsTraysByUnit,
  isPrinterBusyState,
  partitionSelectedBatchSlots,
  printerAssetForModel,
  printerStatusMeta,
  selectDashboardTileSensors,
} from './shared/printer_ui_helpers.js';

function fmtMinutes(mins) {
  const m = Math.max(0, Math.round(Number(mins) || 0));
  if (m < 1) return '<1m';
  const h = Math.floor(m / 60);
  const r = m % 60;
  return h > 0 ? (r > 0 ? `${h}h ${r}m` : `${h}h`) : `${r}m`;
}

function fmtSeconds(sec) {
  const s = Math.max(0, Math.round(Number(sec) || 0));
  if (s < 60) return `${s}s`;
  return fmtMinutes(s / 60);
}

function fmtEtaClock(remMin) {
  if (!Number.isFinite(Number(remMin)) || Number(remMin) <= 0) return '—';
  const eta = new Date(Date.now() + Number(remMin) * 60000);
  return eta.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
}

export function computeDashboardTopoKey({
  dash = null,
  printerId = '',
  pr = {},
  st = null,
  active = false,
  paused = false,
  multiPrinter = false,
  hasActivePrint = false,
  heroMode = 'camera',
  camFullscreen = false,
  camSwitching = false,
  printerOff = false,
  camAngles = [],
  selectedCamId = '',
  sliceColorMode = 'feature',
  hasNozzleR = false,
  chamberControllable = false,
  maintOpen = false,
  openTempOpt = null,
  animateTempOpt = null,
  jogStepMm = 1,
  busyAction = null,
  trays = [],
  amsUnitsList = [],
  amsSelectUnitKey = null,
  amsBatchSelected = [],
  manualPullSlots = null,
  openDryUnitId = null,
  dryDraft = {},
  openDashOpt = null,
  animateDashOpt = null,
  autoPowerExpanded = false,
  ap = {},
  vid = {},
  plugAvailable = false,
  plugBtnMode = 'off',
  clips = [],
  amsEditState = null,
  amsProfilesLoading = false,
  amsProfiles = [],
  amsProfilesRev = 0,
  confirmAction = null,
  hasErr = false,
  hms = [],
  temps = {},
  sidecarKey = '',
  ffmpegBannerKey = '',
} = {}) {
  const stateBucket = !st
    ? 'loading'
    : (!st.connected
      ? (st.plug_state === 'OFF' ? 'off' : 'offline')
      : (active ? (paused ? 'paused' : 'printing') : (st.state === 'FINISH' ? 'finish' : (st.state === 'FAILED' ? 'failed' : 'idle'))));
  const camIds = (Array.isArray(camAngles) ? camAngles : []).map((c) => c.id).join(',');
  const amsDryKey = `${(Array.isArray(amsUnitsList) ? amsUnitsList : []).map((u) => `${u.id}:${u.can_dry ? 1 : 0}:${u.dry_time > 0 ? fmtMinutes(u.dry_time) : 0}`).join(',')}|${st?.drying ? 1 : 0}|${st?.can_bed_dry ? 1 : 0}|${st?.ams_dry_transport || ''}|${st?.ams_cached ? 1 : 0}|${st?.ams_scanning ? 1 : 0}`;
  const amsStructureKey = `${amsDryKey}|${(Array.isArray(trays) ? trays : []).map((t) => `${t.slot}:${t.is_rfid ? 1 : 0}:${t.in_hotend === true ? 1 : (t.in_hotend === false ? 0 : 'x')}`).join(',')}`;
  const batchSelKey = `${amsSelectUnitKey || ''}:${[...(amsBatchSelected || [])].sort().join(',')}:${(manualPullSlots || []).join(',')}`;
  const dryUiKey = `${openDryUnitId ?? ''}:${dryDraft?.temp_c ?? ''}:${dryDraft?.duration_h ?? ''}:${dryDraft?.rotate_tray ? 1 : 0}`;
  const errSig = hasErr ? `${Number(st?.print_error || 0)}:${(Array.isArray(hms) ? hms : []).map((e) => `${e.code || e.attr || ''}|${e.msg || e.error || ''}`).join(';')}` : '';
  const bedMetaKey = `${dash?.active_3d?.bed_label || ''}|${dash?.active_3d?.bed_temp_mismatch ? `${dash.active_3d.gcode_bed_temp_c}:${Math.round(dash.active_3d.live_bed_target_c || 0)}` : '0'}`;
  const clipsSig = (Array.isArray(clips) ? clips : []).slice(0, 6).map((c) => c.clip_id).join(',');
  const amsEditKey = amsEditState
    ? [
      '1',
      amsEditState.slot || '',
      amsEditState.material || '',
      amsEditState.color_hex || '',
      amsEditState.profile_id || '',
      amsEditState.profile_name || '',
      amsEditState.is_rfid ? '1' : '0',
      amsEditState.search || '',
      amsProfilesLoading ? '1' : '0',
      String(Array.isArray(amsProfiles) ? amsProfiles.length : Number(amsProfiles || 0)),
      String(Number(amsProfilesRev || 0)),
    ].join(':')
    : '0';
  const nozNowNum = temps?.nozzle != null ? Number(temps.nozzle) : 0;
  const coldExtrudeLocked = nozNowNum < 170;
  const tempTargetsKey = [
    Number(temps?.nozzle_target || 0) > 0 ? '1' : '0',
    Number(temps?.nozzle_right_target || 0) > 0 ? '1' : '0',
    Number(temps?.bed_target || 0) > 0 ? '1' : '0',
    Number(temps?.chamber_target || 0) > 0 ? '1' : '0',
    temps?.chamber != null ? '1' : '0',
    openTempOpt ? String(Number({
      nozzle: temps?.nozzle_target,
      nozzle_right: temps?.nozzle_right_target,
      bed: temps?.bed_target,
      chamber: temps?.chamber_target,
    }[openTempOpt] || 0)) : '',
  ].join(':');
  return [
    dash ? '1' : '0',
    printerId || '',
    pr?.name || '',
    pr?.model || '',
    (pr?.enclosed === false || pr?.capabilities?.enclosed === false) ? '0' : '1',
    multiPrinter ? '1' : '0',
    stateBucket,
    hasActivePrint ? '1' : '0',
    heroMode || '',
    camFullscreen ? '1' : '0',
    camSwitching ? '1' : '0',
    dash?.camera?.available ? '1' : '0',
    printerOff ? '1' : '0',
    camIds,
    selectedCamId || '',
    Boolean(active && dash?.active_3d?.available && dash?.active_3d?.has_gcode) ? '1' : '0',
    Boolean(active && dash?.active_3d?.available && dash?.active_3d?.has_mesh) ? '1' : '0',
    sliceColorMode,
    vid?.recording ? '1' : '0',
    vid?.rendering ? '1' : '0',
    vid?.mode || '',
    vid?.ffmpeg_available !== false ? '1' : '0',
    hasNozzleR ? '1' : '0',
    chamberControllable ? '1' : '0',
    maintOpen ? '1' : '0',
    openTempOpt || '',
    animateTempOpt || '',
    jogStepMm,
    busyAction || '',
    amsStructureKey,
    batchSelKey,
    dryUiKey,
    openDashOpt || '',
    animateDashOpt || '',
    autoPowerExpanded ? '1' : '0',
    ap?.enabled ? '1' : '0',
    Number(ap?.delay_min || 60),
    ap?.armed ? '1' : '0',
    ap?.on_finish !== false ? '1' : '0',
    ap?.on_dry !== false ? '1' : '0',
    ap?.on_failure ? '1' : '0',
    plugAvailable ? '1' : '0',
    plugBtnMode,
    clipsSig,
    amsEditKey,
    coldExtrudeLocked ? '1' : '0',
    active ? '' : String(st?.active_slot || ''),
    tempTargetsKey,
    confirmAction ? confirmAction.action : '',
    errSig,
    bedMetaKey,
    sidecarKey,
    ffmpegBannerKey,
  ].join('||');
}

export function createDashboardUI({ $, toast, onOpenHistory, onOpenPrintersList, onOpenCloudLogin, onAddLanPrinter, onStatusChange, onAmsUpdated, onNavStateChange, onClose }) {
  let isOpen = false;
  let openSeq = 0;
  let ctrlSeq = 0;
  let pollReqSeq = 0;
  let lastAppliedPollSeq = 0;
  let printerId = '';
  let dash = null;
  let pollTimer = null;
  let powerMonitorTimer = null;
  let powerTransition = null; // null | { target: 'off'|'on', startedAt: number }
  let heroMode = 'camera'; // 'camera' | '3d_sliced' | '3d_model'
  let activeCamId = 'liveview';
  let camFullscreen = false;
  let camFsChromeHidden = false;
  let camLoaded = false;
  let camSwitching = false;
  let camAbort = null;
  let camStreamUrlActive = null;
  let camCanvasEl = null;
  let camVideoEl = null;
  let camCaptureStream = null;
  let camRetryTimer = null;
  let camLastStamp = null;
  let followLive = true;
  let manualLayerIdx = null;
  let sliceColorMode = 'feature';
  let dashView = null;
  let loaded3dSig = null;
  let loaded3dHasSlice = false;
  let loaded3dHasMesh = false;
  let loading3d = false;
  let busyAction = null;
  let confirmAction = null; // { action, title, body, danger, payload }
  let maintOpen = false;
  let openTempOpt = null; // null | 'nozzle' | 'nozzle_right' | 'bed' | 'chamber'
  let animateTempOpt = null;
  let jogStepMm = 1;
  let openDryUnitId = null; // number | 'bed' | null
  const dryDraftByPrinter = new Map(); // printerId -> { temp_c, duration_h, rotate_tray }
  function getDryDraft(pid = printerId) {
    const k = pid || '';
    let d = dryDraftByPrinter.get(k);
    if (!d) {
      d = { temp_c: 55, duration_h: 8, rotate_tray: true };
      dryDraftByPrinter.set(k, d);
    }
    return d;
  }
  function setDryDraft(patch, pid = printerId) {
    const k = pid || '';
    const next = { ...getDryDraft(k), ...patch };
    dryDraftByPrinter.set(k, next);
    return next;
  }
  let amsSelectUnitKey = null; // null | unit group key (checkbox multi-select for Load / Unload)
  let amsBatchSelected = new Set();
  let manualPullSlots = null; // string[] | null (AMS 3P manual-assist cut-complete banner)
  let openDashOpt = null; // null | 'video' | 'auto_power'
  let animateDashOpt = null;
  let autoPowerExpanded = false;
  let amsEditState = null;
  let amsProfiles = [];
  let amsProfilesRev = 0;
  let amsProfReqSeq = 0;
  let amsProfilesLoading = false;
  let renderedTopoKey = null;
  let desktopCaps = null;
  let ffmpegInstalling = false;
  let ffmpegInstallErr = '';

  async function refreshDesktopCaps() {
    try {
      desktopCaps = await apiGet('/api/desktop/capabilities');
      if (isOpen) render();
    } catch (_) {}
  }

  async function runDashboardInstallFfmpeg() {
    if (ffmpegInstalling) return;
    ffmpegInstalling = true;
    ffmpegInstallErr = '';
    render();
    try {
      const res = await apiPost('/api/desktop/install-ffmpeg', {});
      await refreshDesktopCaps();
      if (res?.ffmpeg_installed) {
        toast('ffmpeg installed — camera streaming & recording are ready', 3200);
        if (typeof window !== 'undefined' && typeof CustomEvent === 'function') {
          window.dispatchEvent(new CustomEvent('bambuild:capabilities-changed', {
            detail: { capabilities: desktopCaps },
          }));
        }
        await refreshDashboard({ silent: true });
        startCameraStream(true);
      } else {
        ffmpegInstallErr = res?.error || res?.output || 'ffmpeg was not found after installation';
      }
    } catch (e) {
      ffmpegInstallErr = e?.message || 'Failed to install ffmpeg';
    } finally {
      ffmpegInstalling = false;
      if (isOpen) render();
    }
  }

  if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
    window.addEventListener('bambuild:capabilities-changed', (ev) => {
      if (ev?.detail?.capabilities) {
        desktopCaps = ev.detail.capabilities;
        if (isOpen) {
          render();
          if (desktopCaps.ffmpeg_installed) refreshDashboard({ silent: true });
        }
      } else if (isOpen) {
        refreshDesktopCaps();
      }
    });
    window.addEventListener('bambuild:printer-config-changed', (ev) => {
      const pid = ev?.detail?.printerId || null;
      if (!isOpen || !dash || !pid || pid !== printerId) return;
      let dirty = false;
      if (ev.detail.auto_power) { dash.auto_power = ev.detail.auto_power; dirty = true; }
      if (ev.detail.video) { dash.video = ev.detail.video; dirty = true; }
      if (dirty) render();
    });
  }

  function root() { return $('printer-dashboard'); }
  function scrim() { return $('printer-dashboard-scrim'); }

  function isPrintingState(st) {
    return isPrinterBusyState(st, { requireConnected: true });
  }

  function statusMeta(st) {
    if (powerTransition) {
      if (powerTransition.target === 'off') return { label: 'Powering off…', cls: 'paused' };
      if (st?.plug_state === 'ON' && !st?.connected) return { label: 'Booting printer…', cls: 'paused' };
      return { label: 'Powering on…', cls: 'paused' };
    }
    return printerStatusMeta(st, {
      offLabel: 'Powered Off',
      showStageForRunning: true,
      showAmsScanning: true,
    });
  }

  // ==================== 3D LIVE VIEWER MANAGEMENT ====================

  function syncDash3DBed(view = dashView) {
    if (!view || !dash?.printer) return;
    const pr = dash.printer;
    view.setBedDimensions?.(pr.bed_mm, pr.exclude_mm, pr.plate_family);
    const bt = dash?.active_3d?.bed_type;
    if (bt) view.setBedType?.(bt);
  }

  function mountDash3D() {
    const host = $('db-3d-host');
    if (!host) return null;
    if (dashView && dashView.host === host) {
      syncDash3DBed(dashView);
      dashView.resize();
      return dashView;
    }
    if (dashView) {
      try { dashView.dispose?.(); } catch (_) {}
      dashView = null;
    }
    dashView = new AssemblyView(host, {
      onCameraChange: () => {},
      onSelectPart: () => {},
      onDropPin: () => {},
      onSelectPin: () => {},
    }, { buildPlateMode: true });
    syncDash3DBed(dashView);
    dashView.resize();
    return dashView;
  }

  function sync3DToLiveProgress() {
    if (!dashView || !dashView.slice3d) return;
    const st = dash?.status;
    const layers = dashView.slice3d.hdr?.layers || [];
    if (!layers.length) return;
    let targetIdx = layers.length - 1;
    let segInLayer = null;
    if (followLive && st && st.connected && Number(st.layer_num) > 0) {
      const liveL = Number(st.layer_num);
      // Match by exact layer number (1-based) or clamp to valid index
      const found = layers.findIndex((l) => Number(l.layer) >= liveL);
      targetIdx = found >= 0 ? found : Math.min(layers.length - 1, Math.max(0, liveL - 1));
      // Estimate intra-layer segment progress smoothly when total_layers & mc_percent align
      const lay = layers[targetIdx];
      const totalCnt = Number(lay?.count) || 0;
      if (totalCnt > 4 && Number(st.total_layers) > 0 && Number.isFinite(Number(st.progress))) {
        const expectedPerLayer = 100 / Math.max(1, Number(st.total_layers));
        const rem = Number(st.progress) - (liveL - 1) * expectedPerLayer;
        if (rem > 0 && rem < expectedPerLayer) {
          const frac = Math.max(0.08, Math.min(1.0, rem / expectedPerLayer));
          segInLayer = Math.max(1, Math.round(frac * totalCnt));
        }
      }
      manualLayerIdx = targetIdx;
    } else if (manualLayerIdx !== null) {
      targetIdx = Math.max(0, Math.min(layers.length - 1, manualLayerIdx));
    }
    dashView.setSlice3DLayerIndex(targetIdx, segInLayer, { avoidClipping: false });
    dashView.setSlice3DColorMode?.(sliceColorMode);
    update3DOverlayReadout();
  }

  function update3DOverlayReadout() {
    const badge = $('db-3d-layer-badge');
    const slider = $('db-3d-layer-slider');
    const followBtn = $('db-3d-follow-btn');
    const st = dash?.status;
    const layers = dashView?.slice3d?.hdr?.layers || [];
    if (badge) {
      if (heroMode === '3d_model') {
        badge.textContent = '3D Model';
      } else if (layers.length) {
        const idx = Math.max(0, Math.min(layers.length - 1, manualLayerIdx ?? (layers.length - 1)));
        const layNum = layers[idx]?.layer || (idx + 1);
        const tot = Number(st?.total_layers) || layers.length;
        badge.textContent = (followLive && isPrintingState(st))
          ? `Live · L${layNum} / ${tot}`
          : `L${layNum} / ${tot}`;
      } else {
        badge.textContent = loading3d ? 'Loading 3D…' : '3D Preview';
      }
    }
    if (slider && layers.length) {
      slider.max = String(layers.length - 1);
      slider.value = String(Math.max(0, Math.min(layers.length - 1, manualLayerIdx ?? (layers.length - 1))));
    }
    if (followBtn) {
      followBtn.classList.toggle('active', followLive);
      followBtn.textContent = followLive ? '● Live' : 'Sync';
      followBtn.classList.toggle('hidden', heroMode !== '3d_sliced' || !isPrintingState(st));
    }
  }

  async function ensureActive3DLoaded() {
    const reqSeq = openSeq;
    const reqPid = printerId;
    const a3 = dash?.active_3d;
    if (!a3 || !a3.available) return;
    if (heroMode === 'camera') return;
    const view = mountDash3D();
    if (!view) return;
    const isStale = () => !isOpen || reqSeq !== openSeq || reqPid !== printerId || view._disposed;
    syncDash3DBed(view);

    const targetSig = `${reqPid || ''}|${a3.sig || ''}`;
    const needReload = loaded3dSig !== targetSig;
    if (needReload && !loading3d) {
      loading3d = true;
      loaded3dHasSlice = false;
      loaded3dHasMesh = false;
      renderHeroOverlay();
      try {
        // Load 3D mesh first (fast) if available
        if (a3.has_mesh && a3.mesh_url && a3.mesh_part_base) {
          const metaRes = await fetch(a3.mesh_url, { cache: 'no-store' });
          if (isStale()) return;
          if (metaRes.ok) {
            const meta = await metaRes.json();
            if (isStale()) return;
            const pr = dash?.printer;
            if (pr) {
              if (Array.isArray(pr.bed_mm) && pr.bed_mm.length >= 2) meta.bed_mm = pr.bed_mm;
              if (Array.isArray(pr.exclude_mm)) meta.exclude_mm = pr.exclude_mm;
              if (pr.plate_family) meta.plate_family = pr.plate_family;
            }
            const fetchPart = async (partId) => {
              const r = await fetch(`${a3.mesh_part_base}/${encodeURIComponent(partId)}`, { cache: 'no-store' });
              if (!r.ok) throw new Error(`HTTP ${r.status}`);
              return r.arrayBuffer();
            };
            await view.loadAssembly(meta, null, null, fetchPart);
            if (isStale()) return;
            syncDash3DBed(view);
            loaded3dHasMesh = true;
            if (heroMode === '3d_model') {
              view.setView3DMode('model');
              view.fitCamera('iso', false);
            }
          }
        }
        // Load 3D sliced toolpaths if available
        if (a3.has_gcode && a3.slice_url) {
          const sRes = await fetch(a3.slice_url, { cache: 'no-store' });
          if (isStale()) return;
          if (sRes.ok) {
            const sBuf = await sRes.arrayBuffer();
            if (isStale()) return;
            syncDash3DBed(view);
            view.loadSlice3D(sBuf);
            loaded3dHasSlice = true;
          }
        }
        if (isStale()) return;
        loaded3dSig = targetSig;
        view.fitCamera('iso', false);
      } catch (e) {
        if (!isStale()) toast(`3D preview load error: ${e.message}`, 3000);
      } finally {
        if (reqSeq === openSeq && reqPid === printerId) {
          loading3d = false;
        }
      }
    }

    if (view && !isStale()) {
      syncDash3DBed(view);
      const mode = (heroMode === '3d_sliced' && loaded3dHasSlice) ? 'sliced' : 'model';
      view.setView3DMode(mode);
      if (mode === 'sliced') sync3DToLiveProgress();
      view.resize();
      renderHeroOverlay();
    }
  }

  function renderHeroOverlay() {
    const spin = $('db-3d-loading');
    if (spin) spin.classList.toggle('hidden', !loading3d);
    const bar = $('db-3d-controls');
    if (bar) bar.classList.toggle('hidden', heroMode !== '3d_sliced' || !loaded3dHasSlice);
    update3DOverlayReadout();
  }

  // ==================== DOUBLE-BUFFERED ZERO-FLICKER CAMERA STREAM ====================

  function ensureCamCanvas() {
    if (!camCanvasEl) {
      camCanvasEl = document.createElement('canvas');
      camCanvasEl.id = 'db-cam-img';
      camCanvasEl.setAttribute('aria-label', 'Printer camera');
    }
    return camCanvasEl;
  }

  function ensureNativeFullscreenVideo() {
    const canvas = ensureCamCanvas();
    if (!canvas || typeof canvas.captureStream !== 'function' || canvas.width < 2 || canvas.height < 2) {
      return null;
    }
    if (!camVideoEl) {
      const v = document.createElement('video');
      v.className = 'db-cam-native-vid';
      v.muted = true;
      v.playsInline = true;
      v.autoplay = true;
      v.controls = false;
      v.setAttribute('playsinline', '');
      v.setAttribute('webkit-playsinline', '');
      v.setAttribute('muted', '');
      v.addEventListener('webkitendfullscreen', () => {
        camFullscreen = false;
        disposeNativeFullscreenVideo();
      });
      const onFsChange = () => {
        const isFs = (document.fullscreenElement === v || document.webkitFullscreenElement === v);
        v.controls = isFs;
        if (!isFs) disposeNativeFullscreenVideo();
      };
      v.addEventListener('fullscreenchange', onFsChange);
      v.addEventListener('webkitfullscreenchange', onFsChange);
      document.body.appendChild(v);
      camVideoEl = v;
    }
    if (!camCaptureStream) {
      try {
        camCaptureStream = canvas.captureStream(10);
        camVideoEl.srcObject = camCaptureStream;
        camVideoEl.play().catch(() => {});
      } catch (_) {
        camCaptureStream = null;
      }
    }
    return camVideoEl;
  }

  function disposeNativeFullscreenVideo() {
    if (camCaptureStream) {
      try { camCaptureStream.getTracks().forEach((t) => t.stop()); } catch (_) {}
      camCaptureStream = null;
    }
    if (camVideoEl) {
      try {
        camVideoEl.pause();
        camVideoEl.srcObject = null;
        camVideoEl.remove();
      } catch (_) {}
      camVideoEl = null;
    }
  }

  function stopCameraStream({ clearCanvas = false } = {}) {
    if (camRetryTimer) { clearTimeout(camRetryTimer); camRetryTimer = null; }
    if (camAbort) {
      try { camAbort.abort(); } catch (_) {}
      camAbort = null;
    }
    camStreamUrlActive = null;
    disposeNativeFullscreenVideo();
    if (clearCanvas) {
      if (camCanvasEl) {
        const ctx = camCanvasEl.getContext('2d');
        if (ctx) ctx.clearRect(0, 0, camCanvasEl.width, camCanvasEl.height);
      }
      camLoaded = false;
      camLastStamp = null;
    }
  }

  async function paintJpegBlob(blob, signal = null) {
    if (!isOpen || heroMode !== 'camera' || signal?.aborted) return false;
    const canvas = ensureCamCanvas();
    let drawn = false;
    if (typeof createImageBitmap === 'function') {
      try {
        const bmp = await createImageBitmap(blob);
        if (!isOpen || heroMode !== 'camera' || signal?.aborted) {
          bmp.close();
          return false;
        }
        if (canvas.width !== bmp.width || canvas.height !== bmp.height) {
          canvas.width = bmp.width;
          canvas.height = bmp.height;
        }
        const ctx = canvas.getContext('2d');
        if (ctx) {
          ctx.drawImage(bmp, 0, 0);
          drawn = true;
        }
        bmp.close();
      } catch (_) {
        drawn = false;
      }
    }
    if (!drawn && !signal?.aborted) {
      const objUrl = URL.createObjectURL(blob);
      try {
        const img = new Image();
        img.src = objUrl;
        await img.decode();
        if (!isOpen || heroMode !== 'camera' || signal?.aborted) return false;
        if (canvas.width !== img.naturalWidth || canvas.height !== img.naturalHeight) {
          canvas.width = img.naturalWidth;
          canvas.height = img.naturalHeight;
        }
        const ctx = canvas.getContext('2d');
        if (ctx) {
          ctx.drawImage(img, 0, 0);
          drawn = true;
        }
      } finally {
        URL.revokeObjectURL(objUrl);
      }
    }
    if (drawn) {
      if (!camLoaded) {
        camLoaded = true;
        canvas.classList.add('loaded');
      }
      if (camSwitching) {
        camSwitching = false;
        $('db-cam-switching')?.classList.add('hidden');
      }
      $('db-cam-loading')?.classList.add('hidden');
      $('db-cam-fallback')?.classList.add('hidden');
    }
    return drawn;
  }

  function selectedCameraEntry() {
    const cam = dash?.camera || {};
    const list = Array.isArray(cam.cameras) && cam.cameras.length ? cam.cameras : null;
    if (list) {
      const hit = list.find((c) => c.id === activeCamId);
      if (hit) return hit;
      activeCamId = list[0].id || 'liveview';
      return list[0];
    }
    return { id: 'liveview', label: 'Chamber', snapshot_url: cam.snapshot_url, stream_url: cam.stream_url };
  }

  function startCameraStream(forceRestart = false) {
    const cam = dash?.camera;
    const st = dash?.status || {};
    const printerOff = !st.connected && st.plug_state === 'OFF';
    if (!isOpen || heroMode !== 'camera' || !cam?.available || printerOff || document.hidden) {
      stopCameraStream({ clearCanvas: printerOff });
      return;
    }
    const selCam = selectedCameraEntry();
    const baseUrl = selCam.snapshot_url || cam.snapshot_url;
    if (!baseUrl) return;
    if (!forceRestart && camAbort && camStreamUrlActive === baseUrl) return;

    stopCameraStream({ clearCanvas: false });
    if (forceRestart) {
      // Force repaint on resume (iOS WebKit may purge backgrounded canvas pixel memory)
      camLastStamp = null;
      if (!camLoaded) {
        $('db-cam-fallback')?.classList.add('hidden');
        $('db-cam-loading')?.classList.remove('hidden');
      }
    }
    const ac = new AbortController();
    camAbort = ac;
    camStreamUrlActive = baseUrl;

    // Sequential double-buffered JPEG snapshot loop:
    // - 100% compatible with iOS Safari WebKit (unlike fetch() on multipart/x-mixed-replace, which WebKit rejects!)
    // - Zero progressive black-bottom scanline flashes over 5G (every frame downloads & decodes completely offscreen before painting!)
    // - Natural backpressure (never queues overlapping fetches on slow cellular) + timestamp dedupe!
    (async () => {
      let consecutiveErrs = 0;
      while (!ac.signal.aborted && isOpen && heroMode === 'camera' && !document.hidden) {
        const t0 = performance.now();
        try {
          const url = `${baseUrl}${baseUrl.includes('?') ? '&' : '?'}t=${Date.now()}`;
          const resp = await fetch(url, { signal: ac.signal, cache: 'no-store' });
          if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
          const stamp = resp.headers.get('X-Camera-Timestamp') || '';
          const blob = await resp.blob();
          if (ac.signal.aborted) break;
          if (blob.size > 512 && (!stamp || stamp !== camLastStamp || !camLoaded)) {
            const ok = await paintJpegBlob(blob, ac.signal);
            if (ok && stamp && !ac.signal.aborted) camLastStamp = stamp;
          }
          consecutiveErrs = 0;
        } catch (_) {
          if (ac.signal.aborted) break;
          consecutiveErrs += 1;
          if (consecutiveErrs >= 3 && !camLoaded) {
            $('db-cam-loading')?.classList.add('hidden');
            $('db-cam-fallback')?.classList.remove('hidden');
          }
        }
        if (ac.signal.aborted) break;
        const elapsed = performance.now() - t0;
        const delayMs = consecutiveErrs > 0 ? Math.min(2500, 600 * consecutiveErrs) : Math.max(180, 650 - elapsed);
        await new Promise((resolve) => {
          let settled = false;
          const finish = () => {
            if (settled) return;
            settled = true;
            if (camRetryTimer) { clearTimeout(camRetryTimer); camRetryTimer = null; }
            ac.signal.removeEventListener('abort', finish);
            resolve();
          };
          if (ac.signal.aborted) { finish(); return; }
          ac.signal.addEventListener('abort', finish, { once: true });
          camRetryTimer = setTimeout(finish, delayMs);
        });
      }
      if (camAbort === ac) {
        camAbort = null;
        camStreamUrlActive = null;
      }
    })();
  }

  // ==================== DATA POLLING & LIFECYCLE ====================

  function stopPowerMonitor() {
    if (powerMonitorTimer) { clearInterval(powerMonitorTimer); powerMonitorTimer = null; }
  }

  function settlePowerTransitionIfReady(st) {
    if (!powerTransition || !st) return;
    const elapsed = Date.now() - powerTransition.startedAt;
    if (powerTransition.target === 'off') {
      if (st.plug_state === 'OFF' && !st.connected) {
        powerTransition = null;
        stopPowerMonitor();
        stopCameraStream({ clearCanvas: true });
        toast('Printer powered off', 2200);
      } else if (elapsed > 20000) {
        powerTransition = null;
        stopPowerMonitor();
      }
    } else if (powerTransition.target === 'on') {
      if (st.connected) {
        powerTransition = null;
        stopPowerMonitor();
        toast('Printer online', 2200);
      } else if (elapsed > 90000) {
        powerTransition = null;
        stopPowerMonitor();
      }
    }
  }

  function startPowerMonitor(target) {
    stopPowerMonitor();
    powerTransition = { target, startedAt: Date.now() };
    const intervalMs = target === 'off' ? 750 : 1500;
    powerMonitorTimer = setInterval(() => {
      if (!isOpen || !powerTransition) {
        stopPowerMonitor();
        return;
      }
      refreshDashboard({ silent: true });
    }, intervalMs);
  }

  async function refreshDashboard({ silent = false } = {}) {
    const reqPid = printerId;
    if (!reqPid) return;
    const reqSeq = openSeq;
    const myReqSeq = ++pollReqSeq;
    try {
      const data = await apiGet(`/api/printers/${encodeURIComponent(reqPid)}/dashboard`);
      if (!isOpen || reqPid !== printerId || reqSeq !== openSeq || myReqSeq < lastAppliedPollSeq) return;
      lastAppliedPollSeq = myReqSeq;
      dash = data;
      settlePowerTransitionIfReady(data?.status);
      onStatusChange?.(data?.status);
      // Avoid clobbering active search/profile focus while the shared AMS slot editor subsheet is open
      if (!amsEditState) render();
      if (dashView) syncDash3DBed(dashView);
      if (heroMode !== 'camera') {
        ensureActive3DLoaded();
        if (heroMode === '3d_sliced' && loaded3dHasSlice) sync3DToLiveProgress();
      }
    } catch (e) {
      if (reqPid !== printerId || reqSeq !== openSeq || myReqSeq < lastAppliedPollSeq) return;
      if (!silent) toast(`Dashboard error: ${e.message}`, 3000);
    }
  }

  function startPolling() {
    stopPolling();
    pollTimer = setInterval(() => {
      if (!isOpen || document.hidden) return;
      refreshDashboard({ silent: true });
    }, 3000);
  }

  // Reconnect double-buffered MJPEG camera cleanly when returning from iOS background / app switch
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      if (isOpen) stopCameraStream({ clearCanvas: false });
    } else if (isOpen) {
      if (heroMode === 'camera') startCameraStream(true);
      refreshDashboard({ silent: true });
    }
  });

  function stopPolling() {
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
    stopPowerMonitor();
    stopCameraStream({ clearCanvas: false });
  }

  function emitNavState() {
    if (!isOpen) return;
    onNavStateChange?.({
      surface: 'dashboard',
      printerId: printerId || '',
      heroMode,
      maintOpen: Boolean(maintOpen),
    });
  }

  async function open(prId = null, { heroMode: initHero = 'camera', maintOpen: initMaint = false } = {}) {
    const nextPid = prId || printerId || '';
    if (!nextPid) {
      printerId = '';
      dash = { printers: [] };
      isOpen = true;
      renderedTopoKey = null;
      render();
      openSheet(root(), scrim());
      refreshDesktopCaps();
      emitNavState();
      return;
    }
    const switchingPrinter = Boolean(nextPid !== printerId);
    if (switchingPrinter) {
      dash = null;
      activeCamId = 'liveview';
      followLive = true;
      manualLayerIdx = null;
      if (dashView) {
        try { dashView.dispose?.(); } catch (_) {}
        dashView = null;
      }
      loaded3dSig = null;
      loaded3dHasSlice = false;
      loaded3dHasMesh = false;
      loading3d = false;
      ctrlSeq += 1;
      busyAction = null;
    }
    printerId = nextPid;
    openSeq += 1;
    lastAppliedPollSeq = pollReqSeq;
    const thisSeq = openSeq;
    isOpen = true;
    confirmAction = null;
    maintOpen = Boolean(initMaint);
    openTempOpt = null;
    animateTempOpt = null;
    openDryUnitId = null;
    amsSelectUnitKey = null;
    amsBatchSelected = new Set();
    manualPullSlots = null;
    camSwitching = false;
    amsEditState = null;
    amsProfReqSeq += 1;
    amsProfilesLoading = false;
    loading3d = false;
    stopCameraStream({ clearCanvas: true });
    powerTransition = null;
    stopPowerMonitor();
    openDashOpt = null;
    animateDashOpt = null;
    heroMode = (initHero === '3d_sliced' || initHero === '3d_model') ? initHero : 'camera';
    renderedTopoKey = null;
    render();
    openSheet(root(), scrim());
    refreshDesktopCaps();
    emitNavState();
    await refreshDashboard();
    if (!isOpen || thisSeq !== openSeq) return;
    if (heroMode !== 'camera') {
      const a3 = dash?.active_3d;
      if ((heroMode === '3d_sliced' && a3?.has_gcode) || (heroMode === '3d_model' && a3?.has_mesh)) {
        ensureActive3DLoaded();
      } else {
        heroMode = 'camera';
        render();
        emitNavState();
      }
    }
    if (heroMode === 'camera' && !camAbort) startCameraStream(false);
    startPolling();
  }

  function exitCamFullscreen() {
    if (!camFullscreen) return;
    camFullscreen = false;
    camFsChromeHidden = false;
    if (document.fullscreenElement) {
      document.exitFullscreen?.().catch(() => {});
    }
    render();
  }

  function enterCamFullscreen() {
    if (!dash?.camera?.available) return;
    const camAngles = Array.isArray(dash?.camera?.cameras) ? dash.camera.cameras : [];
    const host = root();
    const hasNativeDivFullscreen = Boolean(
      host && typeof host.requestFullscreen === 'function' && document.fullscreenEnabled !== false
    );
    // Multi-camera printers use the angle-switcher overlay ONLY when true Element fullscreen
    // is supported (desktop / Android). On iOS Safari (where div.requestFullscreen is unsupported),
    // fall through to native AVPlayerViewController (webkitEnterFullscreen) for all printers!
    if (camAngles.length > 1 && hasNativeDivFullscreen) {
      camFullscreen = true;
      camFsChromeHidden = false;
      render();
      host.requestFullscreen().catch(() => {});
      return;
    }
    const vid = ensureNativeFullscreenVideo();
    // 1. iOS Safari native AVPlayerViewController fullscreen (hides Safari chrome, adds pinch-to-zoom, swipe-dismiss & PiP!)
    if (vid && typeof vid.webkitEnterFullscreen === 'function') {
      const tryWebkitFs = () => {
        try {
          vid.webkitEnterFullscreen();
          return true;
        } catch (_) {
          return false;
        }
      };
      try { vid.play().catch(() => {}); } catch (_) {}
      if (vid.readyState >= 1) {
        if (tryWebkitFs()) return;
      } else {
        // iOS Safari throws InvalidStateError if webkitEnterFullscreen() runs before HAVE_METADATA (readyState >= 1)
        let entered = false;
        const fsSeq = openSeq;
        const onMeta = () => {
          if (entered) return;
          entered = true;
          vid.removeEventListener('loadedmetadata', onMeta);
          if (!isOpen || fsSeq !== openSeq) return;
          if (!tryWebkitFs()) {
            camFullscreen = true;
            camFsChromeHidden = false;
            render();
          }
        };
        vid.addEventListener('loadedmetadata', onMeta, { once: true });
        setTimeout(() => {
          if (entered) return;
          vid.removeEventListener('loadedmetadata', onMeta);
          if (!isOpen || fsSeq !== openSeq) return;
          if (vid.readyState >= 1) {
            onMeta();
            return;
          }
          entered = true;
          camFullscreen = true;
          camFsChromeHidden = false;
          render();
        }, 400);
        return;
      }
    }
    // 2. Desktop / Android standard Fullscreen API directly on the live <video> element (zero browser chrome)
    if (vid && typeof vid.requestFullscreen === 'function') {
      try {
        vid.play().catch(() => {});
        vid.requestFullscreen().catch(() => {
          camFullscreen = true;
          camFsChromeHidden = false;
          render();
        });
        return;
      } catch (_) {}
    }
    if (vid && typeof vid.webkitRequestFullscreen === 'function') {
      try {
        vid.play().catch(() => {});
        vid.webkitRequestFullscreen();
        return;
      } catch (_) {}
    }
    // 3. Fallback custom overlay if native fullscreen APIs are unavailable
    camFullscreen = true;
    camFsChromeHidden = false;
    render();
    if (host && host.requestFullscreen) {
      host.requestFullscreen().catch(() => {});
    }
  }

  function close() {
    isOpen = false;
    renderedTopoKey = null;
    camFullscreen = false;
    camFsChromeHidden = false;
    if (document.fullscreenElement) {
      document.exitFullscreen?.().catch(() => {});
    }
    stopPolling();
    stopCameraStream({ clearCanvas: true });
    if (dashView) {
      try { dashView.dispose?.(); } catch (_) {}
      dashView = null;
      loaded3dSig = null;
      loaded3dHasSlice = false;
      loaded3dHasMesh = false;
    }
    closeSheet(root(), scrim());
    onClose?.();
  }

  // ==================== ACTIONS ====================

  async function loadAmsEditorProfiles(editRef, reqMat) {
    const reqSeq = openSeq;
    const reqPid = printerId;
    const reqModel = dash?.printer?.model || null;
    const req = ++amsProfReqSeq;
    amsProfilesLoading = true;
    render();
    try {
      const loaded = await loadFilamentProfiles(reqMat, { printerId: reqPid, printerModel: reqModel });
      if (
        !isOpen
        || reqSeq !== openSeq
        || reqPid !== printerId
        || req !== amsProfReqSeq
        || amsEditState !== editRef
        || editRef.material !== reqMat
      ) {
        return;
      }
      amsProfiles = loaded;
      amsProfilesRev += 1;
    } catch (err) {
      if (reqSeq === openSeq && reqPid === printerId && req === amsProfReqSeq && amsEditState === editRef) {
        toast(`Failed loading profiles: ${err.message}`, 2800);
      }
    } finally {
      if (
        reqSeq === openSeq
        && reqPid === printerId
        && req === amsProfReqSeq
        && amsEditState === editRef
        && editRef.material === reqMat
      ) {
        amsProfilesLoading = false;
        render();
      }
    }
  }

  async function runControl(action, payload = {}, label = '') {
    if (busyAction) return;
    const reqSeq = openSeq;
    const reqPid = printerId;
    const myCtrlSeq = ++ctrlSeq;
    busyAction = action;
    confirmAction = null;
    if (action === 'plug') {
      startPowerMonitor(payload.on ? 'on' : 'off');
    }
    render();
    try {
      const res = await apiPost(`/api/printers/${encodeURIComponent(reqPid)}/control`, { action, ...payload });
      if (!isOpen || reqSeq !== openSeq || reqPid !== printerId) return;
      if (label) toast(label, 2200);
      if (dash && res?.status) {
        lastAppliedPollSeq = ++pollReqSeq;
        dash.status = res.status;
        settlePowerTransitionIfReady(res.status);
        onStatusChange?.(res.status);
        render();
      }
      await refreshDashboard({ silent: true });
    } catch (e) {
      if (reqSeq !== openSeq || reqPid !== printerId) return;
      if (action === 'plug') {
        powerTransition = null;
        stopPowerMonitor();
      }
      toast(`${action} failed: ${e.message}`, 3500);
    } finally {
      if (myCtrlSeq === ctrlSeq && reqPid === printerId) {
        busyAction = null;
        if (isOpen) render();
      }
    }
  }

  async function updateAutoPower(patch, msg = '') {
    const reqSeq = openSeq;
    const reqPid = printerId;
    try {
      const r = await apiPost(`/api/printers/${encodeURIComponent(reqPid)}/auto-power`, patch);
      if (typeof window !== 'undefined' && typeof CustomEvent === 'function') {
        window.dispatchEvent(new CustomEvent('bambuild:printer-config-changed', {
          detail: { printerId: reqPid, kind: 'auto_power', auto_power: r.auto_power || null },
        }));
      }
      if (!isOpen || reqSeq !== openSeq || reqPid !== printerId) return;
      if (dash && r.auto_power) dash.auto_power = r.auto_power;
      if (msg) toast(msg, 2200);
      render();
    } catch (e) {
      if (reqSeq !== openSeq || reqPid !== printerId) return;
      toast(`Auto power-off error: ${e.message}`, 3500);
    }
  }

  async function updateVideoMode(mode) {
    const reqSeq = openSeq;
    const reqPid = printerId;
    try {
      const r = await apiPost(`/api/printers/${encodeURIComponent(reqPid)}/video/config`, { mode });
      if (typeof window !== 'undefined' && typeof CustomEvent === 'function') {
        window.dispatchEvent(new CustomEvent('bambuild:printer-config-changed', {
          detail: { printerId: reqPid, kind: 'video', video: r.video || { mode } },
        }));
      }
      if (!isOpen || reqSeq !== openSeq || reqPid !== printerId) return;
      if (dash && r.video) dash.video = r.video;
      const labels = { hifps: 'Recording all prints', hifps_fail: 'Recording failures only', off: 'Video recording off' };
      toast(labels[mode] || mode, 2000);
      render();
    } catch (e) {
      if (reqSeq !== openSeq || reqPid !== printerId) return;
      toast(`Video config error: ${e.message}`, 3500);
    }
  }

  // ==================== RENDERING ====================

  function buildHeroHtml() {
    const st = dash?.status || {};
    const a3 = dash?.active_3d || {};
    const cam = dash?.camera || {};
    const vid = dash?.video || {};
    const temps = st?.temperatures || {};
    const active = isPrintingState(st);
    const has3DSliced = Boolean(active && a3.available && a3.has_gcode);
    const has3DModel = Boolean(active && a3.available && a3.has_mesh);
    if (!active && heroMode !== 'camera') heroMode = 'camera';
    const printerOff = !st.connected && st.plug_state === 'OFF';
    const camConnecting = Boolean(cam.available && !camLoaded && !printerOff);
    const ribbonParts = formatTempRibbonParts(temps, st?.sidecar_sensors, { connected: Boolean(st?.connected) });

    return `
      <div class="db-hero">
        <div class="db-hero-top">
          <div class="db-hero-tabs" role="tablist">
            <button class="db-htab ${heroMode === 'camera' ? 'active' : ''}" data-hero="camera">Camera</button>
            ${active ? `
              <button class="db-htab ${heroMode === '3d_sliced' ? 'active' : ''}" data-hero="3d_sliced" ${has3DSliced ? '' : 'disabled'}>3D Sliced</button>
              <button class="db-htab ${heroMode === '3d_model' ? 'active' : ''}" data-hero="3d_model" ${has3DModel ? '' : 'disabled'}>3D Model</button>
            ` : ''}
          </div>
          ${vid.recording ? '<div class="db-hero-actions"><span class="db-rec-pill"><span class="db-rec-dot"></span>REC</span></div>' : ''}
        </div>

        <div class="db-hero-stage">
          <div class="db-cam-wrap ${heroMode === 'camera' ? '' : 'hidden'}">
            ${cam.available && !camFullscreen && !printerOff
              ? `<div id="db-cam-slot" class="db-cam-img ${camLoaded ? 'loaded' : ''}"></div>`
              : (printerOff
                ? '<div class="db-cam-empty">Printer powered off</div>'
                : (!cam.available ? '<div class="db-cam-empty">Camera unavailable</div>' : ''))}
            ${cam.available && !printerOff ? `
              <div id="db-cam-loading" class="db-cam-loading ${camConnecting ? '' : 'hidden'}">
                <div class="db-cam-shimmer"></div>
                <div class="db-cam-load-badge">
                  <span class="pd-mini-spin white"></span>
                  <span>Connecting to camera…</span>
                </div>
              </div>
              <div id="db-cam-switching" class="db-cam-switching ${camSwitching && camLoaded ? '' : 'hidden'}">
                <span class="pd-mini-spin white"></span>
                <span>Switching to ${esc(selectedCameraEntry().label || activeCamId)}…</span>
              </div>
            ` : ''}
            <div id="db-cam-fallback" class="db-cam-empty hidden">Waiting for camera frame…</div>
            ${cam.available && !printerOff && Array.isArray(cam.cameras) && cam.cameras.length > 1 ? `
              <div class="db-cam-angles" role="tablist" aria-label="Camera angle">
                ${cam.cameras.map((c) => `
                  <button type="button" class="db-cam-ang-btn ${selectedCameraEntry().id === c.id ? 'active' : ''}" data-cam-angle="${esc(c.id)}">${esc(c.label || c.id)}</button>
                `).join('')}
              </div>
            ` : ''}
            ${cam.available && !printerOff ? `
              <button class="db-cam-fs-btn" data-act="cam-fullscreen" data-cam-fs="1" title="Fullscreen video" aria-label="Fullscreen video">
                <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7"/></svg>
              </button>
            ` : ''}
          </div>

          <div class="db-3d-wrap ${heroMode !== 'camera' ? '' : 'hidden'}">
            <div id="db-3d-host" class="db-3d-host"></div>
            <div id="db-3d-loading" class="db-3d-loading ${loading3d ? '' : 'hidden'}">
              <span class="pd-mini-spin white"></span><span>Loading 3D view…</span>
            </div>
            <div class="db-3d-badges">
              <span id="db-3d-layer-badge" class="db-3d-badge">3D Preview</span>
              <button id="db-3d-follow-btn" class="db-3d-pill ${followLive ? 'active' : ''} ${isPrintingState(st) && heroMode === '3d_sliced' ? '' : 'hidden'}" data-act="toggle-follow">
                ${followLive ? '● Live' : 'Sync'}
              </button>
            </div>
            ${heroMode === '3d_sliced' ? `
              <div class="db-3d-presets">
                <button class="db-3d-chip ${sliceColorMode === 'filament' ? 'active' : ''}" data-act="toggle-slice-color">
                  ${sliceColorMode === 'filament' ? 'Filament' : 'Feature'}
                </button>
              </div>
            ` : ''}
            <div id="db-3d-controls" class="db-3d-slider-bar ${heroMode === '3d_sliced' && loaded3dHasSlice ? '' : 'hidden'}">
              <input id="db-3d-layer-slider" class="db-3d-slider" type="range" min="0" max="1" value="0" aria-label="Inspect layer" />
            </div>
          </div>
        </div>

        ${desktopCaps && desktopCaps.ffmpeg_installed === false ? `
          <div class="db-ff-banner" role="status">
            <div class="db-ff-banner-head">
              <strong>ffmpeg required for live camera &amp; recording</strong>
              ${desktopCaps.can_install_ffmpeg ? `
                <button type="button" class="pd-add-pr-btn primary" data-act="install-ffmpeg" ${ffmpegInstalling ? 'disabled' : ''}>
                  ${ffmpegInstalling ? 'Installing ffmpeg…' : 'Install ffmpeg'}
                </button>
              ` : ''}
            </div>
            <div>Install <code>ffmpeg</code> to enable RTSPS live camera streaming and automatic print video recording.</div>
            ${!desktopCaps.can_install_ffmpeg && desktopCaps.manual_hint ? `
              <div class="db-ff-cmd-row">
                <code class="mono">${esc(desktopCaps.manual_hint)}</code>
                <button type="button" class="pd-edit-btn" data-act="copy-ffmpeg-hint">Copy</button>
              </div>
            ` : ''}
            ${ffmpegInstallErr ? `<div class="db-ff-err">${esc(ffmpegInstallErr)}</div>` : ''}
          </div>
        ` : ''}

        ${st.connected ? `
          <button type="button" class="db-temp-ribbon" data-act="open-temps" title="Open temperature controls">
            <span class="db-temp-ribbon-items" data-db-live="temp-ribbon">
              ${ribbonParts.map((p) => `<span class="db-tr-item ${p.heating ? 'heating' : ''}"><span class="db-tr-lbl">${esc(p.label)}</span> <strong>${esc(p.value)}</strong></span>`).join('<span class="db-tr-sep">·</span>')}
            </span>
            <span class="db-tr-cta">Temps ▾</span>
          </button>
        ` : (ribbonParts.length ? `
          <div class="db-temp-ribbon static">
            <span class="db-temp-ribbon-items" data-db-live="temp-ribbon">
              ${ribbonParts.map((p) => `<span class="db-tr-item ${p.heating ? 'heating' : ''}"><span class="db-tr-lbl">${esc(p.label)}</span> <strong>${esc(p.value)}</strong></span>`).join('<span class="db-tr-sep">·</span>')}
            </span>
          </div>
        ` : '')}
      </div>
    `;
  }

  function render() {
    const el = root();
    if (!el || !isOpen) return;

    if (!printerId || (dash && Array.isArray(dash.printers) && dash.printers.length === 0)) {
      const emptyTopo = 'empty-printers';
      if (renderedTopoKey !== emptyTopo) {
        renderedTopoKey = emptyTopo;
        el.innerHTML = `
          <div class="db-shell">
            <header class="db-header">
              <div class="db-head-left">
                <div class="db-head-titles">
                  <div class="db-head-name">Printer Dashboard</div>
                  <div class="db-head-sub">No printers connected</div>
                </div>
              </div>
              <div class="db-head-right">
                <button class="db-close-btn" data-act="close" aria-label="Close Dashboard">✕</button>
              </div>
            </header>
            <div class="db-scroll">
              <div class="pd-onboard-card">
                <div class="pd-onboard-title">Connect Your First Printer</div>
                <p class="pd-onboard-copy">Sign in to Bambu Cloud to sync your bound printers automatically, or add a printer directly on your local network.</p>
                <div class="pd-onboard-acts">
                  <button type="button" class="pd-add-pr-btn primary" data-act="onboard-cloud">Sign in to Bambu Cloud</button>
                  <button type="button" class="pd-edit-btn" data-act="onboard-lan">+ Add LAN Printer</button>
                </div>
              </div>
            </div>
          </div>
        `;
        wireEvents();
      }
      return;
    }

    const pr = dash?.printer || { id: printerId, name: 'Printer', model: 'P1S' };
    const st = dash?.status || null;
    const sm = statusMeta(st);
    const active = isPrintingState(st);
    const paused = st && ['PAUSE', 'PAUSED'].includes(String(st.state || '').toUpperCase());
    const pct = (st && st.connected && Number.isFinite(Number(st.progress))) ? Math.max(0, Math.min(100, Math.round(Number(st.progress)))) : 0;
    const taskName = st?.subtask_name || dash?.active_3d?.name || dash?.job?.plate_name || 'No active print';
    const layerStr = (st?.total_layers > 0) ? `${st.layer_num || 0} / ${st.total_layers}` : '—';
    const remStr = (active && st?.remaining_min != null) ? fmtMinutes(st.remaining_min) : '—';
    const etaStr = (active && st?.remaining_min != null) ? fmtEtaClock(st.remaining_min) : '—';
    const temps = st?.temperatures || {};
    const fans = st?.fans || {};
    const hms = st?.hms_errors || [];
    const hasErr = hms.length > 0 || Number(st?.print_error || 0) !== 0;
    const ap = dash?.auto_power || {};
    const vid = dash?.video || {};
    const clips = dash?.clips || [];
    const amsUnitsList = st?.ams_units || [];
    const rawTrays = st?.trays || [];
    const extTray = st?.ext_tray || null;
    // Deduplicate EXT slot: prefer live printer vt_tray when connected
    const trays = extTray
      ? [...rawTrays.filter((t) => String(t.slot || '').toUpperCase() !== 'EXT'), extTray]
      : rawTrays;
    const speeds = dash?.speed_levels || [
      { level: 1, label: 'Silent', pct: 50 },
      { level: 2, label: 'Standard', pct: 100 },
      { level: 3, label: 'Sport', pct: 124 },
      { level: 4, label: 'Ludicrous', pct: 166 },
    ];
    const dryPresets = dash?.drying_presets || [
      { id: 'pla', label: 'PLA', temp_c: 50, duration_h: 8 },
      { id: 'tpu', label: 'TPU', temp_c: 55, duration_h: 8 },
      { id: 'petg', label: 'PETG', temp_c: 65, duration_h: 8 },
      { id: 'abs', label: 'ABS / ASA', temp_c: 75, duration_h: 8 },
      { id: 'pa', label: 'PA / PC', temp_c: 80, duration_h: 12 },
    ];
    const multiPrinter = (dash?.printers || []).length > 1;
    const hasNozzleR = temps.nozzle_right != null;
    const chamberControllable = Boolean(
      pr.capabilities?.chamber_heater && Number(pr.capabilities?.chamber_temp_max_c || pr.capabilities?.max_chamber_temp_c || 0) > 0
    );
    const camAngles = Array.isArray(dash?.camera?.cameras) ? dash.camera.cameras : [];
    const trayGroups = groupAmsTraysByUnit(trays);
    const hasRackUnit = amsUnitsList.some((u) => u.is_rack) || trayGroups.some((g) => g.key === 'RACK');
    const hasActivePrint = Boolean(active || st?.state === 'FINISH' || st?.state === 'FAILED');
    const canControlPlug = Boolean(pr.has_smart_plug || st?.plug_state);
    const hasPowerReading = st?.plug_power_w != null && Number.isFinite(Number(st.plug_power_w));
    const plugAvailable = Boolean(canControlPlug || hasPowerReading);
    const plugBtnMode = !canControlPlug
      ? (hasPowerReading ? 'meter' : 'none')
      : (powerTransition ? `tr_${powerTransition.target}` : (st?.plug_state === 'ON' ? 'on' : 'off'));
    const printerOff = Boolean(!st?.connected && st?.plug_state === 'OFF');
    // Close any open AMS editor or batch rack selection immediately if a print starts while open
    if (active && amsEditState) {
      amsEditState = null;
    }
    if (active && amsSelectUnitKey) {
      amsSelectUnitKey = null;
      amsBatchSelected.clear();
    }
    const renderTopoKey = computeDashboardTopoKey({
      dash,
      printerId,
      pr,
      st,
      active,
      paused,
      multiPrinter,
      hasActivePrint,
      heroMode,
      camFullscreen,
      camSwitching,
      printerOff,
      camAngles,
      selectedCamId: selectedCameraEntry().id || '',
      sliceColorMode,
      hasNozzleR,
      chamberControllable,
      maintOpen,
      openTempOpt,
      animateTempOpt,
      jogStepMm,
      busyAction,
      trays,
      amsUnitsList,
      amsSelectUnitKey,
      amsBatchSelected,
      manualPullSlots,
      openDryUnitId,
      dryDraft: getDryDraft(),
      openDashOpt,
      animateDashOpt,
      autoPowerExpanded,
      ap,
      vid,
      plugAvailable,
      plugBtnMode,
      clips,
      amsEditState,
      amsProfilesLoading,
      amsProfiles,
      amsProfilesRev,
      confirmAction,
      hasErr,
      hms,
      temps,
      sidecarKey: `${(st?.sidecar_sensors || []).map((s) => `${s.id}:${s.placement || 'tile'}:${s.bind || ''}:${s.label}:${s.entity_id}`).join(',')}|${!st?.connected && formatTempRibbonParts(temps, st?.sidecar_sensors, { connected: false }).length ? '1' : '0'}`,
      ffmpegBannerKey: `${desktopCaps ? (desktopCaps.ffmpeg_installed ? '1' : '0') : 'u'}:${desktopCaps?.can_install_ffmpeg ? '1' : '0'}:${ffmpegInstalling ? '1' : '0'}:${ffmpegInstallErr || ''}`,
    });

    const renderWifiMeterHtml = (wifiSignal) => {
      if (!wifiSignal) return '';
      const m = String(wifiSignal).match(/-?\d+/);
      const dbm = m ? parseInt(m[0], 10) : null;
      const level = dbm == null ? 2 : (dbm >= -60 ? 3 : (dbm >= -75 ? 2 : 1));
      const cls = level === 1 ? 'db-wifi weak' : 'db-wifi';
      const qual = level === 3 ? 'Strong' : (level === 2 ? 'Fair' : 'Weak');
      const tip = `Wi-Fi: ${String(wifiSignal).trim()} (${qual})`;
      return `<span class="${cls}" title="${esc(tip)}" aria-label="${esc(tip)}">` +
        `<svg width="13" height="11" viewBox="0 0 16 14" aria-hidden="true">` +
        `<path d="M2.6 6.1a7.6 7.6 0 0 1 10.8 0" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" opacity="${level >= 3 ? '1' : '0.26'}"/>` +
        `<path d="M5.0 8.5a4.2 4.2 0 0 1 6.0 0" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" opacity="${level >= 2 ? '1' : '0.26'}"/>` +
        `<circle cx="8" cy="11.5" r="1.4" fill="currentColor" opacity="${level >= 1 ? '1' : '0.26'}"/>` +
        `</svg></span>`;
    };

    const plugSubText = !canControlPlug
      ? (hasPowerReading ? `${Math.round(Number(st.plug_power_w))} W` : '')
      : `${powerTransition
        ? (powerTransition.target === 'off'
          ? 'Powering off…'
          : (st?.plug_state === 'ON' && !st?.connected ? 'Plug ON · Booting printer…' : 'Powering on…'))
        : (st?.plug_state ? `Plug ${st.plug_state}` : 'Plug status unknown')}${!powerTransition && hasPowerReading ? ` · ${Math.round(Number(st.plug_power_w))} W` : ''}`;

    const formatTrayMeta = (tr) => {
      const isAct = Boolean(st?.active_slot && String(st.active_slot).toUpperCase() === String(tr.slot).toUpperCase());
      const rem = (tr.remain_pct != null && tr.remain_pct >= 0) ? Math.round(tr.remain_pct) : null;
      const isExt = String(tr.slot || '').toUpperCase() === 'EXT';
      const spoolTitle = amsSpoolLabel(tr, tr.material || 'PLA');
      const subParts = [tr.material || 'Unset'];
      if (isExt) subParts.push('External');
      else if (rem != null) subParts.push(`${rem}%`);
      else if (tr.remain_g != null) subParts.push(`~${tr.remain_g}g`);
      return { isAct, spoolTitle, subText: subParts.join(' · ') };
    };

    // Incremental 3s-poll fast path: when DOM skeleton topology is unchanged, patch live telemetry
    // in place so open popovers, scroll position, live camera canvas, and 3D WebGL view are untouched.
    if (renderedTopoKey === renderTopoKey && el.querySelector('.db-shell')) {
      const setText = (key, txt) => {
        const node = el.querySelector(`[data-db-live="${key}"]`);
        if (node && node.textContent !== txt) node.textContent = txt;
      };
      el.querySelectorAll('[data-db-live="status-dot"]').forEach((dot) => {
        const nextCls = `db-status-dot ${sm.cls}`;
        if (dot.className !== nextCls) dot.className = nextCls;
      });
      setText('head-state', sm.label);
      const wifiWrap = el.querySelector('[data-db-live="head-wifi"]');
      if (wifiWrap) {
        const nextWifiSig = String(st?.wifi_signal || '');
        if (wifiWrap.dataset.wifiSig !== nextWifiSig) {
          wifiWrap.dataset.wifiSig = nextWifiSig;
          wifiWrap.classList.toggle('hidden', !nextWifiSig);
          wifiWrap.innerHTML = nextWifiSig ? ` · ${renderWifiMeterHtml(nextWifiSig)}` : '';
        }
      }
      const progNameEl = el.querySelector('[data-db-live="prog-name"]');
      if (progNameEl) {
        if (progNameEl.textContent !== taskName) progNameEl.textContent = taskName;
        progNameEl.title = taskName;
      }
      setText('prog-stage-lbl', sm.label);
      const slotEl = el.querySelector('[data-db-live="prog-slot"]');
      if (slotEl) {
        const hasSlot = Boolean(active && st?.active_slot);
        slotEl.classList.toggle('hidden', !hasSlot);
        const slotTxt = hasSlot ? ` · Slot ${st.active_slot}` : '';
        if (slotEl.textContent !== slotTxt) slotEl.textContent = slotTxt;
      }
      const pctEl = el.querySelector('[data-db-live="prog-pct"]');
      if (pctEl) {
        const pctTxt = active || st?.state === 'FINISH' ? `${pct}%` : sm.label;
        if (pctEl.textContent !== pctTxt) pctEl.textContent = pctTxt;
        const nextPctCls = `db-prog-pct ${sm.cls}`;
        if (pctEl.className !== nextPctCls) pctEl.className = nextPctCls;
      }
      const fillEl = el.querySelector('[data-db-live="prog-fill"]');
      if (fillEl) {
        const nextW = `${active || st?.state === 'FINISH' ? pct : 0}%`;
        if (fillEl.style.width !== nextW) fillEl.style.width = nextW;
        const nextFillCls = `db-prog-fill ${sm.cls}`;
        if (fillEl.className !== nextFillCls) fillEl.className = nextFillCls;
      }
      setText('layer', layerStr);
      setText('remaining', remStr);
      setText('eta', etaStr);
      setText('fs-meta', `${pr.name}${active ? ` · ${pct}% · L${st?.layer_num || 0}/${st?.total_layers || '?'}` : ''}`);
      const lightBtn = el.querySelector('[data-db-live="light-btn"]');
      if (lightBtn) {
        lightBtn.classList.toggle('on', Boolean(st?.chamber_light));
        lightBtn.setAttribute('aria-pressed', String(Boolean(st?.chamber_light)));
        lightBtn.title = st?.chamber_light ? 'Chamber light on (tap to turn off)' : 'Chamber light off (tap to turn on)';
      }
      el.querySelectorAll('[data-db-live="speed-btn"]').forEach((btn) => {
        btn.classList.toggle('active', Number(st?.speed_level) === Number(btn.dataset.speed));
      });
      const ribbonEl = el.querySelector('[data-db-live="temp-ribbon"]');
      if (ribbonEl) {
        const nextRibbonHtml = formatTempRibbonParts(temps, st?.sidecar_sensors, { connected: Boolean(st?.connected) })
          .map((p) => `<span class="db-tr-item ${p.heating ? 'heating' : ''}"><span class="db-tr-lbl">${esc(p.label)}</span> <strong>${esc(p.value)}</strong></span>`)
          .join('<span class="db-tr-sep">·</span>');
        if (ribbonEl.innerHTML !== nextRibbonHtml) ribbonEl.innerHTML = nextRibbonHtml;
      }
      const liveScList = Array.isArray(st?.sidecar_sensors) ? st.sidecar_sensors : [];
      for (const lv of liveScList) {
        if (!lv || !lv.id) continue;
        const valStr = lv.display || '—';
        const tileVal = el.querySelector(`[data-db-live="sc-val-${CSS.escape(lv.id)}"]`);
        if (tileVal) {
          if (tileVal.textContent !== valStr) tileVal.textContent = valStr;
          const tileEl = tileVal.closest('.og-tile');
          if (tileEl) tileEl.classList.toggle('sensor-alert', Boolean(lv.alert));
        }
      }
      setText('temp-opt-nozzle', formatTempTileSummary(temps.nozzle, temps.nozzle_target));
      if (hasNozzleR) {
        setText('temp-opt-nozzle_right', formatTempTileSummary(temps.nozzle_right, temps.nozzle_right_target));
      }
      setText('temp-opt-bed', formatTempTileSummary(temps.bed, temps.bed_target));
      setText('temp-opt-chamber', formatTempTileSummary(temps.chamber, temps.chamber_target, { offLabel: chamberControllable ? 'Off' : null }));
      const liveNozNum = temps.nozzle != null ? Number(temps.nozzle) : 0;
      const liveColdLocked = liveNozNum < 170;
      setText('cold-note-txt', `Nozzle ${Math.round(liveNozNum)}°C — heat to ≥170°C to extrude or retract`);
      el.querySelectorAll('[data-extrude]').forEach((btn) => {
        btn.disabled = Boolean(active || busyAction || liveColdLocked);
      });
      for (const ch of ['part', 'aux', 'chamber']) {
        const pctVal = Math.round(Number(fans[ch] || 0));
        setText(`fan-${ch}-pct`, `${pctVal}%`);
        const sl = el.querySelector(`[data-fan-slider="${ch}"]`);
        if (sl && document.activeElement !== sl && Number(sl.value) !== pctVal) {
          sl.value = String(pctVal);
        }
      }
      for (const u of amsUnitsList) {
        const uMeta = el.querySelector(`[data-db-live="ams-unit-meta-${u.id}"]`);
        if (uMeta) {
          const bits = [];
          if (u.temp != null) bits.push(`${Math.round(u.temp)}°C`);
          if (u.humidity_pct != null) bits.push(`${Math.round(u.humidity_pct)}% RH`);
          const txt = bits.join(' · ');
          if (uMeta.textContent !== txt) uMeta.textContent = txt;
        }
      }
      const slotCardBySlot = new Map();
      el.querySelectorAll('[data-db-tray-slot]').forEach((card) => {
        slotCardBySlot.set(String(card.getAttribute('data-db-tray-slot') || ''), card);
      });
      for (const tr of trays) {
        const slotCard = slotCardBySlot.get(String(tr.slot || ''));
        if (!slotCard) continue;
        const tm = formatTrayMeta(tr);
        slotCard.classList.toggle('active', tm.isAct);
        const sw = slotCard.querySelector('[data-db-live="tray-swatch"]');
        if (sw) sw.style.background = safeCssColor(tr.color_hex, '#888');
        const liveDot = slotCard.querySelector('[data-db-live="tray-live"]');
        if (liveDot) liveDot.classList.toggle('hidden', !tm.isAct);
        const matEl = slotCard.querySelector('[data-db-live="tray-mat"]');
        if (matEl) {
          if (matEl.textContent !== tm.spoolTitle) matEl.textContent = tm.spoolTitle;
          matEl.title = tm.spoolTitle;
        }
        const subEl = slotCard.querySelector('[data-db-live="tray-sub"]');
        if (subEl && subEl.textContent !== tm.subText) subEl.textContent = tm.subText;
      }
      if (ap.armed) {
        setText('ap-armed-txt', ap.hold_reason || `Powering off in ${fmtSeconds(ap.remaining_s)}`);
      }
      const apOptSub = el.querySelector('[data-og-key="auto_power"] .og-opt-sub');
      if (apOptSub) {
        const apSum = autoPowerSummaryLabel(ap);
        if (apOptSub.textContent !== apSum) apOptSub.textContent = apSum;
      }
      if (openDashOpt === 'video' && vid.recording) {
        const vidSmall = el.querySelector('.og-panel-head small');
        if (vidSmall) {
          const vTxt = `Recording now · ${Number(vid.frame_count || 0)} frames`;
          if (vidSmall.textContent !== vTxt) vidSmall.textContent = vTxt;
        }
      }
      setText('plug-sub', plugSubText);
      if (heroMode !== 'camera') renderHeroOverlay();
      if (heroMode === 'camera') startCameraStream(false);
      else stopCameraStream({ clearCanvas: false });
      return;
    }

    // Full structural render path: preserve scroll, WebGL 3D host, and live camera canvas across rebuilds
    const prevScrollEl = el.querySelector('.db-scroll');
    const prevScrollTop = prevScrollEl ? prevScrollEl.scrollTop : 0;
    const existing3dHost = $('db-3d-host');
    const preserve3d = Boolean(dashView && existing3dHost);
    if (preserve3d) existing3dHost.remove();
    if (camCanvasEl && camCanvasEl.parentNode) camCanvasEl.remove();

    const renderTrayBtnHtml = (tr, { selecting = false, isRack = false } = {}) => {
      const { isAct, spoolTitle, subText } = formatTrayMeta(tr);
      const isInHotend = tr.in_hotend === true;
      const rackBadgeHtml = isRack
        ? `<span class="db-tray-rack-badge ${isInHotend ? 'loaded' : 'standby'}">${isInHotend ? 'In Hotend' : 'Standby'}</span>`
        : '';
      if (selecting) {
        const hasSpool = Boolean(tr.material || tr.color_hex || tr.name);
        const canSelect = hasSpool && String(tr.slot || '').toUpperCase() !== 'EXT';
        const checked = canSelect && amsBatchSelected.has(String(tr.slot));
        return `
          <button type="button" class="db-tray db-tray-btn db-tray-batch ${checked ? 'batch-selected' : ''} ${canSelect ? '' : 'not-allowed'}"
                  data-batch-toggle="${esc(tr.slot)}" ${canSelect ? '' : 'disabled'}
                  title="${esc(canSelect ? `Select ${tr.slot}` : 'Empty slot')}">
            <div class="db-tray-top">
              <span class="db-swatch" data-db-live="tray-swatch" style="background:${safeCssColor(tr.color_hex, '#888')}"></span>
              <span class="db-tray-slot">${esc(tr.slot)}</span>
              ${tr.is_rfid ? '<span class="db-tray-rfid">RFID</span>' : ''}
              <span class="db-batch-chk ${checked ? 'on' : ''}">${checked ? '✓' : ''}</span>
            </div>
            <div class="db-tray-mat" data-db-live="tray-mat" title="${esc(spoolTitle)}">${esc(spoolTitle)}</div>
            <div class="db-tray-foot">
              <div class="db-tray-sub" data-db-live="tray-sub">${canSelect ? esc(subText) : 'Empty slot'}</div>
              ${rackBadgeHtml}
            </div>
          </button>
        `;
      }
      if (active) {
        return `
          <div class="db-tray db-tray-btn is-locked ${isAct ? 'active' : ''}" data-db-tray-slot="${esc(tr.slot)}" title="AMS slots cannot be edited while printing">
            <div class="db-tray-top">
              <span class="db-swatch" data-db-live="tray-swatch" style="background:${safeCssColor(tr.color_hex, '#888')}"></span>
              <span class="db-tray-slot">${esc(tr.slot)}</span>
              ${tr.is_rfid ? '<span class="db-tray-rfid">RFID</span>' : ''}
              <span class="db-tray-live ${isAct ? '' : 'hidden'}" data-db-live="tray-live">●</span>
            </div>
            <div class="db-tray-mat" data-db-live="tray-mat" title="${esc(spoolTitle)}">${esc(spoolTitle)}</div>
            <div class="db-tray-foot">
              <div class="db-tray-sub" data-db-live="tray-sub">${esc(subText)}</div>
              ${rackBadgeHtml}
            </div>
          </div>
        `;
      }
      return `
        <button type="button" class="db-tray db-tray-btn ${isAct ? 'active' : ''}" data-db-tray-slot="${esc(tr.slot)}" data-db-edit-slot="${esc(tr.slot)}" title="Edit or load/unload slot ${esc(tr.slot)}">
          <div class="db-tray-top">
            <span class="db-swatch" data-db-live="tray-swatch" style="background:${safeCssColor(tr.color_hex, '#888')}"></span>
            <span class="db-tray-slot">${esc(tr.slot)}</span>
            ${tr.is_rfid ? '<span class="db-tray-rfid">RFID</span>' : ''}
            <span class="db-tray-live ${isAct ? '' : 'hidden'}" data-db-live="tray-live">●</span>
          </div>
          <div class="db-tray-mat" data-db-live="tray-mat" title="${esc(spoolTitle)}">${esc(spoolTitle)}</div>
          <div class="db-tray-foot">
            <div class="db-tray-sub" data-db-live="tray-sub">${esc(subText)}</div>
            ${rackBadgeHtml}
          </div>
        </button>
      `;
    };

    const renderDryerPanelHtml = (unit) => {
      const draft = getDryDraft();
      const maxC = Number(unit.max_dry_temp_c || 65);
      const isDryingNow = Number(unit.dry_time || 0) > 0;
      const curTemp = Math.max(45, Math.min(maxC, Number(draft.temp_c || 55)));
      const curHrs = Math.max(1, Math.min(48, Number(draft.duration_h || 8)));
      const availPresets = dryPresets.filter((p) => Number(p.temp_c) <= maxC);
      return `
        <div class="db-dry-panel">
          <div class="db-dry-head">
            <div>
              <strong>${esc(amsUnitLabel(unit))} Dryer</strong>
              <small>${isDryingNow
                ? `Active · ${fmtMinutes(unit.dry_time)} remaining · ${unit.temp != null ? `${Math.round(unit.temp)}°C` : ''}${unit.humidity_pct != null ? ` · ${Math.round(unit.humidity_pct)}% RH` : ''}`
                : `Up to ${maxC}°C${unit.humidity_pct != null ? ` · Currently ${Math.round(unit.humidity_pct)}% RH` : ''}`}</small>
            </div>
            <button type="button" class="db-dry-close" data-dry-toggle="${Number(unit.id)}" aria-label="Close dryer panel">✕</button>
          </div>
          <div class="pg-chips db-dry-presets">
            ${availPresets.map((p) => `
              <button type="button" class="pg-chip ${curTemp === Number(p.temp_c) && curHrs === Number(p.duration_h) ? 'on' : ''}"
                      data-dry-preset="${Number(p.temp_c)}:${Number(p.duration_h)}">
                ${esc(p.label)} ${Number(p.temp_c)}°·${Number(p.duration_h)}h
              </button>
            `).join('')}
          </div>
          <div class="db-dry-inputs">
            <label class="db-num-field">
              <span>Temp (°C)</span>
              <input type="number" id="db-dry-temp" min="45" max="${maxC}" step="1" value="${curTemp}" />
            </label>
            <label class="db-num-field">
              <span>Duration (h)</span>
              <input type="number" id="db-dry-hours" min="1" max="48" step="1" value="${curHrs}" />
            </label>
            ${unit.rotates_tray ? `
              <label class="db-check db-dry-rot">
                <input type="checkbox" id="db-dry-rotate" ${draft.rotate_tray ? 'checked' : ''} />
                <span>Rotate</span>
              </label>
            ` : ''}
          </div>
          <div class="db-dry-actions">
            ${isDryingNow ? `
              <button type="button" class="db-btn db-btn-danger" data-dry-stop="${Number(unit.id)}" ${busyAction ? 'disabled' : ''}>Stop Drying</button>
            ` : ''}
            <button type="button" class="db-btn db-btn-primary" data-dry-start="${Number(unit.id)}" ${busyAction || active ? 'disabled' : ''}>
              ${isDryingNow ? 'Update Dryer' : `Start Drying (${curTemp}°C · ${curHrs}h)`}
            </button>
          </div>
        </div>
      `;
    };

    const renderBedDryPanelHtml = () => {
      const draft = getDryDraft();
      const maxC = Math.min(90, Number(pr.capabilities?.max_bed_temp_c || 100));
      const curTemp = Math.max(40, Math.min(maxC, Number(draft.temp_c || 55)));
      const curHrs = Math.max(1, Math.min(24, Number(draft.duration_h || 6)));
      const availPresets = dryPresets.filter((p) => Number(p.temp_c) <= maxC);
      return `
        <div class="db-dry-panel">
          <div class="db-dry-head">
            <div>
              <strong>Heatbed Chamber Dry</strong>
              <small>Zero-extrusion G-code hold · Place spool on empty bed</small>
            </div>
            <button type="button" class="db-dry-close" data-bed-dry-toggle="1" aria-label="Close bed dryer panel">✕</button>
          </div>
          <div class="pg-chips db-dry-presets">
            ${availPresets.map((p) => `
              <button type="button" class="pg-chip ${curTemp === Number(p.temp_c) && curHrs === Number(p.duration_h) ? 'on' : ''}"
                      data-dry-preset="${Number(p.temp_c)}:${Number(p.duration_h)}">
                ${esc(p.label)} ${Number(p.temp_c)}°·${Number(p.duration_h)}h
              </button>
            `).join('')}
          </div>
          <div class="db-dry-inputs">
            <label class="db-num-field">
              <span>Bed (°C)</span>
              <input type="number" id="db-dry-temp" min="40" max="${maxC}" step="1" value="${curTemp}" />
            </label>
            <label class="db-num-field">
              <span>Duration (h)</span>
              <input type="number" id="db-dry-hours" min="1" max="24" step="1" value="${curHrs}" />
            </label>
          </div>
          <div class="db-dry-actions">
            <button type="button" class="db-btn db-btn-primary" data-bed-dry-start="1" ${busyAction || active ? 'disabled' : ''}>
              Start Bed Dry (${curTemp}°C · ${curHrs}h)
            </button>
          </div>
        </div>
      `;
    };

    const renderTempOptionPanel = (which, maxC) => {
      const presets = dashboardTempPresets(which, pr.capabilities);
      const curTarget = Number({
        nozzle: temps.nozzle_target,
        nozzle_right: temps.nozzle_right_target,
        bed: temps.bed_target,
        chamber: temps.chamber_target,
      }[which] || 0);
      return `
        <div class="og-panel-card">
          <div class="db-preset-pills">
            ${presets.map((c) => `
              <button type="button" class="db-pill-btn ${curTarget === c && c > 0 ? 'go' : ''}" data-set-temp="${which}:${c}" ${busyAction ? 'disabled' : ''}>
                ${c === 0 ? 'Off' : `${c}°C`}
              </button>
            `).join('')}
          </div>
          <div class="db-temp-custom-row">
            <input type="number" class="db-temp-num-in" data-temp-custom-in="${which}" min="0" max="${maxC}" step="1"
                   placeholder="Exact °C (0–${maxC})" value="${curTarget > 0 ? Math.round(curTarget) : ''}" />
            <button type="button" class="db-pill-btn go" data-temp-custom-apply="${which}" ${busyAction ? 'disabled' : ''}>Set</button>
            ${curTarget > 0 ? `<button type="button" class="db-pill-btn danger" data-set-temp="${which}:0" ${busyAction ? 'disabled' : ''}>Off</button>` : ''}
          </div>
        </div>
      `;
    };

    const amsUnitsHtml = !trays.length
      ? '<div class="db-ams-unit"><div class="db-ams-unit-hdr-row"><span class="db-ams-unit-hdr">AMS</span></div><div class="db-ams-grid"><div class="db-muted">No AMS slots reported</div></div></div>'
      : `<div class="db-ams-groups">${trayGroups.map((grp, grpIdx) => {
          const matchedUnits = amsUnitsForGroup(grp, amsUnitsList);
          const primaryUnit = matchedUnits[0] || null;
          const isRackGrp = Boolean(grp.key === 'RACK' || primaryUnit?.is_rack);
          const isManualAssist = Boolean(primaryUnit?.is_manual_assist);
          const inThisBatch = Boolean(!active && amsSelectUnitKey && amsSelectUnitKey === grp.key);
          const selectableInGrp = inThisBatch
            ? grp.trays.filter((t) => Boolean(t.material || t.color_hex || t.name) && String(t.slot || '').toUpperCase() !== 'EXT')
            : [];
          const selInGrp = selectableInGrp.filter((t) => amsBatchSelected.has(String(t.slot)));
          const { loadable: loadableSel, unloadable: unloadableSel } = inThisBatch
            ? partitionSelectedBatchSlots(selectableInGrp, amsBatchSelected, { activeSlot: st?.active_slot })
            : { loadable: [], unloadable: [] };
          const allSel = selectableInGrp.length > 0 && selInGrp.length === selectableInGrp.length;
          const someSel = selInGrp.length > 0 && selInGrp.length < selectableInGrp.length;
          const metaBits = [];
          if (primaryUnit?.temp != null) metaBits.push(`${Math.round(primaryUnit.temp)}°C`);
          if (primaryUnit?.humidity_pct != null) metaBits.push(`${Math.round(primaryUnit.humidity_pct)}% RH`);
          const dryUnits = st?.ams_dry_transport === 'lan_mqtt' ? matchedUnits.filter((u) => u.can_dry) : [];
          const openDryUnit = dryUnits.find((u) => Number(u.id) === Number(openDryUnitId)) || null;
          return `
            <div class="db-ams-unit">
              <div class="db-ams-unit-hdr-row">
                <div class="db-ams-unit-hdr-left">
                  <span class="db-ams-unit-hdr">${esc(primaryUnit ? amsUnitLabel(primaryUnit) : grp.label)}</span>
                  ${primaryUnit ? `<span class="db-ams-unit-meta" data-db-live="ams-unit-meta-${esc(primaryUnit.id)}">${esc(metaBits.join(' · '))}</span>` : ''}
                  ${grpIdx === 0 && st?.ams_cached ? '<span class="db-muted">Cached</span>' : ''}
                </div>
                <div class="db-ams-unit-acts">
                  ${st?.connected && !active && dryUnits.length ? dryUnits.map((du) => {
                    const isDrying = Number(du.dry_time || 0) > 0;
                    const isOpenDry = Number(openDryUnitId) === Number(du.id);
                    const lbl = dryUnits.length > 1
                      ? `${du.id >= 128 ? `HT${du.id - 127}` : `U${du.id + 1}`} ${isDrying ? fmtMinutes(du.dry_time) : 'Dry'}`
                      : (isDrying ? `Drying · ${fmtMinutes(du.dry_time)}` : 'Dry');
                    return `<button type="button" class="db-chip-act ${isDrying ? 'drying' : ''} ${isOpenDry ? 'open' : ''}" data-dry-toggle="${Number(du.id)}">${esc(lbl)}</button>`;
                  }).join('') : ''}
                  ${st?.connected && !active && isRackGrp ? `
                    <button type="button" class="db-chip-act ${inThisBatch ? 'open' : ''}" data-batch-select="${esc(grp.key)}">${inThisBatch ? 'Done' : 'Select'}</button>
                  ` : ''}
                </div>
              </div>
              ${openDryUnit ? renderDryerPanelHtml(openDryUnit) : ''}
              ${inThisBatch && isManualAssist && loadableSel.length > 0 ? `
                <div class="db-batch-tip">
                  <strong>AMS 3P Manual-Assist:</strong> Pre-feed selected filament tips just above each PrintTool inlet before tapping Load; tools heat &amp; grip sequentially.
                </div>
              ` : ''}
              <div class="db-ams-grid">${grp.trays.map((tr) => renderTrayBtnHtml(tr, { selecting: inThisBatch, isRack: isRackGrp })).join('')}</div>
              ${inThisBatch ? `
                <div class="db-batch-footer">
                  <button type="button" class="db-batch-selall ${allSel ? 'checked' : (someSel ? 'mixed' : '')}" data-batch-selall="${esc(grp.key)}" ${selectableInGrp.length ? '' : 'disabled'}>
                    <span class="db-batch-chk ${allSel || someSel ? 'on' : ''}">${allSel ? '✓' : (someSel ? '−' : '')}</span>
                    <span>Select All</span>
                  </button>
                  <span class="db-batch-cnt">${selInGrp.length} selected</span>
                  <div class="db-batch-footer-btns">
                    <button type="button" class="db-pill-btn go" data-batch-run="load:${esc(grp.key)}" ${loadableSel.length && !busyAction ? '' : 'disabled'}>
                      Load${loadableSel.length ? ` (${loadableSel.length})` : ''}
                    </button>
                    <button type="button" class="db-pill-btn warn" data-batch-run="unload:${esc(grp.key)}" ${unloadableSel.length && !busyAction ? '' : 'disabled'}>
                      Unload${unloadableSel.length ? ` (${unloadableSel.length})` : ''}
                    </button>
                  </div>
                </div>
              ` : ''}
            </div>
          `;
        }).join('')}</div>`;
    const prAvatarSrc = printerAssetForModel(pr.model);
    const wifiSigStr = String(st?.wifi_signal || '');
    const maxNozC = Number(pr.capabilities?.max_nozzle_temp_c || 300);
    const maxBedC = Number(pr.capabilities?.max_bed_temp_c || 100);
    const maxChmC = Number(pr.capabilities?.chamber_temp_max_c || pr.capabilities?.max_chamber_temp_c || 65);
    const nozNowNum = temps.nozzle != null ? Number(temps.nozzle) : 0;
    const coldExtrudeLocked = nozNowNum < 170;

    const tempGridItems = [
      {
        key: 'nozzle',
        title: hasNozzleR ? 'Nozzle L' : 'Nozzle',
        summary: formatTempTileSummary(temps.nozzle, temps.nozzle_target),
        liveKey: 'temp-opt-nozzle',
        accentClass: Number(temps.nozzle_target || 0) > 0 ? 'temp-hot' : '',
        disabled: !st?.connected,
        renderPanel: () => renderTempOptionPanel('nozzle', maxNozC),
      },
      ...(hasNozzleR ? [{
        key: 'nozzle_right',
        title: 'Nozzle R',
        summary: formatTempTileSummary(temps.nozzle_right, temps.nozzle_right_target),
        liveKey: 'temp-opt-nozzle_right',
        accentClass: Number(temps.nozzle_right_target || 0) > 0 ? 'temp-hot' : '',
        disabled: !st?.connected,
        renderPanel: () => renderTempOptionPanel('nozzle_right', maxNozC),
      }] : []),
      {
        key: 'bed',
        title: 'Bed',
        summary: formatTempTileSummary(temps.bed, temps.bed_target),
        liveKey: 'temp-opt-bed',
        accentClass: Number(temps.bed_target || 0) > 0 ? 'temp-hot' : '',
        disabled: !st?.connected,
        renderPanel: () => renderTempOptionPanel('bed', maxBedC),
      },
      ...(chamberControllable || temps.chamber != null ? [{
        key: 'chamber',
        title: 'Chamber',
        summary: formatTempTileSummary(temps.chamber, temps.chamber_target, { offLabel: chamberControllable ? 'Off' : null }),
        liveKey: 'temp-opt-chamber',
        accentClass: Number(temps.chamber_target || 0) > 0 ? 'temp-hot' : '',
        static: !chamberControllable,
        disabled: !st?.connected,
        renderPanel: () => renderTempOptionPanel('chamber', maxChmC),
      }] : []),
    ];

    const tileSensors = selectDashboardTileSensors(st?.sidecar_sensors);

    // Slot-sheet Load / Unload bar (shown when connected & idle for non-EXT slots)
    const editTrayObj = amsEditState
      ? ((trays || []).find((x) => String(x.slot || '').toUpperCase() === String(amsEditState.slot || '').toUpperCase()) || null)
      : null;
    const editIsExt = String(amsEditState?.slot || '').toUpperCase() === 'EXT';
    const editIsLoaded = editTrayObj
      ? (editTrayObj.in_hotend != null
        ? Boolean(editTrayObj.in_hotend)
        : Boolean(st?.active_slot && String(st.active_slot).toUpperCase() === String(editTrayObj.slot).toUpperCase()))
      : false;
    const editSlotActions = (amsEditState && st?.connected && !editIsExt) ? {
      isLoaded: editIsLoaded,
      canLoad: !editIsLoaded,
      canUnload: editIsLoaded || !hasRackUnit,
      disabled: Boolean(busyAction || active),
    } : null;

    el.innerHTML = `
      <div class="db-shell">
        <header class="db-header">
          ${multiPrinter ? `
            <button type="button" class="db-head-left db-head-switch" data-act="switch-printer" title="Switch printer dashboard" aria-label="Switch printer dashboard">
              <img class="db-head-avatar" src="${esc(prAvatarSrc)}" alt="" />
              <span class="db-status-dot ${sm.cls}" data-db-live="status-dot"></span>
              <div class="db-head-titles">
                <div class="db-head-name">${esc(pr.name)} <span class="db-head-chev" aria-hidden="true">▾</span></div>
                <div class="db-head-sub"><span data-db-live="head-state">${esc(sm.label)}</span><span data-db-live="head-wifi" data-wifi-sig="${esc(wifiSigStr)}" class="${wifiSigStr ? '' : 'hidden'}">${wifiSigStr ? ` · ${renderWifiMeterHtml(wifiSigStr)}` : ''}</span></div>
              </div>
            </button>
          ` : `
            <div class="db-head-left">
              <img class="db-head-avatar" src="${esc(prAvatarSrc)}" alt="" />
              <span class="db-status-dot ${sm.cls}" data-db-live="status-dot"></span>
              <div class="db-head-titles">
                <div class="db-head-name">${esc(pr.name)}</div>
                <div class="db-head-sub"><span data-db-live="head-state">${esc(sm.label)}</span><span data-db-live="head-wifi" data-wifi-sig="${esc(wifiSigStr)}" class="${wifiSigStr ? '' : 'hidden'}">${wifiSigStr ? ` · ${renderWifiMeterHtml(wifiSigStr)}` : ''}</span></div>
              </div>
            </div>
          `}
          <div class="db-head-right">
            ${st?.connected ? `
              <button type="button" class="db-icon-pill ${st.chamber_light ? 'on' : ''}" data-act="toggle-light" data-db-live="light-btn"
                      aria-label="Toggle chamber light" aria-pressed="${st.chamber_light ? 'true' : 'false'}"
                      title="${st.chamber_light ? 'Chamber light on (tap to turn off)' : 'Chamber light off (tap to turn on)'}"
                      ${busyAction ? 'disabled' : ''}>
                <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="M9 18h6M10 22h4M12 2a7 7 0 0 0-4 12.7V17h8v-2.3A7 7 0 0 0 12 2z"/>
                </svg>
              </button>
            ` : ''}
            <button class="db-close-btn" data-act="close" aria-label="Close Dashboard">✕</button>
          </div>
        </header>

        <div class="db-scroll">
          ${!dash ? `
            <div class="db-card db-skel-card">
              <div class="shimmer-block" style="height:210px;border-radius:14px"></div>
              <div class="shimmer-block" style="height:72px;border-radius:12px;margin-top:12px"></div>
              <div class="shimmer-block" style="height:64px;border-radius:12px;margin-top:10px"></div>
            </div>
          ` : `
            ${hasErr ? `
              <div class="db-alert-card">
                <div class="db-alert-title">⚠ Printer Alert</div>
                <div class="db-alert-body">
                  ${hms.map((e) => `<div><code>${esc(e.code || e.attr || 'HMS')}</code> ${esc(e.msg || e.error || 'Check printer')}</div>`).join('')}
                  ${Number(st?.print_error || 0) !== 0 && !hms.length ? `<div>Error code <code>${esc(st.print_error)}</code> — inspect the printer before resuming.</div>` : ''}
                </div>
              </div>
            ` : ''}

            ${buildHeroHtml()}

            <!-- Tier 1: Active Print Card (progress + pause/stop + speed, shown ONLY when printing/paused/finished/failed) -->
            ${hasActivePrint ? `
              <section class="db-card db-prog-card">
                <div class="db-prog-head">
                  <div class="db-prog-title-wrap">
                    <div class="db-prog-name" data-db-live="prog-name" title="${esc(taskName)}">${esc(taskName)}</div>
                    <div class="db-prog-stage">
                      <span data-db-live="prog-stage-lbl">${esc(sm.label)}</span>${dash?.active_3d?.bed_label
                        ? (dash.active_3d.bed_temp_mismatch
                          ? ` · <span class="db-warn-txt">⚠ ${esc(dash.active_3d.bed_label)} (${esc(dash.active_3d.gcode_bed_temp_c)}°C ≠ ${Math.round(Number(dash.active_3d.live_bed_target_c) || 0)}°C)</span>`
                          : ` · ${esc(dash.active_3d.bed_label)}`)
                        : ''}<span data-db-live="prog-slot" class="${active && st?.active_slot ? '' : 'hidden'}">${active && st?.active_slot ? ` · Slot ${esc(st.active_slot)}` : ''}</span>
                    </div>
                  </div>
                  <div class="db-prog-pct ${sm.cls}" data-db-live="prog-pct">${active || st?.state === 'FINISH' ? `${pct}%` : esc(sm.label)}</div>
                </div>
                <div class="db-prog-track">
                  <div class="db-prog-fill ${sm.cls}" data-db-live="prog-fill" style="width:${active || st?.state === 'FINISH' ? pct : 0}%"></div>
                </div>
                <div class="db-stat-grid">
                  <div class="db-stat">
                    <span class="db-stat-lbl">Layer</span>
                    <span class="db-stat-val" data-db-live="layer">${esc(layerStr)}</span>
                  </div>
                  <div class="db-stat">
                    <span class="db-stat-lbl">Remaining</span>
                    <span class="db-stat-val" data-db-live="remaining">${esc(remStr)}</span>
                  </div>
                  <div class="db-stat">
                    <span class="db-stat-lbl">Done at</span>
                    <span class="db-stat-val" data-db-live="eta">${esc(etaStr)}</span>
                  </div>
                </div>
                ${active && st?.connected ? `
                  <div class="db-ctrl-row db-divider-top">
                    ${paused
                      ? `<button class="db-btn db-btn-go" data-confirm="resume" ${busyAction ? 'disabled' : ''}>▶ Resume</button>`
                      : `<button class="db-btn db-btn-warn" data-confirm="pause" ${busyAction ? 'disabled' : ''}>⏸ Pause</button>`}
                    <button class="db-btn db-btn-danger" data-confirm="stop" ${busyAction ? 'disabled' : ''}>■ Stop</button>
                  </div>
                  <div class="db-speed-row">
                    <span class="db-row-lbl">Speed</span>
                    <div class="db-seg-group">
                      ${speeds.map((sp) => `
                        <button class="db-seg ${Number(st.speed_level) === sp.level ? 'active' : ''}" data-speed="${sp.level}" data-db-live="speed-btn" ${busyAction ? 'disabled' : ''}>
                          ${esc(sp.label)}
                        </button>
                      `).join('')}
                    </div>
                  </div>
                ` : ''}
              </section>
            ` : ''}

            <!-- Tier 1: AMS Units, Drying & Select Load/Unload -->
            <section class="db-card">
              ${!active && st?.ams_scanning ? `
                <div class="db-ams-busy-banner">
                  <span class="pd-mini-spin white"></span>
                  <span>${esc(/filament|ams/i.test(String(st.stage_label || '')) ? st.stage_label : 'Filament change in progress…')}</span>
                  ${st?.ams_dry_transport && st.ams_dry_transport !== 'unsupported'
                    ? `<button type="button" class="db-pill-btn danger" data-ams-ctrl="reset" ${busyAction ? 'disabled' : ''}>Stop</button>`
                    : ''}
                </div>
              ` : ''}
              ${manualPullSlots && manualPullSlots.length && !st?.ams_scanning ? `
                <div class="db-manual-pull-banner">
                  <div>
                    <strong>Manual Pull Ready (${esc(manualPullSlots.join(', '))})</strong>
                    <small>PrintTools cut &amp; docked — pull filaments back out and wind onto spools.</small>
                  </div>
                  <button type="button" class="db-pill-btn go" data-act="manual-pull-done">Done</button>
                </div>
              ` : ''}
              ${amsUnitsHtml}
              ${st?.connected && !active && st?.can_bed_dry && (st?.ams_dry_transport === 'unsupported' || !amsUnitsList.some((u) => u.can_dry)) ? `
                <div class="db-ams-unit db-divider-top">
                  <div class="db-ams-unit-hdr-row">
                    <div class="db-ams-unit-hdr-left">
                      <span class="db-ams-unit-hdr">Chamber Bed Drying</span>
                      <span class="db-ams-unit-meta">Dry spool on build plate</span>
                    </div>
                    <div class="db-ams-unit-acts">
                      <button type="button" class="db-chip-act ${openDryUnitId === 'bed' ? 'active' : ''}" data-bed-dry-toggle="1">Dry</button>
                    </div>
                  </div>
                  ${openDryUnitId === 'bed' ? renderBedDryPanelHtml() : ''}
                </div>
              ` : ''}
            </section>

            <!-- Tier 1/2: External Sensors Card (universal options_grid tiles driven by ~/.bambuild/sensors.json) -->
            ${tileSensors.length ? `
              <section class="db-card">
                <div class="db-card-head">
                  <span class="db-sec-title">Sensors</span>
                </div>
                ${renderOptionsGridHtml({
                  gridId: 'sensors',
                  cols: tileSensors.length === 1 ? 1 : 2,
                  items: tileSensors.map((sc) => ({
                    key: sc.id,
                    title: sc.label,
                    summary: sc.display || '—',
                    liveKey: `sc-val-${sc.id}`,
                    accentClass: sc.alert ? 'sensor-alert' : '',
                    titleAttr: `${sc.entity_id}${sc.provider_label ? ` · ${sc.provider_label}` : ''}`,
                    static: true,
                  })),
                })}
              </section>
            ` : ''}

            <!-- Tier 2: Rarely-Changed Print Presets (Video & Auto Power-Off) + Mains Power -->
            <section class="db-card">
              <div class="db-card-head">
                <span class="db-sec-title">Print Presets &amp; Power</span>
                <span class="db-sec-hint">Saved per printer</span>
              </div>

              ${renderOptionsGridHtml({
                gridId: 'presets',
                cols: 2,
                openKey: openDashOpt,
                animateKey: animateDashOpt,
                items: [
                  {
                    key: 'video',
                    title: 'Video',
                    summary: videoSummaryLabel({ mode: vid.mode, hostCap: true }),
                    renderPanel: () => renderVideoOptionPanel({
                      mode: vid.mode || 'off',
                      hostCap: true,
                      includeTimelapse: false,
                      ffmpegAvailable: vid.ffmpeg_available !== false,
                      recording: Boolean(vid.recording),
                      rendering: Boolean(vid.rendering),
                      frameCount: Number(vid.frame_count || 0),
                    }),
                  },
                  {
                    key: 'auto_power',
                    title: 'Auto Off',
                    summary: autoPowerSummaryLabel(ap),
                    accentClass: ap.enabled ? 'auto-on' : '',
                    renderPanel: () => renderAutoPowerOptionPanel({
                      ap,
                      printerName: pr.name,
                      showRules: true,
                      rulesExpanded: autoPowerExpanded,
                    }),
                  },
                ],
              })}

              ${ap.armed ? `
                <div class="db-armed-banner">
                  <span class="db-warn-txt" data-db-live="ap-armed-txt">${esc(ap.hold_reason || `Powering off in ${fmtSeconds(ap.remaining_s)}`)}</span>
                  <button class="db-pill-btn warn" data-act="cancel-autopower">Cancel</button>
                </div>
              ` : ''}

              ${plugAvailable ? `
                <div class="db-auto-row db-divider-top">
                  <div class="db-auto-info">
                    <div class="db-auto-title">${canControlPlug ? 'Printer Mains Power' : 'Power Draw'}</div>
                    <div class="db-auto-sub" data-db-live="plug-sub">${esc(plugSubText)}</div>
                  </div>
                  ${canControlPlug ? `
                    <button class="db-pill-btn ${powerTransition ? 'warn' : (st?.plug_state === 'ON' ? 'danger' : 'go')}" data-confirm="${st?.plug_state === 'ON' ? 'plug_off' : 'plug_on'}" ${busyAction || powerTransition ? 'disabled' : ''}>
                      ${powerTransition
                        ? (powerTransition.target === 'off' ? 'Powering Off…' : 'Powering On…')
                        : (st?.plug_state === 'ON' ? 'Power Off' : 'Power On')}
                    </button>
                  ` : ''}
                </div>
              ` : ''}
            </section>

            <!-- Recent Recordings Thumbnail Strip + History Link -->
            <section class="db-card">
              <div class="db-card-head">
                <span class="db-sec-title">Recent Recordings</span>
                <button class="db-link-btn" data-act="open-history">History →</button>
              </div>
              ${clips.length ? `
                <div class="db-thumb-strip">
                  ${clips.slice(0, 8).map((c) => {
                    const dispName = cleanRecordingTitle(c.name, c.clip_id);
                    const subParts = [];
                    if (c.kind === 'failure') subParts.push('Failed');
                    else if (c.print_duration_s > 0) subParts.push(fmtDuration(c.print_duration_s));
                    if (c.created_at) subParts.push(fmtRelTime(c.created_at));
                    return `
                    <button class="db-thumb-card" data-clip-id="${esc(c.clip_id)}" data-clip-url="${esc(c.url || '')}" data-clip-title="${esc(dispName)}" title="${esc(dispName)}">
                      <div class="db-thumb-media">
                        ${c.poster_url
                          ? `<img src="${esc(c.poster_url)}" alt="" loading="lazy" />`
                          : '<span class="db-thumb-fallback">▶</span>'}
                        <span class="db-thumb-dot ${c.kind === 'failure' ? 'fail' : 'ok'}"></span>
                        ${c.has_slice3d ? '<span class="db-thumb-3d">3D</span>' : ''}
                        <span class="db-thumb-dur">${esc(fmtSeconds(c.duration_s || 0))}</span>
                        <span class="db-thumb-play">▶</span>
                      </div>
                      <div class="db-thumb-title">${esc(dispName)}</div>
                      <div class="db-thumb-sub">${esc(subParts.join(' · '))}</div>
                    </button>`;
                  }).join('')}
                </div>
              ` : '<div class="db-muted" style="font-size:12.5px">No recordings yet — finished prints appear here.</div>'}
            </section>

            <!-- Tier 3: Maintenance & Recovery (Collapsed by Default: Temps, Motion/Extruder, Fans, Unload) -->
            <section class="db-card db-maint-card" id="db-maint-card">
              <button type="button" class="db-maint-toggle ${maintOpen ? 'open' : ''}" data-act="toggle-maint" aria-expanded="${maintOpen ? 'true' : 'false'}">
                <div class="db-maint-hdr-txt">
                  <span class="db-sec-title">Maintenance &amp; Recovery</span>
                  <span class="db-sec-hint">Temps · Motion · Extruder · Fans</span>
                </div>
                ${chevronHtml(maintOpen)}
              </button>

              ${maintOpen ? `
                <div class="db-maint-body">
                  <!-- Temperatures (reuses shared row-expanding options_grid pattern + custom typed °C input) -->
                  <div class="db-maint-sec">
                    <div class="db-maint-subhdr">
                      <span>Temperatures${(Number(pr.capabilities?.nozzle_count) || 1) > 2 ? ` · ${Number(pr.capabilities.nozzle_count)}-Tool Rack` : ''}</span>
                      ${st?.connected ? '<span class="db-sec-hint">Tap to set</span>' : ''}
                    </div>
                    ${renderOptionsGridHtml({
                      gridId: 'temps',
                      cols: hasNozzleR ? 2 : (tempGridItems.length <= 2 ? 2 : 3),
                      openKey: openTempOpt,
                      animateKey: animateTempOpt,
                      items: tempGridItems,
                    })}
                  </div>

                  <!-- Extruder & Motion -->
                  ${st?.connected ? `
                    <div class="db-maint-sec db-divider-top">
                      <div class="db-maint-subhdr">
                        <span>Motion &amp; Extruder</span>
                        <span class="db-sec-hint">${active ? 'Locked while printing' : 'Manual jog & cold pull'}</span>
                      </div>
                      ${!active ? `
                        <div class="db-motion-top-row">
                          <div class="db-home-btns">
                            <button type="button" class="db-pill-btn" data-home="XYZ" ${busyAction ? 'disabled' : ''}>⌂ Home All</button>
                            <button type="button" class="db-pill-btn" data-home="XY" ${busyAction ? 'disabled' : ''}>Home XY</button>
                            <button type="button" class="db-pill-btn" data-home="Z" ${busyAction ? 'disabled' : ''}>Home Z</button>
                          </div>
                          <div class="pg-chips db-step-chips">
                            ${[0.1, 1, 10].map((mm) => `<button type="button" class="pg-chip ${jogStepMm === mm ? 'on' : ''}" data-jog-step="${mm}" ${busyAction ? 'disabled' : ''}>${mm}mm</button>`).join('')}
                          </div>
                        </div>
                        <div class="db-jog-wrap">
                          <div class="db-xy-pad">
                            <span></span>
                            <button type="button" class="db-jog-btn" data-jog="Y:${jogStepMm}" ${busyAction ? 'disabled' : ''}>Y+</button>
                            <span></span>
                            <button type="button" class="db-jog-btn" data-jog="X:${-jogStepMm}" ${busyAction ? 'disabled' : ''}>X−</button>
                            <button type="button" class="db-jog-btn center" data-home="XY" title="Home XY" ${busyAction ? 'disabled' : ''}>⌂</button>
                            <button type="button" class="db-jog-btn" data-jog="X:${jogStepMm}" ${busyAction ? 'disabled' : ''}>X+</button>
                            <span></span>
                            <button type="button" class="db-jog-btn" data-jog="Y:${-jogStepMm}" ${busyAction ? 'disabled' : ''}>Y−</button>
                            <span></span>
                          </div>
                          <div class="db-z-pad">
                            <button type="button" class="db-jog-btn" data-jog="Z:${-jogStepMm}" title="Move bed up" ${busyAction ? 'disabled' : ''}>Z− Up</button>
                            <button type="button" class="db-jog-btn" data-home="Z" title="Home Z" ${busyAction ? 'disabled' : ''}>⌂ Z</button>
                            <button type="button" class="db-jog-btn" data-jog="Z:${jogStepMm}" title="Move bed down" ${busyAction ? 'disabled' : ''}>Z+ Dn</button>
                          </div>
                        </div>
                        <div class="db-ext-row">
                          <button type="button" class="db-pill-btn" data-extrude="-10" ${busyAction || coldExtrudeLocked ? 'disabled' : ''}>← Retract 10mm</button>
                          <button type="button" class="db-pill-btn" data-extrude="10" ${busyAction || coldExtrudeLocked ? 'disabled' : ''}>Extrude 10mm →</button>
                          ${!hasRackUnit && st?.active_slot ? `
                            <button type="button" class="db-pill-btn warn" data-act="ams-unload-active" ${busyAction ? 'disabled' : ''}>Unload ${esc(st.active_slot)}</button>
                          ` : ''}
                        </div>
                        ${coldExtrudeLocked ? `
                          <div class="db-cold-note">
                            <span data-db-live="cold-note-txt">Nozzle ${Math.round(nozNowNum)}°C — heat to ≥170°C to extrude or retract</span>
                            <button type="button" class="db-link-btn" data-set-temp="nozzle:220">Heat 220°C</button>
                          </div>
                        ` : ''}
                      ` : ''}
                    </div>

                    <!-- Fans -->
                    <div class="db-maint-sec db-divider-top">
                      <div class="db-maint-subhdr"><span>Fans</span><span class="db-sec-hint">0–100%</span></div>
                      <div class="db-fans-list">
                        ${(() => {
                          const isEnclosed = pr.enclosed !== false && pr.capabilities?.enclosed !== false;
                          return [
                            { key: 'part', label: 'Part Cooling' },
                            ...(isEnclosed ? [
                              { key: 'aux', label: 'Aux Fan' },
                              { key: 'chamber', label: 'Chamber Fan' },
                            ] : []),
                          ];
                        })().map((f) => {
                          const val = Math.round(Number(fans[f.key] || 0));
                          return `
                            <div class="db-fan-row">
                              <span class="db-fan-lbl">${esc(f.label)}</span>
                              <input type="range" class="db-fan-slider" min="0" max="100" step="5" value="${val}" data-fan-slider="${f.key}" ${busyAction ? 'disabled' : ''} />
                              <span class="db-fan-pct" data-db-live="fan-${f.key}-pct">${val}%</span>
                            </div>
                          `;
                        }).join('')}
                      </div>
                    </div>
                  ` : ''}
                </div>
              ` : ''}
            </section>
          `}
        </div>

        ${amsEditState ? `
          <div class="db-subsheet-scrim" id="db-ams-scrim">
            <div class="db-subsheet" id="db-ams-editor">
              ${renderAmsSlotEditorHtml(amsEditState, amsProfiles, {
                backLabel: `‹ Edit Slot ${amsEditState.slot}`,
                showClose: true,
                loading: amsProfilesLoading,
                slotActions: editSlotActions,
              })}
            </div>
          </div>
        ` : ''}

        ${confirmAction ? `
          <div class="db-confirm-scrim">
            <div class="db-confirm-card">
              <div class="db-confirm-title">${esc(confirmAction.title)}</div>
              <div class="db-confirm-body">${esc(confirmAction.body)}</div>
              <div class="db-confirm-btns">
                <button class="db-btn db-btn-ghost" data-act="cancel-confirm">Cancel</button>
                <button class="db-btn ${confirmAction.danger ? 'db-btn-danger' : 'db-btn-go'}" data-act="do-confirm">
                  ${esc(confirmAction.confirmLabel || 'Confirm')}
                </button>
              </div>
            </div>
          </div>
        ` : ''}
      </div>
      ${camFullscreen ? `
        <div id="db-cam-fs-overlay" class="db-cam-fs-overlay ${camFsChromeHidden ? 'chrome-hidden' : ''}">
          <div class="db-cam-fs-top">
            <div class="db-cam-fs-meta">
              <span class="db-status-dot ${sm.cls}" data-db-live="status-dot"></span>
              <span data-db-live="fs-meta">${esc(pr.name)}${active ? ` · ${pct}% · L${st?.layer_num || 0}/${st?.total_layers || '?'}` : ''}</span>
              ${vid.recording ? '<span class="db-rec-pill"><span class="db-rec-dot"></span>REC</span>' : ''}
            </div>
            <button class="db-cam-fs-close" data-act="exit-cam-fullscreen" aria-label="Exit fullscreen">✕</button>
          </div>
          <div class="db-cam-fs-stage" data-act="toggle-fs-chrome">
            <div id="db-cam-slot" class="db-cam-fs-img"></div>
          </div>
          ${camAngles.length > 1 ? `
            <div class="db-cam-fs-angles" role="tablist" aria-label="Fullscreen camera angle">
              ${camAngles.map((c) => `
                <button type="button" class="db-cam-ang-btn ${selectedCameraEntry().id === c.id ? 'active' : ''}" data-cam-angle="${esc(c.id)}">${esc(c.label || c.id)}</button>
              `).join('')}
            </div>
          ` : ''}
        </div>
      ` : ''}
    `;
    renderedTopoKey = renderTopoKey;

    // Re-attach preserved WebGL 3D host & double-buffered live camera canvas seamlessly (zero flicker / zero flash)!
    if (preserve3d) {
      const placeholder = $('db-3d-host');
      if (placeholder && placeholder.parentNode) {
        placeholder.parentNode.replaceChild(existing3dHost, placeholder);
        dashView.resize();
      }
    }
    const camSlot = $('db-cam-slot');
    if (camSlot && camSlot.parentNode) {
      const canvas = ensureCamCanvas();
      canvas.className = camFullscreen ? 'db-cam-fs-img' : `db-cam-img ${camLoaded ? 'loaded' : ''}`;
      camSlot.parentNode.replaceChild(canvas, camSlot);
    }
    const newScrollEl = el.querySelector('.db-scroll');
    if (newScrollEl && prevScrollTop > 0) newScrollEl.scrollTop = prevScrollTop;

    wireEvents();
    animateDashOpt = null;
    animateTempOpt = null;
    if (heroMode !== 'camera') renderHeroOverlay();
    if (heroMode === 'camera') startCameraStream(false);
    else stopCameraStream({ clearCanvas: false });
  }

  function wireEvents() {
    const el = root();
    if (!el) return;

    const slider = $('db-3d-layer-slider');
    if (slider) {
      slider.addEventListener('input', () => {
        followLive = false;
        manualLayerIdx = Number(slider.value);
        sync3DToLiveProgress();
      });
    }

    el.querySelectorAll('[data-hero]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const next = btn.dataset.hero;
        if (!next || next === heroMode) return;
        // Stop double-buffered MJPEG stream cleanly when leaving camera tab
        if (heroMode === 'camera') {
          stopCameraStream({ clearCanvas: false });
        }
        heroMode = next;
        render();
        emitNavState();
        if (heroMode === 'camera') {
          startCameraStream(true);
        } else {
          ensureActive3DLoaded();
        }
      });
    });

    el.querySelectorAll('[data-cam-angle]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const nextCam = btn.dataset.camAngle;
        if (!nextCam || nextCam === activeCamId) return;
        activeCamId = nextCam;
        camLastStamp = null;
        camSwitching = true;
        render();
      });
    });

    el.querySelectorAll('[data-speed]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const lvl = Number(btn.dataset.speed);
        runControl('speed', { level: lvl }, `Speed set to ${btn.textContent.trim()}`);
      });
    });

    const applyTempTarget = (which, c) => {
      const meta = {
        nozzle: { action: 'temp_nozzle', label: 'Nozzle' },
        nozzle_right: { action: 'temp_nozzle_right', label: 'Nozzle R' },
        bed: { action: 'temp_bed', label: 'Bed' },
        chamber: { action: 'temp_chamber', label: 'Chamber' },
      }[which] || { action: 'temp_bed', label: 'Bed' };
      runControl(meta.action, { target: c }, `${meta.label} ${c === 0 ? 'turned off' : `set to ${c}°C`}`);
    };

    el.querySelectorAll('[data-set-temp]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const [which, val] = btn.dataset.setTemp.split(':');
        applyTempTarget(which, Number(val));
      });
    });

    el.querySelectorAll('[data-temp-custom-apply]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const which = btn.dataset.tempCustomApply;
        const inp = el.querySelector(`[data-temp-custom-in="${CSS.escape(which)}"]`);
        const raw = inp ? String(inp.value || '').trim() : '';
        const val = Number(raw);
        if (raw === '' || !Number.isFinite(val) || val < 0) {
          toast('Enter a valid temperature in °C', 2200);
          return;
        }
        applyTempTarget(which, Math.round(val));
      });
    });

    el.querySelectorAll('[data-temp-custom-in]').forEach((inp) => {
      inp.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          const which = inp.dataset.tempCustomIn;
          el.querySelector(`[data-temp-custom-apply="${CSS.escape(which)}"]`)?.click();
        }
      });
    });

    // Motion, Homing, Extruder & Fans
    el.querySelectorAll('[data-home]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const axes = btn.dataset.home || 'XYZ';
        runControl('home', { axes }, `Homing ${axes}`);
      });
    });

    el.querySelectorAll('[data-jog-step]').forEach((btn) => {
      btn.addEventListener('click', () => {
        jogStepMm = Number(btn.dataset.jogStep) || 1;
        render();
      });
    });

    el.querySelectorAll('[data-jog]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const [axis, delta] = String(btn.dataset.jog || '').split(':');
        const d = Number(delta);
        if (!axis || !Number.isFinite(d)) return;
        runControl('jog', { axis, delta_mm: d }, `Moved ${axis} ${d > 0 ? '+' : ''}${d}mm`);
      });
    });

    el.querySelectorAll('[data-extrude]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const d = Number(btn.dataset.extrude);
        if (!Number.isFinite(d)) return;
        runControl('extrude', { delta_mm: d }, d > 0 ? `Extruding ${d}mm` : `Retracting ${Math.abs(d)}mm`);
      });
    });

    el.querySelectorAll('[data-fan-slider]').forEach((sl) => {
      sl.addEventListener('input', () => {
        const ch = sl.dataset.fanSlider;
        const lbl = el.querySelector(`[data-db-live="fan-${ch}-pct"]`);
        if (lbl) lbl.textContent = `${sl.value}%`;
      });
      sl.addEventListener('change', () => {
        const ch = sl.dataset.fanSlider;
        const pctVal = Number(sl.value);
        runControl('fan', { which: ch, pct: pctVal }, `${ch[0].toUpperCase()}${ch.slice(1)} fan ${pctVal}%`);
      });
    });

    // AMS Dryer inline controls
    el.querySelectorAll('[data-dry-toggle]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const uid = Number(btn.dataset.dryToggle);
        if (openDryUnitId === uid) {
          openDryUnitId = null;
        } else {
          openDryUnitId = uid;
          const unit = (dash?.status?.ams_units || []).find((u) => Number(u.id) === uid);
          // Preserve raw per-printer temp_c/duration_h without destructive clamping across AMS HT <-> AMS 2 Pro,
          // while always resetting rotate_tray to the opened unit's capability default.
          setDryDraft({ rotate_tray: Boolean(unit?.rotates_tray) });
        }
        render();
      });
    });

    el.querySelectorAll('[data-dry-preset]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const [t, h] = String(btn.dataset.dryPreset || '').split(':');
        setDryDraft({ temp_c: Number(t) || 55, duration_h: Number(h) || 8 });
        render();
      });
    });

    el.querySelector('#db-dry-temp')?.addEventListener('change', (e) => {
      setDryDraft({ temp_c: Number(e.target.value) || 55 });
    });
    el.querySelector('#db-dry-hours')?.addEventListener('change', (e) => {
      setDryDraft({ duration_h: Number(e.target.value) || 8 });
    });
    el.querySelector('#db-dry-rotate')?.addEventListener('change', (e) => {
      setDryDraft({ rotate_tray: Boolean(e.target.checked) });
    });

    el.querySelectorAll('[data-dry-start]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const uid = Number(btn.dataset.dryStart);
        const cur = getDryDraft();
        const t = Number(el.querySelector('#db-dry-temp')?.value || cur.temp_c || 55);
        const h = Number(el.querySelector('#db-dry-hours')?.value || cur.duration_h || 8);
        const rotEl = el.querySelector('#db-dry-rotate');
        const rot = rotEl ? Boolean(rotEl.checked) : false;
        const patch = { temp_c: t, duration_h: h };
        if (rotEl) patch.rotate_tray = rot;
        setDryDraft(patch);
        runControl('ams_dry', { ams_id: uid, start: true, temp_c: t, duration_h: h, rotate_tray: rot }, `AMS drying started (${t}°C · ${h}h)`);
      });
    });

    el.querySelectorAll('[data-dry-stop]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const uid = Number(btn.dataset.dryStop);
        runControl('ams_dry', { ams_id: uid, start: false }, 'AMS drying stopped');
      });
    });

    el.querySelectorAll('[data-bed-dry-toggle]').forEach((btn) => {
      btn.addEventListener('click', () => {
        openDryUnitId = openDryUnitId === 'bed' ? null : 'bed';
        render();
      });
    });

    el.querySelectorAll('[data-bed-dry-start]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const cur = getDryDraft();
        const t = Number(el.querySelector('#db-dry-temp')?.value || cur.temp_c || 55);
        const h = Number(el.querySelector('#db-dry-hours')?.value || cur.duration_h || 6);
        setDryDraft({ temp_c: t, duration_h: h });
        openDryUnitId = null;
        runControl('bed_dry', { start: true, temp_c: t, duration_h: h }, `Bed drying started (${t}°C · ${h}h)`);
      });
    });

    // Multi-select Load / Unload (P3C AMS 3P / H3C AMS 3H)
    el.querySelectorAll('[data-batch-select]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const unitKey = String(btn.dataset.batchSelect || '');
        if (amsSelectUnitKey === unitKey) {
          amsSelectUnitKey = null;
          amsBatchSelected = new Set();
        } else {
          amsSelectUnitKey = unitKey || null;
          amsBatchSelected = new Set();
          openDryUnitId = null;
        }
        render();
      });
    });

    el.querySelectorAll('[data-batch-toggle]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const slot = String(btn.dataset.batchToggle || '');
        if (!slot) return;
        if (amsBatchSelected.has(slot)) amsBatchSelected.delete(slot);
        else amsBatchSelected.add(slot);
        render();
      });
    });

    el.querySelectorAll('[data-batch-selall]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const unitKey = btn.dataset.batchSelall;
        const st = dash?.status || {};
        const grp = groupAmsTraysByUnit(st.trays || []).find((g) => g.key === unitKey);
        if (!grp) return;
        const selectable = grp.trays
          .filter((t) => Boolean(t.material || t.color_hex || t.name) && String(t.slot || '').toUpperCase() !== 'EXT')
          .map((t) => String(t.slot));
        const allSelected = selectable.length > 0 && selectable.every((s) => amsBatchSelected.has(s));
        amsBatchSelected = new Set(allSelected ? [] : selectable);
        render();
      });
    });

    el.querySelectorAll('[data-batch-run]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const [op, unitKey] = String(btn.dataset.batchRun || '').split(':');
        const st = dash?.status || {};
        const grp = groupAmsTraysByUnit(st.trays || []).find((g) => g.key === unitKey);
        if (!grp) return;
        const { loadable, unloadable } = partitionSelectedBatchSlots(grp.trays, amsBatchSelected, { activeSlot: st.active_slot });
        const slots = op === 'unload' ? unloadable : loadable;
        if (!slots.length) return;
        const unit = amsUnitsForGroup(grp, st.ams_units || [])[0] || null;
        const isManualAssist = Boolean(unit?.is_manual_assist);
        amsSelectUnitKey = null;
        amsBatchSelected = new Set();
        if (op === 'unload' && isManualAssist) {
          manualPullSlots = slots;
        } else {
          manualPullSlots = null;
        }
        const act = op === 'unload' ? 'ams_batch_unload' : 'ams_batch_load';
        const lbl = op === 'unload'
          ? `Unloading ${slots.length} slot${slots.length === 1 ? '' : 's'}…`
          : `Loading ${slots.length} slot${slots.length === 1 ? '' : 's'}…`;
        await runControl(act, { slots }, lbl);
      });
    });

    el.querySelectorAll('[data-ams-ctrl]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const p = btn.dataset.amsCtrl;
        runControl('ams_control', { param: p }, `AMS ${p} sent`);
      });
    });

    el.querySelectorAll('[data-confirm]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const act = btn.dataset.confirm;
        if (act === 'pause') {
          confirmAction = { action: 'pause', payload: {}, title: 'Pause Print?', body: 'The printer will park the toolhead and wait until you resume.', confirmLabel: 'Pause Print', danger: false };
        } else if (act === 'resume') {
          confirmAction = { action: 'resume', payload: {}, title: 'Resume Print?', body: 'Make sure the build plate and nozzle are clear before resuming.', confirmLabel: 'Resume Print', danger: false };
        } else if (act === 'stop') {
          confirmAction = { action: 'stop', payload: {}, title: 'Stop Print Permanently?', body: 'This cancels the active job immediately and cannot be resumed.', confirmLabel: 'Stop Print', danger: true };
        } else if (act === 'plug_off') {
          const active = isPrintingState(dash?.status);
          confirmAction = {
            action: 'plug', payload: { on: false },
            title: active ? 'Cut Mains Power While Printing?' : 'Power Off Printer?',
            body: active ? 'WARNING: A print is currently running! Cutting mains power will abort it mid-layer.' : 'Turns off the printer smart plug.',
            confirmLabel: 'Power Off', danger: true,
          };
        } else if (act === 'plug_on') {
          runControl('plug', { on: true }, 'Powering on printer…');
          return;
        }
        render();
      });
    });

    bindOptionsGridEvents(el, {
      gridId: 'presets',
      openKey: openDashOpt,
      onSetOpenKey: (nextKey, { animated } = {}) => {
        openDashOpt = nextKey;
        animateDashOpt = animated ? nextKey : null;
        render();
      },
      onVideoMode: (mode) => updateVideoMode(mode),
      onAutoPowerPatch: (patch) => {
        if (patch.toggle) {
          const next = !dash?.auto_power?.enabled;
          updateAutoPower({ enabled: next }, next ? 'Auto power-off enabled' : 'Auto power-off disabled');
        } else {
          const lbl = patch.delay_min ? `Auto power-off delay: ${patch.delay_min}m` : '';
          updateAutoPower(patch, lbl);
        }
      },
      onToggleApRules: () => {
        autoPowerExpanded = !autoPowerExpanded;
        render();
      },
    });

    bindOptionsGridEvents(el, {
      gridId: 'temps',
      openKey: openTempOpt,
      onSetOpenKey: (nextKey, { animated } = {}) => {
        openTempOpt = nextKey;
        animateTempOpt = animated ? nextKey : null;
        render();
      },
    });

    el.querySelectorAll('[data-clip-id]').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (onOpenHistory) {
          const cid = btn.dataset.clipId;
          close();
          onOpenHistory({ printerId, clipId: cid });
        }
      });
    });

    el.querySelectorAll('[data-db-edit-slot]').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (isPrintingState(dash?.status)) return;
        const slot = btn.dataset.dbEditSlot;
        const slotUp = String(slot || '').toUpperCase();
        const tr = (slotUp === 'EXT' && dash?.status?.ext_tray)
          ? dash.status.ext_tray
          : ((dash?.status?.trays || []).find((x) => String(x.slot || '').toUpperCase() === slotUp)
            || { slot, material: 'PLA', color_hex: '#5A6578', name: slot });
        const editRef = createAmsEditState(tr, slot);
        amsEditState = editRef;
        loadAmsEditorProfiles(editRef, editRef.material);
      });
    });

    const amsEditorEl = el.querySelector('#db-ams-editor');
    if (amsEditorEl && amsEditState) {
      const editRef = amsEditState;
      const closeAmsEditor = () => {
        amsEditState = null;
        amsProfReqSeq += 1;
        amsProfilesLoading = false;
        render();
      };
      el.querySelector('#db-ams-scrim')?.addEventListener('click', (e) => {
        if (e.target.id === 'db-ams-scrim') closeAmsEditor();
      });
      bindAmsSlotEditorEvents(amsEditorEl, {
        printerId,
        printerModel: dash?.printer?.model || null,
        editState: editRef,
        profiles: amsProfiles,
        onMaterialChange: (reqMat) => loadAmsEditorProfiles(editRef, reqMat),
        onProfilesLoaded: (next) => { amsProfiles = next; amsProfilesRev += 1; },
        onRender: () => render(),
        onBack: closeAmsEditor,
        onClose: closeAmsEditor,
        onLoadSlot: async (slot) => {
          amsEditState = null;
          render();
          await runControl('ams_load', { slot }, `Loading ${slot}…`);
        },
        onUnloadSlot: async (slot) => {
          amsEditState = null;
          render();
          await runControl('ams_unload', { slot }, `Unloading ${slot}…`);
        },
        onSaved: async () => {
          amsEditState = null;
          render();
          await refreshDashboard({ silent: true });
          onAmsUpdated?.(printerId);
        },
        toast,
      });
    }

    el.querySelectorAll('[data-cam-fs]').forEach((btn) => {
      btn.addEventListener('pointerdown', () => {
        const camAngles = Array.isArray(dash?.camera?.cameras) ? dash.camera.cameras : [];
        const host = root();
        const hasNativeDivFullscreen = Boolean(
          host && typeof host.requestFullscreen === 'function' && document.fullscreenEnabled !== false
        );
        if (camAngles.length > 1 && hasNativeDivFullscreen) return;
        ensureNativeFullscreenVideo();
      }, { passive: true });
    });

    el.querySelectorAll('[data-act]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const a = btn.dataset.act;
        if (a === 'close') close();
        else if (a === 'switch-printer') {
          if (onOpenPrintersList) {
            close();
            onOpenPrintersList();
          }
        } else if (a === 'open-history') {
          close();
          onOpenHistory?.({ printerId });
        } else if (a === 'cam-fullscreen') {
          enterCamFullscreen();
        } else if (a === 'exit-cam-fullscreen') {
          exitCamFullscreen();
        } else if (a === 'toggle-fs-chrome') {
          camFsChromeHidden = !camFsChromeHidden;
          const ov = $('db-cam-fs-overlay');
          if (ov) ov.classList.toggle('chrome-hidden', camFsChromeHidden);
        } else if (a === 'toggle-light') {
          const next = !dash?.status?.chamber_light;
          runControl('light', { on: next }, next ? 'Chamber light on' : 'Chamber light off');
        } else if (a === 'toggle-maint') {
          maintOpen = !maintOpen;
          render();
          emitNavState();
        } else if (a === 'open-temps') {
          maintOpen = true;
          render();
          emitNavState();
          requestAnimationFrame(() => {
            $('db-maint-card')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
          });
        } else if (a === 'ams-unload-active') {
          const activeSlot = dash?.status?.active_slot;
          runControl('ams_unload', activeSlot ? { slot: activeSlot } : {}, activeSlot ? `Unloading ${activeSlot}…` : 'Unloading filament…');
        } else if (a === 'manual-pull-done') {
          manualPullSlots = null;
          runControl('ams_control', { param: 'done' }, 'Manual pull confirmed');
        } else if (a === 'toggle-follow') {
          followLive = !followLive;
          sync3DToLiveProgress();
        } else if (a === 'toggle-slice-color') {
          sliceColorMode = sliceColorMode === 'feature' ? 'filament' : 'feature';
          render();
          sync3DToLiveProgress();
        } else if (a === 'toggle-autopower') {
          const next = !dash?.auto_power?.enabled;
          updateAutoPower({ enabled: next }, next ? 'Auto power-off enabled' : 'Auto power-off disabled');
        } else if (a === 'cancel-autopower') {
          updateAutoPower({ cancel_countdown: true }, 'Auto power-off countdown cancelled');
        } else if (a === 'toggle-ap-rules') {
          autoPowerExpanded = !autoPowerExpanded;
          render();
        } else if (a === 'cancel-confirm') {
          confirmAction = null;
          render();
        } else if (a === 'install-ffmpeg') {
          runDashboardInstallFfmpeg();
        } else if (a === 'copy-ffmpeg-hint') {
          const hint = desktopCaps?.manual_hint || '';
          if (hint) {
            navigator.clipboard?.writeText?.(hint).then(
              () => toast(`Copied: ${hint}`, 2200),
              () => toast(hint, 3000),
            );
          }
        } else if (a === 'onboard-cloud') {
          if (onOpenCloudLogin) onOpenCloudLogin();
          else { close(); onOpenPrintersList?.({ mode: 'select' }); }
        } else if (a === 'onboard-lan') {
          if (onAddLanPrinter) onAddLanPrinter();
          else { close(); onOpenPrintersList?.({ mode: 'select', openAddForm: true }); }
        } else if (a === 'do-confirm' && confirmAction) {
          const ca = confirmAction;
          runControl(ca.action, ca.payload, `${ca.confirmLabel} sent`);
        }
      });
    });
  }

  // Close on scrim click or Escape
  const sc = scrim();
  if (sc) sc.addEventListener('click', () => close());
  window.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && isOpen) {
      if (amsEditState) { amsEditState = null; amsProfReqSeq += 1; amsProfilesLoading = false; render(); }
      else if (camFullscreen) exitCamFullscreen();
      else close();
    }
  });
  document.addEventListener('fullscreenchange', () => {
    if (camFullscreen && !document.fullscreenElement) {
      camFullscreen = false;
      camFsChromeHidden = false;
      render();
    }
  });

  return {
    open,
    close,
    isOpen: () => isOpen,
    refresh: () => isOpen && refreshDashboard({ silent: true }),
  };
}
