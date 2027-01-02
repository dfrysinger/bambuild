// Full-Screen Chronological Print History — Master-Detail desktop (>=960px) & drill-in mobile,
// inline synchronized 3D sliced preview (shared AssemblyView) + Standard Slicer View jump,
// native OS video fullscreen, and unified dual-axis Temps & Fans telemetry chart with docked
// readout & hover/drag playhead tooltip.

import { AssemblyView } from './assembly_view.js';
import { openSheet, closeSheet } from './ui_motion.js';
import {
  cleanRecordingTitle,
  escHtml as esc,
  fmtDuration,
  fmtBytes as _fmtBytes,
  fmtDateTime as fmtDate,
} from './shared/utils.js';
import { formatActiveToolheadLabel } from './shared/printer_ui_helpers.js';
import { apiGet } from './shared/api.js';
import { readHistoryPrefs, writeHistoryPrefs } from './shared/ui_nav_state.js';

const fmtBytes = (b) => _fmtBytes(b, { emptyZero: true });
const DESKTOP_BP = 960;

const TEMP_SERIES = [
  { key: 'n', tgtKey: 'nt', label: 'Nozzle', shortLabel: 'Noz', color: '#fb923c', unit: '°C' },
  { key: 'n2', tgtKey: 'nt2', label: 'Nozzle R', shortLabel: 'Noz R', color: '#f43f5e', unit: '°C' },
  { key: 'b', tgtKey: 'bt', label: 'Bed', shortLabel: 'Bed', color: '#38bdf8', unit: '°C' },
  { key: 'c', tgtKey: 'ct', label: 'Chamber', shortLabel: 'Chm', color: '#a78bfa', unit: '°C' },
];

const FAN_SERIES = [
  { key: 'fp', label: 'Part Fan', shortLabel: 'Part', color: '#22d3ee', fill: 'rgba(34, 211, 238, 0.08)', unit: '%' },
  { key: 'fa', label: 'Aux Fan', shortLabel: 'Aux', color: '#34d399', fill: 'rgba(52, 211, 153, 0.06)', unit: '%' },
  { key: 'fc', label: 'Ch Fan', shortLabel: 'Ch Fan', color: '#f472b6', fill: 'rgba(244, 114, 182, 0.05)', unit: '%' },
];

