// BamBuild Phase 1 — Unified Print Drawer, Inline Slice Breakdown, AMS Profile Editor & Host Pipeline
import { createProgressBarManager } from './progress_bar.js';
import { chevronHtml, openAccordion, closeAccordion, animateAccordionsIn, openSheet, closeSheet } from './ui_motion.js';
import { acceptRevision, escHtml as esc, fmtDuration, safeCssColor, showToast } from './shared/utils.js';
import { resolveSliceProgressSurface } from './shared/slice_progress_state.js';
import { apiGet, apiPost, apiDelete } from './shared/api.js';
import {
  normalizeVideoMode,
  videoSummaryLabel,
  autoPowerSummaryLabel,
  calibrationSummaryLabel,
  renderVideoOptionPanel,
  renderAutoPowerOptionPanel,
  renderCalibrationOptionPanel,
  renderOptionsGridHtml,
  bindOptionsGridEvents,
} from './options_grid.js';
import {
  amsSpoolLabel,
  loadFilamentProfiles,
  createAmsEditState,
  renderAmsTrayListHtml,
  bindAmsTrayListEvents,
  renderAmsSlotEditorHtml,
  bindAmsSlotEditorEvents,
} from './ams_editor.js';
import {
  bedPreheatPresets,
  groupAmsTraysByUnit,
  isPrinterBusyState,
  printerAssetForModel,
  printerStatusMeta,
  shouldGroupAmsTrays,
} from './shared/printer_ui_helpers.js';

function fmtTime(sec) {
  return fmtDuration(sec, { empty: '—', minMinutes: true });
}

function fmtFinishClock(remainingMin) {
  if (remainingMin == null || Number.isNaN(Number(remainingMin)) || Number(remainingMin) <= 0) return '';
  const mins = Math.round(Number(remainingMin));
  const eta = new Date(Date.now() + mins * 60000);
  const clock = eta.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  return `Finishes ~${clock} (${fmtTime(mins * 60)} left)`;
}

export function resolvePrintCtaTitle({ resolvedTransport, isRemote = false, amsOffline = false, printerName = 'Printer' } = {}) {
  if (resolvedTransport === 'manual_handoff') {
    return isRemote ? 'Prepare Print File' : 'Slice & Open in Bambu Studio';
  }
  return amsOffline ? 'Print via External Spool' : `Print on ${printerName}`;
}

