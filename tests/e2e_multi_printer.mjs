#!/usr/bin/env node
// BamBuild Multi-Printer Fleet — Live Playwright E2E Suite (Slice 5)
// Verifies desktop (1440x900) and mobile iPhone (390x844) against a live
// workspace + [Sim] farm (default http://127.0.0.1:8012) with zero console/page
// errors and full state restoration in `finally`.

import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const BASE_URL = (process.env.BASE_URL || 'http://127.0.0.1:8012').replace(/\/+$/, '');
const PLAYWRIGHT_MOD = process.env.PLAYWRIGHT_MODULE || 'playwright';
const SHOT_DIR = process.env.SHOT_DIR || '';
if (SHOT_DIR) fs.mkdirSync(SHOT_DIR, { recursive: true });

const { chromium } = await import(
  PLAYWRIGHT_MOD.startsWith('/') ? pathToFileURL(PLAYWRIGHT_MOD).href : PLAYWRIGHT_MOD
);

function assert(cond, msg) {
  if (!cond) throw new Error(`ASSERTION FAILED: ${msg}`);
}

async function apiGet(p) {
  const r = await fetch(`${BASE_URL}${p}`, { cache: 'no-store' });
  if (!r.ok) throw new Error(`GET ${p} -> HTTP ${r.status}`);
  return r.json();
}

