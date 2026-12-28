(() => {
  'use strict';

  const prefersReducedMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  /* ==================== 1. HERO INTERACTIVE CURTAIN ==================== */

  function initHeroCurtain() {
    const stage = document.getElementById('hero-curtain');
    const handle = document.getElementById('hero-curtain-handle');
    if (!stage || !handle) return;

    let currentPct = 46;
    let dragging = false;
    let introCancelled = false;
    let rafId = null;

    function setSplit(pct) {
      currentPct = Math.max(4, Math.min(96, pct));
      stage.style.setProperty('--split', `${currentPct.toFixed(2)}%`);
      const rounded = Math.round(currentPct);
      handle.setAttribute('aria-valuenow', String(rounded));
      handle.setAttribute('aria-valuetext', `${rounded}% Model 3D, ${100 - rounded}% Sliced Toolpaths`);
    }

    function cancelIntro() {
      introCancelled = true;
      if (rafId !== null) {
        cancelAnimationFrame(rafId);
        rafId = null;
      }
    }

    function pctFromClientX(clientX) {
      const rect = stage.getBoundingClientRect();
      if (!rect.width) return currentPct;
      return ((clientX - rect.left) / rect.width) * 100;
    }

    stage.addEventListener('pointerdown', (e) => {
      cancelIntro();
      dragging = true;
      stage.classList.add('is-dragging');
      if (stage.setPointerCapture) {
        try { stage.setPointerCapture(e.pointerId); } catch (_) {}
      }
      setSplit(pctFromClientX(e.clientX));
    });

    stage.addEventListener('pointermove', (e) => {
      if (!dragging) return;
      setSplit(pctFromClientX(e.clientX));
    });

    function endDrag(e) {
      if (!dragging) return;
      dragging = false;
      stage.classList.remove('is-dragging');
      if (stage.releasePointerCapture && e && e.pointerId !== undefined) {
        try { stage.releasePointerCapture(e.pointerId); } catch (_) {}
      }
    }

    stage.addEventListener('pointerup', endDrag);
    stage.addEventListener('pointercancel', endDrag);

    handle.addEventListener('keydown', (e) => {
      const step = e.shiftKey ? 10 : 3;
      if (e.key === 'ArrowLeft') {
        e.preventDefault();
        cancelIntro();
        setSplit(currentPct - step);
      } else if (e.key === 'ArrowRight') {
        e.preventDefault();
        cancelIntro();
        setSplit(currentPct + step);
      } else if (e.key === 'Home') {
        e.preventDefault();
        cancelIntro();
        setSplit(4);
      } else if (e.key === 'End') {
        e.preventDefault();
        cancelIntro();
        setSplit(96);
      }
    });

    // Gentle opening sweep to signal interactivity (stops on any interaction)
    if (!prefersReducedMotion) {
      setSplit(24);
      const startTime = performance.now() + 350;
      const dur1 = 1050;
      const dur2 = 700;
      const easeInOut = (t) => (t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2);

      const tick = (now) => {
        if (introCancelled) return;
        const elapsed = now - startTime;
        if (elapsed < 0) {
          rafId = requestAnimationFrame(tick);
          return;
        }
        if (elapsed < dur1) {
          const p = easeInOut(elapsed / dur1);
          setSplit(24 + (64 - 24) * p);
          rafId = requestAnimationFrame(tick);
        } else if (elapsed < dur1 + dur2) {
          const p = easeInOut((elapsed - dur1) / dur2);
          setSplit(64 + (46 - 64) * p);
          rafId = requestAnimationFrame(tick);
        } else {
          setSplit(46);
          rafId = null;
        }
      };
      rafId = requestAnimationFrame(tick);
    } else {
      setSplit(46);
    }
  }

  /* ==================== 2. SIX VIEWS KELVIN CURTAIN WIPE ==================== */

  const VIEWS = [
    {
      label: 'Model 3D',
      src: 'shots/view-model.webp',
      alt: 'BamBuild Model 3D view showing a black and cyan radial PCB baseplate on a Smooth PEI Plate',
      desc: 'Inspect multi-material .3mf meshes on true-scale Bambu build plates with live keepout zones.',
    },
    {
      label: 'Sliced Toolpaths',
      src: 'shots/view-sliced.webp',
      alt: 'BamBuild Sliced Toolpaths view showing layer 35 extrusion paths, prime tower, and Auto-Fix collision alert',
      desc: 'Scrub every layer and move with feature coloring, prime tower geometry, and live collision Auto-Fix.',
    },
    {
      label: 'Slicer Settings',
      src: 'shots/view-settings.webp',
      alt: 'BamBuild Slicer Settings panel with 515+ live Bambu Studio settings next to a 3D plate wireframe',
      desc: 'Edit 515+ schema-reconciled Bambu Studio settings across Project, Plate, Object, and Part scopes.',
    },
    {
      label: 'Assembly 3D',
      src: 'shots/view-assembly.webp',
      alt: 'BamBuild 3D Assembly studio grid view with radial baseplate mesh',
      desc: 'Pose multi-part assemblies, mate planar faces, swing 1-DOF hinges, and persist rigid groups to .3mf.',
    },
    {
      label: 'Multicolor AMS',
      src: 'shots/view-multicolor.webp',
      alt: 'BamBuild Multicolor AMS view showing an 8-color Majoras Mask on a golden Textured PEI H3C plate with Filament Studio',
      desc: 'Assign 8+ filament colors across AMS, AMS 2 Pro, AMS-HT, and 7/9-slot racks with live spool sync.',
    },
    {
      label: 'Print & AMS',
      src: 'shots/view-dashboard.webp',
      alt: 'BamBuild Print & AMS drawer over the 3D baseplate showing H2D Dual-Nozzle status, live AMS filament mapping, bed calibration, and preheat clamping',
      desc: 'Map live AMS filament slots, configure bed calibration and preheat clamping, and dispatch prints across your fleet in one tap.',
    },
  ];

  function initViewsCurtain() {
    const tabsEl = document.getElementById('views-tabs');
    const stage = document.getElementById('views-stage');
    const underlay = document.getElementById('views-underlay');
    const current = document.getElementById('views-current');
    const descEl = document.getElementById('views-desc');
    const badgeEl = document.getElementById('views-badge');
    const cycleBtn = document.getElementById('views-cycle-toggle');
    const cycleLabel = document.getElementById('views-cycle-label');
    if (!tabsEl || !stage || !underlay || !current) return;

    const tabs = Array.from(tabsEl.querySelectorAll('.view-tab'));
    let activeIdx = 0;
    let wipeRaf = null;
    let autoTimer = null;
    let autoEnabled = !prefersReducedMotion;

    // Preload all 6 shots for instant zero-flicker curtain wipes
    VIEWS.forEach((v) => {
      const pre = new Image();
      pre.src = v.src;
    });

    function updateCycleUI() {
      if (!cycleBtn || !cycleLabel) return;
      cycleBtn.setAttribute('aria-pressed', autoEnabled ? 'true' : 'false');
      cycleLabel.textContent = autoEnabled ? 'AUTO-WIPE ON' : 'AUTO-WIPE PAUSED';
    }

    function stopAuto() {
      autoEnabled = false;
      if (autoTimer) {
        clearInterval(autoTimer);
        autoTimer = null;
      }
      updateCycleUI();
    }

    function startAuto() {
      if (autoTimer) clearInterval(autoTimer);
      autoEnabled = true;
      updateCycleUI();
      autoTimer = setInterval(() => {
        selectView((activeIdx + 1) % VIEWS.length, false);
      }, 6200);
    }

    function selectView(idx, userTriggered) {
      if (idx === activeIdx) return;
      if (userTriggered) stopAuto();

      const prev = VIEWS[activeIdx];
      const next = VIEWS[idx];
      activeIdx = idx;

      tabs.forEach((btn, i) => {
        const active = i === idx;
        btn.classList.toggle('is-active', active);
        btn.setAttribute('aria-selected', active ? 'true' : 'false');
      });

      if (descEl) descEl.textContent = next.desc;
      if (badgeEl) badgeEl.textContent = `0${idx + 1} / 0${VIEWS.length} · ${next.label.toUpperCase()}`;

      if (wipeRaf !== null) {
        cancelAnimationFrame(wipeRaf);
        wipeRaf = null;
      }

      if (prefersReducedMotion) {
        underlay.src = next.src;
        current.src = next.src;
        current.alt = next.alt;
        stage.style.setProperty('--wipe', '100%');
        stage.classList.remove('is-wiping');
        return;
      }

      underlay.src = prev.src;
      current.src = next.src;
      current.alt = next.alt;
      stage.style.setProperty('--wipe', '0%');
      stage.classList.add('is-wiping');

      const duration = 540;
      const start = performance.now();
      const easeOutExpo = (t) => (t >= 1 ? 1 : 1 - Math.pow(2, -9 * t));

      const frame = (now) => {
        const t = Math.min(1, (now - start) / duration);
        const pct = easeOutExpo(t) * 100;
        stage.style.setProperty('--wipe', `${pct.toFixed(2)}%`);
        if (t < 1) {
          wipeRaf = requestAnimationFrame(frame);
        } else {
          stage.style.setProperty('--wipe', '100%');
          stage.classList.remove('is-wiping');
          underlay.src = next.src;
          wipeRaf = null;
        }
      };
      wipeRaf = requestAnimationFrame(frame);
    }

    tabs.forEach((btn, i) => {
      btn.addEventListener('click', () => selectView(i, true));
      btn.addEventListener('keydown', (e) => {
        if (e.key === 'ArrowRight') {
          e.preventDefault();
          const next = (i + 1) % tabs.length;
          tabs[next].focus();
          selectView(next, true);
        } else if (e.key === 'ArrowLeft') {
          e.preventDefault();
          const prev = (i - 1 + tabs.length) % tabs.length;
          tabs[prev].focus();
          selectView(prev, true);
        }
      });
    });

    if (cycleBtn) {
      cycleBtn.addEventListener('click', () => {
        if (autoEnabled) stopAuto();
        else startAuto();
      });
    }

    updateCycleUI();
    if (autoEnabled) startAuto();
  }

  /* ==================== 3. 16-PRINTER FLEET SCOREBOARD ==================== */

  // Canonical specs sourced directly from bambu_core/printer_specs.py
  const PRINTERS = [
    { id: 'A1_MINI', name: 'A1 mini', full: 'Bambu Lab A1 mini', series: 'A-SERIES', bed: [180, 180], z: 180, exclude: null, nozzleC: 300, bedC: 80, chamberC: 0, nozzles: 1, ams: '4-Slot AMS lite', camProto: 'TLS :6000', cams: ['Chamber'], svg: 'assets/printer-a1-mini.svg' },
    { id: 'A1', name: 'A1', full: 'Bambu Lab A1', series: 'A-SERIES', bed: [256, 256], z: 256, exclude: null, nozzleC: 300, bedC: 100, chamberC: 0, nozzles: 1, ams: '4-Slot AMS lite', camProto: 'TLS :6000', cams: ['Chamber'], svg: 'assets/printer-a1.svg' },
    { id: 'A2L', name: 'A2L', full: 'Bambu Lab A2L', series: 'A-SERIES', bed: [330, 320], z: 325, exclude: null, nozzleC: 300, bedC: 80, chamberC: 0, nozzles: 1, ams: '4-Slot AMS', camProto: 'TLS :6000', cams: ['Chamber'], svg: 'assets/printer-a1.svg' },
    { id: 'P1P', name: 'P1P', full: 'Bambu Lab P1P', series: 'P-SERIES', bed: [256, 256], z: 250, exclude: [18, 28], nozzleC: 300, bedC: 100, chamberC: 0, nozzles: 1, ams: 'External / Opt. AMS', camProto: 'TLS :6000', cams: ['Chamber'], svg: 'assets/printer-p1s.svg' },
    { id: 'P1S', name: 'P1S', full: 'Bambu Lab P1S', series: 'P-SERIES', bed: [256, 256], z: 250, exclude: [18, 28], nozzleC: 300, bedC: 100, chamberC: 0, nozzles: 1, ams: '4-Slot AMS', camProto: 'TLS :6000', cams: ['Chamber'], svg: 'assets/printer-p1s.svg' },
    { id: 'P2S', name: 'P2S', full: 'Bambu Lab P2S', series: 'P-SERIES', bed: [256, 256], z: 256, exclude: null, nozzleC: 300, bedC: 110, chamberC: 0, nozzles: 1, ams: '4-Slot AMS', camProto: 'RTSPS :322', cams: ['Chamber', 'Nozzle'], svg: 'assets/printer-p1s.svg' },
    { id: 'P3C', name: 'P3C', full: 'Bambu Lab P3C', series: 'P-SERIES', bed: [256, 256], z: 260, exclude: null, nozzleC: 300, bedC: 110, chamberC: 0, nozzles: 7, ams: '7-Slot AMS 3P', camProto: 'RTSPS :322', cams: ['Chamber', 'Nozzle'], svg: 'assets/printer-p3c.svg' },
    { id: 'X1', name: 'X1', full: 'Bambu Lab X1', series: 'X-SERIES', bed: [256, 256], z: 250, exclude: [18, 28], nozzleC: 300, bedC: 120, chamberC: 0, nozzles: 1, ams: '4-Slot AMS', camProto: 'RTSPS :322', cams: ['Chamber'], svg: 'assets/printer-x1c.svg' },
    { id: 'X1C', name: 'X1C', full: 'Bambu Lab X1 Carbon', series: 'X-SERIES', bed: [256, 256], z: 250, exclude: [18, 28], nozzleC: 300, bedC: 120, chamberC: 0, nozzles: 1, ams: '4-Slot AMS', camProto: 'RTSPS :322', cams: ['Chamber'], svg: 'assets/printer-x1c.svg' },
    { id: 'X1E', name: 'X1E', full: 'Bambu Lab X1E', series: 'X-SERIES', bed: [256, 256], z: 250, exclude: [18, 28], nozzleC: 320, bedC: 120, chamberC: 60, nozzles: 1, ams: '4-Slot AMS', camProto: 'RTSPS :322', cams: ['Chamber'], svg: 'assets/printer-x1c.svg' },
    { id: 'X2D', name: 'X2D', full: 'Bambu Lab X2D', series: 'X-SERIES', bed: [256, 256], z: 261, exclude: null, nozzleC: 300, bedC: 120, chamberC: 65, nozzles: 2, ams: '4-Slot AMS', camProto: 'RTSPS :322', cams: ['Chamber', 'Nozzle'], svg: 'assets/printer-x1c.svg' },
    { id: 'H2S', name: 'H2S', full: 'Bambu Lab H2S', series: 'H-SERIES', bed: [340, 320], z: 340, exclude: null, nozzleC: 350, bedC: 120, chamberC: 65, nozzles: 1, ams: '4-Slot AMS', camProto: 'RTSPS :322', cams: ['Chamber', 'Nozzle'], svg: 'assets/printer-h2d.svg' },
    { id: 'H2D', name: 'H2D', full: 'Bambu Lab H2D', series: 'H-SERIES', bed: [350, 320], z: 325, exclude: null, nozzleC: 350, bedC: 120, chamberC: 65, nozzles: 2, ams: '4-Slot AMS', camProto: 'RTSPS :322', cams: ['Chamber', 'Nozzle', 'BirdsEye'], svg: 'assets/printer-h2d.svg' },
    { id: 'H2D_PRO', name: 'H2D Pro', full: 'Bambu Lab H2D Pro', series: 'H-SERIES', bed: [350, 320], z: 325, exclude: null, nozzleC: 350, bedC: 120, chamberC: 65, nozzles: 2, ams: '4-Slot AMS', camProto: 'RTSPS :322', cams: ['Chamber', 'Nozzle', 'BirdsEye'], svg: 'assets/printer-h2d.svg' },
    { id: 'H2C', name: 'H2C', full: 'Bambu Lab H2C', series: 'H-SERIES', bed: [330, 320], z: 325, exclude: null, nozzleC: 350, bedC: 120, chamberC: 65, nozzles: 2, ams: '4-Slot AMS', camProto: 'RTSPS :322', cams: ['Chamber', 'Nozzle', 'BirdsEye'], svg: 'assets/printer-h2d.svg' },
    { id: 'H3C', name: 'H3C', full: 'Bambu Lab H3C', series: 'H-SERIES', bed: [330, 320], z: 325, exclude: null, nozzleC: 350, bedC: 120, chamberC: 65, nozzles: 9, ams: '9-Slot AMS 3H', camProto: 'RTSPS :322', cams: ['Chamber', 'Nozzle', 'BirdsEye'], svg: 'assets/printer-h3c.svg' },
  ];

  const MAX_AREA = 350 * 320; // 112,000 mm^2
  const MAX_Z = 340;          // H2S
  const MAX_NOZZLE = 350;     // H-series
  const MAX_BED = 120;        // X / H series
  const BP_SCALE = 0.76;      // px per mm
  const BP_ORIGIN_X = 42;
  const BP_ORIGIN_Y_BOTTOM = 274;

  function initFleetScoreboard() {
    const rowsEl = document.getElementById('fleet-rows');
    const svgImg = document.getElementById('fleet-svg');
    const nameEl = document.getElementById('fleet-model-name');
    const seriesEl = document.getElementById('fleet-series-tag');
    const badgesEl = document.getElementById('fleet-badges');
    const bpPlate = document.getElementById('bp-plate');
    const bpTab = document.getElementById('bp-tab');
    const bpExcludeGroup = document.getElementById('bp-exclude-group');
    const bpClearGroup = document.getElementById('bp-clear-group');
    const bpAreaLabel = document.getElementById('bp-area-label');
    const bpDimX = document.getElementById('bp-dim-x');
    const bpDimY = document.getElementById('bp-dim-y');
    const bpDimZ = document.getElementById('bp-dim-z');
    if (!rowsEl || !bpPlate) return;

    const barAreaVal = document.getElementById('bar-area-val');
    const barAreaFill = document.getElementById('bar-area-fill');
    const barZVal = document.getElementById('bar-z-val');
    const barZFill = document.getElementById('bar-z-fill');
    const barNozzleVal = document.getElementById('bar-nozzle-val');
    const barNozzleFill = document.getElementById('bar-nozzle-fill');
    const barBedVal = document.getElementById('bar-bed-val');
    const barBedFill = document.getElementById('bar-bed-fill');

    const rowButtons = [];

    PRINTERS.forEach((p, idx) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'fleet-row';
      btn.setAttribute('role', 'option');
      btn.dataset.printerId = p.id;

      const nozTag = p.nozzles > 1 ? `<span class="noz-pill">${p.nozzles}×</span>` : '';
      const keepoutHtml = p.exclude
        ? `<span class="keepout-chip">${p.exclude[0]}×${p.exclude[1]}</span>`
        : `<span class="keepout-none">—</span>`;
      const camShort = p.camProto.startsWith('RTSPS') ? 'RTSPS' : 'TLS';

      btn.innerHTML = `
        <span class="fleet-row-name">${p.name}${nozTag}</span>
        <span class="fleet-cell-mono">${p.bed[0]}×${p.bed[1]}×${p.z}</span>
        <span class="fleet-cell-mono">${p.nozzleC}° / ${p.bedC}°</span>
        ${keepoutHtml}
        <span class="fleet-cell-mono fleet-col-cam">${camShort}</span>
      `;

      btn.addEventListener('click', () => selectPrinter(idx));
      btn.addEventListener('keydown', (e) => {
        if (e.key === 'ArrowDown') {
          e.preventDefault();
          const next = (idx + 1) % PRINTERS.length;
          rowButtons[next].focus();
          selectPrinter(next);
        } else if (e.key === 'ArrowUp') {
          e.preventDefault();
          const prev = (idx - 1 + PRINTERS.length) % PRINTERS.length;
          rowButtons[prev].focus();
          selectPrinter(prev);
        }
      });

      rowsEl.appendChild(btn);
      rowButtons.push(btn);
    });

    function selectPrinter(idx) {
      const p = PRINTERS[idx];
      if (!p) return;

      rowButtons.forEach((btn, i) => {
        const selected = i === idx;
        btn.classList.toggle('is-selected', selected);
        btn.setAttribute('aria-selected', selected ? 'true' : 'false');
      });

      if (svgImg) {
        svgImg.src = p.svg;
        svgImg.alt = `${p.full} hardware silhouette`;
      }
      if (nameEl) nameEl.textContent = p.full;
      if (seriesEl) seriesEl.textContent = p.series;

      if (badgesEl) {
        const toolheadLabel = p.nozzles === 1
          ? `1 Nozzle · ${p.ams}`
          : p.nozzles === 2
            ? `Dual Nozzle · ${p.ams}`
            : `${p.nozzles}-Nozzle Rack · ${p.ams}`;
        const chamberBadge = p.chamberC > 0
          ? `<span class="spec-badge spec-badge-amber">Chamber ${p.chamberC}°C Active</span>`
          : `<span class="spec-badge">Passive Chamber</span>`;
        const camBadge = `<span class="spec-badge spec-badge-emerald">${p.camProto} · ${p.cams.length} ${p.cams.length === 1 ? 'Cam' : 'Cams'}</span>`;
        badgesEl.innerHTML = `${chamberBadge}<span class="spec-badge">${toolheadLabel}</span>${camBadge}`;
      }

      // Morph SVG build plate
      const wPx = p.bed[0] * BP_SCALE;
      const hPx = p.bed[1] * BP_SCALE;
      const yTop = BP_ORIGIN_Y_BOTTOM - hPx;
      bpPlate.setAttribute('x', String(BP_ORIGIN_X));
      bpPlate.setAttribute('y', yTop.toFixed(1));
      bpPlate.setAttribute('width', wPx.toFixed(1));
      bpPlate.setAttribute('height', hPx.toFixed(1));

      if (bpTab) {
        const tabW = Math.min(60, wPx * 0.28);
        bpTab.setAttribute('x', (BP_ORIGIN_X + (wPx - tabW) / 2).toFixed(1));
        bpTab.setAttribute('width', tabW.toFixed(1));
      }

      const hasExclude = Boolean(p.exclude);
      if (bpExcludeGroup) bpExcludeGroup.classList.toggle('is-hidden', !hasExclude);
      if (bpClearGroup) bpClearGroup.classList.toggle('is-hidden', hasExclude);

      const area = p.bed[0] * p.bed[1];
      if (bpAreaLabel) bpAreaLabel.textContent = `${area.toLocaleString('en-US')} mm²`;
      if (bpDimX) {
        bpDimX.setAttribute('x', (BP_ORIGIN_X + wPx / 2).toFixed(1));
        bpDimX.setAttribute('y', Math.max(18, yTop - 9).toFixed(1));
        bpDimX.textContent = `X · ${p.bed[0]} mm`;
      }
      if (bpDimY) {
        bpDimY.setAttribute('x', (BP_ORIGIN_X + wPx + 10).toFixed(1));
        bpDimY.setAttribute('y', (yTop + hPx / 2 - 4).toFixed(1));
        bpDimY.textContent = `Y · ${p.bed[1]} mm`;
      }
      if (bpDimZ) {
        bpDimZ.setAttribute('x', (BP_ORIGIN_X + wPx + 10).toFixed(1));
        bpDimZ.setAttribute('y', (yTop + hPx / 2 + 14).toFixed(1));
        bpDimZ.textContent = `Z · ${p.z} mm`;
      }

      if (barAreaVal && barAreaFill) {
        barAreaVal.textContent = `${area.toLocaleString('en-US')} mm²`;
        barAreaFill.style.width = `${((area / MAX_AREA) * 100).toFixed(1)}%`;
      }
      if (barZVal && barZFill) {
        barZVal.textContent = `${p.z} mm`;
        barZFill.style.width = `${((p.z / MAX_Z) * 100).toFixed(1)}%`;
      }
      if (barNozzleVal && barNozzleFill) {
        barNozzleVal.textContent = `${p.nozzleC} °C`;
        barNozzleFill.style.width = `${((p.nozzleC / MAX_NOZZLE) * 100).toFixed(1)}%`;
      }
      if (barBedVal && barBedFill) {
        barBedVal.textContent = `${p.bedC} °C`;
        barBedFill.style.width = `${((p.bedC / MAX_BED) * 100).toFixed(1)}%`;
      }
    }

    // Default to H2D (index 12)
    selectPrinter(12);
  }

  /* ==================== 4. MCP PAD-MATRIX + AGENT WORKFLOW PALETTE ==================== */

  function initPadMatrix() {
    const bambuildEl = document.getElementById('pad-matrix-bambuild');
    const legacyEl = document.getElementById('pad-matrix-legacy');
    if (!bambuildEl || !legacyEl) return;

    const totalPads = 42; // 1 pad ≈ 1 KB
    // BamBuild MCP: 22.5 KB -> 22 full emerald + 1 half emerald + 19 open
    const fragB = document.createDocumentFragment();
    for (let i = 0; i < totalPads; i += 1) {
      const pad = document.createElement('span');
      if (i < 22) pad.className = 'pad-cell pad-cell-emerald';
      else if (i === 22) pad.className = 'pad-cell pad-cell-emerald-half';
      else pad.className = 'pad-cell';
      fragB.appendChild(pad);
    }
    bambuildEl.appendChild(fragB);

    // Legacy Wrapper: 41.1 KB -> 41 muted ink + 1 open
    const fragL = document.createDocumentFragment();
    for (let i = 0; i < totalPads; i += 1) {
      const pad = document.createElement('span');
      pad.className = i < 41 ? 'pad-cell pad-cell-legacy' : 'pad-cell';
      fragL.appendChild(pad);
    }
    legacyEl.appendChild(fragL);
  }

  const AGENT_TASKS = [
    {
      summary: 'Mate planar faces with bolt-hole keying & swing 1-DOF hinge',
      mcp: `{
  "tool": "workspace_assembly",
  "arguments": {
    "action": "mate_faces",
    "moving_part_id": "lid_shell",
    "target_part_id": "base_frame",
    "moving_face_idx": 2,
    "target_face_idx": 0,
    "align_holes": true
  }
}

// Then inspect clearance at 110 deg:
{
  "tool": "workspace_assembly",
  "arguments": {
    "action": "hinge_rotate",
    "part_id": "lid_shell",
    "hinge_idx": 0,
    "angle_deg": 110
  }
}`,
      cli: `agentctl workspace assembly mate-faces \\
  --moving lid_shell --target base_frame --align-holes

agentctl workspace assembly hinge-rotate \\
  --part lid_shell --angle 110`,
      output: `{
  "ok": true,
  "mated_holes": 2,
  "rms_alignment_mm": 0.012,
  "hinge_axis": [1.0, 0.0, 0.0],
  "angle_deg": 110.0,
  "persisted_to": "working.3mf"
}`,
    },
    {
      summary: 'Retarget active project from P1S (256mm) to A1 mini (180mm) & Auto-Fix',
      mcp: `{
  "tool": "fleet_printer",
  "arguments": {
    "action": "select",
    "printer_id": "a1-mini-desk"
  }
}

{
  "tool": "workspace_plate",
  "arguments": {
    "action": "autofix",
    "plate_id": "P1",
    "repack": true,
    "auto_rotate": true,
    "spacing_mm": 4.0
  }
}`,
      cli: `agentctl fleet printer select a1-mini-desk
agentctl workspace plate autofix --plate P1 --repack --spacing 4`,
      output: `{
  "ok": true,
  "target_model": "A1_MINI",
  "bed_mm": [180.0, 180.0],
  "violations_before": 3,
  "violations_after": 0,
  "repacked_parts": 4
}`,
    },
    {
      summary: 'Background slice Plate 1 & lint for overhangs, air-prints, and keepouts',
      mcp: `{
  "tool": "workspace_plate",
  "arguments": {
    "action": "slice",
    "plate_id": "P1",
    "priority": true
  }
}

{
  "tool": "printer_lint",
  "arguments": {
    "file": "./out/plate1.gcode.3mf",
    "expect_plate": "smooth",
    "keepouts": [[0, 0, 18, 28]]
  }
}`,
      cli: `agentctl workspace plate slice --plate P1 --priority
agentctl lint ./out/plate1.gcode.3mf \\
  --expect-plate smooth --keepout 0,0,18,28`,
      output: `{
  "ok": true,
  "layers": 35,
  "estimate_min": 42,
  "filament_g": 28.4,
  "findings": [],
  "plate_verified": "Smooth PEI Plate"
}`,
    },
    {
      summary: 'Validate dual-nozzle AMS mapping & dry-run a fleet print on H2D',
      mcp: `{
  "tool": "fleet_print",
  "arguments": {
    "action": "context",
    "printer_id": "h2d-lab",
    "plate_id": "P1"
  }
}

{
  "tool": "fleet_print",
  "arguments": {
    "action": "start",
    "printer_id": "h2d-lab",
    "plate_id": "P1",
    "mapping": ["A1", "A4"],
    "bed_leveling": true,
    "dry_run": true
  }
}`,
      cli: `agentctl fleet print context --printer h2d-lab --plate P1
agentctl fleet print start --printer h2d-lab --plate P1 \\
  --mapping A1,A4 --dry-run`,
      output: `{
  "ok": true,
  "dry_run": true,
  "printer": "Bambu Lab H2D",
  "nozzles": ["L: 0.4mm PLA", "R: 0.4mm PETG HF"],
  "ams_match": {"1": "A1", "2": "A4"},
  "blocking_errors": []
}`,
    },
  ];

  function initAgentPalette() {
    const tabsEl = document.getElementById('agent-tabs');
    const summaryEl = document.getElementById('agent-task-summary');
    const mcpEl = document.getElementById('agent-mcp-code');
    const cliEl = document.getElementById('agent-cli-code');
    const outEl = document.getElementById('agent-out-code');
    const copyBtn = document.getElementById('copy-agent-btn');
    if (!tabsEl || !mcpEl || !cliEl || !outEl) return;

    const tabs = Array.from(tabsEl.querySelectorAll('.agent-tab'));
    let activeTask = 0;

    function renderTask(idx) {
      activeTask = idx;
      const task = AGENT_TASKS[idx];
      if (!task) return;
      tabs.forEach((btn, i) => {
        const active = i === idx;
        btn.classList.toggle('is-active', active);
        btn.setAttribute('aria-selected', active ? 'true' : 'false');
      });
      if (summaryEl) summaryEl.textContent = task.summary;
      mcpEl.textContent = task.mcp;
      cliEl.textContent = task.cli;
      outEl.textContent = task.output;
    }

    tabs.forEach((btn, i) => {
      btn.addEventListener('click', () => renderTask(i));
    });

    if (copyBtn) {
      copyBtn.addEventListener('click', () => {
        const task = AGENT_TASKS[activeTask];
        const payload = `# ${task.summary}\n\n# MCP\n${task.mcp}\n\n# CLI\n${task.cli}\n`;
        copyText(payload, copyBtn, 'Copy snippet');
      });
    }

    renderTask(0);
  }

  /* ==================== 5. COPY BUTTONS ==================== */

  function copyText(text, btn, defaultLabel) {
    const markCopied = () => {
      btn.classList.add('is-copied');
      btn.textContent = 'Copied ✓';
      setTimeout(() => {
        btn.classList.remove('is-copied');
        btn.textContent = defaultLabel;
      }, 1700);
    };

    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(markCopied).catch(() => fallbackCopy(text, markCopied));
    } else {
      fallbackCopy(text, markCopied);
    }
  }

  function fallbackCopy(text, cb) {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    try {
      document.execCommand('copy');
      cb();
    } catch (_) {}
    document.body.removeChild(ta);
  }

  function initCopyButtons() {
    document.querySelectorAll('[data-copy-target]').forEach((btn) => {
      const targetId = btn.getAttribute('data-copy-target');
      const defaultLabel = btn.textContent.trim();
      btn.addEventListener('click', () => {
        const target = document.getElementById(targetId);
        if (!target) return;
        copyText(target.textContent.trim(), btn, defaultLabel);
      });
    });
  }

  /* ==================== BOOT ==================== */

  document.addEventListener('DOMContentLoaded', () => {
    initHeroCurtain();
    initViewsCurtain();
    initFleetScoreboard();
    initPadMatrix();
    initAgentPalette();
    initCopyButtons();
  });
})();