export function createPrintUI(ctx) {
  const {
    $, getState, getEffectiveNav, onNavigate, toast, onStateUpdated, onShowViolation3D, onShowLintFinding, onSplitByColor,
    onSwitchToSliced, onSwitchToModel, onOpenPlateEditRefresh, onSelectPlate, onOpenDashboard,
    onPrintersChanged, onAmsUpdated, onNavStateChange, isHistorySlicerActive, onExitHistorySlicer, isPlateLoading, canvasProgress, progMgr: sharedProgMgr, isRemoteClient,
  } = ctx;

  let cachedIsRemote = null;
  function isRemoteClientSession() {
    const ext = typeof isRemoteClient === 'function' ? isRemoteClient() : null;
    if (typeof ext === 'boolean') return ext;
    if (typeof cachedIsRemote === 'boolean') return cachedIsRemote;
    const aj = getActiveJob();
    if (aj?.remote === true) return true;
    if (!aj?.handoff_file && aj?.handoff_download_url) return true;
    try {
      const h = String(window?.location?.hostname || '').trim().toLowerCase();
      if (h && !['127.0.0.1', 'localhost', '::1', '[::1]'].includes(h)) return true;
    } catch (_) {}
    return false;
  }

  function currentNav() {
    if (getEffectiveNav) return getEffectiveNav();
    const st = getState();
    return {
      world: st?.world === 'assembly' ? 'assembly' : 'print',
      projectId: st?.active_project_id || st?.assembly_project_id || null,
      plateId: st?.active_plate_id || null,
      plateView: st?.plate_view || '3d_model',
    };
  }

  function describeSliceTarget(pid, evOrRun = null) {
    const st = getState();
    const pl = (st?.plates || []).find((p) => p.id === pid);
    if (pl) {
      const proj = (st?.projects || []).find((pr) => pr.id === pl.project_id);
      const pName = proj?.name || pl.project_name || '';
      const plNum = pl.plate_num || evOrRun?.plate_num || 1;
      if (pName) return `${pName} · Plate ${plNum}`;
    }
    if (evOrRun?.plate_label) return evOrRun.plate_label;
    return `Plate ${evOrRun?.plate_num || 1}`;
  }

  let drawerOpen = false;
  let subView = 'main'; // 'main' | 'ams_list' | 'ams_edit' | 'printers'
  let printersListMode = 'select'; // 'select' (picker) | 'dashboard' (switch dashboard printer)
  let printersListFromDrawer = false; // true when entered from Print Drawer's printer card
  let printersOverview = null; // cached /api/printers/overview list for rich live status in multi-printer list
  let addPrinterOpen = false;
  let addPrinterSaving = false;
  let syncingCloudPrinters = false;
  let scanningLanPrinters = false;
  let discoveredLanPrinters = null; // null = not scanned yet, [] or [...] after scan
  let discoveredLanNote = '';
  let addPrinterModels = null;
  let addPrinterDraft = { name: '', model: 'P1S', ip: '', serial: '' };
  let confirmRemovePrinterId = null;
  let selectingPrinterId = null;
  let skipNextActivePrinterRefreshFor = null;
  let cloudAuth = null; // { signed_in, email, has_token, pending_verification, verification_type, remote }
  let cloudModalOpen = false;
  let cloudModalStep = 'login'; // 'login' | 'verify'
  let cloudModalBusy = false;
  let cloudModalError = '';
  let cloudModalMessage = '';
  let cloudModalVerifyType = 'email_code';
  let cloudModalEmail = '';
  let slicerEnginesReady = null; // null = unchecked, true = >=1 slicer available, false = 0 available
  let slicerEnginesCheckedAt = 0;
  let editState = null;
  let profilesCache = [];
  let profilesLoading = false;
  let printCtx = null;
  const ctxCacheByPlate = new Map(); // `${plateId}::${printerId}` -> last PrintContext (instant 0ms open on revisit!)

  function ctxCacheKey(plateId, printerId = null) {
    if (!plateId) return null;
    const pid = printerId || getState()?.selected_printer_id || '';
    return `${plateId}::${pid}`;
  }
  let breakdownOpen = false;
  let featureMode = 'time'; // 'time' | 'weight'
  let warningsOpen = false;
  const openIssueClusters = new Set();
  const showAllClusters = new Set();
  let openAmsDropdownKey = null;
  let openOptPop = null; // null | 'video' | 'auto_power' | 'calib' | 'preheat' | 'plate'
  let animateOptPop = null; // tracks freshly opened tile for smooth enter animation without re-animating on inner clicks
  const wakingPrinters = new Set();
  let autoPowerRulesOpen = false;
  let sliceQueue = { running: null, queued: [], queued_count: 0, by_plate: {} };
  const queueRevTracker = { bootId: null, rev: -1 };
  let plateLoadingFlag = false;
  let lastRunningSliceKey = null;
  let lastRunningPlateId = null;
  let loading3DPlateId = null;
  const activeJobByPrinter = new Map(); // printerId -> job
  let livePrinterStatus = null;
  let pollTimer = null;
  let bgStatusTimer = null;
  const progMgr = sharedProgMgr || createProgressBarManager();

  function getActiveJob(pid = null) {
    const k = pid || resolvePrinterId();
    return k ? (activeJobByPrinter.get(k) || null) : null;
  }

  function setActiveJob(pid, job) {
    const k = pid || resolvePrinterId();
    if (!k) return;
    if (job) activeJobByPrinter.set(k, job);
    else activeJobByPrinter.delete(k);
  }

  function canonicalSliceKey(k) {
    if (k == null) return null;
    return Array.isArray(k) ? JSON.stringify(k) : String(k);
  }

  function sliceTimeoutMs(job = null) {
    return Math.max(15000, Number(job?.timeout_s || printCtx?.timeouts?.slice_s || 300) * 1000);
  }

  function sliceSteps(job = null) {
    return [
      { id: 'slicing', timeoutMs: sliceTimeoutMs(job) },
      { id: 'parsing', timeoutMs: 45000 },
      { id: 'load_3d', timeoutMs: 60000 },
    ];
  }

  function getPlateSliceJob(plateId = null) {
    const pid = plateId || getState()?.active_plate_id || null;
    if (!pid) return null;
    return sliceQueue?.by_plate?.[pid] || null;
  }

  function applySliceQueue(sq, { fromHttp = false } = {}) {
    if (!sq || typeof sq !== 'object') return false;
    if (!acceptRevision(queueRevTracker, sq.queue_boot_id, sq.queue_rev)) return false;
    const prevRunPid = lastRunningPlateId;
    const prevRunKey = lastRunningSliceKey;
    const nextQueued = Array.isArray(sq.queued) ? sq.queued : [];
    // Backwards-safe fallback for any snapshot without queue_rev
    if (fromHttp && sq.queue_rev == null && !sq.running && sliceQueue.running && nextQueued.some((q) => q.plate_id === sliceQueue.running.plate_id)) {
      return false;
    }
    sliceQueue = {
      running: sq.running || null,
      queued: nextQueued,
      queued_count: Number(sq.queued_count || nextQueued.length || 0),
      by_plate: sq.by_plate || {},
    };
    const run = sliceQueue.running;
    if (run && run.plate_id) {
      const skey = sliceTrackKey(run.plate_id);
      const runKeyStr = canonicalSliceKey(run.slice_key);
      const isNewJob = Boolean(prevRunKey && runKeyStr && prevRunKey !== runKeyStr && prevRunPid === run.plate_id);
      if (isNewJob) progMgr.clear(skey);
      // Seed monotonic 3-step bar (slicing + parsing + load_3d) via SSOT ensureSliceTrack
      ensureSliceTrack(run.plate_id, run);
      lastRunningPlateId = run.plate_id;
      lastRunningSliceKey = runKeyStr || prevRunKey || null;
    } else if (nextQueued.length === 1 && nextQueued[0]?.plate_id) {
      // Single item just enqueued into an idle worker — start its monotonic progress immediately!
      const q0 = nextQueued[0];
      ensureSliceTrack(q0.plate_id, q0);
    } else {
      if (prevRunPid && prevRunPid !== loading3DPlateId) {
        const oldKey = sliceTrackKey(prevRunPid);
        const ctrl = progMgr.get(oldKey);
        if (ctrl && ctrl.getStatus() === 'running') progMgr.clear(oldKey);
      }
      lastRunningPlateId = null;
      lastRunningSliceKey = null;
    }
    updateAutoSlicePill();
    if (drawerOpen) renderDrawer();
    return true;
  }

  async function cancelPlateSlice(plateId = null) {
    try {
      const targetPid = plateId || sliceQueue.running?.plate_id || getState()?.active_plate_id || null;
      if (targetPid) progMgr.clear(sliceTrackKey(targetPid));
      const res = await apiPost('/api/slice/cancel', { plate_id: targetPid });
      if (res.queue) applySliceQueue(res.queue);
      toast('Slice cancelled', 1600);
    } catch (e) {
      toast(`Cancel failed: ${e.message}`, 2400);
    }
  }

  async function prioritizePlateSlice(plateId) {
    if (!plateId) return;
    try {
      const res = await apiPost('/api/slice/prioritize', { plate_id: plateId });
      if (res.queue) applySliceQueue(res.queue);
      toast('Prioritized slice', 1600);
    } catch (e) {
      toast(`Prioritize failed: ${e.message}`, 2400);
    }
  }

  function bootTrackKey(prId) {
    return `boot:${prId || 'default'}`;
  }

  function sliceTrackKey(plateId) {
    return `slice:${plateId || getState()?.active_plate_id || 'active'}`;
  }

  function pipeTrackKey(job) {
    return `pipe:${job?.id || job?.printer_id || 'job'}`;
  }

  function filamentSlotKey(m) {
    if (m?.slot_key) return String(m.slot_key);
    const fid = m?.filament_id != null ? Number(m.filament_id) : (Number(m?.model_idx ?? 0) + 1);
    return `fil_${Number.isFinite(fid) && fid >= 1 ? Math.trunc(fid) : 1}`;
  }

  function filamentIdFor(m) {
    if (m?.filament_id != null && Number.isFinite(Number(m.filament_id))) return Math.trunc(Number(m.filament_id));
    return Math.max(1, Math.trunc(Number(m?.model_idx ?? 0)) + 1);
  }

  const opts = {
    video: { mode: 'hifps', hifps: true, fail_only: false },
    auto_power: { enabled: false, delay_min: 60, cool_nozzle_c: 50 },
    calib: {},
  };

  let hydratedVideoForPrinterId = null;
  let hydratedCalibForPrinterId = null;
  let calibSchema = null;
  const calibByPrinter = new Map();
  const calibConfirmedByPrinter = new Map();
  const calibSaveChainByPrinter = new Map();
  const calibInFlightByPrinter = new Map();
  const preheatByPrinter = new Map(); // printerId -> { enabled, temp_c, duration_min, chamber_temp_c, touched }
  const timelapseByPrinter = new Map(); // printerId -> boolean

  function defaultPreheatState() {
    return { enabled: false, temp_c: 100, duration_min: 30, chamber_temp_c: 0, touched: false };
  }

  function ensurePreheatEntry(pid = null) {
    const k = pid || resolvePrinterId();
    if (!k) return defaultPreheatState();
    let entry = preheatByPrinter.get(k);
    if (!entry) {
      entry = defaultPreheatState();
      preheatByPrinter.set(k, entry);
    }
    return entry;
  }

  function getEffectivePreheat(pid = null, caps = null) {
    const k = pid || resolvePrinterId();
    const raw = (k && preheatByPrinter.get(k)) || defaultPreheatState();
    const c = caps || (printCtx?.printer?.id === k ? printCtx?.printer?.capabilities : null) || {};
    const maxBed = Number(c.max_bed_temp_c);
    const effTemp = (Number.isFinite(maxBed) && maxBed > 0 && raw.temp_c > maxBed) ? maxBed : raw.temp_c;
    let effChamber = 0;
    if (c.chamber_heater) {
      const rawChm = Number(raw.chamber_temp_c || 0);
      const maxChm = Number(c.chamber_temp_max_c ?? c.max_chamber_temp_c);
      effChamber = (Number.isFinite(maxChm) && maxChm > 0 && rawChm > maxChm) ? maxChm : rawChm;
    }
    return {
      enabled: Boolean(raw.enabled),
      temp_c: effTemp,
      duration_min: Number(raw.duration_min || 30),
      chamber_temp_c: effChamber,
      touched: Boolean(raw.touched),
    };
  }

  function getTimelapse(pid = null) {
    const k = pid || resolvePrinterId();
    return Boolean(k && timelapseByPrinter.get(k));
  }

  function setTimelapse(pid, val) {
    const k = pid || resolvePrinterId();
    if (!k) return;
    timelapseByPrinter.set(k, Boolean(val));
  }

  function syncCachedPrinterField(pid, field, value) {
    if (!pid) return;
    const suffix = `::${pid}`;
    for (const [k, cached] of ctxCacheByPlate.entries()) {
      if (cached && (cached.printer?.id === pid || String(k).endsWith(suffix))) {
        cached[field] = value && typeof value === 'object' ? { ...value } : value;
      }
    }
    if (printCtx?.printer?.id === pid) {
      printCtx[field] = value && typeof value === 'object' ? { ...value } : value;
    }
  }

  function invalidatePrinterCache(pid = null) {
    if (!pid) {
      ctxCacheByPlate.clear();
      return;
    }
    const suffix = `::${pid}`;
    for (const [k, cached] of ctxCacheByPlate.entries()) {
      if (cached?.printer?.id === pid || String(k).endsWith(suffix)) {
        ctxCacheByPlate.delete(k);
      }
    }
  }

  function evictPrinterState(pid) {
    if (!pid) return;
    calibByPrinter.delete(pid);
    calibConfirmedByPrinter.delete(pid);
    calibSaveChainByPrinter.delete(pid);
    calibInFlightByPrinter.delete(pid);
    preheatByPrinter.delete(pid);
    timelapseByPrinter.delete(pid);
    activeJobByPrinter.delete(pid);
    wakingPrinters.delete(pid);
    invalidatePrinterCache(pid);
    if (hydratedVideoForPrinterId === pid) hydratedVideoForPrinterId = null;
    if (hydratedCalibForPrinterId === pid) hydratedCalibForPrinterId = null;
    if (printCtx?.printer?.id === pid) printCtx = null;
  }

  function syncCachedCalibForPrinter(pid, calib, schema) {
    if (!pid || !calib || typeof calib !== 'object') return;
    const calibCopy = { ...calib };
    const schemaCopy = Array.isArray(schema) ? schema.slice() : null;
    const suffix = `::${pid}`;
    for (const [k, cached] of ctxCacheByPlate.entries()) {
      if (cached && (cached.printer?.id === pid || String(k).endsWith(suffix))) {
        cached.calib = { ...calibCopy };
        if (schemaCopy !== null) cached.calib_schema = schemaCopy.slice();
      }
    }
    if (printCtx?.printer?.id === pid) {
      printCtx.calib = { ...calibCopy };
      if (schemaCopy !== null) printCtx.calib_schema = schemaCopy.slice();
    }
  }

  function hydratePrinterAutomationOpts(ctx, { fromCache = false } = {}) {
    const pid = ctx?.printer?.id || null;
    const rawMode = ctx?.video?.mode;
    const vMode = typeof rawMode === 'string' ? rawMode.trim().toLowerCase() : '';
    if (vMode === 'hifps' || vMode === 'hifps_fail' || vMode === 'off') {
      opts.video.mode = vMode;
      opts.video.hifps = vMode !== 'off';
      opts.video.fail_only = vMode === 'hifps_fail';
      hydratedVideoForPrinterId = pid;
    }
    if (ctx?.auto_power && typeof ctx.auto_power === 'object') {
      opts.auto_power = {
        ...ctx.auto_power,
        enabled: Boolean(ctx.auto_power.enabled),
        delay_min: Number(ctx.auto_power.delay_min ?? 60),
        cool_nozzle_c: Number(ctx.auto_power.cool_nozzle_c ?? 50),
      };
    }
    // Never overwrite a newer per-printer calibration entry with a stale plate cache or while saves are in flight
    const hasPendingSave = Boolean(pid && (calibInFlightByPrinter.get(pid) || 0) > 0);
    const existing = pid ? calibByPrinter.get(pid) : null;
    if ((fromCache && existing) || hasPendingSave) {
      if (existing) {
        opts.calib = { ...existing.calib };
        calibSchema = Array.isArray(existing.schema) ? existing.schema.slice() : null;
        hydratedCalibForPrinterId = pid;
      }
      return;
    }
    if (Array.isArray(ctx?.calib_schema)) {
      calibSchema = ctx.calib_schema.slice();
    }
    if (ctx?.calib && typeof ctx.calib === 'object') {
      opts.calib = { ...ctx.calib };
      if (pid) {
        hydratedCalibForPrinterId = pid;
        const entry = {
          calib: { ...ctx.calib },
          schema: Array.isArray(calibSchema) ? calibSchema.slice() : null,
        };
        calibByPrinter.set(pid, entry);
        calibConfirmedByPrinter.set(pid, {
          calib: { ...entry.calib },
          schema: entry.schema ? entry.schema.slice() : null,
        });
        syncCachedCalibForPrinter(pid, entry.calib, entry.schema);
      }
    }
  }

  function hasHostVideoCapability() {
    return Boolean(printCtx?.printer?.capabilities?.host_video_capture || printCtx?.video?.ffmpeg_available);
  }

  function autoPowerClosedLabel() {
    return autoPowerSummaryLabel(opts.auto_power);
  }

  // ==================== CLOSED-FORM OPTION SUMMARIES (AC-8) ====================

  function videoClosedLabel() {
    const hostCap = hasHostVideoCapability();
    const pid = printCtx?.printer?.id || resolvePrinterId();
    return videoSummaryLabel({
      mode: normalizeVideoMode(opts.video),
      timelapse: getTimelapse(pid),
      hostCap,
    });
  }

  function calibClosedLabel() {
    return calibrationSummaryLabel(opts.calib, calibSchema);
  }

  function preheatClosedLabel() {
    const pid = printCtx?.printer?.id || resolvePrinterId();
    const caps = printCtx?.printer?.capabilities || {};
    const ph = getEffectivePreheat(pid, caps);
    const chmT = caps.chamber_heater ? Number(ph.chamber_temp_c || 0) : 0;
    if (ph.enabled && chmT > 0) return `${ph.temp_c}° · C${chmT}°`;
    if (ph.enabled) return `${ph.temp_c}° · ${ph.duration_min}m`;
    if (chmT > 0) return `Chamber ${chmT}°C`;
    return 'Off';
  }

  // ==================== TOPBAR PRINT BUTTON & AUTO-SLICE PILL ====================

  function isPrinterActivelyPrinting() {
    const st = livePrinterStatus || printCtx?.status || null;
    if (st && st.connected) {
      return isPrinterBusyState(st, { requireConnected: true });
    }
    const aj = getActiveJob();
    return Boolean(aj && aj.state === 'printing');
  }

  function resolvePrinterId() {
    return getState()?.selected_printer_id
      || printCtx?.printer?.id
      || printCtx?.printers?.[0]?.id
      || printersOverview?.[0]?.id
      || null;
  }

  async function pollBackgroundPrinterStatus() {
    if (drawerOpen || document.hidden) return;
    try {
      const prId = resolvePrinterId();
      if (!prId) return;
      const data = await apiGet(`/api/printers/${encodeURIComponent(prId)}/status`);
      if (prId !== resolvePrinterId()) return;
      if (data.status) livePrinterStatus = data.status;
      if (data.job !== undefined) setActiveJob(prId, data.job);
      updateTopbarPrintBtn();
    } catch (_) {
      // Quietly ignore transient offline/gateway errors during background poll
    }
  }

  function ensureBgStatusPoll() {
    if (bgStatusTimer) return;
    pollBackgroundPrinterStatus();
    bgStatusTimer = setInterval(pollBackgroundPrinterStatus, 12000);
  }

  function updateTopbarPrintBtn() {
    const btn = $('btn-top-print');
    if (!btn) return;
    if (isHistorySlicerActive?.()) {
      btn.classList.add('hidden');
      return;
    }
    const st = getState();
    const nav = currentNav();
    const inPrint = Boolean(st && nav.world === 'print');
    btn.classList.toggle('hidden', !inPrint);
    if (!inPrint) return;
    ensureBgStatusPoll();

    btn.classList.remove('print-active', 'print-printing', 'print-err', 'print-ready', 'is-pending');
    const j = getActiveJob();
    const pSt = livePrinterStatus || printCtx?.status || null;
    const isPipelineActive = Boolean(j && ['booting', 'slicing', 'verifying_ams', 'preheating', 'sending'].includes(j.state));
    const isActivelyPrinting = isPrinterActivelyPrinting();
    const plateBusy = Boolean((plateLoadingFlag || isPlateLoading?.()) && !isPipelineActive && !isActivelyPrinting);
    const effPid = nav.plateId || st.active_plate_id || null;
    const navPlate = (st.plates || []).find((p) => p.id === effPid);
    const navHasSlice = navPlate
      ? Boolean(navPlate.has_gcode || (effPid === st.active_plate_id && st.has_slice))
      : Boolean(st.has_slice);
    btn.disabled = plateBusy;
    if (plateBusy) {
      btn.classList.add('is-pending');
      btn.innerHTML = `<span>Print</span>`;
      btn.title = 'Loading plate…';
    } else if (isPipelineActive) {
      btn.classList.add('print-active');
      btn.innerHTML = `<span class="pd-mini-spin white"></span><span>${esc(j.verb || 'Starting…')}</span>`;
      btn.title = 'Print pipeline active — click to view progress';
    } else if (isActivelyPrinting) {
      btn.classList.add('print-printing');
      const pct = (pSt && pSt.connected && Number.isFinite(Number(pSt.progress)) && Number(pSt.progress) > 0 && Number(pSt.progress) < 100)
        ? ` ${Math.round(Number(pSt.progress))}%`
        : '';
      btn.innerHTML = `<span class="pd-live-dot"></span><span>Printing${pct}</span>`;
      btn.title = 'Printer is printing — click to view status & dashboard';
    } else if (j && j.state === 'failed') {
      btn.classList.add('print-err');
      btn.innerHTML = `<span>Print</span><span class="pd-err-badge">!</span>`;
      btn.title = 'Last print failed — click for details';
    } else if (navHasSlice && nav.plateView === '3d_sliced') {
      btn.classList.add('print-ready');
      btn.innerHTML = `<span>Print</span>`;
      btn.title = 'Open Print & AMS Drawer';
    } else {
      btn.innerHTML = `<span>Print</span>`;
      btn.title = 'Open Print & AMS Drawer';
    }
    updateAutoSlicePill();
  }

  function ensureSliceTrack(pid, runObj = null) {
    if (!pid) return null;
    const skey = sliceTrackKey(pid);
    const existing = progMgr.get(skey);
    const job = runObj || (sliceQueue.running?.plate_id === pid ? sliceQueue.running : null) || getPlateSliceJob(pid);
    if (existing && existing.isActive()) {
      if (job?.phase === 'parsing' && existing.getStatus() === 'running') {
        existing.setActiveStep('parsing');
      }
      return skey;
    }
    const ctrl = progMgr.ensure(skey, {
      steps: sliceSteps(job),
      initialElapsedMs: Math.max(0, Number(job?.elapsed_s || 0) * 1000),
    });
    if (job?.phase === 'parsing' && ctrl.getStatus() === 'running') {
      ctrl.setActiveStep('parsing');
    }
    return skey;
  }

  function updateAutoSlicePill() {
    const pill = $('autoslice-pill');
    const st = getState();
    const run = sliceQueue.running;
    const nav = currentNav();
    const effActivePid = nav.plateId || st?.active_plate_id || null;
    const runPid = run?.plate_id || null;
    const queuedForActive = (sliceQueue.queued || []).find((q) => q.plate_id === effActivePid) || null;
    const runKey = runPid ? ensureSliceTrack(runPid, run) : null;
    const skey = runKey || (effActivePid ? sliceTrackKey(effActivePid) : null);
    const sCtrl = skey ? progMgr.get(skey) : null;
    const runningAnim = Boolean(sCtrl && sCtrl.isActive());
    const activePlateAnim = Boolean(effActivePid && progMgr.get(sliceTrackKey(effActivePid))?.isActive());
    const navPlate = (st?.plates || []).find((p) => p.id === effActivePid);
    const effHasSlice = navPlate
      ? Boolean(navPlate.has_gcode || (effActivePid === st?.active_plate_id && st?.has_slice))
      : Boolean(st?.has_slice);

    const surf = resolveSliceProgressSurface({
      nav,
      activePlateId: effActivePid,
      runningPlateId: runPid,
      loading3DPlateId,
      hasSlice: effHasSlice,
      activePlateAnim,
      runningAnim,
      queuedForActive: Boolean(queuedForActive),
      drawerOpen,
      drawerPlateId: printCtx?.plate?.id || null,
      canvasLoadVisible: Boolean(canvasProgress?.isVisible?.() && canvasProgress?.isOwner?.('load')),
    });

    if (canvasProgress) {
      if (surf.showCenterCard) {
        const cp = canvasProgress.claim('slice');
        if (cp) {
          const titleEl = cp.title;
          const subEl = cp.sub;
          const fillEl = cp.fill;
          const pctEl = cp.pct;
          const actsEl = cp.acts;
          const prioBtn = $('btn-cp-prioritize');
          const cancelBtn = $('btn-cp-cancel');
          const actKey = surf.centerTrackPlateId ? ensureSliceTrack(surf.centerTrackPlateId) : skey;
          const actCtrl = actKey ? progMgr.get(actKey) : null;
          if (surf.waitingOnOtherPlate) {
            progMgr.unbindElements?.(fillEl, pctEl);
            if (titleEl) titleEl.textContent = 'Queued to slice…';
            const otherPl = (st?.plates || []).find((p) => p.id === runPid);
            const otherLbl = otherPl?.name || run?.plate_label || `Plate ${run?.plate_num || 1}`;
            if (subEl) subEl.textContent = `Behind ${otherLbl}`;
            if (pctEl) pctEl.textContent = 'Queued';
            if (fillEl) fillEl.style.transform = 'scaleX(0.06)';
            if (actsEl) actsEl.classList.remove('hidden');
            if (prioBtn) { prioBtn.classList.remove('hidden'); prioBtn.dataset.plateId = effActivePid || ''; }
            if (cancelBtn) { cancelBtn.classList.remove('hidden'); cancelBtn.dataset.plateId = effActivePid || ''; }
          } else {
            const curPlate = (st?.plates || []).find((p) => p.id === effActivePid);
            const lbl = curPlate ? `Slicing Plate ${curPlate.plate_num || 1}…` : 'Slicing plate…';
            if (titleEl) titleEl.textContent = lbl;
            if (subEl) subEl.textContent = surf.activePlateLoading3D ? 'Loading 3D toolpaths…' : (run?.stage || 'Starting slicer…');
            if (prioBtn) prioBtn.classList.add('hidden');
            const hideCancel = surf.activePlateLoading3D || (actCtrl?.getStatus() === 'completing');
            if (cancelBtn) {
              cancelBtn.classList.toggle('hidden', hideCancel);
              cancelBtn.dataset.plateId = effActivePid || runPid || '';
            }
            if (actsEl) actsEl.classList.toggle('hidden', hideCancel);
            if (actKey && progMgr.get(actKey)) {
              progMgr.bind(actKey, fillEl, pctEl);
            }
          }
        }
      } else {
        canvasProgress.release('slice');
      }
    }

    if (!pill) return;
    pill.classList.toggle('hidden', !surf.showPill);
    if (surf.showPill) {
      const pillPid = surf.pillTrackPlateId || runPid;
      const pillJob = (run && (!pillPid || run.plate_id === pillPid))
        ? run
        : (getPlateSliceJob(pillPid) || run);
      const jumpBtn = $('as-jump');
      if (jumpBtn) {
        const phaseVerb = (pillPid && loading3DPlateId === pillPid)
          ? 'Loading'
          : (pillJob?.phase === 'parsing' ? 'Parsing' : 'Slicing');
        jumpBtn.textContent = `${phaseVerb} ${describeSliceTarget(pillPid, pillJob)}…`;
        jumpBtn.dataset.plateId = pillPid || '';
      }
      const fill = pill.querySelector('.as-fill');
      const pct = pill.querySelector('.as-pct');
      const qBadge = $('as-q-badge');
      if (qBadge) {
        const qn = sliceQueue.queued_count || 0;
        qBadge.classList.toggle('hidden', qn <= 0);
        if (qn > 0) qBadge.textContent = `+${qn}`;
      }
      const pillKey = pillPid ? ensureSliceTrack(pillPid, pillJob) : skey;
      if (pillKey && progMgr.get(pillKey)) {
        progMgr.bind(pillKey, fill, pct);
      }
    }
  }

  // ==================== OPEN / CLOSE & POLLING ====================

  async function refreshCloudStatus() {
    try {
      const data = await apiGet('/api/cloud/status');
      cloudAuth = {
        signed_in: Boolean(data?.signed_in),
        email: data?.email || null,
        has_token: Boolean(data?.has_token),
        pending_verification: Boolean(data?.pending_verification),
        verification_type: data?.verification_type || null,
        remote: false,
      };
    } catch (e) {
      if (String(e?.message || '').toLowerCase().includes('localhost')) {
        cloudAuth = { signed_in: false, email: null, has_token: false, remote: true };
      } else if (!cloudAuth) {
        cloudAuth = { signed_in: false, email: null, has_token: false, remote: isRemoteClientSession() };
      }
    }
    if (drawerOpen && (subView === 'printers' || !printCtx?.printer)) renderDrawer();
    return cloudAuth;
  }

  async function ensureSlicerReadiness(force = false) {
    const now = Date.now();
    if (!force && slicerEnginesReady !== null && (now - slicerEnginesCheckedAt) < 30000) {
      return slicerEnginesReady;
    }
    try {
      const data = await apiGet('/api/slicer/engines?all=1');
      const list = Array.isArray(data?.engines) ? data.engines : [];
      slicerEnginesReady = list.some((e) => Boolean(e && e.available));
      slicerEnginesCheckedAt = Date.now();
      if (drawerOpen && subView === 'main') renderDrawer();
    } catch (_) {
      // Non-fatal; leave unknown rather than showing a false alarm
    }
    return slicerEnginesReady;
  }

  function closeCloudLoginModal() {
    cloudModalOpen = false;
    cloudModalBusy = false;
    cloudModalError = '';
    cloudModalMessage = '';
    cloudModalStep = 'login';
    const body = $('cloud-login-body');
    if (body) body.innerHTML = '';
    $('cloud-login-scrim')?.classList.add('hidden');
    $('cloud-login-modal')?.classList.add('hidden');
  }

  function openCloudLoginModal() {
    if (cloudAuth?.remote || isRemoteClientSession()) {
      toast('Bambu Cloud sign-in is only available directly on localhost', 3200);
      return;
    }
    cloudModalOpen = true;
    cloudModalStep = 'login';
    cloudModalBusy = false;
    cloudModalError = '';
    cloudModalMessage = '';
    $('cloud-login-scrim')?.classList.remove('hidden');
    $('cloud-login-modal')?.classList.remove('hidden');
    renderCloudLoginModal();
  }

  async function handleCloudSignInSuccess(res, fallbackEmail) {
    const syncedN = Number(res?.synced_count ?? (Array.isArray(res?.printers) ? res.printers.length : 0));
    cloudAuth = {
      signed_in: true,
      email: res?.email || fallbackEmail || null,
      has_token: true,
      pending_verification: false,
      verification_type: null,
      remote: false,
    };
    closeCloudLoginModal();
    await refreshPrintersOverview();
    onPrintersChanged?.();
    if (drawerOpen) {
      if (subView === 'main') {
        await refreshContext().catch(() => {});
      } else {
        renderDrawer();
      }
    }
    toast(
      syncedN > 0
        ? `Signed in to Bambu Cloud — synced ${syncedN} printer${syncedN === 1 ? '' : 's'}`
        : 'Signed in to Bambu Cloud',
      3200,
    );
  }

  function renderCloudLoginModal() {
    const body = $('cloud-login-body');
    if (!body || !cloudModalOpen) return;
    if (cloudModalStep === 'verify') {
      const isTfa = cloudModalVerifyType === 'tfa';
      body.innerHTML = `
        <p class="cl-desc">${esc(cloudModalMessage || (isTfa ? 'Enter the 6-digit code from your authenticator app.' : 'Enter the verification code sent to your email.'))}</p>
        ${cloudModalError ? `<div class="cl-notice err">${esc(cloudModalError)}</div>` : ''}
        <form class="cl-form" id="cl-verify-form" autocomplete="off">
          <label class="cl-field">
            <span>${isTfa ? 'Authenticator Code' : 'Email Verification Code'}</span>
            <input type="text" id="cl-code" inputmode="numeric" autocomplete="one-time-code" maxlength="16" required placeholder="6-digit code" ${cloudModalBusy ? 'disabled' : ''} />
          </label>
          <div class="cl-acts">
            <button type="button" class="pd-edit-btn" id="cl-back" ${cloudModalBusy ? 'disabled' : ''}>← Back</button>
            <button type="submit" class="pd-add-pr-btn primary" id="cl-submit" ${cloudModalBusy ? 'disabled' : ''}>${cloudModalBusy ? 'Verifying…' : 'Verify'}</button>
          </div>
        </form>
      `;
      body.querySelector('#cl-back')?.addEventListener('click', () => {
        cloudModalStep = 'login';
        cloudModalError = '';
        cloudModalMessage = '';
        renderCloudLoginModal();
      });
      body.querySelector('#cl-verify-form')?.addEventListener('submit', async (e) => {
        e.preventDefault();
        if (cloudModalBusy) return;
        const codeIn = body.querySelector('#cl-code');
        const code = String(codeIn?.value || '').trim();
        if (!code) {
          cloudModalError = 'Please enter your verification code.';
          renderCloudLoginModal();
          return;
        }
        cloudModalBusy = true;
        cloudModalError = '';
        renderCloudLoginModal();
        try {
          const res = await apiPost('/api/cloud/verify', { code, email: cloudModalEmail });
          cloudModalBusy = false;
          if (res?.signed_in) {
            await handleCloudSignInSuccess(res, cloudModalEmail);
          } else {
            cloudModalError = res?.error || 'Verification did not complete.';
            renderCloudLoginModal();
          }
        } catch (err) {
          cloudModalBusy = false;
          cloudModalError = err?.message || 'Verification failed.';
          renderCloudLoginModal();
        }
      });
      body.querySelector('#cl-code')?.focus();
      return;
    }

    body.innerHTML = `
      <p class="cl-desc">Connect your Bambu Lab account to sync bound printers automatically. Credentials are sent directly to Bambu Cloud and never logged.</p>
      ${cloudModalError ? `<div class="cl-notice err">${esc(cloudModalError)}</div>` : ''}
      <form class="cl-form" id="cl-login-form" autocomplete="on">
        <label class="cl-field">
          <span>Bambu Account Email</span>
          <input type="email" id="cl-email" required autocomplete="username" placeholder="you@example.com" value="${esc(cloudModalEmail)}" ${cloudModalBusy ? 'disabled' : ''} />
        </label>
        <label class="cl-field">
          <span>Password</span>
          <input type="password" id="cl-password" required autocomplete="current-password" placeholder="Bambu Lab password" ${cloudModalBusy ? 'disabled' : ''} />
        </label>
        <div class="cl-acts">
          <button type="button" class="pd-edit-btn" id="cl-cancel" ${cloudModalBusy ? 'disabled' : ''}>Cancel</button>
          <button type="submit" class="pd-add-pr-btn primary" id="cl-submit" ${cloudModalBusy ? 'disabled' : ''}>${cloudModalBusy ? 'Signing in…' : 'Sign In'}</button>
        </div>
        <div class="cl-foot-note">Saved token is stored locally with owner-only (0600) permissions.</div>
      </form>
    `;
    body.querySelector('#cl-cancel')?.addEventListener('click', closeCloudLoginModal);
    body.querySelector('#cl-login-form')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (cloudModalBusy) return;
      const emailIn = body.querySelector('#cl-email');
      const pwIn = body.querySelector('#cl-password');
      const email = String(emailIn?.value || '').trim();
      const password = String(pwIn?.value || '');
      if (pwIn) pwIn.value = '';
      if (!email || !password) {
        cloudModalError = 'Email and password are required.';
        renderCloudLoginModal();
        return;
      }
      cloudModalEmail = email;
      cloudModalBusy = true;
      cloudModalError = '';
      renderCloudLoginModal();
      try {
        const res = await apiPost('/api/cloud/login', { email, password });
        cloudModalBusy = false;
        if (res?.needs_verification) {
          cloudModalStep = 'verify';
          cloudModalVerifyType = res.verification_type || 'email_code';
          cloudModalMessage = res.message || 'Verification code required.';
          renderCloudLoginModal();
          return;
        }
        if (res?.signed_in) {
          await handleCloudSignInSuccess(res, email);
          return;
        }
        cloudModalError = res?.error || 'Sign-in did not complete.';
        renderCloudLoginModal();
      } catch (err) {
        cloudModalBusy = false;
        cloudModalError = err?.message || 'Bambu Cloud sign-in failed.';
        renderCloudLoginModal();
      }
    });
    const focusTarget = cloudModalEmail ? body.querySelector('#cl-password') : body.querySelector('#cl-email');
    focusTarget?.focus();
  }

  async function signOutBambuCloud() {
    try {
      await apiPost('/api/cloud/logout', {});
      cloudAuth = { signed_in: false, email: null, has_token: false, pending_verification: false, remote: false };
      toast('Signed out of Bambu Cloud', 2200);
      await refreshPrintersOverview();
      onPrintersChanged?.();
      if (drawerOpen) renderDrawer();
    } catch (err) {
      toast(`Sign out failed: ${err.message}`, 3000);
    }
  }

  function renderOnboardingCardHtml({ idPrefix = 'pr' } = {}) {
    const remoteBlocked = Boolean(cloudAuth?.remote || isRemoteClientSession());
    return `
      <div class="pd-onboard-card">
        <div class="pd-onboard-title">Connect Your First Printer</div>
        <p class="pd-onboard-copy">Sign in to Bambu Cloud to sync your bound printers automatically, or add a printer directly on your local network.</p>
        <div class="pd-onboard-acts">
          ${remoteBlocked
            ? '<span class="muted" style="font-size:11.5px">Open BamBuild on localhost to sign in to Bambu Cloud</span>'
            : `<button type="button" class="pd-add-pr-btn primary" id="${esc(idPrefix)}-onboard-cloud">Sign in to Bambu Cloud</button>`}
          <button type="button" class="pd-edit-btn" id="${esc(idPrefix)}-onboard-lan">+ Add LAN Printer</button>
        </div>
      </div>
    `;
  }

  function renderSlicerMissingBannerHtml() {
    if (slicerEnginesReady !== false) return '';
    return `
      <div class="pd-dep-banner" role="status">
        <div class="pd-dep-banner-head">
          <strong>No slicer found — install Bambu Studio or OrcaSlicer to slice &amp; print</strong>
        </div>
        <div class="pd-dep-links">
          <a href="https://bambulab.com/en/download/studio" target="_blank" rel="noopener noreferrer">Download Bambu Studio ↗</a>
          <a href="https://github.com/SoftFever/OrcaSlicer/releases" target="_blank" rel="noopener noreferrer">Download OrcaSlicer ↗</a>
        </div>
      </div>
    `;
  }

  async function openDrawer({ speculative = true } = {}) {
    clearOverviewRetry();
    drawerOpen = true;
    subView = 'main';
    openAmsDropdownKey = null;
    openOptPop = null;
    // Reuse cached context for the active plate & printer so Print Dialog renders on frame 1 (0ms) while refreshing quietly!
    const curPlateId = getState()?.active_plate_id || null;
    const curPrinterId = getState()?.selected_printer_id || null;
    if (!printCtx || printCtx.plate?.id !== curPlateId || (curPrinterId && printCtx.printer?.id !== curPrinterId)) {
      const ck = ctxCacheKey(curPlateId, curPrinterId);
      printCtx = (ck && ctxCacheByPlate.get(ck)) || null;
      if (printCtx) hydratePrinterAutomationOpts(printCtx, { fromCache: true });
    }
    renderDrawer();
    openSheet($('print-drawer'), $('print-drawer-scrim'));
    onNavStateChange?.({ surface: 'print' });
    ensureSlicerReadiness().catch(() => {});
    refreshCloudStatus().catch(() => {});

    try {
      await refreshContext();
      const alreadyInFlight = Boolean(printCtx?.slice_job && ['running', 'queued'].includes(printCtx.slice_job.state));
      if (speculative && !alreadyInFlight && !printCtx?.slice_summary && !printCtx?.plate?.has_gcode && !(printCtx?.violations?.length)) {
        triggerSpeculativeSlice();
      }
      if (drawerOpen && printCtx?.printer && !printCtx?.status?.status_pending && !printCtx?.status?.status_refreshing) {
        refreshContext(null, { fresh: true }).catch(() => {});
      }
    } catch (e) {
      toast(`Could not load Print Drawer: ${e.message}`, 3000);
    }
    startPolling();
  }

  let overviewRetryTimer = null;
  let overviewRetryCount = 0;
  function clearOverviewRetry() {
    if (overviewRetryTimer) { clearTimeout(overviewRetryTimer); overviewRetryTimer = null; }
    overviewRetryCount = 0;
  }

  async function refreshPrintersOverview({ _fromRetry = false } = {}) {
    if (!_fromRetry) clearOverviewRetry();
    try {
      const data = await apiGet('/api/printers/overview');
      if (Array.isArray(data?.printers)) {
        printersOverview = data.printers;
        if (drawerOpen && subView === 'printers' && !selectingPrinterId && !addPrinterOpen) renderDrawer();
        const anyPending = printersOverview.some((p) => p && p.status_pending);
        if (drawerOpen && subView === 'printers' && anyPending && overviewRetryCount < 15) {
          if (overviewRetryTimer) clearTimeout(overviewRetryTimer);
          overviewRetryCount += 1;
          overviewRetryTimer = setTimeout(() => {
            overviewRetryTimer = null;
            if (drawerOpen && subView === 'printers') {
              refreshPrintersOverview({ _fromRetry: true }).catch(() => {});
            }
          }, 1500);
        } else if (!anyPending) {
          clearOverviewRetry();
        }
      }
      return printersOverview;
    } catch (_) {
      return printersOverview;
    }
  }

  async function ensurePrinterModels() {
    if (Array.isArray(addPrinterModels) && addPrinterModels.length) return addPrinterModels;
    try {
      const data = await apiGet('/api/printers/models');
      if (Array.isArray(data?.models)) {
        addPrinterModels = data.models;
        if (drawerOpen && subView === 'printers' && addPrinterOpen) renderDrawer();
      }
    } catch (_) {
      // Fallback handled gracefully in form
    }
    return addPrinterModels || [];
  }

  async function openPrintersList({ mode = 'dashboard', fromDrawer = false, openAddForm = false } = {}) {
    drawerOpen = true;
    printersListMode = mode === 'select' ? 'select' : 'dashboard';
    printersListFromDrawer = Boolean(fromDrawer);
    addPrinterOpen = Boolean(openAddForm);
    confirmRemovePrinterId = null;
    subView = 'printers';
    openAmsDropdownKey = null;
    openOptPop = null;
    if (addPrinterOpen) ensurePrinterModels();
    renderDrawer();
    openSheet($('print-drawer'), $('print-drawer-scrim'));
    onNavStateChange?.({ surface: 'printers', mode: printersListMode });
    await Promise.all([refreshPrintersOverview(), refreshCloudStatus()]);
    startPolling();
  }

  function closeDrawer() {
    const wasOpen = drawerOpen;
    drawerOpen = false;
    subView = 'main';
    addPrinterOpen = false;
    discoveredLanPrinters = null;
    discoveredLanNote = '';
    confirmRemovePrinterId = null;
    selectingPrinterId = null;
    skipNextActivePrinterRefreshFor = null;
    openAmsDropdownKey = null;
    openOptPop = null;
    if (pendingRetryTimer) { clearTimeout(pendingRetryTimer); pendingRetryTimer = null; }
    clearOverviewRetry();
    closeSheet($('print-drawer'), $('print-drawer-scrim'));
    const el = $('print-drawer');
    if (el) { el._renderedView = null; el._renderedHtml = null; }
    if (wasOpen) onNavStateChange?.(null);
    stopPolling();
    updateAutoSlicePill();
  }

  let pollTicks = 0;
  let amsStatusPolling = false;
  function startPolling() {
    stopPolling();
    pollTicks = 0;
    pollTimer = setInterval(() => {
      if (!drawerOpen) return;
      if (subView === 'printers' && addPrinterOpen) return;
      pollTicks += 1;
      const curPid = printCtx?.printer?.id || resolvePrinterId();
      const curJob = getActiveJob(curPid);
      const jobActive = Boolean(curJob && ['booting', 'slicing', 'verifying_ams', 'preheating', 'sending'].includes(curJob.state));
      const st = printCtx?.status;
      if (jobActive) {
        refreshContext().catch(() => {});
        return;
      }
      if (!st?.connected) {
        // When printer is cleanly powered off & idle, check every 12s instead of 3s to avoid unnecessary chatter
        const cleanlyOff = st?.plug_state === 'OFF' && !(curPid && wakingPrinters.has(curPid)) && !printCtx?.owned_wake;
        if (!cleanlyOff || (pollTicks % 4) === 0) {
          refreshContext().catch(() => {});
        }
        return;
      }
      if (subView === 'ams_edit' || subView === 'ams_list') {
        const pid = printCtx?.printer?.id;
        if (!pid || amsStatusPolling) return;
        amsStatusPolling = true;
        apiGet(`/api/printers/${encodeURIComponent(pid)}/status`)
          .then((res) => {
            if (!drawerOpen || !printCtx || printCtx.printer?.id !== pid) return;
            const freshSt = res?.status;
            if (!freshSt) return;
            const wasLocked = isPrinterBusyState(printCtx.status);
            printCtx.status = freshSt;
            const jobNowActive = Boolean(
              res?.job && ['booting', 'slicing', 'verifying_ams', 'preheating', 'sending'].includes(res.job.state)
            );
            if (res?.job !== undefined) setActiveJob(pid, res.job);
            const nowLocked = isPrinterBusyState(freshSt) || jobNowActive;
            if (subView === 'ams_edit' && nowLocked) {
              editState = null;
              subView = 'ams_list';
              renderDrawer();
            } else if (subView === 'ams_list' && (nowLocked !== wasLocked || jobNowActive)) {
              renderDrawer();
            }
          })
          .catch(() => {})
          .finally(() => {
            amsStatusPolling = false;
          });
      }
    }, 3000);
  }

  function stopPolling() {
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  }

  let ctxReqSeq = 0;
  let pendingRetryTimer = null;
  function applyPrintContext(data, printerId = null) {
    printCtx = data;
    if (data?.plate?.id) {
      const ck = ctxCacheKey(data.plate.id, data.printer?.id || printerId);
      if (ck) ctxCacheByPlate.set(ck, data);
    }
    if (pendingRetryTimer) { clearTimeout(pendingRetryTimer); pendingRetryTimer = null; }
    const needsQuickRetry = Boolean(
      data?.status?.status_pending || data?.status?.status_refreshing || data?.summary_pending
      || data?.lint_status === 'processing' || data?.slice_summary?.lint_status === 'processing'
    );
    if (drawerOpen && needsQuickRetry) {
      const delayMs = data?.status?.status_pending ? 350 : 900;
      pendingRetryTimer = setTimeout(() => {
        pendingRetryTimer = null;
        if (drawerOpen) refreshContext(printerId || data?.printer?.id || null).catch(() => {});
      }, delayMs);
    }
    hydratePrinterAutomationOpts(data);
    const prId = data.printer?.id || printerId || resolvePrinterId();
    if (prId) {
      if (data.job) setActiveJob(prId, data.job);
      else activeJobByPrinter.delete(prId);
      const rawPh = ensurePreheatEntry(prId);
      if (!rawPh.touched && data.preheat_default) {
        rawPh.enabled = Boolean(data.preheat_default.enabled);
        rawPh.temp_c = data.preheat_default.temp_c || 100;
        rawPh.duration_min = data.preheat_default.duration_min || 30;
        rawPh.chamber_temp_c = 0;
      }
    }
    // Sync monotonic timeout-paced Boot progress bar with live server boot state
    const bKey = bootTrackKey(prId);
    const bInfo = data.boot || {};
    const stNow = data.status || {};
    if (prId && (stNow.connected || stNow.plug_state === 'ON')) wakingPrinters.delete(prId);
    const bootActive = Boolean(!stNow.connected && stNow.plug_state === 'ON' && data.owned_wake && !bInfo.timed_out);
    if (bootActive) {
      progMgr.ensure(bKey, {
        steps: [{ id: 'boot', timeoutMs: Math.max(5000, Number(bInfo.timeout_s || data.timeouts?.boot_s || 180) * 1000) }],
        initialElapsedMs: Math.max(0, Number(bInfo.elapsed_s || 0) * 1000),
      });
    } else if (stNow.connected) {
      const existing = progMgr.get(bKey);
      if (existing && existing.getStatus() === 'running') {
        progMgr.complete(bKey, () => {
          progMgr.clear(bKey);
          if (drawerOpen) renderDrawer();
        });
      }
    } else if (bInfo.timed_out) {
      progMgr.fail(bKey);
    }

    if (data.slice_queue) {
      applySliceQueue(data.slice_queue);
    }
    if (data.slice_summary) {
      const pid = data.plate?.id;
      const skey = sliceTrackKey(pid);
      const sCtrl = progMgr.get(skey);
      if (sCtrl && sCtrl.getStatus() === 'running' && !data.slice_job) {
        progMgr.complete(skey, () => {
          progMgr.clear(skey);
          updateAutoSlicePill();
          if (drawerOpen) renderDrawer();
        });
      }
    }
    if (data.status && !data.status.status_pending) livePrinterStatus = data.status;
    updateTopbarPrintBtn();
    if (drawerOpen) renderDrawer();
  }

  async function refreshContext(printerId = null, { fresh = false } = {}) {
    const mySeq = ++ctxReqSeq;
    const st = getState();
    const qs = new URLSearchParams();
    if (st?.active_plate_id) qs.set('plate_id', st.active_plate_id);
    const targetPrId = printerId || st?.selected_printer_id || printCtx?.printer?.id || null;
    if (targetPrId) qs.set('printer_id', targetPrId);
    if (fresh) qs.set('fresh', '1');
    const data = await apiGet(`/api/print/context?${qs.toString()}`);
    if (mySeq !== ctxReqSeq) return data;
    applyPrintContext(data, targetPrId);
    return data;
  }

  function buildMappingPayload() {
    const maps = printCtx?.mappings || [];
    const amsOff = printCtx?.status?.connected && !printCtx?.status?.ams_online;
    return maps.map((m) => {
      const slot = amsOff ? 'EXT' : (m.slot || 'EXT');
      const tray = m.tray || {};
      return {
        slot_key: filamentSlotKey(m),
        filament_id: filamentIdFor(m),
        model_idx: m.model_idx,
        slot,
        expected_material: tray.material || m.model_material || 'PLA',
        expected_hex: tray.color_hex || m.model_hex || '#888888',
        profile_id: tray.profile_id || null,
        profile_name: tray.profile_name || null,
        requires_reslice: Boolean(m.material_mismatch_warn),
      };
    });
  }

  async function triggerSpeculativeSlice({ force = false, priority = false } = {}) {
    const st = getState();
    const nav = currentNav();
    const pid = nav.plateId || st?.active_plate_id;
    if (!pid) return;
    const plRec = (st?.plates || []).find((p) => p.id === pid);
    const plateHasSlice = plRec
      ? Boolean(plRec.has_gcode || (pid === st?.active_plate_id && st?.has_slice))
      : Boolean(st?.has_slice);
    if (!force && plateHasSlice) return;
    const skey = sliceTrackKey(pid);
    // Show the centered slicing progress bar immediately on frame 1 (zero empty-plate pause during HTTP round-trip!)
    const optimisticSeed = !sliceQueue.running;
    if (optimisticSeed) {
      const pnum = plRec?.plate_num ?? st?.plate ?? 1;
      const rawNm = String(plRec?.name || '').trim();
      const pLabel = rawNm && !/^plate\s+\d+$/i.test(rawNm) ? `Plate ${pnum} · ${rawNm}` : `Plate ${pnum}`;
      const optJob = { plate_id: pid, plate_num: pnum, plate_label: pLabel, state: 'running', pct: 4, stage: 'Preparing slicer…' };
      sliceQueue.running = optJob;
      sliceQueue.by_plate = { ...(sliceQueue.by_plate || {}), [pid]: optJob };
      ensureSliceTrack(pid, optJob);
      updateAutoSlicePill();
    }
    try {
      const targetPrId = printCtx?.printer?.id || getState()?.selected_printer_id || null;
      const res = await apiPost('/api/slice/run', {
        plate_id: pid,
        printer_id: targetPrId,
        speculative: !priority,
        priority,
        timelapse: getTimelapse(targetPrId),
        mapping: buildMappingPayload(),
      });
      if (res.queue) applySliceQueue(res.queue, { fromHttp: true });
      if (res.state === 'done') {
        const hadTrack = Boolean(progMgr.get(skey));
        const finish = async () => {
          progMgr.clear(skey);
          updateAutoSlicePill();
          if (drawerOpen) await refreshContext();
          if (onOpenPlateEditRefresh) await onOpenPlateEditRefresh({ silent: drawerOpen });
        };
        if (hadTrack) progMgr.complete(skey, finish);
        else await finish();
      } else if (res.state === 'queued' && !drawerOpen && sliceQueue.running && sliceQueue.running.plate_id !== pid) {
        toast(`Queued behind ${sliceQueue.running?.plate_label || 'current slice'}`, 2000);
      }
    } catch (e) {
      if (optimisticSeed && sliceQueue.running?.plate_id === pid) {
        sliceQueue.running = null;
        if (sliceQueue.by_plate?.[pid]) delete sliceQueue.by_plate[pid];
      }
      progMgr.fail(skey);
      progMgr.clear(skey);
      toast(`Slice failed: ${e.message}`, 3000);
      if (drawerOpen) renderDrawer();
      updateAutoSlicePill();
    }
  }

  async function loadProfiles(material = 'ALL') {
    profilesLoading = true;
    try {
      profilesCache = await loadFilamentProfiles(material, {
        printerId: printCtx?.printer?.id || resolvePrinterId(),
        printerModel: printCtx?.printer?.model || getState()?.selected_printer_model || null,
      });
      return profilesCache;
    } finally {
      profilesLoading = false;
    }
  }

  // ==================== RENDER DISPATCHER ====================

  function renderDrawerSkeletonHtml() {
    const st = getState();
    const pl = (st?.plates || []).find((p) => p.id === st?.active_plate_id);
    const title = pl ? `Plate ${pl.plate_num || 1}${pl.name && !/^plate\s+\d+$/i.test(pl.name) ? ` · ${pl.name}` : ''}` : 'Print';
    return `
      <div class="pd-head">
        <h3>${esc(title)}</h3>
        <button class="pd-x" id="pd-close" aria-label="Close">×</button>
      </div>
      <div class="pd-skel-card" style="--shimmer-i:0">
        <div class="pd-skel-stats">
          <div class="pd-skel-stat"><span class="ui-shimmer pd-skel-lg" style="width:68%"></span><span class="ui-shimmer pd-skel-sm" style="width:42%"></span></div>
          <div class="pd-skel-stat"><span class="ui-shimmer pd-skel-lg" style="width:60%"></span><span class="ui-shimmer pd-skel-sm" style="width:38%"></span></div>
          <div class="pd-skel-stat"><span class="ui-shimmer pd-skel-lg" style="width:44%"></span><span class="ui-shimmer pd-skel-sm" style="width:48%"></span></div>
        </div>
        <div class="ui-shimmer pd-skel-track"></div>
        <div class="ui-shimmer pd-skel-sm" style="width:58%"></div>
      </div>
      <div class="pd-hw-grid">
        <div class="pd-skel-hw" style="--shimmer-i:1">
          <span class="ui-shimmer pd-skel-img"></span>
          <div class="pd-skel-col"><span class="ui-shimmer pd-skel-md" style="width:55%"></span><span class="ui-shimmer pd-skel-sm" style="width:82%"></span></div>
        </div>
        <div class="pd-skel-hw" style="--shimmer-i:2">
          <span class="ui-shimmer pd-skel-img"></span>
          <div class="pd-skel-col"><span class="ui-shimmer pd-skel-md" style="width:74%"></span><span class="ui-shimmer pd-skel-sm" style="width:52%"></span></div>
        </div>
      </div>
      <div class="pd-sec-row"><span class="pd-sec-title">AMS Filaments</span></div>
      <div class="pd-skel-ams" style="--shimmer-i:3">
        <span class="ui-shimmer pd-skel-tag"></span>
        <span class="ui-shimmer pd-skel-sw"></span>
        <span class="ui-shimmer pd-skel-md" style="flex:1"></span>
        <span class="ui-shimmer pd-skel-sm" style="width:46px"></span>
      </div>
      <div class="pd-opt3-strip">
        <div class="ui-shimmer pd-skel-opt" style="--shimmer-i:4"></div>
        <div class="ui-shimmer pd-skel-opt" style="--shimmer-i:5"></div>
        <div class="ui-shimmer pd-skel-opt" style="--shimmer-i:6"></div>
      </div>
      <div class="pd-cta-stack">
        <div class="ui-shimmer pd-skel-cta" style="--shimmer-i:7"></div>
      </div>
    `;
  }

  function commitDrawerHtml(el, viewKey, html) {
    if (el._renderedView === viewKey && el._renderedHtml === html) return false;
    el._renderedView = viewKey;
    el._renderedHtml = html;
    el.innerHTML = html;
    return true;
  }

  function renderDrawer() {
    const el = $('print-drawer');
    if (!el) return;
    if (subView === 'printers') { renderPrintersView(el); return; }
    clearOverviewRetry();
    if (!printCtx) {
      if (commitDrawerHtml(el, 'skeleton', renderDrawerSkeletonHtml())) {
        el.querySelector('#pd-close').onclick = closeDrawer;
      }
      return;
    }

    // Active host-owned print pipeline screen when a job is in flight
    const curJob = getActiveJob(printCtx?.printer?.id);
    if (curJob && ['booting', 'slicing', 'verifying_ams', 'preheating', 'sending'].includes(curJob.state)) {
      renderActivePipeline(el);
      return;
    }
    if (subView === 'ams_list') { renderAmsListView(el); return; }
    if (subView === 'ams_edit') { renderAmsEditView(el); return; }
    renderMainPrintView(el);
  }

  // ==================== MAIN UNIFIED PRINT DRAWER ====================

  function renderMainPrintView(el) {
    const pl = printCtx.plate || {};
    const hasConfiguredPrinters = Boolean(printCtx.printer && Array.isArray(printCtx.printers) && printCtx.printers.length > 0);
    const pr = printCtx.printer || { name: 'No Printer', model: 'P1S', capabilities: {} };
    const st = printCtx.status || {};
    const sum = printCtx.slice_summary;
    const pre = printCtx.pre_slice || {};
    const skey = sliceTrackKey(pl.id);
    const plJob = getPlateSliceJob(pl.id) || printCtx.slice_job || null;
    const sCtrl = progMgr.get(skey);
    const isSliceCompleting = Boolean(sCtrl && sCtrl.getStatus() === 'completing');
    const isSlicing = plJob?.state === 'running' || isSliceCompleting;
    const isSliceQueued = !isSlicing && plJob?.state === 'queued';

    const blockingErrors = (sum?.blocking_errors?.length ? sum.blocking_errors : (printCtx.violations || []));
    const lintWarnings = [...(sum?.warnings || [])];
    // Include low-filament warnings in collapsible warnings; color mismatches are shown inline
    // via the ! warning badge directly on each AMS / color picker row.
    for (const m of (printCtx.mappings || [])) {
      const mKey = filamentSlotKey(m);
      if (m.low_weight_warn) {
        lintWarnings.push({
          id: `ams_low_${mKey}`,
          kind: 'LOW_FILAMENT',
          title: `${m.slot} ${m.tray?.name || ''} low`,
          detail: `~${m.tray?.remain_g}g left · needs ${m.needed_g}g`,
          swapKey: mKey,
        });
      }
    }

    const plateTitle = `Plate ${pl.plate_num || 1}${pl.name && !/^plate\s+\d+$/i.test(pl.name) ? ` · ${pl.name}` : ''}`;
    const timeTxt = sum ? fmtTime(sum.time_s) : (pre.time_s ? `~${fmtTime(pre.time_s)}` : '—');
    const wtTxt = sum ? `${Number(sum.total_g).toFixed(1)}g` : (pre.total_g ? `~${pre.total_g}g` : '—');
    const swapTxt = sum ? String(sum.swaps ?? 0) : (pre.swaps != null ? `~${pre.swaps}` : '—');

    const totalG = Math.max(0.01, Number(sum?.total_g || 0));
    const modPct = sum ? Math.round((sum.model_g / totalG) * 100) : 0;
    const fluPct = sum ? Math.round((sum.flushed_g / totalG) * 100) : 0;
    const towPct = sum ? Math.max(0, 100 - modPct - fluPct) : 0;

    const bKey = bootTrackKey(pr.id);
    const bInfo = printCtx.boot || {};
    const bCtrl = progMgr.get(bKey);
    const isWakingManual = Boolean(pr.id && wakingPrinters.has(pr.id));
    const isCheckingStatus = Boolean(st.status_pending && !isWakingManual);
    const isBootCompleting = Boolean(st.connected && bCtrl && bCtrl.getStatus() === 'completing');
    const isBooting = Boolean(isWakingManual || (!st.connected && st.plug_state === 'ON' && printCtx.owned_wake && !bInfo.timed_out));
    const showBootBar = isBooting || isBootCompleting;
    const isOffline = !isCheckingStatus && !st.connected && !isBooting;
    const canWakeNow = Boolean(isOffline && st.plug_state === 'OFF' && pr.has_smart_plug);
    const isBusy = isPrinterBusyState(st, { requireConnected: true }) || Boolean(st.connected && st.drying);
    const isAmsBusy = Boolean(st.connected && !isBusy && (st.ams_scanning ?? (Number(st.ams_status_main || 0) !== 0)));
    const amsOffline = Boolean(st.connected && !st.ams_online && !isAmsBusy);
    const bedInfo = (printCtx.bed_types || []).find((b) => b.key === printCtx.bed_type) || {
      label: 'Textured PEI', asset: 'plate-textured-pei.png', default_temp_c: 55,
    };
    const bedTemp = sum?.bed_temp_c || bedInfo.default_temp_c || 55;
    const multiPrinter = (printCtx.printers || []).length > 1;
    const busyPct = st.progress != null ? `${Math.round(Number(st.progress))}%` : '';
    const busyStateLabel = st.drying ? 'Drying' : (st.state === 'PAUSE' || st.state === 'PAUSED' ? 'Paused' : 'Printing');
    const effPreheat = getEffectivePreheat(pr.id, pr.capabilities);
    const curJob = getActiveJob(pr.id);

    // Build CTA state
    const isManualHandoff = printCtx.resolved_transport === 'manual_handoff';
    const isRemote = isRemoteClientSession();
    let ctaDisabled = false;
    let ctaTitle = resolvePrintCtaTitle({
      resolvedTransport: printCtx.resolved_transport,
      isRemote,
      amsOffline,
      printerName: pr.name,
    });
    let ctaSub = isManualHandoff
      ? (isRemote
        ? `Download .gcode.3mf to send to ${pr.name}`
        : `Opens sliced file for ${pr.name} — click Send there`)
      : (effPreheat.enabled
        ? `Preheat ${effPreheat.temp_c}°C (${effPreheat.duration_min}m) → Print`
        : (isSlicing || isBooting
          ? 'Starts automatically once ready'
          : (isCheckingStatus
            ? `Checking ${pr.name} — print still ready`
            : (isOffline && st.plug_state === 'OFF'
              ? `Turns on ${pr.name} automatically`
              : `${pr.name} ${st.state || 'Ready'}`))));
    if (!hasConfiguredPrinters) {
      ctaDisabled = true;
      ctaTitle = 'Connect a Printer to Print';
      ctaSub = 'Sign in to Bambu Cloud or add a LAN printer';
    } else if (blockingErrors.length > 0) {
      ctaDisabled = true;
      ctaTitle = `Fix ${blockingErrors.length} Error${blockingErrors.length === 1 ? '' : 's'} to Print`;
      ctaSub = 'Warnings alone never block printing';
    } else if (isBusy) {
      ctaDisabled = true;
      ctaTitle = `${pr.name} is ${busyStateLabel}`;
      const finTxt = fmtFinishClock(st.remaining_min);
      if (finTxt) {
        ctaSub = busyPct ? `${busyPct} · ${finTxt}` : finTxt;
      } else {
        ctaSub = busyPct ? `${busyPct} complete · Busy` : 'Job in progress';
      }
    } else if (isOffline && st.plug_state !== 'OFF') {
      ctaDisabled = true;
      ctaTitle = 'Retry Connection to Print';
      ctaSub = `Tap ↻ Retry after checking ${pr.name}`;
    } else if (lintWarnings.length > 0 && !effPreheat.enabled) {
      ctaSub = `${lintWarnings.length} warning${lintWarnings.length === 1 ? '' : 's'}`;
    }

    const layersTxt = sum?.layers ? ` · ${sum.layers} layers` : '';
    const printerSubLine = isCheckingStatus
      ? `<span class="pd-mini-spin"></span> Checking…`
      : (isBooting
        ? 'Booting…'
        : (isOffline
          ? (st.plug_state === 'OFF' ? 'Powered off' : 'Not responding')
          : (isBusy
            ? `<i class="pd-dot warn"></i>${esc(busyStateLabel)}${busyPct ? ` ${busyPct}` : ''}`
            : (isAmsBusy
              ? `<span class="pd-mini-spin"></span> Checking AMS…`
              : `<i class="pd-dot ok"></i>${esc(st.state || 'Idle')} · ${Math.round(st.temperatures?.bed || 24)}°C`))));

    const nextHtml = `
      <div class="pd-head">
        <h3>${esc(plateTitle)}</h3>
        <button class="pd-x" id="pd-close" aria-label="Close">×</button>
      </div>

      ${renderSlicerMissingBannerHtml()}

      <!-- Morphing Summary Card + Smoothly Animated Inline Slice Breakdown -->
      <div class="pd-telemetry ${breakdownOpen ? 'expanded' : ''}" id="pd-summary-card">
        <div class="pd-stat-row">
          <div class="pd-stat"><strong class="${sum ? '' : 'est'}">${esc(timeTxt)}</strong><span>Time</span></div>
          <div class="pd-stat"><strong class="${sum ? '' : 'est'}">${esc(wtTxt)}</strong><span>Total</span></div>
          <div class="pd-stat"><strong class="${sum ? (sum.swaps > 0 ? 'warn' : '') : 'est'}">${esc(swapTxt)}</strong><span>Swaps</span></div>
          ${sum ? chevronHtml(breakdownOpen, 'pd-chev-lg') : ''}
        </div>
        <div class="pd-morph-track">
          ${isSlicing
            ? `<div class="pd-morph-slice" id="pd-slice-fill" style="width:${Math.round((sCtrl ? sCtrl.getProgress() : ((plJob?.pct || 5) / 100)) * 100)}%"></div>`
            : (sum
              ? `<div style="width:${modPct}%;background:var(--accent)"></div><div style="width:${fluPct}%;background:var(--warn)"></div><div style="width:${towPct}%;background:#a78bfa"></div>`
              : `<div class="pd-morph-slice" style="width:0%"></div>`)}
        </div>
        ${isSlicing
          ? `<div class="pd-morph-sub"><span>${isSliceCompleting ? 'Sliced' : 'Slicing…'}</span><span class="pd-slice-acts"><span id="pd-slice-pct" style="color:var(--accent)">${Math.round((sCtrl ? sCtrl.getProgress() : ((plJob?.pct || 5) / 100)) * 100)}%</span>${!isSliceCompleting ? `<button type="button" class="pd-link danger" id="pd-slice-cancel">Cancel</button>` : ''}</span></div>`
          : (isSliceQueued
            ? `<div class="pd-morph-sub"><span>Queued (${plJob.ahead || 1} ahead)</span><span class="pd-slice-acts"><button type="button" class="pd-link" id="pd-slice-prio">Slice now</button><button type="button" class="pd-link danger" id="pd-slice-cancel">Cancel</button></span></div>`
            : (sum
              ? `<div class="pd-morph-sub" id="pd-summary-sub"><span>Model ${sum.model_g}g · Flush ${(sum.flushed_g + sum.tower_g).toFixed(1)}g${layersTxt}</span><span class="pd-det-lbl">${breakdownOpen ? '' : 'Details'}</span></div>`
              : `<div class="pd-morph-sub"><span>Not sliced yet</span><span class="pd-link" id="pd-slice-now">Slice now</span></div>`))}
        ${sum ? `<div class="ui-acc ${breakdownOpen ? 'open' : ''}" id="pd-bd-acc"><div class="ui-acc-inner">${renderInlineBreakdownHtml(sum, modPct, fluPct, towPct)}</div></div>` : ''}
      </div>

      <!-- Severity-Stacked Blocking Slice Errors (grouped by error type) -->
      ${blockingErrors.length > 0 ? `
        <div class="pd-issue-group err">
          <div class="pd-issue-head">
            <span>⛔ ${blockingErrors.length} Blocking Slice Error${blockingErrors.length === 1 ? '' : 's'}</span>
            <div class="pd-issue-acts">
              ${blockingErrors.some((e) => e.kind === 'prime_tower_collision') ? `<button class="pd-link" id="pd-disable-tower" type="button">Disable tower</button>` : ''}
              ${blockingErrors.some((e) => e.autofix_kind === 'move_inside') ? `<button class="pd-strip-btn" id="pd-fix-all">Fix all</button>` : ''}
            </div>
          </div>
          <div class="pd-issue-body">
            ${renderGroupedIssuesHtml(blockingErrors, 'err')}
          </div>
        </div>
      ` : ''}

      <!-- Background Lint Processing Notice -->
      ${(printCtx.lint_status === 'processing' || sum?.lint_status === 'processing') && !isSlicing ? `
        <div class="pd-issue-group" style="opacity:0.9">
          <div class="pd-issue-head" style="cursor:default">
            <span style="display:inline-flex;align-items:center;gap:8px"><span class="pd-mini-spin"></span><span>Lint analysis: Processing…</span></span>
          </div>
        </div>
      ` : ''}

      <!-- Non-Blocking Lint Warnings (grouped by type inside collapsible accordion) -->
      ${lintWarnings.length > 0 ? `
        <div class="pd-issue-group warn ${warningsOpen ? 'open' : ''}" id="pd-warn-group">
          <div class="pd-issue-head" id="pd-warn-toggle">
            <span>⚠ ${lintWarnings.length} Lint Warning${lintWarnings.length === 1 ? '' : 's'}</span>
            ${chevronHtml(warningsOpen)}
          </div>
          <div class="ui-acc ${warningsOpen ? 'open' : ''}" id="pd-warn-acc">
            <div class="ui-acc-inner">
              <div class="pd-issue-body">
                ${renderGroupedIssuesHtml(lintWarnings, 'warn')}
              </div>
            </div>
          </div>
        </div>
      ` : ''}

      <!-- 2-Up Hardware Cards (or First-Run Onboarding Card when 0 printers configured) -->
      ${!hasConfiguredPrinters ? renderOnboardingCardHtml({ idPrefix: 'pd' }) : `
      <div class="pd-hw-grid">
        <div class="pd-hw-card ${isBooting || isBusy || isAmsBusy || amsOffline ? 'waking' : (isOffline ? 'err' : '')} clickable" id="pd-printer-card" title="${multiPrinter ? 'Switch printer or open dashboard' : 'Open printer dashboard'}">
          <div class="pd-hw-top">
            <img class="pd-hw-img" src="${esc(printerAssetForModel(pr.model))}" alt="${esc(pr.name)}" />
            <div class="pd-hw-meta">
              <strong>${esc(pr.name)}${amsOffline ? ' <span class="pd-ams-warn-tag">⚠ AMS</span>' : ''}</strong>
              <span class="${isCheckingStatus ? '' : (isBooting || isBusy || isAmsBusy || amsOffline ? 'warn' : (isOffline ? 'err' : 'ok'))}">${printerSubLine}</span>
            </div>
            ${multiPrinter ? chevronHtml(false) : '<span class="pd-card-chev" aria-hidden="true">›</span>'}
          </div>
          ${showBootBar ? `<div class="pd-boot-track"><div class="pd-boot-fill" id="pd-boot-fill"></div></div>` : ''}
          ${canWakeNow ? `<button class="pd-hw-wake-btn" id="pd-wake-btn" type="button">⏻ Wake</button>` : ''}
        </div>
        <div class="pd-hw-card clickable ${openOptPop === 'plate' ? 'open' : ''}" id="pd-plate-card">
          <div class="pd-hw-top">
            <img class="pd-hw-img" src="/assets/${esc(bedInfo.asset)}" alt="${esc(bedInfo.label)}" />
            <div class="pd-hw-meta">
              <strong>${esc(bedInfo.label)}</strong>
              <span>${bedTemp}°C bed</span>
            </div>
            ${chevronHtml(openOptPop === 'plate')}
          </div>
        </div>
      </div>
      `}

      ${openOptPop === 'plate' ? `<div class="ui-acc ${animateOptPop === 'plate' ? '' : 'open'}" ${animateOptPop === 'plate' ? 'data-acc-enter="plate"' : ''}><div class="ui-acc-inner">${renderPlateTypePopoverHtml()}</div></div>` : ''}

      <!-- Inline Hardware Recovery Strips -->
      ${hasConfiguredPrinters && amsOffline ? `
        <div class="pd-inline-strip warn">
          <span><strong>AMS not responding</strong> · Using External</span>
          <button class="pd-strip-btn" id="pd-retry-hw">Retry</button>
        </div>
      ` : ''}
      ${hasConfiguredPrinters && isOffline && st.plug_state !== 'OFF' ? `
        <div class="pd-inline-strip err">
          <span><strong>${esc(pr.name)} offline</strong></span>
          <div class="pd-issue-acts">
            <button class="pd-strip-btn" id="pd-retry-hw">↻ Retry</button>
            ${pr.has_smart_plug ? `<button class="pd-strip-btn" id="pd-cycle-plug">Cycle Plug</button>` : ''}
          </div>
        </div>
      ` : ''}

      <!-- Gestalt AMS-First Filament Mapping -->
      ${hasConfiguredPrinters ? `
      <div class="pd-sec-row">
        <span class="pd-sec-title">AMS Filaments ${isBooting || isCheckingStatus || isAmsBusy ? '<span class="pd-mini-spin"></span>' : ''}</span>
        <button class="pd-link" id="pd-edit-ams">Edit AMS</button>
      </div>
      <div class="pd-map-list">
        ${(printCtx.mappings || []).map((m) => renderAmsMappingCardHtml(m, amsOffline)).join('')}
      </div>
      ` : ''}
      ${printCtx.prime_tower?.needed ? `
        <div class="pd-pt-strip">
          <div class="pd-pt-copy">
            <strong>Prime Tower</strong>
            <small>${printCtx.prime_tower.enabled
              ? `On · ${Math.round(printCtx.prime_tower.width_mm)}×${Math.round(printCtx.prime_tower.depth_mm)}×${Math.round(printCtx.prime_tower.height_mm)}mm`
              : 'Off · multi-color transitions without tower'}</small>
          </div>
          <button class="pg-tog ${printCtx.prime_tower.enabled ? 'on' : ''}" id="pd-pt-tog" type="button" aria-label="Toggle prime tower" aria-pressed="${printCtx.prime_tower.enabled ? 'true' : 'false'}"></button>
        </div>
      ` : ''}

      <!-- Shared Animated 2x2 Options Grid (each tile expands directly beneath its own row) -->
      ${renderOptionsGridHtml({
        cols: 2,
        openKey: ['video', 'auto_power', 'calib', 'preheat'].includes(openOptPop) ? openOptPop : null,
        animateKey: animateOptPop,
        items: [
          {
            key: 'video',
            id: 'pd-opt-video',
            title: 'Video',
            summary: videoClosedLabel(),
            renderPanel: () => renderVideoOptionPanel({
              mode: normalizeVideoMode(opts.video),
              timelapse: getTimelapse(pr.id),
              hostCap: hasHostVideoCapability(),
              includeTimelapse: true,
              ffmpegAvailable: printCtx?.video?.ffmpeg_available !== false,
              recording: Boolean(printCtx?.video?.recording),
              rendering: Boolean(printCtx?.video?.rendering),
              frameCount: Number(printCtx?.video?.frame_count || 0),
            }),
          },
          {
            key: 'auto_power',
            id: 'pd-opt-autopower',
            title: 'Auto Off',
            summary: autoPowerClosedLabel(),
            accentClass: opts.auto_power.enabled ? 'auto-on' : '',
            renderPanel: () => renderAutoPowerOptionPanel({
              ap: opts.auto_power,
              printerName: pr.name,
              showRules: true,
              rulesExpanded: autoPowerRulesOpen,
            }),
          },
          {
            key: 'calib',
            id: 'pd-opt-calib',
            title: 'Calib',
            summary: calibClosedLabel(),
            renderPanel: () => renderCalibPopoverHtml(),
          },
          {
            key: 'preheat',
            id: 'pd-opt-preheat',
            title: 'Preheat',
            summary: preheatClosedLabel(),
            accentClass: effPreheat.enabled ? 'heat-on' : '',
            renderPanel: () => renderPreheatPopoverHtml(),
          },
        ],
      })}

      ${curJob?.state === 'handoff_ready' ? `
        <div class="pd-inline-strip ok">
          <span><strong>${esc(curJob.handoff_opened === false ? 'Handoff file ready' : `Ready in ${curJob.handoff_app || 'your slicer'}`)}:</strong> ${esc(curJob.detail || 'Click Send there to start printing')}</span>
          <div style="display:flex;gap:6px;flex-shrink:0">
            ${curJob.handoff_download_url ? `<a class="pd-strip-btn" id="pd-download-handoff" href="${esc(curJob.handoff_download_url)}" download="${esc(curJob.handoff_filename || 'plate.gcode.3mf')}" style="text-decoration:none;display:inline-flex;align-items:center">Download .gcode.3mf</a>` : ''}
            ${(!isRemoteClientSession() && curJob.handoff_file) ? `<button class="pd-strip-btn" id="pd-reveal-handoff" type="button">Reveal File</button>` : ''}
            <button class="pd-strip-btn" id="pd-dismiss-err" title="Dismiss" aria-label="Dismiss">✕</button>
          </div>
        </div>
      ` : ''}

      ${curJob?.state === 'failed' ? `
        <div class="pd-inline-strip err">
          <span><strong>Last job failed:</strong> ${esc(curJob.error || curJob.error_code)}</span>
          <button class="pd-strip-btn" id="pd-dismiss-err" title="Dismiss" aria-label="Dismiss error">✕</button>
        </div>
      ` : ''}

      <!-- Primary Direct Print CTA -->
      <div class="pd-cta-stack">
        <button class="pd-btn-hero ${ctaDisabled ? 'disabled' : ''}" id="pd-start-print" ${ctaDisabled ? 'disabled' : ''}>
          <strong>${esc(ctaTitle)}</strong>
          <span>${esc(ctaSub)}</span>
        </button>
      </div>
    `;

    const changed = commitDrawerHtml(el, 'main', nextHtml);
    if (changed) {
      bindMainPrintEvents(el, blockingErrors, lintWarnings, multiPrinter);
      animateAccordionsIn(el);
    }
    animateOptPop = null;
    if (showBootBar) {
      progMgr.bind(bKey, el.querySelector('#pd-boot-fill'));
    }
    if (isSlicing) {
      progMgr.bind(skey, el.querySelector('#pd-slice-fill'), el.querySelector('#pd-slice-pct'));
    }
  }

  function renderGroupedIssuesHtml(items, kindPrefix) {
    const groups = [];
    const byKey = new Map();
    items.forEach((item, idx) => {
      const cat = String(item.category || item.kind || item.title || 'ISSUE');
      const title = String(item.title || cat);
      const key = `${kindPrefix}:${cat}:${title}`;
      let g = byKey.get(key);
      if (!g) {
        g = { key, title, hint: item.hint || '', entries: [] };
        byKey.set(key, g);
        groups.push(g);
      }
      g.entries.push({ item, idx });
    });

    const renderActionBtn = (entry) => {
      const { item, idx } = entry;
      if (kindPrefix === 'err') {
        const show = (item.clip_bbox || item.bbox) ? `<button class="pd-strip-btn" data-show-err="${idx}">Show</button>` : '';
        const fix = item.autofix_kind === 'move_inside' ? `<button class="pd-strip-btn primary" data-fix-err="${idx}">Auto-Fix</button>` : '';
        return `${show}${fix}`;
      }
      if (item.swapKey != null) return `<button class="pd-strip-btn" data-swap-warn="${esc(item.swapKey)}">Swap</button>`;
      if (item.bbox) return `<button class="pd-strip-btn" data-show-warn="${idx}">Show</button>`;
      return '';
    };

    return groups.map((g) => {
      if (g.entries.length === 1) {
        const e = g.entries[0];
        return `
          <div class="pd-issue-row">
            <div class="pd-issue-txt">
              <strong>${esc(e.item.title)}</strong>
              <span>${esc(e.item.detail)}</span>
              ${e.item.hint ? `<span class="pd-issue-hint">${esc(e.item.hint)}</span>` : ''}
            </div>
            <div class="pd-issue-acts">${renderActionBtn(e)}</div>
          </div>
        `;
      }
      const isOpen = openIssueClusters.has(g.key);
      const showAll = showAllClusters.has(g.key);
      const layers = [...new Set(g.entries.map((e) => e.item.layer).filter((l) => l != null))].sort((a, b) => a - b);
      const layerSpan = layers.length > 1
        ? `Layers ${layers[0]}–${layers[layers.length - 1]}`
        : (layers.length === 1 ? `Layer ${layers[0]}` : `${g.entries.length} occurrences`);
      const firstShowable = g.entries.find((e) => e.item.clip_bbox || e.item.bbox || e.item.swapKey != null) || g.entries[0];
      const MAX_PREVIEW = 8;
      const visibleEntries = showAll ? g.entries : g.entries.slice(0, MAX_PREVIEW);
      const hiddenCount = g.entries.length - visibleEntries.length;
      return `
        <div class="pd-issue-cluster ${isOpen ? 'open' : ''}">
          <div class="pd-issue-row pd-cluster-head" data-toggle-cluster="${esc(g.key)}">
            <div class="pd-issue-txt">
              <strong>${esc(g.title)} <span class="pd-cluster-cnt">${g.entries.length}</span></strong>
              <span>${esc(layerSpan)} · ${esc(firstShowable.item.detail)}</span>
              ${g.hint ? `<span class="pd-issue-hint">${esc(g.hint)}</span>` : ''}
            </div>
            <div class="pd-issue-acts">
              ${renderActionBtn(firstShowable)}
              ${chevronHtml(isOpen)}
            </div>
          </div>
          ${isOpen ? `
            <div class="pd-cluster-list">
              ${visibleEntries.map((e) => `
                <div class="pd-cluster-item">
                  <span class="pd-cluster-detail">${esc(e.item.detail)}</span>
                  <div class="pd-issue-acts">${renderActionBtn(e)}</div>
                </div>
              `).join('')}
              ${hiddenCount > 0 ? `
                <button type="button" class="pd-cluster-more" data-more-cluster="${esc(g.key)}">Show ${hiddenCount} more…</button>
              ` : ''}
            </div>
          ` : ''}
        </div>
      `;
    }).join('');
  }

  function renderInlineBreakdownHtml(sum, modPct, fluPct, towPct) {
    const feats = sum.by_feature || [];
    const maxF = Math.max(1, ...feats.map((f) => (featureMode === 'time' ? f.time_pct : f.weight_pct)));
    return `
      <div class="pd-inline-bd">
        <div class="pd-b-list">
          <div class="pd-b-row"><span class="pd-b-dot" style="background:var(--accent)"></span><span class="pd-b-lbl">Model Parts</span><span class="pd-b-val">${sum.model_g}g</span><span class="pd-b-pct">${modPct}%</span></div>
          <div class="pd-b-row"><span class="pd-b-dot" style="background:var(--warn)"></span><span class="pd-b-lbl">Flushed</span><span class="pd-b-val">${sum.flushed_g}g</span><span class="pd-b-pct">${fluPct}%</span></div>
          <div class="pd-b-row"><span class="pd-b-dot" style="background:#a78bfa"></span><span class="pd-b-lbl">Prime Tower</span><span class="pd-b-val">${sum.tower_g}g</span><span class="pd-b-pct">${towPct}%</span></div>
        </div>
        ${sum.split_color_tip ? `
          <div class="pd-tip-strip">
            <span>${esc(sum.split_color_tip.message)}</span>
            <button class="pd-tip-act" id="pd-split-color-tip">Split by Color</button>
          </div>
        ` : ''}
        <div class="pd-bd-sec">
          <div class="pd-sec-row"><span class="pd-sec-title">By Filament</span><span class="pd-mono-muted">Solid · Striped flush</span></div>
          ${(sum.by_filament || []).map((bf) => {
            const tot = Math.max(0.01, bf.total_g);
            const mPct = Math.round((bf.model_g / tot) * 100);
            const fPct = Math.max(0, 100 - mPct);
            const bfHex = safeCssColor(bf.hex, '#5a6578');
            return `
              <div class="pd-spool-bd">
                <div class="pd-spool-bd-top">
                  <span class="pd-sw-sm" style="background:${bfHex}"></span>
                  <span class="pd-spool-bd-nm">${esc(bf.name)} <span class="pd-mat-tag">${esc(bf.material)}</span></span>
                  <strong class="pd-mono-val">${bf.total_g}g</strong>
                </div>
                <div class="pd-spool-bar">
                  <div style="width:${mPct}%;background:${bfHex}"></div>
                  <div class="pd-hatch" style="width:${fPct}%;--hatch-col:${bfHex}"></div>
                </div>
              </div>
            `;
          }).join('')}
        </div>
        <div class="pd-bd-sec">
          <div class="pd-sec-row">
            <span class="pd-sec-title">By Feature</span>
            <div class="pd-mini-seg" id="pd-feat-seg">
              <button type="button" class="${featureMode === 'time' ? 'active' : ''}" data-fm="time">Time</button>
              <button type="button" class="${featureMode === 'weight' ? 'active' : ''}" data-fm="weight">Weight</button>
            </div>
          </div>
          ${feats.slice(0, 5).map((f) => {
            const pct = featureMode === 'time' ? f.time_pct : f.weight_pct;
            const val = featureMode === 'time' ? `${fmtTime(f.time_s)} · ${pct}%` : `${f.weight_g}g · ${pct}%`;
            const fHex = safeCssColor(f.color_hex, '#5a6578');
            return `
              <div class="pd-ft-row">
                <div class="pd-ft-top"><span><i class="pd-b-dot" style="background:${fHex}"></i>${esc(f.name)}</span><strong>${val}</strong></div>
                <div class="pd-ft-track"><div class="pd-ft-fill" style="width:${Math.round((pct / maxF) * 100)}%;background:${fHex}"></div></div>
              </div>
            `;
          }).join('')}
        </div>
      </div>
    `;
  }

  function renderAmsMappingCardHtml(m, amsOffline) {
    const skey = filamentSlotKey(m);
    const slot = amsOffline ? 'EXT' : (m.slot || 'EXT');
    const tray = m.tray || {};
    const trayLabel = amsOffline ? 'External Spool' : amsSpoolLabel(tray, slot);
    const isOpen = openAmsDropdownKey === skey;
    const remTxt = (!amsOffline && tray.remain_g != null) ? `${m.low_weight_warn ? '⚠ ' : ''}~${tray.remain_g}g` : '';
    const allOpts = m.options || [];
    const compatOpts = allOpts.filter((o) => o.compatible);
    const otherOpts = allOpts.filter((o) => !o.compatible);
    const groupByUnit = shouldGroupAmsTrays(allOpts);
    const renderOptionBucket = (list, dimmed) => {
      if (!list.length) return '';
      if (!groupByUnit) {
        return list.map((o) => renderAmsDropdownItemHtml(m, o, o.slot === slot, dimmed)).join('');
      }
      return groupAmsTraysByUnit(list).map((grp) => `
        <div class="pd-dd-unit">${esc(grp.label)}</div>
        ${grp.trays.map((o) => renderAmsDropdownItemHtml(m, o, o.slot === slot, dimmed)).join('')}
      `).join('');
    };

    return `
      <div class="pd-ams-card ${isOpen ? 'open' : ''}">
        <div class="pd-ams-row" data-ams-toggle="${esc(skey)}">
          <span class="pd-slot-tag ${slot === 'EXT' ? 'ext' : ''}">${esc(slot)}</span>
          <span class="pd-sw" style="background:${safeCssColor(tray.color_hex, '#5a6578')}"></span>
          <span class="pd-name-mat">
            <span class="pd-spool-nm" title="${esc(trayLabel)}">${esc(trayLabel)}</span>
            <span class="pd-mat-tag ${m.material_match ? 'match' : 'mismatch'}">${esc(tray.material || m.model_material)}</span>
          </span>
          <span class="pd-grams-col ${m.low_weight_warn ? 'low' : ''}">${esc(remTxt)}</span>
          ${chevronHtml(isOpen)}
        </div>
        <div class="pd-model-row">
          <span class="pd-model-gutter">
            <span class="pd-arrow-sub">↳</span>
            ${m.color_mismatch_warn ? `<span class="pd-warn-sm" title="Auto-matched color differs">!</span>` : ''}
          </span>
          <span class="pd-model-sw-wrap"><span class="pd-sw-sm" style="background:${safeCssColor(m.model_hex, '#5a6578')}"></span></span>
          <span class="pd-name-mat"><span title="${esc(m.model_name)}">${esc(String(m.model_name || '').replace(/\([^()]*\.3mf\)\s*$/i, '').trim() || m.model_name)}</span><span class="pd-mat-tag">${esc(m.model_material)}</span></span>
          <span class="pd-grams-col">${Number(m.needed_g) > 0 ? `${esc(m.needed_g)}g` : ''}</span>
          <span class="ui-chev-spacer"></span>
        </div>
        ${isOpen ? `
          <div class="ui-acc" data-acc-enter="ams-${esc(skey)}">
            <div class="ui-acc-inner">
              <div class="pd-ams-dd">
                ${compatOpts.length ? `<div class="pd-dd-sec">Matching ${esc(m.model_material)}</div>` : ''}
                ${renderOptionBucket(compatOpts, false)}
                ${otherOpts.length ? `<div class="pd-dd-sec">Other Materials (Requires Re-Slice)</div>` : ''}
                ${renderOptionBucket(otherOpts, true)}
                <button class="pd-dd-foot" data-open-ams-edit="1"><span>Edit AMS Spools &amp; Profiles…</span>${chevronHtml(false, 'ui-chev-right')}</button>
              </div>
            </div>
          </div>
        ` : ''}
      </div>
    `;
  }

  function renderAmsDropdownItemHtml(m, o, isSel, dimmed) {
    const skey = filamentSlotKey(m);
    const fid = filamentIdFor(m);
    const remTxt = o.remain_g != null ? `~${o.remain_g}g` : '';
    const optLabel = amsSpoolLabel(o, o.slot);
    return `
      <button class="pd-dd-item ${isSel ? 'sel' : ''} ${dimmed ? 'dimmed' : ''}" data-pick-slot-key="${esc(skey)}" data-pick-fid="${fid}" data-pick-midx="${esc(String(m.model_idx ?? 0))}" data-pick-slot="${esc(o.slot)}">
        <span class="pd-sel-chk">${isSel ? '✓' : ''}</span>
        <span class="pd-slot-tag ${o.slot === 'EXT' ? 'ext' : ''}">${esc(o.slot)}</span>
        <span class="pd-sw-sm" style="background:${safeCssColor(o.color_hex, '#5a6578')}"></span>
        <span class="pd-name-mat"><span class="pd-spool-nm" title="${esc(optLabel)}">${esc(optLabel)}</span><span class="pd-mat-tag ${o.compatible ? 'match' : ''}">${esc(o.material)}</span></span>
        <span class="pd-grams-col">${esc(remTxt)}</span>
      </button>
    `;
  }

  function renderPlateTypePopoverHtml() {
    return `
      <div class="pd-chk-pop">
        ${(printCtx.bed_types || []).map((b) => `
          <button class="pd-dd-item ${b.key === printCtx.bed_type ? 'sel' : ''}" data-pick-bed="${esc(b.key)}">
            <span class="pd-sel-chk">${b.key === printCtx.bed_type ? '✓' : ''}</span>
            <img class="pd-hw-img-sm" src="/assets/${esc(b.asset)}" alt="" />
            <span class="pd-name-mat"><span class="pd-spool-nm">${esc(b.label)}</span></span>
            <span class="pd-grams-col">${esc(b.default_temp_c)}°C</span>
          </button>
        `).join('')}
      </div>
    `;
  }

  function renderCalibPopoverHtml() {
    return renderCalibrationOptionPanel({
      calib: opts.calib,
      schema: calibSchema,
    });
  }

  function renderPreheatPopoverHtml() {
    const pid = printCtx?.printer?.id || resolvePrinterId();
    const caps = printCtx?.printer?.capabilities || {};
    const ph = getEffectivePreheat(pid, caps);
    const chmCap = Boolean(caps.chamber_heater);
    const chmMax = Number(caps.chamber_temp_max_c || caps.max_chamber_temp_c || 65);
    const chmChoices = [0, 45, 55, 60, 65].filter((t) => t <= chmMax);
    const maxBed = Number(caps.max_bed_temp_c || 100);
    const bedChoices = bedPreheatPresets(maxBed);
    const curBedTemp = Math.min(Number(ph.temp_c || bedChoices[bedChoices.length - 1]), maxBed);
    return `
      <div class="pd-chk-pop heat">
        ${chmCap ? `
          <div class="pd-heat-sec">
            <div class="pd-sec-title">Active Chamber Heater (max ${chmMax}°C)</div>
            <div class="pg-chips">
              ${chmChoices.map((t) => `<button type="button" class="pg-chip ${Number(ph.chamber_temp_c || 0) === t ? 'on' : ''}" data-chmtemp="${t}">${t === 0 ? 'Off' : `${t}°C`}</button>`).join('')}
            </div>
          </div>
        ` : ''}
        <div class="pg-row">
          <div><strong>Preheat Bed Before Print</strong><small>Auto-on for ASA / ABS / PA / PC</small></div>
          <button class="pg-tog heat ${ph.enabled ? 'on' : ''}" id="pd-heat-tog"></button>
        </div>
        <div class="pd-heat-sec">
          <div class="pd-sec-title">Bed Temperature (max ${maxBed}°C)</div>
          <div class="pg-chips">
            ${bedChoices.map((t) => `<button class="pg-chip ${curBedTemp === t ? 'on' : ''}" data-htemp="${t}">${t}°C</button>`).join('')}
          </div>
        </div>
        <div class="pd-heat-sec">
          <div class="pd-sec-title">Soak Duration</div>
          <div class="pg-chips">
            ${[15, 30, 45, 60].map((m) => `<button class="pg-chip ${ph.duration_min === m ? 'on' : ''}" data-hmin="${m}">${m}m</button>`).join('')}
          </div>
        </div>
        <div class="pd-heat-desc">${ph.enabled ? `Holds bed at <strong>${curBedTemp}°C for ${ph.duration_min}m</strong> before printing.` : (chmCap && ph.chamber_temp_c > 0 ? `Active chamber heater set to <strong>${ph.chamber_temp_c}°C</strong>.` : 'Bed preheat soak disabled.')}</div>
      </div>
    `;
  }

  function bindMainPrintEvents(el, blockingErrors, lintWarnings, multiPrinter) {
    el.querySelector('#pd-close').onclick = closeDrawer;
    el.querySelector('#pd-summary-card').onclick = (e) => {
      if (e.target.closest('button') || e.target.closest('#pd-slice-now')) return;
      if (!printCtx.slice_summary) return;
      breakdownOpen = !breakdownOpen;
      const card = el.querySelector('#pd-summary-card');
      const acc = el.querySelector('#pd-bd-acc');
      const chev = card?.querySelector('.pd-stat-row .ui-chev');
      const detLbl = card?.querySelector('.pd-det-lbl');
      if (card) card.classList.toggle('expanded', breakdownOpen);
      if (chev) chev.classList.toggle('open', breakdownOpen);
      if (detLbl) detLbl.textContent = breakdownOpen ? '' : 'Details';
      if (acc) {
        if (breakdownOpen) openAccordion(acc);
        else closeAccordion(acc);
      } else {
        renderDrawer();
      }
    };
    el.querySelector('#pd-slice-now')?.addEventListener('click', (e) => { e.stopPropagation(); triggerSpeculativeSlice({ force: true }); });
    el.querySelector('#pd-slice-cancel')?.addEventListener('click', (e) => { e.stopPropagation(); cancelPlateSlice(printCtx?.plate?.id); });
    el.querySelector('#pd-slice-prio')?.addEventListener('click', (e) => { e.stopPropagation(); prioritizePlateSlice(printCtx?.plate?.id); });
    el.querySelectorAll('#pd-feat-seg button').forEach((b) => {
      b.onclick = (e) => { e.stopPropagation(); featureMode = b.dataset.fm; renderDrawer(); };
    });
    el.querySelector('#pd-split-color-tip')?.addEventListener('click', async (e) => {
      e.stopPropagation();
      if (onSplitByColor) {
        await onSplitByColor();
        await refreshContext();
      }
    });

    // Blocking errors Show / Auto-Fix / Fix All
    el.querySelector('#pd-fix-all')?.addEventListener('click', async () => {
      try {
        const res = await apiPost('/api/plates/autofix', { plate_id: printCtx.plate?.id || getState()?.active_plate_id });
        if (res.state) await onStateUpdated(res.state);
        await refreshContext();
        triggerSpeculativeSlice();
      } catch (e) { toast(`Fix all failed: ${e.message}`, 3000); }
    });
    el.querySelectorAll('[data-show-err]').forEach((b) => {
      b.onclick = (e) => {
        e.stopPropagation();
        const err = blockingErrors[Number(b.dataset.showErr)];
        closeDrawer();
        if (err?.clip_bbox && onShowViolation3D) onShowViolation3D(err);
        else if (err && onShowLintFinding) onShowLintFinding(err);
      };
    });
    el.querySelectorAll('[data-fix-err]').forEach((b) => {
      b.onclick = async (e) => {
        e.stopPropagation();
        try {
          const err = blockingErrors[Number(b.dataset.fixErr)];
          const res = await apiPost('/api/plates/autofix', {
            plate_id: printCtx.plate?.id || getState()?.active_plate_id,
            part_ids: err.part_id ? [err.part_id] : undefined,
          });
          if (res.state) await onStateUpdated(res.state);
          await refreshContext();
          triggerSpeculativeSlice();
        } catch (e) { toast(`Auto-Fix failed: ${e.message}`, 3000); }
      };
    });
    el.querySelector('#pd-warn-toggle')?.addEventListener('click', () => {
      warningsOpen = !warningsOpen;
      const grp = el.querySelector('#pd-warn-group');
      const acc = el.querySelector('#pd-warn-acc');
      const chev = grp?.querySelector('.pd-issue-head .ui-chev');
      if (grp) grp.classList.toggle('open', warningsOpen);
      if (chev) chev.classList.toggle('open', warningsOpen);
      if (acc) {
        if (warningsOpen) openAccordion(acc);
        else closeAccordion(acc);
      } else {
        renderDrawer();
      }
    });
    el.querySelectorAll('[data-swap-warn]').forEach((b) => {
      b.onclick = () => { openAmsDropdownKey = b.dataset.swapWarn; renderDrawer(); };
    });
    el.querySelectorAll('[data-show-warn]').forEach((b) => {
      b.onclick = (e) => {
        e.stopPropagation();
        const w = lintWarnings[Number(b.dataset.showWarn)];
        closeDrawer();
        if (w && onShowLintFinding) onShowLintFinding(w);
      };
    });
    el.querySelectorAll('[data-toggle-cluster]').forEach((row) => {
      row.onclick = (e) => {
        if (e.target.closest('button')) return;
        const k = row.dataset.toggleCluster;
        if (openIssueClusters.has(k)) openIssueClusters.delete(k);
        else openIssueClusters.add(k);
        renderDrawer();
      };
    });
    el.querySelectorAll('[data-more-cluster]').forEach((b) => {
      b.onclick = (e) => {
        e.stopPropagation();
        showAllClusters.add(b.dataset.moreCluster);
        renderDrawer();
      };
    });

    // Hardware cards & inline recovery
    const wakeBtn = el.querySelector('#pd-wake-btn');
    if (wakeBtn) {
      wakeBtn.onclick = async (ev) => {
        ev.stopPropagation();
        const pid = printCtx?.printer?.id;
        if (!pid || wakingPrinters.has(pid)) return;
        wakingPrinters.add(pid);
        renderDrawer();
        try {
          await apiPost(`/api/printers/${encodeURIComponent(pid)}/wake`, {});
          toast(`Waking ${printCtx?.printer?.name || 'printer'}…`, 2200);
          if (printCtx?.printer?.id === pid) await refreshContext(pid);
        } catch (e) {
          wakingPrinters.delete(pid);
          toast(`Wake failed: ${e.message}`, 3200);
          if (drawerOpen) renderDrawer();
        }
      };
    }
    const prCard = el.querySelector('#pd-printer-card');
    if (prCard) {
      prCard.onclick = () => {
        if (multiPrinter) {
          printersListMode = 'select';
          printersListFromDrawer = true;
          subView = 'printers';
          onNavStateChange?.({ surface: 'printers', mode: printersListMode });
          renderDrawer();
          refreshPrintersOverview();
        } else {
          const pid = resolvePrinterId();
          if (pid) onOpenDashboard?.(pid);
        }
      };
    }
    el.querySelector('#pd-onboard-cloud')?.addEventListener('click', () => openCloudLoginModal());
    el.querySelector('#pd-onboard-lan')?.addEventListener('click', () => {
      printersListMode = 'select';
      printersListFromDrawer = true;
      addPrinterOpen = true;
      subView = 'printers';
      onNavStateChange?.({ surface: 'printers', mode: printersListMode });
      ensurePrinterModels();
      renderDrawer();
      refreshPrintersOverview();
    });
    const plateCard = el.querySelector('#pd-plate-card');
    if (plateCard) plateCard.onclick = () => { openOptPop = openOptPop === 'plate' ? null : 'plate'; renderDrawer(); };
    el.querySelectorAll('[data-pick-bed]').forEach((b) => {
      b.onclick = async () => {
        openOptPop = null;
        try {
          const res = await apiPost('/api/plates/bed-type', { bed_type: b.dataset.pickBed });
          if (res.state) await onStateUpdated(res.state);
          await refreshContext();
          triggerSpeculativeSlice({ force: true });
        } catch (e) { toast(`Bed type change failed: ${e.message}`, 3000); }
      };
    });
    el.querySelector('#pd-disable-tower')?.addEventListener('click', async () => {
      try {
        const res = await apiPost('/api/plates/prime-tower', {
          plate_id: printCtx?.plate?.id || getState()?.active_plate_id,
          enabled: false,
        });
        if (res.state) await onStateUpdated(res.state, { silent: true, violations: res.violations });
        await refreshContext();
        toast('Prime tower disabled', 2000);
        if ((res.violations || []).length === 0) triggerSpeculativeSlice({ force: true });
      } catch (e) { toast(`Disable tower failed: ${e.message}`, 2800); }
    });
    el.querySelector('#pd-pt-tog')?.addEventListener('click', async () => {
      const nextOn = !Boolean(printCtx?.prime_tower?.enabled);
      try {
        const res = await apiPost('/api/plates/prime-tower', {
          plate_id: printCtx?.plate?.id || getState()?.active_plate_id,
          enabled: nextOn,
        });
        if (res.state) await onStateUpdated(res.state, { silent: true, violations: res.violations });
        await refreshContext();
        toast(nextOn ? 'Prime tower enabled' : 'Prime tower disabled', 1800);
        if ((res.violations || []).length === 0) triggerSpeculativeSlice({ force: true });
      } catch (e) { toast(`Prime tower toggle failed: ${e.message}`, 2800); }
    });
    el.querySelector('#pd-retry-hw')?.addEventListener('click', () => refreshContext(null, { fresh: true }).catch((e) => toast(e.message, 2600)));
    el.querySelector('#pd-cycle-plug')?.addEventListener('click', async () => {
      try {
        toast('Cycling smart plug…', 2500);
        await apiPost(`/api/printers/${encodeURIComponent(printCtx.printer.id)}/cycle-plug`, {});
        await refreshContext(null, { fresh: true });
      } catch (e) { toast(e.message, 2800); }
    });

    // AMS rows & dropdown
    const editAmsBtn = el.querySelector('#pd-edit-ams');
    if (editAmsBtn) editAmsBtn.onclick = () => { subView = 'ams_list'; renderDrawer(); };
    el.querySelectorAll('[data-ams-toggle]').forEach((row) => {
      row.onclick = () => {
        const key = row.dataset.amsToggle;
        openAmsDropdownKey = openAmsDropdownKey === key ? null : key;
        renderDrawer();
      };
    });
    el.querySelectorAll('[data-pick-slot]').forEach((b) => {
      b.onclick = async () => {
        const slotKey = b.dataset.pickSlotKey;
        const fid = Number(b.dataset.pickFid);
        const midx = Number(b.dataset.pickMidx);
        const slot = b.dataset.pickSlot;
        openAmsDropdownKey = null;
        try {
          const data = await apiPost('/api/print/manual-pick', {
            plate_id: printCtx.plate?.id || getState()?.active_plate_id,
            printer_id: printCtx.printer.id,
            slot_key: slotKey,
            filament_id: Number.isFinite(fid) ? fid : undefined,
            model_idx: Number.isFinite(midx) ? midx : undefined,
            slot,
          });
          applyPrintContext(data, printCtx?.printer?.id || null);
          const m = (data.mappings || []).find((x) => filamentSlotKey(x) === slotKey);
          if (m && m.material_mismatch_warn) triggerSpeculativeSlice({ force: true });
        } catch (e) { toast(`Tray pick failed: ${e.message}`, 2800); }
      };
    });
    el.querySelectorAll('[data-open-ams-edit]').forEach((b) => {
      b.onclick = () => { openAmsDropdownKey = null; subView = 'ams_list'; renderDrawer(); };
    });

    // Shared Animated 2x2 Options Grid
    const saveAutoPower = async (patch) => {
      const pid = printCtx?.printer?.id;
      if (!pid) return;
      const body = patch.toggle ? { enabled: !opts.auto_power.enabled } : patch;
      opts.auto_power = { ...opts.auto_power, ...body };
      renderDrawer();
      try {
        const res = await apiPost(`/api/printers/${encodeURIComponent(pid)}/auto-power`, body);
        if (res.auto_power) {
          syncCachedPrinterField(pid, 'auto_power', res.auto_power);
          if (typeof window !== 'undefined' && typeof CustomEvent === 'function') {
            window.dispatchEvent(new CustomEvent('bambuild:printer-config-changed', {
              detail: { printerId: pid, kind: 'auto_power', auto_power: res.auto_power },
            }));
          }
          if (printCtx?.printer?.id === pid) {
            hydratePrinterAutomationOpts(printCtx);
            renderDrawer();
          }
        }
      } catch (e) { toast(`Auto power-off save failed: ${e.message}`, 2800); }
    };
    const saveCalibPatch = (patch) => {
      const pid = printCtx?.printer?.id;
      if (!pid || !patch || typeof patch !== 'object') return;
      const curSchema = Array.isArray(calibSchema) ? calibSchema.slice() : null;
      const nextCalib = { ...opts.calib, ...patch };
      if (Array.isArray(curSchema)) {
        for (const item of curSchema) {
          if (item.kind === 'tri_mode' && Object.prototype.hasOwnProperty.call(patch, item.key) && item.bool_key) {
            nextCalib[item.bool_key] = String(patch[item.key]).toLowerCase() !== 'off';
          }
        }
      }
      opts.calib = nextCalib;
      hydratedCalibForPrinterId = pid;
      calibByPrinter.set(pid, { calib: { ...nextCalib }, schema: curSchema ? curSchema.slice() : null });
      syncCachedCalibForPrinter(pid, nextCalib, curSchema);
      renderDrawer();

      // Serialize calibration saves per printer in strict click order so overlapping clicks
      // can never persist an earlier selection after a later one.
      calibInFlightByPrinter.set(pid, (calibInFlightByPrinter.get(pid) || 0) + 1);
      const prevChain = calibSaveChainByPrinter.get(pid) || Promise.resolve();
      const nextChain = prevChain.catch(() => {}).then(async () => {
        try {
          const res = await apiPost(`/api/printers/${encodeURIComponent(pid)}/calibration`, patch);
          const remaining = Math.max(0, (calibInFlightByPrinter.get(pid) || 1) - 1);
          calibInFlightByPrinter.set(pid, remaining);
          if (res?.calib && typeof res.calib === 'object') {
            const respSchema = Array.isArray(res.calib_schema)
              ? res.calib_schema.slice()
              : (calibByPrinter.get(pid)?.schema?.slice() ?? curSchema);
            calibConfirmedByPrinter.set(pid, {
              calib: { ...res.calib },
              schema: respSchema ? respSchema.slice() : null,
            });
            // Apply server response once this printer's queued edits have drained
            if (remaining === 0) {
              calibByPrinter.set(pid, {
                calib: { ...res.calib },
                schema: respSchema ? respSchema.slice() : null,
              });
              syncCachedCalibForPrinter(pid, res.calib, respSchema);
              if (printCtx?.printer?.id === pid) {
                opts.calib = { ...res.calib };
                calibSchema = respSchema ? respSchema.slice() : null;
                hydratedCalibForPrinterId = pid;
                renderDrawer();
              }
            }
          }
        } catch (e) {
          const remaining = Math.max(0, (calibInFlightByPrinter.get(pid) || 1) - 1);
          calibInFlightByPrinter.set(pid, remaining);
          const confirmed = calibConfirmedByPrinter.get(pid);
          if (remaining === 0 && confirmed) {
            calibByPrinter.set(pid, {
              calib: { ...confirmed.calib },
              schema: confirmed.schema ? confirmed.schema.slice() : null,
            });
            syncCachedCalibForPrinter(pid, confirmed.calib, confirmed.schema);
            if (printCtx?.printer?.id === pid) {
              opts.calib = { ...confirmed.calib };
              calibSchema = confirmed.schema ? confirmed.schema.slice() : null;
              renderDrawer();
            }
          }
          toast(`Calibration save failed: ${e.message}`, 2800);
        }
      });
      calibSaveChainByPrinter.set(pid, nextChain);
      return nextChain;
    };
    bindOptionsGridEvents(el, {
      openKey: ['video', 'auto_power', 'calib', 'preheat'].includes(openOptPop) ? openOptPop : null,
      onSetOpenKey: (nextKey, { animated } = {}) => {
        openOptPop = nextKey;
        animateOptPop = animated ? nextKey : null;
        renderDrawer();
      },
      onVideoMode: async (mode) => {
        const pid = printCtx?.printer?.id;
        opts.video.mode = mode;
        opts.video.hifps = mode !== 'off';
        opts.video.fail_only = mode === 'hifps_fail';
        renderDrawer();
        if (pid) {
          try {
            const res = await apiPost(`/api/printers/${encodeURIComponent(pid)}/video/config`, { mode });
            if (res.video) {
              syncCachedPrinterField(pid, 'video', res.video);
              if (typeof window !== 'undefined' && typeof CustomEvent === 'function') {
                window.dispatchEvent(new CustomEvent('bambuild:printer-config-changed', {
                  detail: { printerId: pid, kind: 'video', video: res.video },
                }));
              }
              if (printCtx?.printer?.id === pid) {
                hydratePrinterAutomationOpts(printCtx);
                renderDrawer();
              }
            }
          } catch (e) { toast(`Video save failed: ${e.message}`, 2800); }
        }
      },
      onTimelapse: () => {
        const pid = printCtx?.printer?.id || resolvePrinterId();
        setTimelapse(pid, !getTimelapse(pid));
        renderDrawer();
        triggerSpeculativeSlice({ force: true });
      },
      onAutoPowerPatch: (patch) => saveAutoPower(patch),
      onToggleApRules: () => {
        autoPowerRulesOpen = !autoPowerRulesOpen;
        renderDrawer();
      },
      onCalibToggle: (key) => {
        const item = Array.isArray(calibSchema) ? calibSchema.find((x) => x.key === key) : null;
        const cur = Object.prototype.hasOwnProperty.call(opts.calib, key)
          ? Boolean(opts.calib[key])
          : Boolean(item?.default);
        saveCalibPatch({ [key]: !cur });
      },
      onCalibMode: (key, val) => {
        saveCalibPatch({ [key]: val });
      },
    });
    el.querySelectorAll('[data-chmtemp]').forEach((b) => {
      b.onclick = () => {
        const ph = ensurePreheatEntry(printCtx?.printer?.id);
        ph.touched = true;
        ph.chamber_temp_c = Number(b.dataset.chmtemp);
        renderDrawer();
      };
    });
    el.querySelector('#pd-reveal-handoff')?.addEventListener('click', async () => {
      if (isRemoteClientSession()) return;
      const fp = getActiveJob(printCtx?.printer?.id)?.handoff_file;
      if (!fp) return;
      try {
        await apiPost('/api/desktop/reveal-handoff', { path: fp });
      } catch (e) {
        toast(`Could not reveal file: ${e.message}`, 3000);
      }
    });
    el.querySelector('#pd-dismiss-err')?.addEventListener('click', async () => {
      const pid = printCtx?.printer?.id || resolvePrinterId();
      if (pid) activeJobByPrinter.delete(pid);
      if (printCtx) printCtx.job = null;
      updateTopbarPrintBtn();
      renderDrawer();
      try {
        await apiPost('/api/print/dismiss', { printer_id: pid });
      } catch (_) {}
    });
    el.querySelector('#pd-heat-tog')?.addEventListener('click', () => {
      const ph = ensurePreheatEntry(printCtx?.printer?.id);
      ph.touched = true;
      ph.enabled = !ph.enabled;
      renderDrawer();
    });
    el.querySelectorAll('[data-htemp]').forEach((b) => {
      b.onclick = () => {
        const ph = ensurePreheatEntry(printCtx?.printer?.id);
        ph.touched = true;
        ph.enabled = true;
        ph.temp_c = Number(b.dataset.htemp);
        renderDrawer();
      };
    });
    el.querySelectorAll('[data-hmin]').forEach((b) => {
      b.onclick = () => {
        const ph = ensurePreheatEntry(printCtx?.printer?.id);
        ph.touched = true;
        ph.enabled = true;
        ph.duration_min = Number(b.dataset.hmin);
        renderDrawer();
      };
    });

    // Start Print (always submit the exact plate_id & mapping validated in the displayed printCtx!)
    el.querySelector('#pd-start-print')?.addEventListener('click', async () => {
      if (!printCtx?.plate?.id) return;
      try {
        const pid = printCtx.printer.id;
        const tl = getTimelapse(pid);
        const effPh = getEffectivePreheat(pid, printCtx.printer?.capabilities);
        const videoPayload = (hydratedVideoForPrinterId && hydratedVideoForPrinterId === pid)
          ? { ...opts.video, timelapse: tl }
          : { timelapse: tl };
        const calibPayload = (hydratedCalibForPrinterId && hydratedCalibForPrinterId === pid)
          ? { ...opts.calib }
          : undefined;
        const res = await apiPost('/api/print/start', {
          printer_id: pid,
          plate_id: printCtx.plate.id,
          mapping: buildMappingPayload(),
          options: {
            video: videoPayload,
            ...(calibPayload ? { calib: calibPayload } : {}),
            preheat: {
              enabled: effPh.enabled,
              temp_c: effPh.temp_c,
              duration_min: effPh.duration_min,
              chamber_temp_c: effPh.chamber_temp_c || 0,
            },
          },
        });
        setActiveJob(pid, res.job);
        updateTopbarPrintBtn();
        renderDrawer();
      } catch (e) {
        toast(`Print blocked: ${e.message}`, 3500);
      }
    });
  }

  // ==================== AMS TRAYS & MATERIAL-FILTERED PROFILE EDITOR (SHARED COMPONENT) ====================

  function renderAmsListView(el) {
    el._renderedView = 'ams_list';
    el._renderedHtml = null;
    const st = printCtx?.status || {};
    const amsLocked = isPrinterBusyState(st);
    const trays = st.trays || [];
    el.innerHTML = renderAmsTrayListHtml(trays, { backLabel: '‹ AMS Spools', showSync: true, readOnly: amsLocked });
    bindAmsTrayListEvents(el, {
      trays,
      onBack: () => { subView = 'main'; renderDrawer(); },
      onSync: () => refreshContext(null, { fresh: true }),
      onEditSlot: async (slot, tr) => {
        if (amsLocked) return;
        editState = createAmsEditState(tr, slot);
        subView = 'ams_edit';
        renderDrawer();
        try {
          await loadProfiles(editState.material);
          renderDrawer();
        } catch (err) {
          toast(`Failed loading profiles: ${err.message}`, 2800);
        }
      },
    });
  }

  function renderAmsEditView(el) {
    el._renderedView = 'ams_edit';
    el._renderedHtml = null;
    const st = printCtx?.status || {};
    if (!editState || isPrinterBusyState(st)) {
      editState = null;
      subView = 'ams_list';
      renderAmsListView(el);
      return;
    }
    el.innerHTML = renderAmsSlotEditorHtml(editState, profilesCache, {
      showClose: true,
      loading: profilesLoading,
    });
    bindAmsSlotEditorEvents(el, {
      printerId: printCtx?.printer?.id,
      printerModel: printCtx?.printer?.model || getState()?.selected_printer_model || null,
      editState,
      profiles: profilesCache,
      onProfilesLoaded: (next) => { profilesCache = next; },
      onRender: () => renderDrawer(),
      onBack: () => { subView = 'ams_list'; renderDrawer(); },
      onClose: closeDrawer,
      onSaved: async () => {
        const savedPid = printCtx?.printer?.id || resolvePrinterId();
        subView = 'main';
        invalidatePrinterCache(savedPid);
        await refreshContext();
        onAmsUpdated?.(savedPid);
        triggerSpeculativeSlice({ force: true });
      },
      toast,
    });
  }

  // ==================== MULTI-PRINTER SELECTOR & DIRECTORY ====================

  function printerRowStatusMeta(p) {
    return printerStatusMeta(p, { allowNullWhenUnknown: true });
  }

  function formatModelSpecLine(m) {
    if (!m) return '';
    const bed = Array.isArray(m.bed_mm) && m.bed_mm.length >= 2
      ? `${Math.round(Number(m.bed_mm[0]))}×${Math.round(Number(m.bed_mm[1]))}×${Math.round(Number(m.max_z_mm || 250))} mm`
      : '';
    const noz = Number(m.nozzle_count || 1) > 1 ? `${m.nozzle_count} nozzles` : '1 nozzle';
    const cam = m.camera_protocol === 'rtsps' ? 'RTSPS' : 'LAN Cam';
    return [bed, noz, cam].filter(Boolean).join(' · ');
  }

  function isPrinterRemovable(p) {
    if (!p) return false;
    if (p.removable === false || p.source === 'cloud') return false;
    return true;
  }

  function isPrinterIdleForRemove(p) {
    if (!p) return false;
    return !isPrinterBusyState(p);
  }

  function renderPrintersView(el) {
    const isDashMode = printersListMode === 'dashboard';
    const ctxPrinters = printCtx?.printers || [];
    const ovById = new Map((printersOverview || []).map((x) => [x.id, x]));
    const baseList = Array.isArray(printersOverview)
      ? printersOverview
      : ctxPrinters;
    const list = baseList.map((p) => {
      const ctxMatch = ctxPrinters.find((x) => x.id === p.id) || {};
      const ovMatch = ovById.get(p.id) || {};
      return { ...ctxMatch, ...ovMatch, ...p };
    });
    const curId = getState()?.selected_printer_id || printCtx?.printer?.id || null;
    const headLeft = isDashMode
      ? '<h3>Printers</h3>'
      : (printersListFromDrawer
        ? '<button class="pd-back-title" id="pr-back">‹ Select Printer</button>'
        : '<h3>Select Printer</h3>');
    const dashIconSvg = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="7" height="9" rx="1.5"/><rect x="14" y="3" width="7" height="5" rx="1.5"/><rect x="14" y="12" width="7" height="9" rx="1.5"/><rect x="3" y="16" width="7" height="5" rx="1.5"/></svg>';

    const models = Array.isArray(addPrinterModels) ? addPrinterModels : [];
    const selModelObj = models.find((m) => m.id === addPrinterDraft.model) || models[0] || {
      id: addPrinterDraft.model || 'P1S',
      label: addPrinterDraft.model || 'P1S',
      bed_mm: [256, 256],
      max_z_mm: 250,
      nozzle_count: 1,
      camera_protocol: 'tls_jpeg',
    };
    const modelOptionsHtml = models.length
      ? models.map((m) => {
          const bedStr = `${Math.round(Number(m.bed_mm?.[0] || 256))}×${Math.round(Number(m.bed_mm?.[1] || 256))} mm`;
          const selected = m.id === selModelObj.id ? ' selected' : '';
          return `<option value="${esc(m.id)}"${selected}>${esc(m.label)} · ${bedStr}</option>`;
        }).join('')
      : `<option value="${esc(selModelObj.id)}">Loading models…</option>`;

    const lanDiscHtml = (() => {
      if (scanningLanPrinters) {
        return '<div class="pd-pr-scan-note">Scanning local network for Bambu printers…</div>';
      }
      if (!Array.isArray(discoveredLanPrinters)) return '';
      if (!discoveredLanPrinters.length) {
        return discoveredLanNote
          ? `<div class="pd-pr-scan-note">${esc(discoveredLanNote)}</div>`
          : '';
      }
      return `
        <div class="pd-pr-scan-list">
          ${discoveredLanPrinters.map((d, idx) => {
            const sub = [d.model || '', d.ip || '', d.bind_state === 'free' ? 'LAN-only' : ''].filter(Boolean).join(' · ');
            const badge = d.already_added
              ? `<span class="pd-pr-scan-badge">${d.existing_source === 'cloud' ? 'Cloud' : 'Added'}</span>`
              : '<span class="pd-pr-scan-pick">Use ›</span>';
            return `
              <button type="button" class="pd-pr-scan-item${d.already_added ? ' is-added' : ''}" data-lan-pick="${idx}" ${d.already_added ? 'disabled' : ''}>
                <img class="pd-hw-img sm" src="${esc(printerAssetForModel(d.model))}" alt="" />
                <div class="pd-tray-info">
                  <strong>${esc(d.name || d.model || 'Bambu Printer')}</strong>
                  <div class="pd-tray-sub">${esc(sub)}</div>
                </div>
                ${badge}
              </button>
            `;
          }).join('')}
        </div>
      `;
    })();

    const addFormHtml = addPrinterOpen ? `
      <form class="pd-pr-form" id="pr-add-form" autocomplete="off">
        <div class="pd-pr-form-head">
          <div class="pd-pr-form-hint">
            <strong>Add Non-Cloud Printer</strong>
            <span>Bambu Cloud printers sync automatically from your account.</span>
          </div>
          <button type="button" class="pd-edit-btn pd-scan-lan-btn" id="pr-scan-lan" ${scanningLanPrinters ? 'disabled' : ''}>${scanningLanPrinters ? 'Scanning…' : 'Scan LAN'}</button>
        </div>
        ${lanDiscHtml}
        <div class="pd-pr-preview">
          <img class="pd-hw-img" id="pr-add-preview-img" src="${esc(printerAssetForModel(selModelObj.id))}" alt="" />
          <div class="pd-tray-info">
            <strong id="pr-add-preview-title">Bambu Lab ${esc(selModelObj.label)}</strong>
            <div class="pd-tray-sub" id="pr-add-preview-meta">${esc(formatModelSpecLine(selModelObj))}</div>
          </div>
        </div>
        <label class="pd-pr-field">
          <span>Printer Model</span>
          <select id="pr-add-model">${modelOptionsHtml}</select>
        </label>
        <label class="pd-pr-field">
          <span>Printer Name</span>
          <input type="text" id="pr-add-name" maxlength="80" required placeholder="e.g. Workshop P3C" value="${esc(addPrinterDraft.name)}" />
        </label>
        <div class="pd-pr-form-row">
          <label class="pd-pr-field">
            <span>LAN IP Address <em class="muted">(optional)</em></span>
            <input type="text" id="pr-add-ip" maxlength="128" placeholder="e.g. 192.168.1.50" value="${esc(addPrinterDraft.ip)}" />
          </label>
          <label class="pd-pr-field">
            <span>Serial Number <em class="muted">(optional)</em></span>
            <input type="text" id="pr-add-serial" maxlength="64" placeholder="Optional" value="${esc(addPrinterDraft.serial)}" />
          </label>
        </div>
        <label class="pd-pr-field">
          <span>LAN Access Code <em class="muted">(optional, stored privately)</em></span>
          <input type="password" id="pr-add-code" maxlength="64" autocomplete="new-password" placeholder="8-character LAN code" value="" />
        </label>
        <div class="pd-pr-form-acts">
          <button type="button" class="pd-edit-btn" id="pr-add-cancel" ${addPrinterSaving ? 'disabled' : ''}>Cancel</button>
          <button type="submit" class="pd-add-pr-btn primary" id="pr-add-save" ${addPrinterSaving ? 'disabled' : ''}>${addPrinterSaving ? 'Saving…' : 'Save Printer'}</button>
        </div>
      </form>
    ` : '';

    const emptyHtml = (printersOverview === null)
      ? '<div class="muted" style="padding:18px;text-align:center">Loading printers…</div>'
      : (addPrinterOpen ? '' : renderOnboardingCardHtml({ idPrefix: 'pr' }));

    const cloudSignedIn = Boolean(cloudAuth?.signed_in);
    const cloudRemote = Boolean(cloudAuth?.remote || isRemoteClientSession());
    const cloudBarHtml = cloudSignedIn
      ? `
        <div class="pd-cloud-bar connected">
          <div class="pd-cloud-meta">
            <span class="pd-cloud-pill">Cloud Connected</span>
            ${cloudAuth?.email ? `<span class="pd-cloud-email" title="${esc(cloudAuth.email)}">${esc(cloudAuth.email)}</span>` : ''}
          </div>
          <div class="pd-cloud-acts">
            <button type="button" class="pd-edit-btn pd-sync-pr-btn" id="pr-sync-cloud" ${syncingCloudPrinters ? 'disabled' : ''} title="Sync printers from Bambu Cloud">${syncingCloudPrinters ? 'Syncing…' : '↻ Sync'}</button>
            <button type="button" class="pd-edit-btn" id="pr-cloud-logout" title="Sign out of Bambu Cloud">Sign out</button>
          </div>
        </div>
      `
      : `
        <div class="pd-cloud-bar">
          <div class="pd-cloud-meta">
            <span class="muted" style="font-size:12px">${cloudRemote ? 'Bambu Cloud sign-in requires localhost' : 'Bambu Cloud not connected'}</span>
          </div>
          <div class="pd-cloud-acts">
            ${cloudRemote ? '' : '<button type="button" class="pd-add-pr-btn" id="pr-cloud-signin">Sign in to Bambu Cloud</button>'}
          </div>
        </div>
      `;

    const html = `
      <div class="pd-head">
        ${headLeft}
        <div class="pd-head-acts">
          <button type="button" class="pd-add-pr-btn" id="pr-toggle-add">${addPrinterOpen ? 'Close' : '+ Add'}</button>
          <button class="pd-x" id="pr-close">×</button>
        </div>
      </div>
      ${cloudBarHtml}
      ${addFormHtml}
      <div class="pd-tray-list">
        ${list.length === 0
          ? emptyHtml
          : list.map((p) => {
              const sm = printerRowStatusMeta(p);
              const isSelected = !isDashMode && p.id === curId;
              const isPendingSelect = !isDashMode && selectingPrinterId === p.id;
              const bedLabel = (Array.isArray(p.bed_mm) && p.bed_mm.length >= 2)
                ? ` · ${Math.round(Number(p.bed_mm[0]))}×${Math.round(Number(p.bed_mm[1]))}mm`
                : '';
              const statusHtml = sm
                ? `<span class="pd-pr-status ${sm.cls}"><span class="db-status-dot ${sm.cls}"></span>${esc(sm.label)}</span>`
                : '';
              const canRemove = isPrinterRemovable(p) && isPrinterIdleForRemove(p);
              const confirmRm = canRemove && confirmRemovePrinterId === p.id;
              const removeCtrl = !canRemove
                ? ''
                : (confirmRm
                  ? `<button type="button" class="pd-edit-btn pd-pr-rm-confirm" data-confirm-remove="${esc(p.id)}">Confirm</button><button type="button" class="pd-edit-btn" data-cancel-remove="1">Keep</button>`
                  : `<button type="button" class="pd-edit-btn pd-pr-rm-btn" data-remove-pr="${esc(p.id)}" title="Remove ${esc(p.name)}">Remove</button>`);
              return `
                <div class="pd-tray-card pd-pr-card ${(isSelected || isPendingSelect) ? 'editing' : ''}${isPendingSelect ? ' is-pending' : ''}" data-pr-card="${esc(p.id)}" role="button" tabindex="0"${isPendingSelect ? ' aria-busy="true"' : ''}>
                  <img class="pd-hw-img" src="${esc(printerAssetForModel(p.model))}" alt="" />
                  <div class="pd-tray-info">
                    <div class="pd-pr-name-row">
                      <strong>${esc(p.name)}</strong>
                      ${statusHtml}
                    </div>
                    <div class="pd-tray-sub">${esc(p.model || '')}${bedLabel}${p.source === 'cloud' ? ' · Cloud' : ''}${p.has_smart_plug ? ' · Smart Plug' : ''}</div>
                  </div>
                  <div class="pd-pr-acts">
                    ${removeCtrl}
                    ${isDashMode
                      ? '<span class="pd-card-chev">›</span>'
                      : `${isPendingSelect ? '<span class="pd-mini-spin" aria-label="Selecting"></span>' : (isSelected ? '<span class="pd-rfid">Active</span>' : '')}<button type="button" class="pd-edit-btn pd-dash-btn" data-open-dash="${esc(p.id)}" title="Open ${esc(p.name)} Dashboard" aria-label="Open ${esc(p.name)} Dashboard">${dashIconSvg}</button>`}
                  </div>
                </div>
              `;
            }).join('')}
      </div>
    `;
    const viewKey = `printers:${printersListMode}:${printersListFromDrawer ? 'in' : 'ext'}:${addPrinterOpen ? 'add' : 'list'}:${models.length}:${addPrinterSaving ? 's' : 'i'}:${syncingCloudPrinters ? 'y' : 'n'}:${scanningLanPrinters ? 'l' : 'd'}:${Array.isArray(discoveredLanPrinters) ? discoveredLanPrinters.length : 'x'}:${confirmRemovePrinterId || ''}:${selectingPrinterId || ''}:${cloudSignedIn ? 'cin' : 'cout'}:${cloudAuth?.email || ''}`;
    if (!commitDrawerHtml(el, viewKey, html)) return;
    el.querySelector('#pr-back')?.addEventListener('click', () => {
      addPrinterOpen = false;
      discoveredLanPrinters = null;
      discoveredLanNote = '';
      confirmRemovePrinterId = null;
      subView = 'main';
      onNavStateChange?.({ surface: 'print' });
      renderDrawer();
    });
    el.querySelector('#pr-close').onclick = closeDrawer;
    el.querySelector('#pr-cloud-signin')?.addEventListener('click', () => openCloudLoginModal());
    el.querySelector('#pr-onboard-cloud')?.addEventListener('click', () => openCloudLoginModal());
    el.querySelector('#pr-cloud-logout')?.addEventListener('click', () => signOutBambuCloud());
    el.querySelector('#pr-onboard-lan')?.addEventListener('click', () => {
      addPrinterOpen = true;
      ensurePrinterModels();
      renderDrawer();
      if (window.matchMedia?.('(pointer: fine)')?.matches) {
        el.querySelector('#pr-add-name')?.focus();
      }
    });

    el.querySelector('#pr-sync-cloud')?.addEventListener('click', async () => {
      if (syncingCloudPrinters) return;
      syncingCloudPrinters = true;
      renderDrawer();
      try {
        const res = await apiPost('/api/printers/sync', {});
        syncingCloudPrinters = false;
        await refreshPrintersOverview();
        if (res?.state && onStateUpdated) {
          await onStateUpdated(res.state, { silent: true, nonBlocking: true });
        }
        onPrintersChanged?.();
        const addedN = (res?.added || []).length;
        const removedN = (res?.removed || []).length;
        const parts = [];
        if (addedN) parts.push(`${addedN} added`);
        if (removedN) parts.push(`${removedN} removed`);
        const msg = parts.length
          ? `Cloud sync: ${parts.join(', ')}`
          : `Cloud printers up to date (${res?.cloud_count ?? 0})`;
        toast(msg, 2400);
        if (drawerOpen && !addPrinterOpen) renderDrawer();
      } catch (err) {
        syncingCloudPrinters = false;
        toast(`Cloud sync failed: ${err.message}`, 3200);
        if (drawerOpen && !addPrinterOpen) renderDrawer();
      }
    });

    const openAddFormHandler = () => {
      addPrinterOpen = !addPrinterOpen;
      confirmRemovePrinterId = null;
      if (addPrinterOpen) {
        ensurePrinterModels();
      } else {
        discoveredLanPrinters = null;
        discoveredLanNote = '';
      }
      renderDrawer();
      if (addPrinterOpen && window.matchMedia?.('(pointer: fine)')?.matches) {
        el.querySelector('#pr-add-name')?.focus();
      }
    };
    el.querySelector('#pr-toggle-add')?.addEventListener('click', openAddFormHandler);
    el.querySelector('#pr-empty-add')?.addEventListener('click', () => {
      addPrinterOpen = true;
      ensurePrinterModels();
      renderDrawer();
      if (window.matchMedia?.('(pointer: fine)')?.matches) {
        el.querySelector('#pr-add-name')?.focus();
      }
    });

    const addForm = el.querySelector('#pr-add-form');
    if (addForm) {
      const nameIn = addForm.querySelector('#pr-add-name');
      const modelSel = addForm.querySelector('#pr-add-model');
      const ipIn = addForm.querySelector('#pr-add-ip');
      const serialIn = addForm.querySelector('#pr-add-serial');
      const codeIn = addForm.querySelector('#pr-add-code');

      nameIn?.addEventListener('input', () => { addPrinterDraft.name = nameIn.value; });
      ipIn?.addEventListener('input', () => { addPrinterDraft.ip = ipIn.value; });
      serialIn?.addEventListener('input', () => { addPrinterDraft.serial = serialIn.value; });
      addForm.querySelector('#pr-scan-lan')?.addEventListener('click', async () => {
        if (scanningLanPrinters) return;
        scanningLanPrinters = true;
        discoveredLanNote = '';
        renderDrawer();
        try {
          const res = await apiPost('/api/printers/discover-lan', { timeout: 3.0 });
          scanningLanPrinters = false;
          discoveredLanPrinters = Array.isArray(res?.printers) ? res.printers : [];
          discoveredLanNote = res?.note || '';
          if (drawerOpen) renderDrawer();
        } catch (err) {
          scanningLanPrinters = false;
          discoveredLanPrinters = [];
          discoveredLanNote = `LAN scan failed: ${err.message}`;
          if (drawerOpen) renderDrawer();
        }
      });
      addForm.querySelectorAll('[data-lan-pick]').forEach((btn) => {
        btn.addEventListener('click', () => {
          const idx = Number(btn.dataset.lanPick);
          const picked = Array.isArray(discoveredLanPrinters) ? discoveredLanPrinters[idx] : null;
          if (!picked || picked.already_added) return;
          addPrinterDraft.model = picked.model || addPrinterDraft.model || 'P1S';
          addPrinterDraft.name = picked.name || picked.model || '';
          addPrinterDraft.ip = picked.ip || '';
          addPrinterDraft.serial = picked.serial || '';
          renderDrawer();
          toast('Filled printer details — enter LAN Access Code to connect', 2600);
          el.querySelector('#pr-add-code')?.focus();
        });
      });
      modelSel?.addEventListener('change', () => {
        const nextId = modelSel.value;
        addPrinterDraft.model = nextId;
        const mObj = (addPrinterModels || []).find((m) => m.id === nextId);
        const img = addForm.querySelector('#pr-add-preview-img');
        const title = addForm.querySelector('#pr-add-preview-title');
        const meta = addForm.querySelector('#pr-add-preview-meta');
        if (img) img.src = printerAssetForModel(nextId);
        if (title) title.textContent = `Bambu Lab ${mObj?.label || nextId}`;
        if (meta && mObj) meta.textContent = formatModelSpecLine(mObj);
      });
      addForm.querySelector('#pr-add-cancel')?.addEventListener('click', () => {
        addPrinterOpen = false;
        discoveredLanPrinters = null;
        discoveredLanNote = '';
        renderDrawer();
      });
      addForm.addEventListener('submit', async (e) => {
        e.preventDefault();
        if (addPrinterSaving) return;
        const name = String(nameIn?.value || '').trim();
        const model = String(modelSel?.value || addPrinterDraft.model || 'P1S').trim();
        const ip = String(ipIn?.value || '').trim();
        const serial = String(serialIn?.value || '').trim();
        const accessCode = String(codeIn?.value || '').trim();
        if (!name) {
          toast('Please enter a printer name', 2200);
          nameIn?.focus();
          return;
        }
        const payload = { name, model };
        if (ip) payload.ip = ip;
        if (serial) payload.serial = serial;
        if (accessCode) payload.access_code = accessCode;
        addPrinterSaving = true;
        renderDrawer();
        try {
          const res = await apiPost('/api/printers', payload);
          addPrinterDraft = { name: '', model, ip: '', serial: '' };
          discoveredLanPrinters = null;
          discoveredLanNote = '';
          addPrinterOpen = false;
          addPrinterSaving = false;
          await refreshPrintersOverview();
          if (res?.state && onStateUpdated) {
            await onStateUpdated(res.state, { silent: true, nonBlocking: true });
          }
          onPrintersChanged?.();
          toast(`Added ${res?.printer?.name || name}`, 2400);
          renderDrawer();
        } catch (err) {
          addPrinterSaving = false;
          toast(`Add printer failed: ${err.message}`, 3200);
          renderDrawer();
        }
      });
    }

    const handleCardActivate = async (pid) => {
      if (!pid || selectingPrinterId) return;
      if (isDashMode) {
        closeDrawer();
        onOpenDashboard?.(pid);
        return;
      }
      if (pid === curId) {
        if (printersListFromDrawer) {
          subView = 'main';
          onNavStateChange?.({ surface: 'print' });
          renderDrawer();
        } else {
          closeDrawer();
        }
        return;
      }
      const picked = list.find((x) => x.id === pid);
      selectingPrinterId = pid;
      renderDrawer();
      try {
        const res = await apiPost(`/api/printers/${encodeURIComponent(pid)}/select`, { wake: true });
        selectingPrinterId = null;
        if (res?.wake_error) {
          toast(`Active printer: ${picked?.name || pid} (wake failed: ${res.wake_error})`, 3200);
        } else if (!printersListFromDrawer) {
          toast(`Active printer: ${picked?.name || pid}`, 2000);
        }
        if (printersListFromDrawer) {
          subView = 'main';
          onNavStateChange?.({ surface: 'print' });
          const curPlateId = getState()?.active_plate_id || null;
          const ck = ctxCacheKey(curPlateId, pid);
          printCtx = (ck && ctxCacheByPlate.get(ck)) || null;
          if (printCtx) hydratePrinterAutomationOpts(printCtx, { fromCache: true });
          renderDrawer();
          skipNextActivePrinterRefreshFor = pid;
          try {
            if (res?.state && onStateUpdated) {
              await onStateUpdated(res.state, { silent: true, nonBlocking: true, forceAcceptSettled: true });
            }
          } finally {
            if (skipNextActivePrinterRefreshFor === pid) skipNextActivePrinterRefreshFor = null;
          }
          onPrintersChanged?.();
          await refreshContext(pid);
        } else {
          closeDrawer();
          if (res?.state && onStateUpdated) {
            await onStateUpdated(res.state, { silent: true, nonBlocking: true, forceAcceptSettled: true });
          }
          onPrintersChanged?.();
        }
      } catch (e) {
        selectingPrinterId = null;
        if (skipNextActivePrinterRefreshFor === pid) skipNextActivePrinterRefreshFor = null;
        toast(e.message, 2800);
        if (drawerOpen) renderDrawer();
      }
    };

    const listWrap = el.querySelector('.pd-tray-list');
    if (listWrap) {
      listWrap.onclick = (e) => {
        if (e.target.closest('[data-open-dash], [data-remove-pr], [data-confirm-remove], [data-cancel-remove]')) return;
        const card = e.target.closest('[data-pr-card]');
        if (card) handleCardActivate(card.dataset.prCard);
      };
      listWrap.onkeydown = (e) => {
        if (e.key !== 'Enter' && e.key !== ' ') return;
        const card = e.target.closest('[data-pr-card]');
        if (card) {
          e.preventDefault();
          handleCardActivate(card.dataset.prCard);
        }
      };
    }
    el.querySelectorAll('[data-open-dash]').forEach((b) => {
      b.onclick = (e) => {
        e.stopPropagation();
        const pid = b.dataset.openDash;
        closeDrawer();
        onOpenDashboard?.(pid);
      };
    });
    el.querySelectorAll('[data-remove-pr]').forEach((b) => {
      b.onclick = (e) => {
        e.stopPropagation();
        confirmRemovePrinterId = b.dataset.removePr;
        renderDrawer();
      };
    });
    el.querySelectorAll('[data-cancel-remove]').forEach((b) => {
      b.onclick = (e) => {
        e.stopPropagation();
        confirmRemovePrinterId = null;
        renderDrawer();
      };
    });
    el.querySelectorAll('[data-confirm-remove]').forEach((b) => {
      b.onclick = async (e) => {
        e.stopPropagation();
        const pid = b.dataset.confirmRemove;
        const target = list.find((x) => x.id === pid);
        confirmRemovePrinterId = null;
        try {
          const res = await apiDelete(`/api/printers/${encodeURIComponent(pid)}`);
          evictPrinterState(pid);
          await refreshPrintersOverview();
          if (res?.state && onStateUpdated) {
            await onStateUpdated(res.state, { silent: true, nonBlocking: true });
          }
          onPrintersChanged?.();
          toast(`Removed ${target?.name || pid}`, 2200);
          renderDrawer();
        } catch (err) {
          toast(`Remove failed: ${err.message}`, 3200);
          renderDrawer();
        }
      };
    });
  }

  // ==================== ACTIVE HOST-OWNED PRINT PIPELINE VIEW ====================

  function renderActivePipeline(el) {
    el._renderedView = 'pipeline';
    el._renderedHtml = null;
    const j = getActiveJob(printCtx?.printer?.id);
    if (!j) {
      renderMainPrintView(el);
      return;
    }
    const stepIdx = { booting: 0, slicing: 1, verifying_ams: 1, preheating: 2, sending: 3 }[j.state] ?? 0;
    const ico = (i) => (i < stepIdx ? '<span class="pd-step-ico done">✓</span>' : (i === stepIdx ? '<span class="pd-step-ico run"><span class="pd-mini-spin"></span></span>' : `<span class="pd-step-ico wait">${i + 1}</span>`));
    const pKey = pipeTrackKey(j);
    const to = printCtx?.timeouts || {};
    const pipeSteps = [
      { id: 'booting', timeoutMs: Number(to.boot_s || 180) * 1000 },
      { id: 'slicing', timeoutMs: Number(to.slice_s || 120) * 1000 },
      { id: 'verifying_ams', timeoutMs: Number(to.verify_ams_s || 20) * 1000 },
    ];
    if (j.preheat_enabled) {
      pipeSteps.push({ id: 'preheating', timeoutMs: Math.max(60, Number(j.preheat_duration_min || 30) * 60 + 300) * 1000 });
    }
    pipeSteps.push({ id: 'sending', timeoutMs: Number(to.send_s || 60) * 1000 });
    const pCtrl = progMgr.ensure(pKey, { steps: pipeSteps });
    pCtrl.setActiveStep(j.state);

    el.innerHTML = `
      <div class="pd-head">
        <h3>Starting Print · Plate ${Number(j.plate_num) || 1}</h3>
        <button class="pd-x" id="pd-close">×</button>
      </div>
      <div class="pd-pipe-card">
        <div class="pd-pipe-prog-track"><div class="pd-pipe-prog-fill" id="pd-pipe-fill"></div></div>
        <div class="pd-pipe-step">${ico(0)}<div><strong>${esc(j.printer_name || 'Printer')} Online &amp; AMS</strong><small>${stepIdx > 0 ? 'Verified' : esc(j.detail || 'Waking…')}</small></div></div>
        <div class="pd-pipe-step">${ico(1)}<div><strong>Slice &amp; Preflight</strong><small>${stepIdx > 1 ? 'Passed' : esc(j.verb)}</small></div></div>
        ${j.preheat_enabled ? `<div class="pd-pipe-step">${ico(2)}<div><strong>${stepIdx === 2 ? esc(j.verb) : `Bed Preheat (${esc(j.preheat_temp_c)}°C · ${esc(j.preheat_duration_min)}m)`}</strong><small>${stepIdx === 2 ? esc(j.detail) : 'Chamber soak before start'}</small></div></div>` : ''}
        <div class="pd-pipe-step">${ico(3)}<div><strong>Send Print${j.video_mode && j.video_mode !== 'off' ? ' &amp; Video' : ''}</strong><small>Handled on host computer</small></div></div>
      </div>
      <div class="pd-safe-banner">
        <strong>Safe to close app</strong> — your host computer finishes preparing and starts the print automatically.
      </div>
      <div class="pd-cta-stack">
        <button class="pd-btn-sec danger" id="pd-cancel-print">Cancel Print</button>
      </div>
    `;
    progMgr.bind(pKey, el.querySelector('#pd-pipe-fill'));
    el.querySelector('#pd-close').onclick = closeDrawer;
    el.querySelector('#pd-cancel-print').onclick = async () => {
      try {
        await apiPost('/api/print/cancel', { printer_id: j.printer_id });
        toast('Canceling print…', 1800);
      } catch (e) { toast(e.message, 2500); }
    };
  }

  // ==================== SSE EVENT HANDLERS & INIT ====================

  if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
    window.addEventListener('bambuild:printer-config-changed', (ev) => {
      const pid = ev?.detail?.printerId || null;
      if (!pid) {
        ctxCacheByPlate.clear();
        hydratedVideoForPrinterId = null;
        return;
      }
      for (const [k, cached] of ctxCacheByPlate.entries()) {
        if (cached?.printer?.id === pid || k.endsWith(`::${pid}`)) {
          ctxCacheByPlate.delete(k);
        }
      }
      if (hydratedVideoForPrinterId === pid) {
        hydratedVideoForPrinterId = null;
      }
      if (printCtx?.printer?.id === pid) {
        if (ev.detail.video) printCtx.video = ev.detail.video;
        if (ev.detail.auto_power) printCtx.auto_power = ev.detail.auto_power;
        hydratePrinterAutomationOpts(printCtx);
        if (drawerOpen) renderDrawer();
      }
    });
  }

  $('btn-top-print')?.addEventListener('click', async () => {
    if (isHistorySlicerActive?.()) await onExitHistorySlicer?.();
    const j = getActiveJob();
    const isPipelineActive = Boolean(j && ['booting', 'slicing', 'verifying_ams', 'preheating', 'sending'].includes(j.state));
    if (isPrinterActivelyPrinting() && onOpenDashboard) {
      const pid = resolvePrinterId();
      if (pid) {
        if (drawerOpen) closeDrawer();
        onOpenDashboard(pid);
        return;
      }
    }
    if (!isPipelineActive && (plateLoadingFlag || isPlateLoading?.())) return;
    if (drawerOpen) closeDrawer();
    else openDrawer({ speculative: true });
  });
  $('cloud-login-close')?.addEventListener('click', closeCloudLoginModal);
  $('cloud-login-scrim')?.addEventListener('click', closeCloudLoginModal);
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && cloudModalOpen) closeCloudLoginModal();
  });
  $('print-drawer-scrim')?.addEventListener('click', closeDrawer);
  $('as-jump')?.addEventListener('click', () => {
    const pid = $('as-jump')?.dataset?.plateId;
    if (!pid) return;
    if (onNavigate) onNavigate({ plateId: pid, world: 'print', plateView: '3d_sliced' }, { showUi: true });
    else if (onSelectPlate) onSelectPlate(pid);
  });
  $('btn-autoslice-cancel')?.addEventListener('click', () => {
    cancelPlateSlice(sliceQueue.running?.plate_id || getState()?.active_plate_id || null);
  });
  $('btn-cp-prioritize')?.addEventListener('click', () => {
    const pid = $('btn-cp-prioritize')?.dataset?.plateId || getState()?.active_plate_id;
    if (pid) prioritizePlateSlice(pid);
  });
  $('btn-cp-cancel')?.addEventListener('click', async () => {
    const pid = $('btn-cp-cancel')?.dataset?.plateId || getState()?.active_plate_id || null;
    await cancelPlateSlice(pid);
    if (onSwitchToModel) onSwitchToModel();
  });

  return {
    openDrawer,
    openPrintersList,
    openCloudLoginModal,
    closeCloudLoginModal,
    setPrintersOverview(list) {
      if (Array.isArray(list)) {
        printersOverview = list;
        if (drawerOpen && subView === 'printers' && !selectingPrinterId && !addPrinterOpen) renderDrawer();
      }
    },
    closeDrawer,
    refreshContext,
    invalidatePrinterCache,
    evictPrinterState,
    isDrawerOpen: () => drawerOpen,
    setPlateLoading(loading) {
      plateLoadingFlag = Boolean(loading);
      updateTopbarPrintBtn();
    },
    updateTopbarPrintBtn,
    updateAutoSlicePill,
    isPlateSlicing(plateId = null, { includeQueued = false } = {}) {
      const pid = plateId || currentNav().plateId || getState()?.active_plate_id || null;
      if (!pid) return false;
      return Boolean(
        sliceQueue.running?.plate_id === pid
        || loading3DPlateId === pid
        || (includeQueued && (sliceQueue.queued || []).some((q) => q.plate_id === pid))
      );
    },
    triggerSpeculativeSlice,
    async autoSliceForSlicedTab() {
      await triggerSpeculativeSlice({ priority: true });
    },
    onSliceQueueEvent(sq) {
      return applySliceQueue(sq);
    },
    onLintReady() {
      if (drawerOpen) refreshContext().catch(() => {});
    },
    beginSlice3DLoad(plateId) {
      if (!plateId) return;
      loading3DPlateId = plateId;
      const skey = sliceTrackKey(plateId);
      const ctrl = progMgr.get(skey);
      if (ctrl && ctrl.getStatus() === 'running') {
        ctrl.setActiveStep('load_3d');
      } else if (!ctrl) {
        progMgr.ensure(skey, { steps: [{ id: 'load_3d', timeoutMs: 60000 }], initialElapsedMs: 2000 });
      }
      updateAutoSlicePill();
    },
    finishSlice3DLoad(plateId) {
      const pid = plateId || loading3DPlateId;
      if (!pid) return;
      // Guard: NEVER clear or complete an actively running slice track when switching tabs!
      // Only finish when this plate was actually in the post-slice load_3d phase.
      if (loading3DPlateId !== pid) {
        updateAutoSlicePill();
        return;
      }
      const skey = sliceTrackKey(pid);
      const finalize = () => {
        if (loading3DPlateId === pid) loading3DPlateId = null;
        progMgr.clear(skey);
        updateAutoSlicePill();
        if (drawerOpen) refreshContext().catch(() => {});
      };
      if (progMgr.get(skey)) progMgr.complete(skey, finalize);
      else finalize();
    },
    onSliceProgressEvent(ev) {
      const pid = ev.plate_id || null;
      if (!pid) return;
      const skey = sliceTrackKey(pid);
      const eff = currentNav();
      const viewingThisSlicedPlate = Boolean(
        eff.world === 'print' && eff.plateId === pid && eff.plateView === '3d_sliced'
      );
      const viewingThisPrintPlate = Boolean(eff.world === 'print' && eff.plateId === pid);
      if (ev.state === 'running') {
        // Keep live stage/pct fresh & recover cleanly if an HTTP snapshot lagged behind worker startup
        const prev = sliceQueue.running?.plate_id === pid ? sliceQueue.running : {};
        sliceQueue.running = {
          ...prev,
          plate_id: pid,
          plate_num: ev.plate_num ?? prev.plate_num ?? 1,
          plate_label: ev.plate_label || prev.plate_label || describeSliceTarget(pid, ev),
          state: 'running',
          pct: ev.pct ?? prev.pct ?? 5,
          stage: ev.stage || prev.stage || 'Slicing…',
          phase: ev.phase || prev.phase || 'slicing',
          elapsed_s: ev.elapsed_s ?? prev.elapsed_s ?? 0,
        };
        sliceQueue.queued = (sliceQueue.queued || []).filter((q) => q.plate_id !== pid);
        sliceQueue.queued_count = sliceQueue.queued.length;
        ensureSliceTrack(pid, sliceQueue.running);
        updateAutoSlicePill();
        return;
      }
      if (ev.state === 'done') {
        if (viewingThisSlicedPlate) {
          // Fold 3D toolpath download & GPU build directly into the SAME monotonic progress bar (step 3: load_3d)!
          loading3DPlateId = pid;
          const ctrl = progMgr.get(skey);
          if (ctrl && ctrl.getStatus() === 'running') ctrl.setActiveStep('load_3d');
          updateAutoSlicePill();
          const loadP = onOpenPlateEditRefresh ? Promise.resolve(onOpenPlateEditRefresh({ silent: true })) : Promise.resolve();
          loadP.finally(() => {
            const finalize = () => {
              if (loading3DPlateId === pid) loading3DPlateId = null;
              progMgr.clear(skey);
              updateAutoSlicePill();
              if (drawerOpen) refreshContext().catch(() => {});
            };
            if (progMgr.get(skey)) progMgr.complete(skey, finalize);
            else finalize();
          });
        } else {
          // Zero view yanking: user is viewing Assembly, Model, or another plate/project —
          // keep their viewport untouched and surface a non-intrusive toast with a View action!
          const hadTrack = Boolean(progMgr.get(skey));
          const lbl = describeSliceTarget(pid, sliceQueue.running?.plate_id === pid ? sliceQueue.running : ev);
          const finishOther = () => {
            if (loading3DPlateId === pid) loading3DPlateId = null;
            progMgr.clear(skey);
            updateAutoSlicePill();
            if (drawerOpen) {
              if (printCtx?.plate?.id === pid) refreshContext().catch(() => {});
              else renderDrawer();
            }
            showToast(`Sliced ${lbl}`, {
              ms: 5200,
              actionLabel: 'View',
              onAction: () => {
                if (onNavigate) onNavigate({ plateId: pid, world: 'print', plateView: '3d_sliced' }, { showUi: true });
                else if (onSelectPlate) onSelectPlate(pid);
              },
            });
          };
          if (hadTrack) progMgr.complete(skey, finishOther);
          else finishOther();
        }
      } else if (ev.state === 'error') {
        if (loading3DPlateId === pid) loading3DPlateId = null;
        progMgr.fail(skey);
        progMgr.clear(skey);
        updateAutoSlicePill();
        if (viewingThisPrintPlate) {
          if (drawerOpen) renderDrawer();
          if (ev.violation && onShowViolation3D) {
            onShowViolation3D(ev.violation);
          } else {
            toast(`Slice error: ${ev.error || 'failed'}`, 3500);
            if (eff.plateView === '3d_sliced' && !getState()?.has_slice && onSwitchToModel) {
              onSwitchToModel();
            }
          }
        }
      }
    },
    onActivePrinterChanged(printer) {
      const nextId = printer?.id || printer?.selected_printer_id || getState()?.selected_printer_id || null;
      if (pendingRetryTimer) { clearTimeout(pendingRetryTimer); pendingRetryTimer = null; }
      ctxReqSeq += 1;
      if (printCtx && nextId && printCtx.printer?.id !== nextId) {
        printCtx = null;
      }
      livePrinterStatus = null;
      subView = (subView === 'printers') ? 'printers' : 'main';
      editState = null;
      openOptPop = null;
      openAmsDropdownKey = null;
      hydratedVideoForPrinterId = null;
      opts.video = { mode: 'hifps', hifps: true, fail_only: false };
      opts.auto_power = { enabled: false, delay_min: 60, cool_nozzle_c: 50 };
      const curPlateId = getState()?.active_plate_id || null;
      const cachedCtx = (curPlateId && nextId) ? ctxCacheByPlate.get(ctxCacheKey(curPlateId, nextId)) : null;
      if (cachedCtx) {
        hydratePrinterAutomationOpts(cachedCtx, { fromCache: true });
      }
      const cachedCalib = nextId ? calibByPrinter.get(nextId) : null;
      if (cachedCalib) {
        opts.calib = { ...cachedCalib.calib };
        calibSchema = Array.isArray(cachedCalib.schema) ? cachedCalib.schema.slice() : null;
        hydratedCalibForPrinterId = nextId;
      } else {
        opts.calib = {};
        calibSchema = null;
        hydratedCalibForPrinterId = null;
      }
      updateTopbarPrintBtn();
      if (drawerOpen) {
        if (skipNextActivePrinterRefreshFor && skipNextActivePrinterRefreshFor === nextId) {
          skipNextActivePrinterRefreshFor = null;
        } else {
          refreshContext(nextId).catch(() => {});
        }
      } else {
        pollBackgroundPrinterStatus().catch(() => {});
      }
    },
    onPrintJobEvent(job) {
      const jobPid = job?.printer_id || resolvePrinterId();
      if (jobPid) setActiveJob(jobPid, job);
      const isCurrentPrinter = !jobPid || jobPid === resolvePrinterId();
      const pKey = pipeTrackKey(job);
      if (isCurrentPrinter) updateTopbarPrintBtn();
      if (job.state === 'printing') {
        progMgr.complete(pKey, () => {
          progMgr.clear(pKey);
          if (drawerOpen && isCurrentPrinter) {
            const targetPrId = job.printer_id || resolvePrinterId();
            closeDrawer();
            if (targetPrId) onOpenDashboard?.(targetPrId);
          }
        });
        toast(`Started print on ${job.printer_name || 'printer'}`, 3000);
      } else if (job.state === 'handoff_ready') {
        progMgr.complete(pKey, () => {
          progMgr.clear(pKey);
        });
        toast(job.detail || `Opened in ${job.handoff_app || 'Bambu Studio'} — click Send there to start printing`, 5000);
        if (drawerOpen && isCurrentPrinter) renderDrawer();
      } else if (job.state === 'failed' || job.state === 'canceled') {
        progMgr.fail(pKey);
        progMgr.clear(pKey);
        if (job.state === 'failed') toast(`Print failed: ${job.error || job.error_code}`, 4500);
        if (drawerOpen && isCurrentPrinter) refreshContext().catch(() => {});
      } else if (drawerOpen && isCurrentPrinter) {
        renderDrawer();
      }
    },
  };
}