async function apiPost(p, body = {}) {
  const r = await fetch(`${BASE_URL}${p}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (!r.ok) {
    const txt = await r.text().catch(() => '');
    throw new Error(`POST ${p} -> HTTP ${r.status}: ${txt.slice(0, 200)}`);
  }
  return r.json();
}

async function maybeShot(page, name) {
  if (!SHOT_DIR) return;
  await page.screenshot({ path: path.join(SHOT_DIR, `${name}.png`) });
}

const SIM_IDS = ['sim-a1m', 'sim-x1c', 'sim-h2d', 'sim-p3c', 'sim-h3c'];

// Capture original live state BEFORE touching anything so we restore cleanly.
const initialState = await apiGet('/api/state');
const initialOverview = await apiGet('/api/printers/overview');
const origPrinterId = initialState.selected_printer_id || 'p1s-default';
const origPlateId = initialState.active_plate_id || null;
const initialPlates = Array.isArray(initialState.plates) ? initialState.plates : [];
const overviewPrinters = Array.isArray(initialOverview.printers) ? initialOverview.printers : [];
const printerById = new Map(overviewPrinters.map((p) => [p.id, p]));

for (const sid of SIM_IDS) {
  assert(printerById.has(sid), `Expected live overview to include ${sid}; got ${overviewPrinters.map((p) => p.id).join(', ')}`);
}

// Pick two distinct plates for the Per-Plate Remembered Printer test (if >= 2 exist).
const plateA = initialPlates.find((p) => p.id === origPlateId) || initialPlates[0] || null;
const plateB = initialPlates.find((p) => plateA && p.id !== plateA.id) || null;
const origPlateAPrinter = plateA?.printer_id || null;
const origPlateBPrinter = plateB?.printer_id || null;

const browser = await chromium.launch({
  headless: true,
  args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-webgl'],
});

const consoleErrors = [];
const pageErrors = [];
const results = {};

async function openLeftMenu(page, isMobile) {
  if (isMobile) {
    const isOpen = await page.evaluate(() => document.getElementById('left-panel')?.classList.contains('mob-open'));
    if (!isOpen) {
      await page.click('#btn-mob-left');
      await page.waitForSelector('#left-panel.mob-open', { timeout: 5000 });
    }
  } else {
    await page.waitForSelector('#left-panel', { state: 'visible', timeout: 5000 });
  }
  await page.waitForSelector('#sb-printers-list #btn-sb-printer-picker', { timeout: 8000 });
}

async function closeLeftMenuIfMobile(page, isMobile) {
  if (!isMobile) return;
  const isOpen = await page.evaluate(() => document.getElementById('left-panel')?.classList.contains('mob-open'));
  if (isOpen) {
    await page.click('#btn-mob-left');
    await page.waitForFunction(() => !document.getElementById('left-panel')?.classList.contains('mob-open'), { timeout: 4000 });
  }
}

async function cancelActiveSlice() {
  try { await apiPost('/api/slice/cancel', {}); } catch (_) {}
}

async function selectPrinterViaHamburger(page, isMobile, printerId) {
  await openLeftMenu(page, isMobile);
  const ovWait = page.waitForResponse(
    (r) => r.url().includes('/api/printers/overview') && r.status() === 200,
    { timeout: 6000 }
  ).catch(() => null);
  await page.click('#btn-sb-printer-picker');
  await page.waitForSelector('#print-drawer.open:not(.hidden) .pd-pr-card', { timeout: 10000 });
  await ovWait;
  await page.click(`.pd-pr-card[data-pr-card="${printerId}"]`);
  await page.waitForSelector('#print-drawer.hidden', { state: 'attached', timeout: 15000 });
  await page.waitForFunction(
    async (expectedId) => {
      const r = await fetch('/api/state', { cache: 'no-store' });
      const st = await r.json();
      return st.selected_printer_id === expectedId;
    },
    printerId,
    { timeout: 10000 }
  );
}

async function runViewportSuite({ label, viewport, isMobile, hasTouch }) {
  const ctx = await browser.newContext({
    viewport,
    deviceScaleFactor: 2,
    isMobile,
    hasTouch,
  });
  const page = await ctx.newPage();
  page.on('console', (msg) => {
    if (msg.type() === 'error') consoleErrors.push(`[${label}] ${msg.text()}`);
  });
  page.on('pageerror', (err) => pageErrors.push(`[${label}] ${err.message}`));

  const checks = [];
  try {
    await page.goto(BASE_URL, { waitUntil: 'networkidle' });
    await page.waitForSelector('#loading-overlay', { state: 'hidden', timeout: 20000 });
    await page.waitForSelector('#btn-top-print:not(.hidden):not([disabled])', { timeout: 25000 });

    // 1. Hamburger Printer Picker + Shared Printers Modal (Select Mode)
    await openLeftMenu(page, isMobile);
    assert(
      (await page.locator('#sb-printers-list #btn-sb-printer-picker').count()) === 1,
      `[${label}] Expected #btn-sb-printer-picker in #sb-printers-list`
    );
    assert(
      (await page.locator('#sb-printers-list #btn-sb-printer-dash').count()) === 1,
      `[${label}] Expected 1-tap #btn-sb-printer-dash in #sb-printers-list`
    );

    await page.click('#btn-sb-printer-picker');
    await page.waitForSelector('#print-drawer:not(.hidden) .pd-pr-card', { timeout: 8000 });
    const headText = (await page.locator('#print-drawer .pd-head').textContent()) || '';
    assert(headText.includes('Select Printer'), `[${label}] Expected Select Printer modal header, got: ${headText}`);
    for (const sid of SIM_IDS) {
      const card = page.locator(`.pd-pr-card[data-pr-card="${sid}"]`);
      assert((await card.count()) === 1, `[${label}] Missing printer card for ${sid}`);
      assert(
        (await card.locator(`.pd-dash-btn[data-open-dash="${sid}"]`).count()) === 1,
        `[${label}] Missing Dashboard button on ${sid} card`
      );
    }
    await maybeShot(page, `${label}_01_printers_modal`);
    checks.push('hamburger_picker_and_modal');

    // 2. A1 mini (sim-a1m): select via UI -> verify /api/state bed/Z/exclude/family & preheat chips <= 80°C
    await page.click('.pd-pr-card[data-pr-card="sim-a1m"]');
    await page.waitForSelector('#print-drawer.hidden', { state: 'attached', timeout: 8000 });
    await page.waitForFunction(
      async () => (await (await fetch('/api/state', { cache: 'no-store' })).json()).selected_printer_id === 'sim-a1m',
      { timeout: 10000 }
    );
    const stA1m = await apiGet('/api/state');
    assert(
      Array.isArray(stA1m.bed_mm) && stA1m.bed_mm[0] === 180 && stA1m.bed_mm[1] === 180,
      `[${label}] Expected sim-a1m bed_mm=[180,180], got ${JSON.stringify(stA1m.bed_mm)}`
    );
    assert(stA1m.max_z_mm === 180, `[${label}] Expected sim-a1m max_z_mm=180, got ${stA1m.max_z_mm}`);
    assert(
      Array.isArray(stA1m.exclude_mm) && stA1m.exclude_mm.length === 4 && stA1m.exclude_mm.every((v) => Number(v) === 0),
      `[${label}] Expected sim-a1m exclude_mm=[0,0,0,0], got ${JSON.stringify(stA1m.exclude_mm)}`
    );
    assert(stA1m.plate_family === 'a1_mini', `[${label}] Expected sim-a1m plate_family="a1_mini", got ${stA1m.plate_family}`);

    await closeLeftMenuIfMobile(page, isMobile);
    await page.waitForSelector('#btn-top-print:not(.hidden):not([disabled])', { timeout: 20000 });
    await page.click('#btn-top-print');
    await page.waitForSelector('#print-drawer:not(.hidden) #pd-opt-preheat', { timeout: 10000 });
    await page.click('#pd-opt-preheat');
    await page.waitForSelector('.pd-chk-pop.heat .pg-chip[data-htemp]', { timeout: 5000 });
    const a1mTemps = await page.locator('.pd-chk-pop.heat .pg-chip[data-htemp]').evaluateAll((els) =>
      els.map((el) => Number(el.dataset.htemp))
    );
    assert(a1mTemps.length > 0, `[${label}] Expected A1 mini bed preheat chips`);
    assert(
      a1mTemps.every((t) => Number.isFinite(t) && t <= 80),
      `[${label}] Expected all A1 mini bed preheat chips <= 80°C, got ${JSON.stringify(a1mTemps)}`
    );
    await maybeShot(page, `${label}_02_a1m_preheat`);
    await page.click('#pd-close');
    await page.waitForSelector('#print-drawer.hidden', { state: 'attached', timeout: 5000 });
    await cancelActiveSlice();
    checks.push('a1m_spec_and_preheat_clamp');

    // 3. H2D (sim-h2d): select -> Dashboard 2x2 thermals, Nozzle R & Chamber target popovers & live set/reset,
    //    multi-cam non-overlap & fullscreen angle pills, Dashboard header switcher
    await selectPrinterViaHamburger(page, isMobile, 'sim-h2d');
    await openLeftMenu(page, isMobile);
    await page.click('#btn-sb-printer-dash');
    await page.waitForSelector('#printer-dashboard.open:not(.hidden) .db-temp-grid[data-count="4"]', { timeout: 10000 });

    // Verify 4 temperature tiles in 2x2 grid (Nozzle L, Nozzle R, Bed, Chamber)
    const tempGridInfo = await page.evaluate(() => {
      const grid = document.querySelector('#printer-dashboard .db-temp-grid[data-count="4"]');
      const tiles = [...grid.querySelectorAll('.db-temp-tile')];
      const labels = tiles.map((t) => t.querySelector('.db-temp-lbl')?.textContent?.trim() || '');
      const rects = tiles.map((t) => t.getBoundingClientRect());
      const distinctRows = new Set(rects.map((r) => Math.round(r.top / 10))).size;
      const distinctCols = new Set(rects.map((r) => Math.round(r.left / 10))).size;
      const nozzleR = grid.querySelector('[data-temp-edit="nozzle_right"]');
      const chamber = grid.querySelector('[data-temp-edit="chamber"]');
      return {
        count: tiles.length,
        labels,
        distinctRows,
        distinctCols,
        nozzleRInteractive: Boolean(nozzleR && nozzleR.tagName === 'BUTTON' && !nozzleR.classList.contains('static')),
        chamberInteractive: Boolean(chamber && chamber.tagName === 'BUTTON' && !chamber.classList.contains('static')),
      };
    });
    assert(tempGridInfo.count === 4, `[${label}] Expected 4 H2D temp tiles, got ${tempGridInfo.count}`);
    assert(
      JSON.stringify(tempGridInfo.labels) === JSON.stringify(['Nozzle L', 'Nozzle R', 'Bed', 'Chamber']),
      `[${label}] Unexpected H2D temp labels: ${JSON.stringify(tempGridInfo.labels)}`
    );
    assert(
      tempGridInfo.distinctRows === 2 && tempGridInfo.distinctCols === 2,
      `[${label}] Expected 2x2 H2D temp grid, got ${tempGridInfo.distinctRows}x${tempGridInfo.distinctCols}`
    );
    assert(tempGridInfo.nozzleRInteractive, `[${label}] Nozzle R tile must be interactive (not .static)`);
    assert(tempGridInfo.chamberInteractive, `[${label}] Chamber tile must be interactive (not .static)`);

    // Tap Nozzle R -> verify popover opens -> set target to 220°C -> verify on sim-h2d -> reset to 0°C
    await page.click('#printer-dashboard [data-temp-edit="nozzle_right"]');
    await page.waitForSelector('#printer-dashboard .db-temp-editor [data-set-temp^="nozzle_right:"]', { timeout: 4000 });
    await page.click('#printer-dashboard [data-set-temp="nozzle_right:220"]');
    await page.waitForFunction(
      async () => {
        const d = await (await fetch('/api/printers/sim-h2d/dashboard', { cache: 'no-store' })).json();
        return Number(d?.status?.temperatures?.nozzle_right_target) === 220;
      },
      { timeout: 8000 }
    );
    await page.click('#printer-dashboard [data-temp-edit="nozzle_right"]');
    await page.waitForSelector('#printer-dashboard [data-set-temp="nozzle_right:0"]', { timeout: 4000 });
    await page.click('#printer-dashboard [data-set-temp="nozzle_right:0"]');
    await page.waitForFunction(
      async () => {
        const d = await (await fetch('/api/printers/sim-h2d/dashboard', { cache: 'no-store' })).json();
        return Number(d?.status?.temperatures?.nozzle_right_target) === 0;
      },
      { timeout: 8000 }
    );

    // Tap Chamber -> verify popover opens -> set non-zero target -> verify on sim-h2d -> reset to 0°C
    await page.click('#printer-dashboard [data-temp-edit="chamber"]');
    await page.waitForSelector('#printer-dashboard .db-temp-editor [data-set-temp^="chamber:"]', { timeout: 4000 });
    const chamberVal = await page.locator('#printer-dashboard [data-set-temp^="chamber:"]').evaluateAll((btns) => {
      const vals = btns.map((b) => Number(b.dataset.setTemp.split(':')[1])).filter((v) => v > 0);
      return vals[0] || 0;
    });
    assert(chamberVal > 0, `[${label}] Expected at least one non-zero Chamber preset`);
    await page.click(`#printer-dashboard [data-set-temp="chamber:${chamberVal}"]`);
    await page.waitForFunction(
      async (expected) => {
        const d = await (await fetch('/api/printers/sim-h2d/dashboard', { cache: 'no-store' })).json();
        return Number(d?.status?.temperatures?.chamber_target) === expected;
      },
      chamberVal,
      { timeout: 8000 }
    );
    await page.click('#printer-dashboard [data-temp-edit="chamber"]');
    await page.waitForSelector('#printer-dashboard [data-set-temp="chamber:0"]', { timeout: 4000 });
    await page.click('#printer-dashboard [data-set-temp="chamber:0"]');
    await page.waitForFunction(
      async () => {
        const d = await (await fetch('/api/printers/sim-h2d/dashboard', { cache: 'no-store' })).json();
        return Number(d?.status?.temperatures?.chamber_target) === 0;
      },
      { timeout: 8000 }
    );

    // Verify multi-camera angle pills (liveview/nozzle/birdseye) do NOT overlap .db-cam-fs-btn
    await page.waitForSelector('#printer-dashboard .db-cam-angles [data-cam-angle="liveview"]', { timeout: 5000 });
    const camOverlapInfo = await page.evaluate(() => {
      const angles = document.querySelector('#printer-dashboard .db-cam-angles');
      const fsBtn = document.querySelector('#printer-dashboard .db-cam-fs-btn');
      const pills = [...(angles?.querySelectorAll('[data-cam-angle]') || [])].map((b) => b.dataset.camAngle);
      const ar = angles?.getBoundingClientRect();
      const fr = fsBtn?.getBoundingClientRect();
      return {
        pills,
        hasFsBtn: Boolean(fsBtn),
        anglesRight: ar ? ar.right : null,
        fsLeft: fr ? fr.left : null,
        overlap: Boolean(ar && fr && ar.right > fr.left + 1 && ar.bottom > fr.top && ar.top < fr.bottom),
      };
    });
    assert(
      ['liveview', 'nozzle', 'birdseye'].every((id) => camOverlapInfo.pills.includes(id)),
      `[${label}] Expected liveview/nozzle/birdseye camera pills, got ${JSON.stringify(camOverlapInfo.pills)}`
    );
    assert(camOverlapInfo.hasFsBtn, `[${label}] Expected .db-cam-fs-btn on H2D dashboard`);
    assert(
      !camOverlapInfo.overlap,
      `[${label}] Camera angle pills overlap .db-cam-fs-btn: ${JSON.stringify(camOverlapInfo)}`
    );
    await maybeShot(page, `${label}_03_h2d_dashboard`);

    // Fullscreen camera overlay shows angle pills
    await page.click('#printer-dashboard .db-cam-fs-btn');
    await page.waitForSelector('#db-cam-fs-overlay .db-cam-fs-angles [data-cam-angle]', { timeout: 5000 });
    const fsAngles = await page.locator('#db-cam-fs-overlay .db-cam-fs-angles [data-cam-angle]').evaluateAll((els) =>
      els.map((el) => el.dataset.camAngle)
    );
    assert(
      ['liveview', 'nozzle', 'birdseye'].every((id) => fsAngles.includes(id)),
      `[${label}] Expected fullscreen angle pills liveview/nozzle/birdseye, got ${JSON.stringify(fsAngles)}`
    );
    await page.click('#db-cam-fs-overlay .db-cam-fs-angles [data-cam-angle="nozzle"]');
    await page.waitForSelector('#db-cam-fs-overlay .db-cam-fs-angles [data-cam-angle="nozzle"].active', { timeout: 4000 });
    await maybeShot(page, `${label}_04_h2d_cam_fs`);
    await page.click('#db-cam-fs-overlay [data-act="exit-cam-fullscreen"]');
    await page.waitForSelector('#db-cam-fs-overlay', { state: 'detached', timeout: 5000 });

    // Dashboard header ▾ opens printer switcher in dashboard mode
    await page.click('#printer-dashboard [data-act="switch-printer"]');
    await page.waitForSelector('#print-drawer:not(.hidden) .pd-pr-card', { timeout: 8000 });
    const dashSwitchHead = (await page.locator('#print-drawer .pd-head h3').textContent()) || '';
    assert(dashSwitchHead.trim() === 'Printers', `[${label}] Expected dashboard-mode header "Printers", got: ${dashSwitchHead}`);
    assert(
      (await page.locator('#print-drawer [data-open-dash]').count()) === 0,
      `[${label}] Dashboard-mode printer list should not render secondary [data-open-dash] buttons`
    );
    await page.click('#pr-close');
    await page.waitForSelector('#print-drawer.hidden', { state: 'attached', timeout: 5000 });
    checks.push('h2d_thermals_cameras_and_switcher');

    // 4. H3C (9-slot) & P3C (7-slot): Print Drawer scrollable .pd-ams-dd + unit headers, Dashboard AMS groups no overflow
    for (const multiId of ['sim-h3c', 'sim-p3c']) {
      await selectPrinterViaHamburger(page, isMobile, multiId);
      await closeLeftMenuIfMobile(page, isMobile);

      // Print Drawer AMS dropdown
      await page.waitForSelector('#btn-top-print:not(.hidden):not([disabled])', { timeout: 20000 });
      await page.click('#btn-top-print');
      await page.waitForSelector('#print-drawer:not(.hidden) [data-ams-toggle]', { timeout: 10000 });
      await page.locator('#print-drawer [data-ams-toggle]').first().click();
      await page.waitForSelector('#print-drawer .pd-ams-dd', { timeout: 5000 });
      await page.waitForTimeout(250); // allow accordion open transition to settle
      const ddMetrics = await page.evaluate(() => {
        const dd = document.querySelector('#print-drawer .pd-ams-dd');
        const cs = getComputedStyle(dd);
        const r = dd.getBoundingClientRect();
        const units = [...dd.querySelectorAll('.pd-dd-unit')].map((u) => u.textContent.trim());
        return {
          overflowY: cs.overflowY,
          maxHeight: cs.maxHeight,
          top: r.top,
          bottom: r.bottom,
          height: r.height,
          vh: window.innerHeight,
          units,
          itemCount: dd.querySelectorAll('.pd-dd-item').length,
        };
      });
      assert(
        ddMetrics.overflowY === 'auto' || ddMetrics.overflowY === 'scroll',
        `[${label}/${multiId}] Expected scrollable .pd-ams-dd, got overflowY=${ddMetrics.overflowY}`
      );
      assert(
        ddMetrics.maxHeight && ddMetrics.maxHeight !== 'none' && ddMetrics.height <= 420,
        `[${label}/${multiId}] Expected bounded max-height on .pd-ams-dd, got ${JSON.stringify(ddMetrics)}`
      );
      assert(
        ddMetrics.top >= -2 && ddMetrics.bottom <= ddMetrics.vh + 2,
        `[${label}/${multiId}] .pd-ams-dd overflowed viewport: ${JSON.stringify(ddMetrics)}`
      );
      assert(
        ddMetrics.units.length >= 2,
        `[${label}/${multiId}] Expected >=2 AMS unit headers in .pd-ams-dd, got ${JSON.stringify(ddMetrics.units)}`
      );
      await maybeShot(page, `${label}_05_${multiId}_ams_dd`);
      await page.click('#pd-close');
      await page.waitForSelector('#print-drawer.hidden', { state: 'attached', timeout: 5000 });
      await cancelActiveSlice();

      // Dashboard AMS groups render cleanly without horizontal overflow
      await openLeftMenu(page, isMobile);
      await page.click('#btn-sb-printer-dash');
      await page.waitForSelector('#printer-dashboard.open:not(.hidden) .db-ams-groups .db-ams-unit-hdr', { timeout: 10000 });
      await page.waitForTimeout(260);
      const amsDashMetrics = await page.evaluate(() => {
        const root = document.getElementById('printer-dashboard');
        const groups = root.querySelector('.db-ams-groups');
        const unitHdrs = [...root.querySelectorAll('.db-ams-unit-hdr')].map((u) => u.textContent.trim());
        const trays = [...root.querySelectorAll('.db-tray')];
        const rootRect = root.getBoundingClientRect();
        const maxRight = trays.reduce((m, t) => Math.max(m, t.getBoundingClientRect().right), 0);
        return {
          unitHdrs,
          trayCount: trays.length,
          groupsOverflowX: groups.scrollWidth > groups.clientWidth + 2,
          rootOverflowX: root.scrollWidth > root.clientWidth + 2,
          traysClippedRight: maxRight > rootRect.right + 2,
        };
      });
      assert(
        amsDashMetrics.unitHdrs.length >= 2,
        `[${label}/${multiId}] Expected >=2 Dashboard AMS unit groups, got ${JSON.stringify(amsDashMetrics.unitHdrs)}`
      );
      assert(
        !amsDashMetrics.groupsOverflowX && !amsDashMetrics.rootOverflowX && !amsDashMetrics.traysClippedRight,
        `[${label}/${multiId}] Dashboard AMS groups overflowed: ${JSON.stringify(amsDashMetrics)}`
      );
      await maybeShot(page, `${label}_06_${multiId}_dash_ams`);
      await page.click('#printer-dashboard [data-act="close"]');
      await page.waitForSelector('#printer-dashboard.hidden', { state: 'attached', timeout: 5000 });
    }
    checks.push('h3c_p3c_ams_dropdown_and_dashboard_groups');

    // 5. Per-Plate Remembered Printer
    if (plateA && plateB) {
      // Assign sim-a1m to Plate A
      await apiPost('/api/plates/select', { plate_id: plateA.id });
      await selectPrinterViaHamburger(page, isMobile, 'sim-a1m');

      // Switch to Plate B and assign sim-h2d to Plate B
      await apiPost('/api/plates/select', { plate_id: plateB.id });
      await page.waitForFunction(
        async (pid) => (await (await fetch('/api/state', { cache: 'no-store' })).json()).active_plate_id === pid,
        plateB.id,
        { timeout: 10000 }
      );
      await selectPrinterViaHamburger(page, isMobile, 'sim-h2d');

      // Switch back to Plate A and verify BOTH state.selected_printer_id === 'sim-a1m'
      // AND the hamburger Printer Picker label immediately switches back to sim-a1m's name!
      await apiPost('/api/plates/select', { plate_id: plateA.id });
      await page.waitForFunction(
        async (pid) => {
          const st = await (await fetch('/api/state', { cache: 'no-store' })).json();
          return st.active_plate_id === pid && st.selected_printer_id === 'sim-a1m';
        },
        plateA.id,
        { timeout: 10000 }
      );
      await openLeftMenu(page, isMobile);
      const expectedA1mName = printerById.get('sim-a1m')?.name || 'A1 mini';
      await page.waitForFunction(
        (expName) => {
          const nm = document.querySelector('#btn-sb-printer-picker .sb-pr-name')?.textContent?.trim() || '';
          return nm === expName;
        },
        expectedA1mName,
        { timeout: 8000 }
      );
      const finalSt = await apiGet('/api/state');
      const pickerName = (await page.locator('#btn-sb-printer-picker .sb-pr-name').textContent())?.trim() || '';
      assert(finalSt.selected_printer_id === 'sim-a1m', `[${label}] Expected state.selected_printer_id === "sim-a1m", got ${finalSt.selected_printer_id}`);
      assert(pickerName === expectedA1mName, `[${label}] Expected picker label "${expectedA1mName}", got "${pickerName}"`);
      checks.push('per_plate_remembered_printer');
    }

    results[label] = { passed: true, checks };
  } finally {
    await ctx.close();
  }
}