function fmtClipClock(sec) {
  const s = Math.max(0, Math.round(Number(sec) || 0));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${m}:${String(r).padStart(2, '0')}`;
}

const ICON_PLAY_SVG = '<svg viewBox="0 0 16 16" width="12" height="12" fill="currentColor" aria-hidden="true"><path d="M4.5 2.75L13 8l-8.5 5.25V2.75z"/></svg>';
const ICON_PAUSE_SVG = '<svg viewBox="0 0 16 16" width="12" height="12" fill="currentColor" aria-hidden="true"><rect x="3.5" y="2.75" width="3.2" height="10.5" rx="1"/><rect x="9.3" y="2.75" width="3.2" height="10.5" rx="1"/></svg>';
const ICON_FS_SVG = '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 6V2.5H6M10 2.5h3.5V6M13.5 10v3.5H10M6 13.5H2.5V10"/></svg>';

function enterNativeVideoFullscreen(vid) {
  if (!vid) return false;
  const ua = typeof navigator !== 'undefined' ? (navigator.userAgent || '') : '';
  const isIOS = /iPad|iPhone|iPod/.test(ua)
    || (typeof navigator !== 'undefined' && navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  const webkitEnter = typeof vid.webkitEnterFullscreen === 'function'
    ? () => vid.webkitEnterFullscreen()
    : (typeof vid.webkitEnterFullScreen === 'function' ? () => vid.webkitEnterFullScreen() : null);
  if (isIOS && webkitEnter) {
    if (vid.readyState >= 1) {
      try {
        webkitEnter();
        return true;
      } catch (_) {}
    }
    const restoreInline = () => {
      vid.removeEventListener('webkitendfullscreen', restoreInline);
      vid.playsInline = true;
      vid.setAttribute('playsinline', '');
      vid.setAttribute('webkit-playsinline', '');
    };
    vid.playsInline = false;
    vid.removeAttribute('playsinline');
    vid.removeAttribute('webkit-playsinline');
    vid.addEventListener('webkitendfullscreen', restoreInline, { once: true });
    try {
      const playProm = vid.play();
      if (playProm && typeof playProm.then === 'function') {
        playProm.then(() => {
          try {
            if (!vid.webkitDisplayingFullscreen) webkitEnter();
          } catch (_) {
            restoreInline();
          }
        }).catch(() => { restoreInline(); });
      }
      return true;
    } catch (_) {
      restoreInline();
    }
  }
  if (typeof vid.requestFullscreen === 'function') {
    try {
      const p = vid.requestFullscreen();
      if (p && typeof p.catch === 'function') p.catch(() => {});
      return true;
    } catch (_) {}
  }
  if (webkitEnter) {
    try {
      webkitEnter();
      return true;
    } catch (_) {}
  }
  if (typeof vid.webkitRequestFullscreen === 'function') {
    try {
      vid.webkitRequestFullscreen();
      return true;
    } catch (_) {}
  }
  return false;
}

export function createHistoryUI({ $, toast, onOpenDashboard, onOpenInSlicer, onNavStateChange }) {
  const prefs = readHistoryPrefs();
  let isOpen = false;
  let items = [];
  let printers = [];
  let printerCounts = {};
  let totalUnfilteredCount = 0;
  let filterPrinter = '';
  let filterKind = '';
  let loadingList = false;
  let listReqSeq = 0;

  // Detail state
  let activeDetail = null;
  let loadingDetail = false;
  let detailReqSeq = 0;
  let cursorIdx = 0;
  let hoverIdx = null;
  let rafId = null;
  let draggingChart = false;
  let draggingVideoScrubber = false;
  let stageLayout = prefs.layout === 'stack' ? 'stack' : 'split';
  let hiddenSeries = new Set(prefs.hiddenSeries || []);
  let playbackSpeed = 1;
  let pendingResumeTime = null;
  let lastNavEmitMs = 0;
  let lastDesktopMode = typeof window !== 'undefined' ? window.innerWidth >= DESKTOP_BP : true;

  // Inline 3D state (reusing BamBuild's standard AssemblyView)
  let histView = null;
  let sliceColorMode = 'filament';
  let loading3d = false;
  let loaded3dKey = null;
  let loaded3dError = false;

  function root() { return $('print-history'); }
  function scrim() { return $('print-history-scrim'); }
  function isDesktop() { return typeof window !== 'undefined' && window.innerWidth >= DESKTOP_BP; }

  function persistPrefs() {
    writeHistoryPrefs({
      layout: stageLayout,
      hiddenSeries: Array.from(hiddenSeries),
    });
  }

  function currentVideoTime() {
    if (pendingResumeTime != null && Number.isFinite(pendingResumeTime) && pendingResumeTime > 0) {
      return Math.round(pendingResumeTime * 10) / 10;
    }
    const vid = $('ph-video');
    if (activeDetail?.has_video && vid && Number.isFinite(vid.currentTime)) {
      return Math.round(vid.currentTime * 10) / 10;
    }
    const samples = samplesList();
    if (samples.length) {
      const s = samples[Math.max(0, Math.min(samples.length - 1, cursorIdx))];
      const fps = Number(activeDetail?.telemetry?.fps || activeDetail?.fps || 12);
      if (activeDetail?.has_video && typeof s?.f === 'number' && fps > 0) {
        return Math.round((s.f / fps) * 10) / 10;
      }
      if (typeof s?.t === 'number' && Number.isFinite(s.t)) {
        return Math.round(s.t * 10) / 10;
      }
    }
    return 0;
  }

  function emitNavState({ force = false } = {}) {
    if (!isOpen) return;
    const now = Date.now();
    if (!force && now - lastNavEmitMs < 1200) return;
    lastNavEmitMs = now;
    onNavStateChange?.({
      surface: 'history',
      printerId: activeDetail?.printer_id || '',
      clipId: activeDetail?.clip_id || null,
      filterPrinter,
      filterKind,
      t: activeDetail ? currentVideoTime() : 0,
    });
  }

  function stopSyncLoop() {
    if (rafId != null) {
      cancelAnimationFrame(rafId);
      rafId = null;
    }
  }

  function dispose3D() {
    if (histView) {
      try { histView.dispose?.(); } catch (_) {}
      histView = null;
    }
    loaded3dKey = null;
    loading3d = false;
    loaded3dError = false;
  }

  function detachVideo() {
    const vid = $('ph-video');
    if (vid) {
      try { vid.pause(); } catch (_) {}
      vid.removeAttribute('src');
      try { vid.load(); } catch (_) {}
    }
  }

  function samplesList() {
    return activeDetail?.telemetry?.samples || [];
  }

  function findFirstAlertSampleIndex(samples) {
    for (let i = 0; i < samples.length; i += 1) {
      const evs = samples[i]?.ev;
      if (Array.isArray(evs) && evs.some((e) => e.kind === 'hms' || e.kind === 'error')) {
        return i;
      }
    }
    return -1;
  }

  function getAlertBannerText(item, samples) {
    const alertIdx = findFirstAlertSampleIndex(samples);
    if (alertIdx >= 0) {
      const pt = samples[alertIdx];
      const ev = (pt.ev || []).find((e) => e.kind === 'hms' || e.kind === 'error');
      const where = [
        pt.l != null ? `L${pt.l}` : '',
        pt.t != null ? fmtDuration(pt.t) : '',
      ].filter(Boolean).join(' · ');
      return {
        text: `${ev?.label || 'Print alert'}${where ? ` at ${where}` : ''}`,
        idx: alertIdx,
      };
    }
    if (item?.kind === 'failure') {
      const where = item.total_layers ? ` at L${item.layer_num || 0}/${item.total_layers}` : '';
      return { text: `Print failed${where}`, idx: samples.length ? samples.length - 1 : -1 };
    }
    return null;
  }

  // ==================== DATA LOADING ====================

  function renderDesktopRailOnly() {
    const rail = root()?.querySelector('.ph-md-rail');
    if (!rail) return false;
    rail.innerHTML = renderDesktopRailInnerHtml();
    wireRailEvents(rail);
    return true;
  }

  async function loadList({ silent = false, autoSelectDesktop = true } = {}) {
    const mySeq = ++listReqSeq;
    loadingList = true;
    if (!silent) {
      if (isDesktop() && activeDetail) renderDesktopRailOnly();
      else if (!activeDetail) render();
    }
    try {
      const qs = new URLSearchParams();
      if (filterPrinter) qs.set('printer_id', filterPrinter);
      if (filterKind) qs.set('kind', filterKind);
      qs.set('limit', '60');
      const data = await apiGet(`/api/history?${qs.toString()}`);
      if (mySeq !== listReqSeq || !isOpen) return;
      items = data.items || [];
      printers = data.printers || [];
      if (data.printer_counts && typeof data.printer_counts === 'object') {
        printerCounts = data.printer_counts;
        totalUnfilteredCount = Number(data.total_all ?? items.length) || 0;
      } else if (!filterPrinter && !filterKind) {
        const counts = {};
        for (const it of items) {
          const pid = it.printer_id || '';
          counts[pid] = (counts[pid] || 0) + 1;
        }
        printerCounts = counts;
        totalUnfilteredCount = items.length;
      }
    } catch (e) {
      if (mySeq !== listReqSeq) return;
      toast(`History error: ${e.message}`, 3000);
    } finally {
      if (mySeq !== listReqSeq || !isOpen) return;
      loadingList = false;
      if (isDesktop() && autoSelectDesktop && !activeDetail && items.length > 0) {
        await openDetail(items[0].printer_id, items[0].clip_id, { fromAutoSelect: true });
      } else if (isDesktop() && activeDetail) {
        // Patch ONLY the left rail so mounted <video> playback & WebGL 3D view stay completely undisturbed!
        if (!renderDesktopRailOnly()) render();
      } else if (!activeDetail) {
        render();
      }
    }
  }

  function sampleIdxForTelemetryTime(targetSec) {
    const samples = samplesList();
    if (!samples.length) return 0;
    let lo = 0;
    let hi = samples.length - 1;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (Number(samples[mid]?.t ?? 0) < targetSec) lo = mid + 1;
      else hi = mid;
    }
    if (lo > 0 && Math.abs(Number(samples[lo - 1]?.t ?? 0) - targetSec) < Math.abs(Number(samples[lo]?.t ?? 0) - targetSec)) {
      return lo - 1;
    }
    return lo;
  }

  async function openDetail(printerId, clipId, { resumeTime = null, fromAutoSelect = false } = {}) {
    const reqSeq = ++detailReqSeq;
    stopSyncLoop();
    detachVideo();
    dispose3D();
    loadingDetail = true;
    draggingChart = false;
    draggingVideoScrubber = false;
    playbackSpeed = 1;
    hoverIdx = null;
    pendingResumeTime = (Number.isFinite(Number(resumeTime)) && Number(resumeTime) > 0) ? Number(resumeTime) : null;
    activeDetail = { printer_id: printerId, clip_id: clipId, name: 'Loading…' };
    cursorIdx = 0;
    render();
    try {
      const data = await apiGet(`/api/history/${encodeURIComponent(printerId)}/${encodeURIComponent(clipId)}`);
      if (reqSeq !== detailReqSeq || !isOpen || !activeDetail) return;
      activeDetail = data.item;
      const samples = samplesList();
      if (pendingResumeTime != null && samples.length) {
        if (activeDetail?.has_video) {
          cursorIdx = sampleIdxForVideoTime(pendingResumeTime, activeDetail?.duration_s || 0);
        } else {
          cursorIdx = sampleIdxForTelemetryTime(pendingResumeTime);
          pendingResumeTime = null;
        }
      } else {
        cursorIdx = 0;
        if (!activeDetail?.has_video) pendingResumeTime = null;
      }
    } catch (e) {
      if (reqSeq !== detailReqSeq) return;
      toast(`Could not load print details: ${e.message}`, 3200);
      activeDetail = null;
      if (!fromAutoSelect) emitNavState({ force: true });
    } finally {
      if (reqSeq !== detailReqSeq) return;
      loadingDetail = false;
      render();
      if (activeDetail) {
        emitNavState({ force: true });
        applyPendingResumeToVideo();
        drawChart();
        updateReadout();
        startSyncLoop();
        if (activeDetail.has_slice3d && activeDetail.slice3d_url) {
          mountAndSync3D();
        }
      }
    }
  }

  function applyPendingResumeToVideo() {
    if (pendingResumeTime == null) return;
    const vid = $('ph-video');
    if (!vid) return;
    const apply = () => {
      if (pendingResumeTime == null) return;
      if (!Number.isFinite(vid.duration) || vid.duration <= 0) return;
      const clamped = Math.max(0, Math.min(vid.duration, pendingResumeTime));
      if (Math.abs(vid.currentTime - clamped) > 0.05) {
        try { vid.currentTime = clamped; } catch (_) {}
      }
      pendingResumeTime = null;
      updateVideoClockUi();
    };
    if (vid.readyState >= 1) apply();
    else vid.addEventListener('loadedmetadata', apply, { once: true });
  }

  async function open({
    printerId = '',
    clipId = null,
    filterPrinter: initFilterPr = undefined,
    filterKind: initFilterKind = '',
    resumeTime = null,
  } = {}) {
    isOpen = true;
    filterPrinter = initFilterPr !== undefined ? (initFilterPr || '') : (clipId ? '' : (printerId || ''));
    filterKind = (initFilterKind === 'print' || initFilterKind === 'failure') ? initFilterKind : '';
    activeDetail = null;
    lastDesktopMode = isDesktop();
    openSheet(root(), scrim());
    if (clipId && printerId) {
      loadList({ silent: true, autoSelectDesktop: false });
      await openDetail(printerId, clipId, { resumeTime });
    } else {
      emitNavState({ force: true });
      await loadList({ autoSelectDesktop: true });
    }
  }

  function close({ clearNav = true } = {}) {
    if (!isOpen) return;
    isOpen = false;
    listReqSeq += 1;
    detailReqSeq += 1;
    draggingChart = false;
    draggingVideoScrubber = false;
    stopSyncLoop();
    detachVideo();
    dispose3D();
    activeDetail = null;
    closeSheet(root(), scrim());
    if (clearNav) onNavStateChange?.(null);
  }

  // ==================== INLINE 3D ASSEMBLYVIEW SYNC ====================

  function sync3DBed(view) {
    if (!view || !activeDetail) return;
    const pr = printers.find((p) => p.id === activeDetail.printer_id);
    const bedMm = activeDetail.bed_mm || pr?.bed_mm;
    const excludeMm = pr?.exclude_mm;
    const plateFamily = activeDetail.plate_family || pr?.plate_family;
    if (bedMm) view.setBedDimensions?.(bedMm, excludeMm, plateFamily);
    if (activeDetail.bed_type) view.setBedType?.(activeDetail.bed_type);
  }

  function sync3DToCursor() {
    if (!histView || !histView.slice3d) return;
    const layers = histView.slice3d.hdr?.layers || [];
    if (!layers.length) return;
    const samples = samplesList();
    let targetIdx = layers.length - 1;
    if (samples.length) {
      const s = samples[Math.max(0, Math.min(samples.length - 1, cursorIdx))] || {};
      if (Number(s.l) > 0) {
        const found = layers.findIndex((lay) => Number(lay.layer) >= Number(s.l));
        targetIdx = found >= 0 ? found : Math.min(layers.length - 1, Math.max(0, Number(s.l) - 1));
      } else {
        const frac = samples.length > 1 ? cursorIdx / (samples.length - 1) : 1;
        targetIdx = Math.round(frac * (layers.length - 1));
      }
    } else {
      const vid = $('ph-video');
      if (vid && Number.isFinite(vid.duration) && vid.duration > 0) {
        const frac = Math.max(0, Math.min(1, vid.currentTime / vid.duration));
        targetIdx = Math.round(frac * (layers.length - 1));
      }
    }
    histView.setSlice3DLayerIndex(targetIdx, null, { avoidClipping: false });
    histView.setSlice3DColorMode?.(sliceColorMode);
    update3DOverlayUi(targetIdx, layers);
  }

  function update3DOverlayUi(targetIdx, layers) {
    const badge = $('ph-3d-layer-badge');
    const slider = $('ph-3d-slider');
    const colorBtn = $('ph-3d-color-btn');
    const tot = Number(activeDetail?.total_layers) || layers.length;
    const layNum = layers[targetIdx]?.layer || (targetIdx + 1);
    if (badge) {
      badge.textContent = layers.length ? `L${layNum} / ${tot}` : (loading3d ? 'Loading 3D…' : '3D');
    }
    if (slider && layers.length) {
      slider.max = String(layers.length - 1);
      slider.value = String(Math.max(0, Math.min(layers.length - 1, targetIdx)));
    }
    if (colorBtn) {
      colorBtn.textContent = sliceColorMode === 'filament' ? 'Filament' : 'Feature';
    }
  }

  async function mountAndSync3D() {
    if (!isOpen || !activeDetail || !activeDetail.has_slice3d || !activeDetail.slice3d_url) return;
    const host = $('ph-3d-host');
    if (!host) return;
    const key = `${activeDetail.printer_id}/${activeDetail.clip_id}`;
    if (histView && histView.host === host && loaded3dKey === key) {
      sync3DBed(histView);
      histView.resize();
      sync3DToCursor();
      return;
    }
    if (histView) {
      try { histView.dispose?.(); } catch (_) {}
      histView = null;
    }
    const reqSeq = detailReqSeq;
    const view = new AssemblyView(host, {
      onCameraChange: () => {},
      onSelectPart: () => {},
      onDropPin: () => {},
      onSelectPin: () => {},
    }, { buildPlateMode: true });
    histView = view;
    sync3DBed(view);
    view.resize();

    loading3d = true;
    loaded3dError = false;
    const spin = $('ph-3d-loading');
    if (spin) spin.classList.remove('hidden');

    try {
      const res = await fetch(activeDetail.slice3d_url, { cache: 'default' });
      if (!isOpen || reqSeq !== detailReqSeq || view._disposed) return;
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const buf = await res.arrayBuffer();
      if (!isOpen || reqSeq !== detailReqSeq || view._disposed) return;
      sync3DBed(view);
      view.loadSlice3D(buf);
      view.setView3DMode('sliced');
      view.setSlice3DColorMode?.(sliceColorMode);
      view.fitCamera('iso', false);
      loaded3dKey = key;
      loading3d = false;
      if (spin) spin.classList.add('hidden');
      sync3DToCursor();
    } catch (_) {
      if (reqSeq !== detailReqSeq || view._disposed) return;
      loading3d = false;
      loaded3dError = true;
      if (spin) {
        spin.classList.remove('hidden');
        spin.textContent = '3D slice unavailable';
      }
    }
  }

  function seekToLayerIndex(layerIdx) {
    const layers = histView?.slice3d?.hdr?.layers || [];
    if (!layers.length) return;
    const clamped = Math.max(0, Math.min(layers.length - 1, layerIdx));
    const targetLayerNum = Number(layers[clamped]?.layer || (clamped + 1));
    const samples = samplesList();
    if (samples.length) {
      let best = 0;
      let bestDist = Infinity;
      for (let i = 0; i < samples.length; i += 1) {
        const l = Number(samples[i]?.l);
        if (!Number.isFinite(l)) continue;
        const d = Math.abs(l - targetLayerNum);
        if (d < bestDist) { bestDist = d; best = i; }
      }
      if (bestDist < Infinity) {
        seekVideoToSample(best);
        return;
      }
    }
    const frac = layers.length > 1 ? clamped / (layers.length - 1) : 1;
    const vid = $('ph-video');
    if (vid && Number.isFinite(vid.duration) && vid.duration > 0) {
      vid.currentTime = frac * vid.duration;
    }
    histView.setSlice3DLayerIndex(clamped, null, { avoidClipping: false });
    update3DOverlayUi(clamped, layers);
  }

  // ==================== BIDIRECTIONAL VIDEO <-> CHART <-> 3D SYNC ====================

  function sampleIdxForVideoTime(curTime, duration) {
    const samples = samplesList();
    if (!samples.length) return 0;
    const fps = Number(activeDetail?.telemetry?.fps || activeDetail?.fps || 12);
    const hasFrameIdx = samples.some((s) => typeof s.f === 'number');
    if (hasFrameIdx) {
      const maxF = Number(samples[samples.length - 1]?.f ?? 0);
      let targetFrame = curTime * fps;
      if (duration > 0 && maxF > 0 && Math.abs(maxF - duration * fps) > Math.max(2, duration * fps * 0.1)) {
        targetFrame = Math.max(0, Math.min(1, curTime / duration)) * maxF;
      }
      let lo = 0;
      let hi = samples.length - 1;
      while (lo < hi) {
        const mid = (lo + hi) >> 1;
        if ((samples[mid].f ?? 0) < targetFrame) lo = mid + 1;
        else hi = mid;
      }
      if (lo > 0 && Math.abs((samples[lo - 1].f ?? 0) - targetFrame) < Math.abs((samples[lo].f ?? 0) - targetFrame)) {
        return lo - 1;
      }
      return lo;
    }
    if (duration > 0) {
      const frac = Math.max(0, Math.min(1, curTime / duration));
      return Math.round(frac * (samples.length - 1));
    }
    return 0;
  }

  function seekVideoToSample(idx) {
    const samples = samplesList();
    if (!samples.length) return;
    const clamped = Math.max(0, Math.min(samples.length - 1, idx));
    cursorIdx = clamped;
    const vid = $('ph-video');
    if (vid && Number.isFinite(vid.duration) && vid.duration > 0) {
      const s = samples[clamped];
      const fps = Number(activeDetail?.telemetry?.fps || activeDetail?.fps || 12);
      const maxF = Number(samples[samples.length - 1]?.f ?? 0);
      let targetT;
      if (typeof s.f === 'number' && fps > 0) {
        if (maxF > 0 && Math.abs(maxF - vid.duration * fps) > Math.max(2, vid.duration * fps * 0.1)) {
          targetT = Math.max(0, Math.min(vid.duration, (s.f / maxF) * vid.duration));
        } else {
          targetT = Math.max(0, Math.min(vid.duration, s.f / fps));
        }
      } else {
        targetT = (clamped / Math.max(1, samples.length - 1)) * vid.duration;
      }
      if (Math.abs(vid.currentTime - targetT) > 0.03) {
        vid.currentTime = targetT;
      }
    }
    drawChart();
    updateReadout();
    sync3DToCursor();
    updateVideoClockUi();
  }

  function toggleVideoPlay(vid) {
    if (!vid) return;
    if (vid.error || vid.networkState === 3) {
      try { vid.load(); } catch (_) {}
    }
    if (vid.paused) {
      vid.play().catch(() => {
        try {
          vid.load();
          vid.play().catch(() => {});
        } catch (_) {}
      });
    } else {
      vid.pause();
    }
    updateVideoClockUi();
  }

  function updateVideoClockUi() {
    const vid = $('ph-video');
    const playBtn = $('ph-vid-play-btn');
    const scrubber = $('ph-vid-scrubber');
    if (playBtn && vid) {
      const nextState = vid.paused ? 'play' : 'pause';
      if (playBtn.dataset.iconState !== nextState) {
        playBtn.dataset.iconState = nextState;
        playBtn.innerHTML = vid.paused ? ICON_PLAY_SVG : ICON_PAUSE_SVG;
      }
    }
    if (scrubber && vid && !draggingVideoScrubber) {
      const cur = Number.isFinite(vid.currentTime) ? vid.currentTime : 0;
      const dur = Number.isFinite(vid.duration) && vid.duration > 0
        ? vid.duration
        : (Number(activeDetail?.duration_s) || 0);
      const frac = dur > 0 ? Math.max(0, Math.min(1, cur / dur)) : 0;
      scrubber.value = String(Math.round(frac * 1000));
      scrubber.style.setProperty('--prog', `${(frac * 100).toFixed(2)}%`);
    }
  }

  function startSyncLoop() {
    stopSyncLoop();
    const step = () => {
      if (!isOpen || !activeDetail) return;
      const vid = $('ph-video');
      const samples = samplesList();
      if (vid && !draggingChart && !draggingVideoScrubber && !vid.paused) {
        updateVideoClockUi();
        if (samples.length) {
          const nextIdx = sampleIdxForVideoTime(vid.currentTime, vid.duration);
          if (nextIdx !== cursorIdx) {
            cursorIdx = nextIdx;
            drawChart();
            updateReadout();
            sync3DToCursor();
          }
        } else if (histView?.slice3d) {
          sync3DToCursor();
        }
        emitNavState();
      }
      rafId = requestAnimationFrame(step);
    };
    rafId = requestAnimationFrame(step);
  }

  // ==================== UNIFIED DUAL-AXIS TEMPS & FANS CHART + TOOLTIP ====================

  function presentTempSeries(samples) {
    return TEMP_SERIES.filter((ser) => samples.some((pt) => pt[ser.key] != null));
  }

  function presentFanSeries(samples) {
    return FAN_SERIES.filter((ser) => samples.some((pt) => pt[ser.key] != null));
  }

  function formatAmsSummary(s) {
    if (Array.isArray(s.ams) && s.ams.length > 0) {
      return s.ams.map((u) => {
        const lbl = u.id >= 128 ? `HT${u.id - 127}` : (u.id === 32 ? 'AMS 3H' : (u.id === 33 ? 'AMS 3P' : `AMS${u.id + 1}`));
        const bits = [];
        if (u.t != null && Number(u.t) > 0) bits.push(`${Math.round(u.t)}°`);
        if (u.h != null && Number(u.h) > 0) bits.push(`${Math.round(u.h)}%`);
        if (u.d > 0) bits.push(`Dry ${u.d}m`);
        return bits.length ? `${lbl} ${bits.join('/')}` : '';
      }).filter(Boolean).join(' · ');
    }
    const hasT = s.at != null && Number(s.at) > 0;
    const hasH = s.ah != null && Number(s.ah) > 0;
    if (hasT || hasH) {
      const bits = [];
      if (hasT) bits.push(`${Math.round(s.at)}°`);
      if (hasH) bits.push(`${Math.round(s.ah)}%`);
      return `AMS ${bits.join(' · ')}`;
    }
    return '';
  }

  function updateReadout() {
    const dockedEl = $('ph-docked-readout');
    const samples = samplesList();
    if (!dockedEl || !samples.length) return;
    const s = samples[Math.max(0, Math.min(samples.length - 1, cursorIdx))] || {};
    const totL = activeDetail?.total_layers || '';
    const leftParts = [];
    if (s.t != null) leftParts.push(esc(fmtDuration(s.t)));
    if (s.l != null) leftParts.push(`L${s.l}${totL ? `/${totL}` : ''}`);
    const pctBit = s.p != null ? `<span class="ph-dr-pct"> (${Math.round(s.p)}%)</span>` : '';
    const dotVals = [];
    if (s.n != null) dotVals.push(`<span><i style="background:#fb923c"></i>${Math.round(s.n)}°</span>`);
    if (s.n2 != null) dotVals.push(`<span><i style="background:#f43f5e"></i>${Math.round(s.n2)}°</span>`);
    if (s.b != null) dotVals.push(`<span><i style="background:#38bdf8"></i>${Math.round(s.b)}°</span>`);
    if (s.c != null) dotVals.push(`<span><i style="background:#a78bfa"></i>${Math.round(s.c)}°</span>`);
    if (s.fp != null) dotVals.push(`<span><i style="background:#22d3ee"></i>${Math.round(s.fp)}%</span>`);
    const extras = [];
    if (s.sl) extras.push(esc(s.sl));
    const amsTxt = formatAmsSummary(s);
    if (amsTxt) extras.push(esc(amsTxt));
    if (s.sp != null) extras.push(`${Math.round(s.sp)}% spd`);

    dockedEl.innerHTML = `
      <span class="ph-dr-time">${leftParts.join(' · ') || '—'}${pctBit}</span>
      <div class="ph-dr-right">
        <div class="ph-dr-vals">${dotVals.join('')}</div>
        ${extras.length ? `<span class="ph-dr-extra">· ${extras.join(' · ')}</span>` : ''}
      </div>
    `;
  }

  function updateTooltipHtml(tooltipEl, s, px, cw) {
    if (!tooltipEl) return;
    const samples = samplesList();
    const totL = activeDetail?.total_layers || '';
    const isMob = cw < 420;
    const ttW = isMob ? Math.min(246, Math.max(210, Math.floor(cw - 12))) : 254;
    tooltipEl.style.width = `${ttW}px`;
    const leftPx = Math.round(
      px + 14 + ttW < cw - 6
        ? px + 12
        : Math.max(6, Math.min(cw - ttW - 6, px - ttW - 12)),
    );
    tooltipEl.style.left = `${leftPx}px`;

    const headMain = [
      s.t != null ? fmtDuration(s.t) : '',
      s.l != null ? `L${s.l}${totL ? `/${totL}` : ''}` : '',
    ].filter(Boolean).join(' · ');
    const headLeft = `${headMain}${s.p != null ? `${headMain ? ' ' : ''}(${Math.round(s.p)}%)` : ''}` || 'Sample';
    const stageStr = s.st || (activeDetail?.kind === 'failure' ? 'Failed' : '');
    const isErrStage = /fail|err|hms|pause/i.test(stageStr);

    const rows = [];
    if (s.n != null) {
      rows.push(`<div class="ph-tt-row"><span class="ph-tt-k"><i style="background:#fb923c"></i>${s.n2 != null ? 'Noz L' : 'Nozzle'}</span><span class="ph-tt-v">${Math.round(s.n)}°${s.nt != null ? `/${Math.round(s.nt)}°` : ''}</span></div>`);
    }
    if (s.fp != null) {
      rows.push(`<div class="ph-tt-row"><span class="ph-tt-k"><i style="background:#22d3ee"></i>Part</span><span class="ph-tt-v">${Math.round(s.fp)}%</span></div>`);
    }
    if (s.n2 != null) {
      rows.push(`<div class="ph-tt-row"><span class="ph-tt-k"><i style="background:#f43f5e"></i>Noz R</span><span class="ph-tt-v">${Math.round(s.n2)}°${s.nt2 != null ? `/${Math.round(s.nt2)}°` : ''}</span></div>`);
    }
    if (s.b != null) {
      rows.push(`<div class="ph-tt-row"><span class="ph-tt-k"><i style="background:#38bdf8"></i>Bed</span><span class="ph-tt-v">${Math.round(s.b)}°${s.bt != null ? `/${Math.round(s.bt)}°` : ''}</span></div>`);
    }
    if (s.fa != null) {
      rows.push(`<div class="ph-tt-row"><span class="ph-tt-k"><i style="background:#34d399"></i>Aux</span><span class="ph-tt-v">${Math.round(s.fa)}%</span></div>`);
    }
    if (s.c != null) {
      rows.push(`<div class="ph-tt-row"><span class="ph-tt-k"><i style="background:#a78bfa"></i>Chamb</span><span class="ph-tt-v">${Math.round(s.c)}°${s.ct != null ? `/${Math.round(s.ct)}°` : ''}</span></div>`);
    }
    if (s.fc != null) {
      rows.push(`<div class="ph-tt-row"><span class="ph-tt-k"><i style="background:#f472b6"></i>Ch Fan</span><span class="ph-tt-v">${Math.round(s.fc)}%</span></div>`);
    }

    const detailNozzleCount = Number(
      activeDetail?.nozzle_count
      || activeDetail?.capabilities?.nozzle_count
      || printers.find((p) => p.id === activeDetail?.printer_id)?.capabilities?.nozzle_count
      || (samples.some((pt) => Number(pt.an) > 1) ? 7 : 0)
    );
    const activeToolLbl = formatActiveToolheadLabel(s, detailNozzleCount || null);
    const footBits = [];
    if (s.sl) footBits.push(`<span>Slot <b>${esc(s.sl)}</b></span>`);
    if (activeToolLbl) {
      const prefix = /^T\d+$/i.test(activeToolLbl) ? 'Tool' : 'Nozzle';
      footBits.push(`<span>${prefix} <b>${esc(activeToolLbl)}</b></span>`);
    }
    const amsTxt = formatAmsSummary(s);
    if (amsTxt) footBits.push(`<span>${esc(amsTxt)}</span>`);
    if (s.sp != null) footBits.push(`<span>${Math.round(s.sp)}% spd</span>`);

    const evs = Array.isArray(s.ev) ? s.ev : [];
    const evHtml = evs.map((ev) => {
      const isAlert = ev.kind === 'hms' || ev.kind === 'error';
      return `<div class="ph-tt-ev ${isAlert ? 'alert' : ''}">${isAlert ? '⚠ ' : '● '}${esc(ev.label || ev.kind)}</div>`;
    }).join('');

    tooltipEl.innerHTML = `
      <div class="ph-tt-top">
        <span>${esc(headLeft)}</span>
        ${stageStr ? `<span class="ph-tt-stage ${isErrStage ? 'err' : ''}">${esc(stageStr)}</span>` : ''}
      </div>
      <div class="ph-tt-grid">${rows.join('')}</div>
      ${footBits.length ? `<div class="ph-tt-foot">${footBits.join('')}</div>` : ''}
      ${evHtml}
    `;
  }

  function drawChart() {
    const canvas = $('ph-chart-canvas');
    const stageEl = $('ph-chart-stage');
    const tooltipEl = $('ph-chart-tooltip');
    if (!canvas || !stageEl) return;
    const samples = samplesList();
    const rect = canvas.getBoundingClientRect();
    if (rect.width < 10 || rect.height < 10) return;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const W = Math.round(rect.width * dpr);
    const H = Math.round(rect.height * dpr);
    if (canvas.width !== W || canvas.height !== H) {
      canvas.width = W;
      canvas.height = H;
    }
    const ctx = canvas.getContext('2d');
    ctx.save();
    ctx.scale(dpr, dpr);
    const cw = rect.width;
    const ch = rect.height;
    ctx.clearRect(0, 0, cw, ch);

    const temps = presentTempSeries(samples);
    const fans = presentFanSeries(samples);
    const activeTemps = temps.filter((ser) => !hiddenSeries.has(ser.key));
    const activeFans = fans.filter((ser) => !hiddenSeries.has(ser.key));

    const padL = cw < 420 ? 32 : 38;
    const padR = fans.length ? (cw < 420 ? 32 : 38) : 12;
    const padT = 14;
    const padB = 22;
    const plotW = Math.max(10, cw - padL - padR);
    const plotH = Math.max(10, ch - padT - padB);

    if (!samples.length || (!temps.length && !fans.length)) {
      ctx.fillStyle = '#64748b';
      ctx.font = '12px -apple-system, BlinkMacSystemFont, system-ui, sans-serif';
      ctx.textAlign = 'center';
      ctx.fillText('No temperature or fan telemetry in this recording', cw / 2, ch / 2 + 4);
      ctx.restore();
      return;
    }

    // Compute temperature Y bounds (left axis)
    let tMin = 0;
    let tMax = 260;
    if (activeTemps.length) {
      let lo = Infinity;
      let hi = -Infinity;
      for (const ser of activeTemps) {
        for (const pt of samples) {
          const v = pt[ser.key];
          if (v != null) {
            if (v < lo) lo = v;
            if (v > hi) hi = v;
          }
          if (ser.tgtKey && pt[ser.tgtKey] != null) {
            const tv = pt[ser.tgtKey];
            if (tv > hi) hi = tv;
          }
        }
      }
      if (Number.isFinite(hi)) {
        tMin = Math.max(0, Math.floor((lo - 10) / 10) * 10);
        tMax = Math.max(tMin + 20, Math.ceil((hi + 15) / 10) * 10);
      }
    }

    const xOf = (i) => padL + (samples.length > 1 ? (i / (samples.length - 1)) * plotW : plotW * 0.5);
    const yT = (v) => padT + plotH - ((v - tMin) / Math.max(1, tMax - tMin)) * plotH;
    const yP = (v) => padT + plotH - (Math.max(0, Math.min(100, v)) / 100) * plotH;

    // Gridlines + Dual Y axes
    ctx.strokeStyle = 'rgba(255, 255, 255, 0.068)';
    ctx.lineWidth = 1;
    ctx.font = '10px ui-monospace, SFMono-Regular, Menlo, monospace';
    const ticks = 4;
    for (let k = 0; k <= ticks; k += 1) {
      const frac = k / ticks;
      const y = padT + plotH * frac;
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(cw - padR, y);
      ctx.stroke();

      if (temps.length) {
        const tVal = tMin + (tMax - tMin) * (1 - frac);
        ctx.fillStyle = '#94a3b8';
        ctx.textAlign = 'right';
        ctx.fillText(`${Math.round(tVal)}°`, padL - 5, y + 3.5);
      }
      if (fans.length) {
        const pVal = 100 * (1 - frac);
        ctx.fillStyle = 'rgba(34, 211, 238, 0.72)';
        ctx.textAlign = 'left';
        ctx.fillText(`${Math.round(pVal)}%`, cw - padR + 5, y + 3.5);
      }
    }

    // X-axis time ticks
    ctx.fillStyle = '#64748b';
    const t0 = samples[0]?.t ?? 0;
    const tMid = samples[Math.floor(samples.length / 2)]?.t ?? 0;
    const tEnd = samples[samples.length - 1]?.t ?? 0;
    ctx.textAlign = 'left';
    ctx.fillText(fmtDuration(t0), padL, ch - 6);
    if (samples.length > 2) {
      ctx.textAlign = 'center';
      ctx.fillText(fmtDuration(tMid), padL + plotW * 0.5, ch - 6);
    }
    ctx.textAlign = 'right';
    ctx.fillText(fmtDuration(tEnd), cw - padR, ch - 6);

    // Draw Fan curves (dashed + light area fill) on right axis.
    // When sample density exceeds ~1.5 samples/px, bucket-average by ~2px bins so 1-step
    // 0..15 tachometer quantization jitter (e.g. 93.3% <-> 100%) draws as a crisp line instead
    // of a solid fuzz band, while exact raw values remain shown on scrub/tooltip.
    const fanBucketCount = samples.length > plotW * 1.5 ? Math.max(24, Math.floor(plotW / 2)) : 0;
    for (const fs of activeFans) {
      ctx.save();
      ctx.beginPath();
      let started = false;
      let firstX = null;
      let lastX = null;
      if (fanBucketCount > 0) {
        for (let b = 0; b < fanBucketCount; b += 1) {
          const i0 = Math.floor((b / fanBucketCount) * samples.length);
          const i1 = Math.max(i0 + 1, Math.floor(((b + 1) / fanBucketCount) * samples.length));
          let sum = 0;
          let cnt = 0;
          for (let i = i0; i < i1 && i < samples.length; i += 1) {
            const v = samples[i][fs.key];
            if (v != null) { sum += v; cnt += 1; }
          }
          if (!cnt) { started = false; continue; }
          const x = padL + (fanBucketCount > 1 ? (b / (fanBucketCount - 1)) * plotW : plotW * 0.5);
          const y = yP(sum / cnt);
          if (firstX == null) firstX = x;
          lastX = x;
          if (!started) { ctx.moveTo(x, y); started = true; }
          else ctx.lineTo(x, y);
        }
      } else {
        for (let i = 0; i < samples.length; i += 1) {
          const v = samples[i][fs.key];
          if (v == null) { started = false; continue; }
          const x = xOf(i);
          const y = yP(v);
          if (firstX == null) firstX = x;
          lastX = x;
          if (!started) { ctx.moveTo(x, y); started = true; }
          else ctx.lineTo(x, y);
        }
      }
      ctx.setLineDash([4, 3]);
      ctx.strokeStyle = fs.color;
      ctx.globalAlpha = 0.78;
      ctx.lineWidth = 1.4;
      ctx.stroke();
      if (firstX != null && lastX != null) {
        ctx.setLineDash([]);
        ctx.lineTo(lastX, padT + plotH);
        ctx.lineTo(firstX, padT + plotH);
        ctx.closePath();
        ctx.globalAlpha = 1;
        ctx.fillStyle = fs.fill;
        ctx.fill();
      }
      ctx.restore();
    }

    // Draw Temperature target lines (subtle dotted) & actual lines (solid) on left axis
    for (const ts of activeTemps) {
      if (ts.tgtKey && samples.some((pt) => pt[ts.tgtKey] != null)) {
        ctx.save();
        ctx.strokeStyle = ts.color;
        ctx.globalAlpha = 0.34;
        ctx.lineWidth = 1.1;
        ctx.setLineDash([3, 4]);
        ctx.beginPath();
        let started = false;
        for (let i = 0; i < samples.length; i += 1) {
          const v = samples[i][ts.tgtKey];
          if (v == null) { started = false; continue; }
          const x = xOf(i);
          const y = yT(v);
          if (!started) { ctx.moveTo(x, y); started = true; }
          else ctx.lineTo(x, y);
        }
        ctx.stroke();
        ctx.restore();
      }
      ctx.save();
      ctx.strokeStyle = ts.color;
      ctx.lineWidth = 2;
      ctx.beginPath();
      let started = false;
      for (let i = 0; i < samples.length; i += 1) {
        const v = samples[i][ts.key];
        if (v == null) { started = false; continue; }
        const x = xOf(i);
        const y = yT(v);
        if (!started) { ctx.moveTo(x, y); started = true; }
        else ctx.lineTo(x, y);
      }
      ctx.stroke();
      ctx.restore();
    }

    // Event markers (HMS/error red, swap teal)
    ctx.save();
    for (let i = 0; i < samples.length; i += 1) {
      const evs = samples[i]?.ev;
      if (!Array.isArray(evs) || !evs.length) continue;
      const ex = xOf(i);
      const isAlert = evs.some((e) => e.kind === 'hms' || e.kind === 'error');
      ctx.strokeStyle = isAlert ? 'rgba(248, 113, 113, 0.88)' : 'rgba(45, 212, 191, 0.65)';
      ctx.lineWidth = isAlert ? 2 : 1.25;
      ctx.beginPath();
      ctx.moveTo(ex, padT);
      ctx.lineTo(ex, padT + plotH);
      ctx.stroke();
      ctx.fillStyle = isAlert ? '#f87171' : '#2dd4bf';
      ctx.beginPath();
      ctx.arc(ex, padT + 3, isAlert ? 3.5 : 2.5, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.restore();

    // Playhead cursor (active scrub or hover preview) + active temp value dots
    const displayIdx = hoverIdx != null ? hoverIdx : cursorIdx;
    const ci = Math.max(0, Math.min(samples.length - 1, displayIdx));
    const cx = xOf(ci);
    const curPt = samples[ci] || {};
    ctx.save();
    ctx.strokeStyle = 'rgba(248, 250, 252, 0.85)';
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.moveTo(cx, padT - 2);
    ctx.lineTo(cx, padT + plotH + 2);
    ctx.stroke();

    for (const ts of activeTemps) {
      const v = curPt[ts.key];
      if (v == null) continue;
      const cy = yT(v);
      ctx.fillStyle = ts.color;
      ctx.beginPath();
      ctx.arc(cx, cy, 4, 0, Math.PI * 2);
      ctx.fill();
      ctx.strokeStyle = '#0f172a';
      ctx.lineWidth = 1.5;
      ctx.stroke();
    }
    ctx.restore();
    ctx.restore();

    updateTooltipHtml(tooltipEl, curPt, cx, cw);
  }

  // ==================== HTML RENDERING ====================

  function visiblePrintersForChips() {
    if (!printers.length) return [];
    const hasCountMap = Object.keys(printerCounts).length > 0;
    return printers.filter((p) => {
      if (filterPrinter === p.id) return true;
      if (!hasCountMap) return true;
      return (printerCounts[p.id] || 0) > 0;
    });
  }

  function renderListItemsHtml({ compact = false } = {}) {
    if (loadingList) {
      return `
        <div class="db-card">
          <div class="shimmer-block" style="height:64px;border-radius:12px"></div>
          <div class="shimmer-block" style="height:64px;border-radius:12px;margin-top:9px"></div>
          <div class="shimmer-block" style="height:64px;border-radius:12px;margin-top:9px"></div>
        </div>
      `;
    }
    if (!items.length) {
      const filtered = Boolean(filterPrinter || filterKind);
      if (filtered) {
        const prName = filterPrinter ? (printers.find((p) => p.id === filterPrinter)?.name || filterPrinter) : '';
        const kindLabel = filterKind === 'failure' ? 'failed ' : (filterKind === 'print' ? 'completed ' : '');
        return `
          <div class="db-card ph-empty">
            <div class="ph-empty-title">No ${esc(kindLabel)}prints${prName ? ` on ${esc(prName)}` : ''}</div>
            <div class="ph-empty-sub" style="margin-bottom:11px">Try switching printer or outcome filters to view other recordings.</div>
            <button type="button" class="db-head-btn" data-act="reset-filters">Reset Filters</button>
          </div>
        `;
      }
      return `
        <div class="db-card ph-empty">
          <div class="ph-empty-title">No recorded prints yet</div>
          <div class="ph-empty-sub">Completed and failed prints appear here with their video recording, synced 3D sliced preview, and telemetry chart.</div>
        </div>
      `;
    }
    return items.map((c) => {
      const isFail = c.kind === 'failure';
      const dispName = cleanRecordingTitle(c.name, c.clip_id);
      const isSelected = Boolean(
        activeDetail && activeDetail.printer_id === c.printer_id && activeDetail.clip_id === c.clip_id
      );
      const durTxt = c.print_duration_s > 0 ? fmtDuration(c.print_duration_s) : '';
      const layTxt = c.total_layers > 0 ? `L${c.layer_num || 0}/${c.total_layers}` : '';
      const metaBits = [];
      if (printers.length > 1) metaBits.push(c.printer_name || c.printer_id);
      if (layTxt) metaBits.push(layTxt);
      if (durTxt) metaBits.push(durTxt);
      if (!compact && c.created_at) metaBits.push(fmtDate(c.created_at));
      if (!c.has_video) metaBits.push('No video');

      return `
        <button type="button" class="ph-item-card ${compact ? 'compact' : ''} ${isSelected ? 'selected' : ''}" data-open-pr="${esc(c.printer_id)}" data-open-clip="${esc(c.clip_id)}">
          <div class="ph-thumb">
            ${c.poster_url
              ? `<img src="${esc(c.poster_url)}" alt="" loading="lazy" />`
              : `<span class="ph-thumb-ico">${c.has_video ? '▶' : '📈'}</span>`}
            ${c.has_slice3d ? '<span class="ph-thumb-3d">3D</span>' : ''}
            ${c.has_video && c.duration_s > 0 ? `<span class="ph-thumb-dur">${esc(fmtDuration(c.duration_s))}</span>` : ''}
          </div>
          <div class="ph-item-body">
            <div class="ph-item-top">
              <span class="ph-item-name">${esc(dispName)}</span>
              <span class="db-clip-badge ${isFail ? 'fail' : 'ok'}">${isFail ? (compact ? 'Fail' : 'Failed') : (compact ? 'Done' : 'Completed')}</span>
            </div>
            <div class="ph-item-meta">${esc(metaBits.join(' · '))}</div>
          </div>
          ${compact ? '' : '<span class="sb-chev">›</span>'}
        </button>
      `;
    }).join('');
  }

  function renderFilterControlsHtml() {
    const chipPrinters = visiblePrintersForChips();
    const showChips = chipPrinters.length > 1 || Boolean(filterPrinter);
    const allCountTxt = totalUnfilteredCount > 0 ? ` ${totalUnfilteredCount}` : '';
    return `
      <div class="ph-filters">
        <div class="db-seg-group ph-kind-seg">
          <button type="button" class="db-seg ${filterKind === '' ? 'active' : ''}" data-kind="">All</button>
          <button type="button" class="db-seg ${filterKind === 'print' ? 'active' : ''}" data-kind="print">Completed</button>
          <button type="button" class="db-seg ${filterKind === 'failure' ? 'active' : ''}" data-kind="failure">Failed</button>
        </div>
        ${showChips ? `
          <div class="ph-pr-chips">
            <button type="button" class="ph-chip ${filterPrinter === '' ? 'active' : ''}" data-pr="">All${esc(allCountTxt)}</button>
            ${chipPrinters.map((p) => {
              const cnt = printerCounts[p.id];
              return `<button type="button" class="ph-chip ${filterPrinter === p.id ? 'active' : ''}" data-pr="${esc(p.id)}">${esc(p.name)}${cnt != null ? ` <span class="ph-chip-cnt">${cnt}</span>` : ''}</button>`;
            }).join('')}
          </div>
        ` : ''}
      </div>
    `;
  }

  function renderMobileListHtml() {
    return `
      <header class="db-header">
        <div class="db-head-left">
          <div class="db-head-titles">
            <div class="db-head-name">Print History</div>
            <div class="db-head-sub">${items.length} ${items.length === 1 ? 'print' : 'prints'}${filterPrinter ? ` · ${esc(printers.find((p) => p.id === filterPrinter)?.name || filterPrinter)}` : ' · All Printers'}</div>
          </div>
        </div>
        <div class="db-head-right">
          <button type="button" class="db-close-btn" data-act="close" aria-label="Close History">✕</button>
        </div>
      </header>
      ${renderFilterControlsHtml()}
      <div class="db-scroll ph-list-scroll">
        ${renderListItemsHtml({ compact: false })}
      </div>
    `;
  }

  function renderDetailPaneHtml({ showBackBtn = true } = {}) {
    if (!activeDetail) {
      return `
        <header class="db-header">
          <div class="db-head-left">
            <div class="db-head-titles">
              <div class="db-head-name">Print History</div>
              <div class="db-head-sub">Select a recording to inspect video, 3D layers, and telemetry</div>
            </div>
          </div>
          <div class="db-head-right">
            <button type="button" class="db-close-btn" data-act="close" aria-label="Close History">✕</button>
          </div>
        </header>
        <div class="db-scroll ph-detail-scroll">
          <div class="db-card ph-empty">
            <div class="ph-empty-title">${items.length ? 'Select a recording' : 'No recorded prints yet'}</div>
            <div class="ph-empty-sub">${items.length ? 'Choose a print from the list on the left to replay camera video, inspect 3D sliced layers, and scrub temperatures and fans.' : 'Completed and failed prints appear here automatically.'}</div>
          </div>
        </div>
      `;
    }
    const it = activeDetail;
    const isFail = it.kind === 'failure';
    const dispName = cleanRecordingTitle(it.name, it.clip_id);
    const samples = samplesList();
    const hasSamples = samples.length > 0;
    const hasVideo = Boolean(it.has_video && it.url);
    const has3d = Boolean(it.has_slice3d && it.slice3d_url);
    const hasBoth = hasVideo && has3d;
    const alertInfo = !loadingDetail ? getAlertBannerText(it, samples) : null;

    const subBits = [
      it.printer_name || it.printer_id,
      isFail ? 'Failed' : 'Completed',
      it.total_layers ? `L${it.layer_num || 0}/${it.total_layers}` : '',
      it.print_duration_s > 0 ? fmtDuration(it.print_duration_s) : '',
      it.created_at ? fmtDate(it.created_at) : '',
      it.size_bytes > 0 ? fmtBytes(it.size_bytes) : '',
    ].filter(Boolean);

    const temps = presentTempSeries(samples);
    const fans = presentFanSeries(samples);

    return `
      <header class="db-header">
        <div class="db-head-left">
          ${showBackBtn ? '<button type="button" class="db-head-btn ph-back-btn" data-act="back-list">‹ History</button>' : ''}
          <div class="db-head-titles">
            <div class="db-head-name" title="${esc(dispName)}">${esc(dispName)}</div>
            <div class="db-head-sub">${esc(subBits.join(' · '))}</div>
          </div>
        </div>
        <div class="db-head-right">
          ${!loadingDetail && hasBoth ? `
            <div class="ph-layout-seg" role="group" aria-label="Stage layout">
              <button type="button" class="${stageLayout === 'split' ? 'active' : ''}" data-set-layout="split" title="Side-by-side Video & 3D" aria-label="Split layout">
                <svg viewBox="0 0 16 16" aria-hidden="true"><rect x="1.5" y="2.5" width="5.5" height="11" rx="1.5"/><rect x="9" y="2.5" width="5.5" height="11" rx="1.5"/></svg>
                <span class="ph-lay-lbl">Split</span>
              </button>
              <button type="button" class="${stageLayout === 'stack' ? 'active' : ''}" data-set-layout="stack" title="Stacked Video & 3D" aria-label="Stack layout">
                <svg viewBox="0 0 16 16" aria-hidden="true"><rect x="2" y="1.5" width="12" height="5.5" rx="1.5"/><rect x="2" y="9" width="12" height="5.5" rx="1.5"/></svg>
                <span class="ph-lay-lbl">Stack</span>
              </button>
            </div>
          ` : ''}
          ${onOpenDashboard ? '<button type="button" class="db-head-btn ph-pr-dash-btn" data-act="open-pr-dash">Printer</button>' : ''}
          <button type="button" class="db-close-btn" data-act="close" aria-label="Close History">✕</button>
        </div>
      </header>

      <div class="db-scroll ph-detail-scroll">
        ${loadingDetail ? `
          <div class="db-card">
            <div class="shimmer-block" style="height:210px;border-radius:14px"></div>
            <div class="shimmer-block" style="height:175px;border-radius:14px;margin-top:12px"></div>
          </div>
        ` : `
          ${alertInfo ? `
            <div class="ph-hms-banner">
              <span>⚠ ${esc(alertInfo.text)}</span>
              ${alertInfo.idx >= 0 ? `<button type="button" class="db-head-btn ph-jump-alert" data-jump-idx="${alertInfo.idx}">Jump to Alert</button>` : ''}
            </div>
          ` : ''}

          ${!hasVideo && has3d ? `
            <div class="ph-info-banner">No video saved for this print — 3D sliced layers and machine telemetry remain synced.</div>
          ` : (!hasVideo && !has3d ? `
            <div class="ph-info-banner">No video saved for this print — showing recorded machine telemetry.</div>
          ` : (hasVideo && !has3d ? `
            <div class="ph-info-banner">3D sliced preview was not archived for this older recording — showing full-width video and synced telemetry.</div>
          ` : ''))}

          ${(hasVideo || has3d) ? `
            <div class="ph-media-stage ${hasBoth ? (stageLayout === 'stack' ? 'stacked' : 'split') : 'single'}" id="ph-media-stage">
              ${hasVideo ? `
                <div class="ph-media-box ph-video-box">
                  <video id="ph-video" class="ph-video" src="${esc(it.url)}" ${it.poster_url ? `poster="${esc(it.poster_url)}"` : ''} playsinline preload="metadata"></video>
                  <div class="ph-ov-top-right">
                    <button type="button" class="ph-glass-chip" id="ph-vid-speed-btn" data-act="cycle-speed">${playbackSpeed}×</button>
                  </div>
                  <div class="ph-ov-bot ph-vid-bot">
                    <button type="button" class="ph-play-btn" id="ph-vid-play-btn" data-act="toggle-play" data-icon-state="play" aria-label="Play or pause">${ICON_PLAY_SVG}</button>
                    <input type="range" id="ph-vid-scrubber" class="ph-vid-scrubber" min="0" max="1000" value="0" step="1" aria-label="Video scrubber" />
                    <button type="button" class="ph-glass-chip ph-vid-fs-btn" data-act="video-fs" title="Native Fullscreen Video" aria-label="Fullscreen video">${ICON_FS_SVG}</button>
                  </div>
                </div>
              ` : ''}

              ${has3d ? `
                <div class="ph-media-box ph-3d-box">
                  <div id="ph-3d-host" class="ph-3d-host"></div>
                  <div id="ph-3d-loading" class="ph-3d-loading">Loading 3D Slice…</div>
                  <div class="ph-ov-top-left">
                    <span class="ph-glass-chip sky mono" id="ph-3d-layer-badge">L${it.layer_num || 0} / ${it.total_layers || '?'}</span>
                  </div>
                  <div class="ph-ov-top-right">
                    <button type="button" class="ph-glass-chip ph-3d-color-chip" id="ph-3d-color-btn" data-act="toggle-3d-color">${sliceColorMode === 'filament' ? 'Filament' : 'Feature'}</button>
                    ${onOpenInSlicer ? '<button type="button" class="ph-glass-chip" data-act="open-slicer-fs" title="Open in Standard Slicer View" aria-label="Open in Standard Slicer View">⛶<span class="ph-slicer-lbl"> Slicer</span></button>' : ''}
                  </div>
                  <div class="ph-ov-bot">
                    <input type="range" id="ph-3d-slider" class="ph-3d-slider" min="0" max="1" value="0" aria-label="3D layer scrubber" />
                  </div>
                </div>
              ` : ''}
            </div>
          ` : ''}

          ${hasSamples ? `
            <section class="db-card ph-tele-card">
              <div class="ph-tele-head">
                <div class="ph-tele-titles">
                  <span class="db-sec-title">Temps &amp; Fans</span>
                </div>
                <div class="ph-series-toggles">
                  ${temps.map((ts) => `
                    <button type="button" class="ph-ser-chip ${hiddenSeries.has(ts.key) ? 'muted' : ''}" data-ser="${ts.key}" title="${esc(ts.label)}">
                      <span class="ph-ser-sw" style="background:${ts.color}"></span><span class="ph-ser-full">${esc(ts.label)}</span><span class="ph-ser-short">${esc(ts.shortLabel || ts.label)}</span>
                    </button>
                  `).join('')}
                  ${fans.map((fs) => `
                    <button type="button" class="ph-ser-chip fan ${hiddenSeries.has(fs.key) ? 'muted' : ''}" data-ser="${fs.key}" title="${esc(fs.label)}">
                      <span class="ph-ser-sw" style="background:${fs.color}"></span>${esc(fs.shortLabel || fs.label)}
                    </button>
                  `).join('')}
                </div>
              </div>
              <div id="ph-docked-readout" class="ph-docked-readout"></div>
              <div id="ph-chart-stage" class="ph-chart-stage">
                <canvas id="ph-chart-canvas" class="ph-chart-canvas"></canvas>
                <div id="ph-chart-tooltip" class="ph-chart-tooltip"></div>
              </div>
            </section>
          ` : `
            <section class="db-card ph-tele-empty">
              <div class="db-sec-title" style="margin-bottom:4px">Temps &amp; Fans</div>
              <div class="ph-empty-sub">This recording was saved before per-frame telemetry logging was enabled. Future prints automatically record nozzle, bed, chamber, AMS, and fan speeds synced to the video scrubber.</div>
            </section>
          `}
        `}
      </div>
    `;
  }

  function renderDesktopRailInnerHtml() {
    return `
      <div class="ph-md-rail-head">
        <div class="db-head-name">Print History</div>
        <div class="db-head-sub">${items.length} ${items.length === 1 ? 'print' : 'prints'}${filterPrinter ? ` · ${esc(printers.find((p) => p.id === filterPrinter)?.name || filterPrinter)}` : ' · All Printers'}</div>
      </div>
      ${renderFilterControlsHtml()}
      <div class="db-scroll ph-md-list-scroll">
        ${renderListItemsHtml({ compact: true })}
      </div>
    `;
  }

  function renderDesktopMasterDetailHtml() {
    return `
      <div class="ph-md-grid">
        <aside class="ph-md-rail">
          ${renderDesktopRailInnerHtml()}
        </aside>
        <div class="ph-md-main">
          ${renderDetailPaneHtml({ showBackBtn: false })}
        </div>
      </div>
    `;
  }

  function render() {
    const el = root();
    if (!el || !isOpen) return;
    const desktop = isDesktop();
    lastDesktopMode = desktop;
    el.innerHTML = desktop
      ? `<div class="db-shell ph-shell ph-shell-desktop">${renderDesktopMasterDetailHtml()}</div>`
      : `<div class="db-shell ph-shell">${activeDetail ? renderDetailPaneHtml({ showBackBtn: true }) : renderMobileListHtml()}</div>`;
    wireEvents();
  }

  // ==================== EVENT WIRING ====================

  function wireRailEvents(container) {
    if (!container) return;
    container.querySelectorAll('[data-act="reset-filters"]').forEach((b) => {
      b.onclick = () => {
        filterPrinter = '';
        filterKind = '';
        emitNavState({ force: true });
        loadList({ autoSelectDesktop: isDesktop() && !activeDetail });
      };
    });
    container.querySelectorAll('[data-kind]').forEach((b) => {
      b.onclick = () => {
        filterKind = b.dataset.kind || '';
        emitNavState({ force: true });
        loadList({ autoSelectDesktop: false });
      };
    });
    container.querySelectorAll('[data-pr]').forEach((b) => {
      b.onclick = () => {
        filterPrinter = b.dataset.pr || '';
        emitNavState({ force: true });
        loadList({ autoSelectDesktop: false });
      };
    });
    container.querySelectorAll('[data-open-clip]').forEach((b) => {
      b.onclick = () => openDetail(b.dataset.openPr, b.dataset.openClip);
    });
  }

  function wireEvents() {
    const el = root();
    if (!el) return;
    wireRailEvents(el);

    el.querySelectorAll('.ph-ov-bot, .ph-ov-top-left, .ph-ov-top-right').forEach((ov) => {
      ov.addEventListener('click', (e) => e.stopPropagation());
    });

    el.querySelectorAll('[data-act]').forEach((b) => {
      b.onclick = (e) => {
        e?.stopPropagation?.();
        const a = b.dataset.act;
        if (a === 'close') {
          close();
        } else if (a === 'back-list') {
          detailReqSeq += 1;
          draggingChart = false;
          draggingVideoScrubber = false;
          stopSyncLoop();
          detachVideo();
          dispose3D();
          activeDetail = null;
          emitNavState({ force: true });
          render();
          if (!items.length) loadList({ autoSelectDesktop: false });
        } else if (a === 'open-pr-dash' && activeDetail?.printer_id) {
          const pid = activeDetail.printer_id;
          close({ clearNav: false });
          onOpenDashboard?.(pid);
        } else if (a === 'reset-filters') {
          filterPrinter = '';
          filterKind = '';
          emitNavState({ force: true });
          loadList({ autoSelectDesktop: isDesktop() });
        } else if (a === 'toggle-play') {
          toggleVideoPlay($('ph-video'));
        } else if (a === 'cycle-speed') {
          playbackSpeed = playbackSpeed === 1 ? 2 : (playbackSpeed === 2 ? 4 : 1);
          const vid = $('ph-video');
          if (vid) vid.playbackRate = playbackSpeed;
          const spBtn = $('ph-vid-speed-btn');
          if (spBtn) spBtn.textContent = `${playbackSpeed}×`;
        } else if (a === 'video-fs') {
          enterNativeVideoFullscreen($('ph-video'));
        } else if (a === 'toggle-3d-color') {
          sliceColorMode = sliceColorMode === 'filament' ? 'feature' : 'filament';
          histView?.setSlice3DColorMode?.(sliceColorMode);
          const cb = $('ph-3d-color-btn');
          if (cb) cb.textContent = sliceColorMode === 'filament' ? 'Filament' : 'Feature';
        } else if (a === 'open-slicer-fs' && activeDetail?.has_slice3d && onOpenInSlicer) {
          const layers = histView?.slice3d?.hdr?.layers || [];
          const slider = $('ph-3d-slider');
          const curIdx = slider ? Number(slider.value) : Math.max(0, layers.length - 1);
          const layerNum = Number(layers[curIdx]?.layer || samplesList()[cursorIdx]?.l || activeDetail.layer_num || 1);
          const pr = printers.find((p) => p.id === activeDetail.printer_id);
          const ctx = {
            printerId: activeDetail.printer_id,
            clipId: activeDetail.clip_id,
            name: cleanRecordingTitle(activeDetail.name, activeDetail.clip_id),
            slice3dUrl: activeDetail.slice3d_url,
            layerNum,
            totalLayers: Number(activeDetail.total_layers) || layers.length,
            bedType: activeDetail.bed_type || null,
            bedMm: activeDetail.bed_mm || pr?.bed_mm || null,
            plateFamily: activeDetail.plate_family || pr?.plate_family || null,
            resumeTime: currentVideoTime(),
            filterPrinter,
            filterKind,
          };
          close({ clearNav: false });
          onOpenInSlicer(ctx);
        }
      };
    });

    el.querySelectorAll('[data-jump-idx]').forEach((b) => {
      b.onclick = () => {
        const idx = Number(b.dataset.jumpIdx);
        if (Number.isFinite(idx) && idx >= 0) seekVideoToSample(idx);
      };
    });

    el.querySelectorAll('[data-set-layout]').forEach((b) => {
      b.onclick = () => {
        const next = b.dataset.setLayout === 'stack' ? 'stack' : 'split';
        if (next === stageLayout) return;
        stageLayout = next;
        persistPrefs();
        el.querySelectorAll('[data-set-layout]').forEach((x) => x.classList.toggle('active', x.dataset.setLayout === stageLayout));
        const stEl = $('ph-media-stage');
        if (stEl && !stEl.classList.contains('single')) {
          stEl.classList.toggle('stacked', stageLayout === 'stack');
          stEl.classList.toggle('split', stageLayout === 'split');
        }
        requestAnimationFrame(() => {
          histView?.resize();
          drawChart();
        });
      };
    });

    el.querySelectorAll('[data-kind]').forEach((b) => {
      b.onclick = () => {
        filterKind = b.dataset.kind || '';
        emitNavState({ force: true });
        loadList({ autoSelectDesktop: false });
      };
    });

    el.querySelectorAll('[data-pr]').forEach((b) => {
      b.onclick = () => {
        filterPrinter = b.dataset.pr || '';
        emitNavState({ force: true });
        loadList({ autoSelectDesktop: false });
      };
    });

    el.querySelectorAll('[data-open-clip]').forEach((b) => {
      b.onclick = () => openDetail(b.dataset.openPr, b.dataset.openClip);
    });

    el.querySelectorAll('[data-ser]').forEach((b) => {
      b.onclick = () => {
        const k = b.dataset.ser;
        if (!k) return;
        if (hiddenSeries.has(k)) hiddenSeries.delete(k);
        else hiddenSeries.add(k);
        persistPrefs();
        b.classList.toggle('muted', hiddenSeries.has(k));
        drawChart();
      };
    });

    const slider3d = $('ph-3d-slider');
    if (slider3d) {
      slider3d.addEventListener('input', () => {
        seekToLayerIndex(Number(slider3d.value));
      });
    }

    const vid = $('ph-video');
    if (vid) {
      vid.playbackRate = playbackSpeed;
      vid.addEventListener('click', () => {
        toggleVideoPlay(vid);
      });
      const syncFromVideo = () => {
        updateVideoClockUi();
        if (draggingChart || draggingVideoScrubber) return;
        const samples = samplesList();
        if (samples.length) {
          const idx = sampleIdxForVideoTime(vid.currentTime, vid.duration);
          if (idx !== cursorIdx) {
            cursorIdx = idx;
            drawChart();
            updateReadout();
            sync3DToCursor();
          }
        } else if (histView?.slice3d) {
          sync3DToCursor();
        }
      };
      vid.addEventListener('timeupdate', syncFromVideo);
      vid.addEventListener('seeked', () => { syncFromVideo(); emitNavState({ force: true }); });
      vid.addEventListener('pause', () => { updateVideoClockUi(); emitNavState({ force: true }); });
      vid.addEventListener('webkitendfullscreen', () => {
        updateVideoClockUi();
        syncFromVideo();
      });
      vid.addEventListener('play', updateVideoClockUi);
      vid.addEventListener('loadedmetadata', () => {
        applyPendingResumeToVideo();
        syncFromVideo();
      });

      const vidScrubber = $('ph-vid-scrubber');
      if (vidScrubber) {
        const scrubToFrac = (frac) => {
          const clamped = Math.max(0, Math.min(1, frac));
          vidScrubber.style.setProperty('--prog', `${(clamped * 100).toFixed(2)}%`);
          const loadedDur = Number.isFinite(vid.duration) && vid.duration > 0 ? vid.duration : 0;
          const dur = loadedDur || (Number(activeDetail?.duration_s) || 0);
          if (loadedDur > 0) {
            const targetT = clamped * loadedDur;
            if (Math.abs(vid.currentTime - targetT) > 0.02) {
              try { vid.currentTime = targetT; } catch (_) {}
            }
          } else if (dur > 0) {
            pendingResumeTime = clamped * dur;
            if (vid.error || vid.networkState === 3) {
              try { vid.load(); } catch (_) {}
            }
          }
          const samples = samplesList();
          if (samples.length) {
            const idx = dur > 0
              ? sampleIdxForVideoTime(clamped * dur, dur)
              : Math.round(clamped * (samples.length - 1));
            if (idx !== cursorIdx) {
              cursorIdx = idx;
              drawChart();
              updateReadout();
              sync3DToCursor();
            }
          } else if (histView?.slice3d) {
            sync3DToCursor();
          }
        };
        const endVidScrub = () => {
          window.removeEventListener('pointerup', endVidScrub);
          window.removeEventListener('pointercancel', endVidScrub);
          if (draggingVideoScrubber) {
            draggingVideoScrubber = false;
            updateVideoClockUi();
            emitNavState({ force: true });
          }
        };
        vidScrubber.addEventListener('pointerdown', (e) => {
          e.stopPropagation();
          draggingVideoScrubber = true;
          // Do NOT call setPointerCapture on native <input type="range">: WebKit on iOS Safari
          // breaks native touch sliding when pointer capture is set on range inputs.
          window.addEventListener('pointerup', endVidScrub, { once: true });
          window.addEventListener('pointercancel', endVidScrub, { once: true });
        });
        vidScrubber.addEventListener('input', (e) => {
          e.stopPropagation();
          draggingVideoScrubber = true;
          scrubToFrac(Number(vidScrubber.value) / 1000);
        });
        vidScrubber.addEventListener('change', endVidScrub);
        vidScrubber.addEventListener('blur', endVidScrub);
      }
    }

    const stage = $('ph-chart-stage');
    const canvas = $('ph-chart-canvas');
    if (stage && canvas) {
      const idxAtClientX = (clientX) => {
        const samples = samplesList();
        if (!samples.length) return -1;
        const rect = canvas.getBoundingClientRect();
        const padL = rect.width < 420 ? 32 : 38;
        const fansPresent = presentFanSeries(samples).length > 0;
        const padR = fansPresent ? (rect.width < 420 ? 32 : 38) : 12;
        const plotW = Math.max(10, rect.width - padL - padR);
        const frac = Math.max(0, Math.min(1, (clientX - rect.left - padL) / plotW));
        return Math.round(frac * (samples.length - 1));
      };
      stage.addEventListener('pointerdown', (e) => {
        const idx = idxAtClientX(e.clientX);
        if (idx < 0) return;
        draggingChart = true;
        hoverIdx = null;
        stage.classList.add('show-tt');
        stage.setPointerCapture?.(e.pointerId);
        seekVideoToSample(idx);
      });
      stage.addEventListener('pointermove', (e) => {
        const idx = idxAtClientX(e.clientX);
        if (idx < 0) return;
        if (draggingChart) {
          hoverIdx = null;
          seekVideoToSample(idx);
        } else if (e.pointerType === 'mouse') {
          stage.classList.add('show-tt');
          if (hoverIdx !== idx) {
            hoverIdx = idx;
            drawChart();
          }
        }
      });
      const endDrag = () => {
        if (draggingChart) {
          draggingChart = false;
          emitNavState({ force: true });
        }
        stage.classList.remove('show-tt');
      };
      stage.addEventListener('pointerup', endDrag);
      stage.addEventListener('pointercancel', endDrag);
      stage.addEventListener('pointerleave', () => {
        if (hoverIdx != null) {
          hoverIdx = null;
          drawChart();
        }
        if (!draggingChart) stage.classList.remove('show-tt');
      });
    }
  }

  window.addEventListener('resize', () => {
    if (!isOpen) return;
    const nowDesktop = isDesktop();
    if (nowDesktop !== lastDesktopMode) {
      draggingChart = false;
      draggingVideoScrubber = false;
      const savedT = currentVideoTime();
      if (savedT > 0) pendingResumeTime = savedT;
      dispose3D();
      render();
      if (activeDetail && !loadingDetail) {
        applyPendingResumeToVideo();
        drawChart();
        updateReadout();
        if (activeDetail.has_slice3d && activeDetail.slice3d_url) mountAndSync3D();
      }
      return;
    }
    if (activeDetail && !loadingDetail) {
      histView?.resize();
      drawChart();
    }
  });

  const sc = scrim();
  if (sc) sc.addEventListener('click', () => close());
  window.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && isOpen) close();
  });

  return {
    open,
    close,
    isOpen: () => isOpen,
    getLayout: () => stageLayout,
  };
}