try {
  await runViewportSuite({
    label: 'desktop_1440x900',
    viewport: { width: 1440, height: 900 },
    isMobile: false,
    hasTouch: false,
  });
  await runViewportSuite({
    label: 'mobile_390x844',
    viewport: { width: 390, height: 844 },
    isMobile: true,
    hasTouch: true,
  });

  assert(consoleErrors.length === 0, `Console errors encountered: ${consoleErrors.join(' | ')}`);
  assert(pageErrors.length === 0, `Page errors encountered: ${pageErrors.join(' | ')}`);
  console.log(JSON.stringify({ ok: true, base_url: BASE_URL, results }));
} finally {
  // Always reset simulator thermal targets and restore original plate/printer state!
  const safePost = async (p, body) => {
    try { await apiPost(p, body); } catch (_) {}
  };
  await safePost('/api/slice/cancel', {});
  await safePost('/api/printers/sim-h2d/control', { action: 'temp_nozzle', target: 0 });
  await safePost('/api/printers/sim-h2d/control', { action: 'temp_nozzle_right', target: 0 });
  await safePost('/api/printers/sim-h2d/control', { action: 'temp_bed', target: 0 });
  await safePost('/api/printers/sim-h2d/control', { action: 'temp_chamber', target: 0 });

  if (plateB) {
    await safePost('/api/plates/select', { plate_id: plateB.id });
    await safePost(`/api/printers/${encodeURIComponent(origPlateBPrinter || origPrinterId)}/select`, { wake: false });
  }
  if (plateA) {
    await safePost('/api/plates/select', { plate_id: plateA.id });
    await safePost(`/api/printers/${encodeURIComponent(origPlateAPrinter || origPrinterId)}/select`, { wake: false });
  }
  if (origPlateId) {
    await safePost('/api/plates/select', { plate_id: origPlateId });
  }
  await safePost(`/api/printers/${encodeURIComponent(origPrinterId)}/select`, { wake: false });
  await browser.close();
}
