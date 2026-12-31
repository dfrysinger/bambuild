#!/usr/bin/env node
// BamBuild — Layer 4: Playwright UI Multi-Model Cloud Sweep
//
// Launches tests/e2e_cloud_multi_model_harness.py (isolated empty printers.json +
// VirtualBambuCloud with 6 distinct model families + loopback mock bsgui + loopback
// TLS JPEG / RTSPS cameras) and drives real headless Chromium clicks across:
//   1. Sidebar / Printer Switcher: all 6 cloud-synced printers, valid loaded <img> avatars, live badges
//   2. Dashboard sweep across A1_MINI, P1S, X1C, P3C, H2D, H3C verifying exact model-specific DOM
//      (open-frame vs enclosed fans, bogus 5°C stripped vs passive vs active chamber heater,
//      dual-nozzle L+R, AMS Lite / 4-slot / multi-AMS+HT / 7-slot R1..R7 / 9-slot R1..R9,
//      and multi-camera switchers)
//   3. Print Drawer model switching (accurate printer selection & bed/capability updates)
//   4. Dynamic hot-add of A2L (N9) via harness control endpoint + live UI cloud sync (no restart)
//
// Strict invariants: 0 console.error, 0 pageerror, 0 HTTP >= 500 responses.

import { spawn } from 'node:child_process';
import fs from 'node:fs';
import { createRequire } from 'node:module';
import os from 'node:os';
import path from 'node:path';
import readline from 'node:readline';
import { pathToFileURL } from 'node:url';

const HOME = os.homedir();
const REPO_ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), '..');
const HARNESS_PATH = path.join(REPO_ROOT, 'tests', 'e2e_cloud_multi_model_harness.py');

const DEFAULT_VENV_PY = path.join(HOME, 'venvs', 'bsgui', 'bin', 'python');
const PYTHON_BIN = process.env.PYTHON_BIN || (fs.existsSync(DEFAULT_VENV_PY) ? DEFAULT_VENV_PY : 'python3');

async function loadPlaywright() {
  if (process.env.PLAYWRIGHT_MODULE) {
    const mod = process.env.PLAYWRIGHT_MODULE;
    return import(mod.startsWith('/') ? pathToFileURL(mod).href : mod);
  }
  const cachedPkg = path.join(HOME, '.cache', 'copilot-skills', 'authenticated-browse', 'package.json');
  if (fs.existsSync(cachedPkg)) {
    const req = createRequire(cachedPkg);
    return req('playwright');
  }
  return import('playwright');
}

const { chromium } = await loadPlaywright();

function assert(cond, msg) {
  if (!cond) throw new Error(`ASSERTION FAILED: ${msg}`);
}

let harnessProc = null;
let browser = null;
let cleanupPromise = null;

async function cleanupResources() {
  if (cleanupPromise) return cleanupPromise;
  cleanupPromise = (async () => {
    if (browser) {
      const b = browser;
      browser = null;
      try { await b.close(); } catch (_) {}
    }
    if (harnessProc) {
      const p = harnessProc;
      harnessProc = null;
      if (p.exitCode === null && !p.killed) {
        try { p.kill('SIGTERM'); } catch (_) {}
        await new Promise((resolve) => {
          const t = setTimeout(() => {
            try { if (p.exitCode === null) p.kill('SIGKILL'); } catch (_) {}
            resolve();
          }, 5000);
          p.once('exit', () => { clearTimeout(t); resolve(); });
        });
      }
    }
  })();
  return cleanupPromise;
}

for (const sig of ['SIGINT', 'SIGTERM']) {
  process.on(sig, () => {
    cleanupResources().finally(() => process.exit(1));
  });
}

async function startHarness() {
  const proc = spawn(PYTHON_BIN, [HARNESS_PATH], {
    cwd: REPO_ROOT,
    stdio: ['ignore', 'pipe', 'pipe'],
    env: { ...process.env, PYTHONUNBUFFERED: '1' },
  });
  harnessProc = proc;

  const stderrLines = [];
  proc.stderr.on('data', (chunk) => {
    const s = chunk.toString('utf8');
    stderrLines.push(s);
    if (process.env.DEBUG_HARNESS) process.stderr.write(s);
  });

  const ready = await new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      reject(new Error(`Harness did not become ready within 45s. stderr:\n${stderrLines.join('')}`));
    }, 45000);

    const rl = readline.createInterface({ input: proc.stdout });
    rl.on('line', (line) => {
      const trimmed = line.trim();
      if (!trimmed.startsWith('{')) return;
      try {
        const obj = JSON.parse(trimmed);
        if (obj.ok && obj.url) {
          clearTimeout(timer);
          rl.close();
          resolve(obj);
        }
      } catch (_) {}
    });
    proc.once('exit', (code) => {
      clearTimeout(timer);
      rl.close();
      reject(new Error(`Harness exited prematurely (code=${code}). stderr:\n${stderrLines.join('')}`));
    });
  });

  return ready;
}

async function apiGet(baseUrl, p) {
  const r = await fetch(`${baseUrl}${p}`, { cache: 'no-store' });
  if (!r.ok) throw new Error(`GET ${p} -> HTTP ${r.status}`);
  return r.json();
}

async function apiPost(baseUrl, p, body = {}) {
  const r = await fetch(`${baseUrl}${p}`, {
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

async function verifyLoadedImages(page, selector, contextLabel) {
  await page.waitForFunction(
    (sel) => {
      const imgs = [...document.querySelectorAll(sel)];
      return imgs.length > 0 && imgs.every((img) => img.complete && img.naturalWidth > 0);
    },
    selector,
    { timeout: 10000 }
  );
  const info = await page.locator(selector).evaluateAll((imgs) =>
    imgs.map((img) => ({
      src: img.getAttribute('src'),
      complete: img.complete,
      naturalWidth: img.naturalWidth,
      naturalHeight: img.naturalHeight,
    }))
  );
  assert(info.length > 0, `[${contextLabel}] Expected at least 1 image matching ${selector}`);
  for (const im of info) {
    assert(
      im.complete && im.naturalWidth > 0,
      `[${contextLabel}] Broken image detected: ${JSON.stringify(im)}`
    );
  }
  return info;
}

async function openPrinterSwitcherFromSidebar(page) {
  await page.waitForSelector('#left-panel', { state: 'visible', timeout: 8000 });
  await page.waitForSelector('#sb-printers-list #btn-sb-printer-picker', { timeout: 10000 });
  const ovWait = page.waitForResponse(
    (r) => r.url().includes('/api/printers/overview') && r.status() === 200,
    { timeout: 8000 }
  ).catch(() => null);
  await page.click('#btn-sb-printer-picker');
  await page.waitForSelector('#print-drawer.open:not(.hidden) .pd-pr-card', { timeout: 10000 });
  await ovWait;
}

async function openDashboardForPrinter(page, printerId, expectedName) {
  const dashOpen = await page.evaluate(() => {
    const el = document.getElementById('printer-dashboard');
    return Boolean(el && el.classList.contains('open') && !el.classList.contains('hidden'));
  });

  if (dashOpen) {
    // Use Dashboard header switcher (real user click!)
    await page.click('#printer-dashboard [data-act="switch-printer"]');
    await page.waitForSelector('#print-drawer.open:not(.hidden) .pd-pr-card', { timeout: 10000 });
    await page.click(`#print-drawer .pd-pr-card[data-pr-card="${printerId}"]`);
  } else {
    // Ensure printer switcher modal is open, then click the Dashboard button on the printer card
    const cardVisible = await page.locator(`#print-drawer.open:not(.hidden) .pd-dash-btn[data-open-dash="${printerId}"]`).count();
    if (!cardVisible) {
      await openPrinterSwitcherFromSidebar(page);
    }
    await page.click(`#print-drawer .pd-dash-btn[data-open-dash="${printerId}"]`);
  }

  await page.waitForSelector('#printer-dashboard.open:not(.hidden) .db-shell', { timeout: 10000 });
  await page.waitForFunction(
    (expName) => {
      const el = document.querySelector('#printer-dashboard .db-head-name');
      const txt = (el?.textContent || '').replace(/▾/g, '').trim();
      const loaded = !document.querySelector('#printer-dashboard .db-skel-card');
      return loaded && txt === expName;
    },
    expectedName,
    { timeout: 12000 }
  );
  // Wait for live telemetry to settle (connected status dot = idle/printing/etc., not off)
  await page.waitForFunction(
    () => {
      const st = document.querySelector('#printer-dashboard [data-db-live="head-state"]')?.textContent?.trim() || '';
      return st && st !== 'Loading…' && st !== 'Offline' && st !== 'Checking…';
    },
    { timeout: 10000 }
  );
}

async function ensureMaintExpanded(page) {
  await page.waitForSelector('#db-maint-card .db-maint-toggle', { timeout: 8000 });
  const isExpanded = await page.getAttribute('#db-maint-card .db-maint-toggle', 'aria-expanded');
  if (isExpanded !== 'true') {
    await page.click('#db-maint-card .db-maint-toggle');
  }
  await page.waitForSelector('#db-maint-card .db-maint-body [data-og-grid="temps"]', { timeout: 8000 });
  await page.waitForSelector('#db-maint-card .db-maint-body .db-fans-list', { timeout: 8000 });
}

async function inspectDashboardModelDom(page) {
  return page.evaluate(() => {
    const root = document.getElementById('printer-dashboard');
    const tempGrid = root.querySelector('[data-og-grid="temps"]');
    const tempTiles = [...(tempGrid?.querySelectorAll('.og-tile') || [])].map((el) => ({
      tag: el.tagName,
      key: el.getAttribute('data-og-key') || null,
      isStatic: el.classList.contains('static'),
      title: el.querySelector('strong span')?.textContent?.trim() || '',
      summary: el.querySelector('[data-db-live]')?.textContent?.trim() || '',
      liveKey: el.querySelector('[data-db-live]')?.getAttribute('data-db-live') || null,
    }));
    const fanSliders = [...root.querySelectorAll('.db-fans-list [data-fan-slider]')].map((el) =>
      el.getAttribute('data-fan-slider')
    );
    const traySlots = [...root.querySelectorAll('[data-db-tray-slot]')].map((el) =>
      el.getAttribute('data-db-tray-slot')
    );
    const unitHeaders = [...root.querySelectorAll('.db-ams-unit-hdr')].map((el) =>
      el.textContent.trim()
    );
    const camAngles = [...root.querySelectorAll('.db-cam-angles [data-cam-angle]')].map((el) =>
      el.getAttribute('data-cam-angle')
    );
    const ribbonText = root.querySelector('.db-temp-ribbon')?.textContent?.trim() || '';
    const headState = root.querySelector('[data-db-live="head-state"]')?.textContent?.trim() || '';
    return {
      headState,
      tempTiles,
      fanSliders,
      traySlots,
      unitHeaders,
      camAngles,
      ribbonText,
    };
  });
}

// ==================== MAIN RUN ====================

const consoleErrors = [];
const pageErrors = [];
const http5xxErrors = [];
const checks = [];

try {
  const ready = await startHarness();
  const BASE_URL = ready.url;
  const CTL_URL = ready.ctl_url;
  const initialPrinters = ready.printers || [];
  assert(
    initialPrinters.length === 6,
    `Expected 6 initial cloud-synced printers from harness, got ${initialPrinters.length}`
  );
  const byModel = new Map(initialPrinters.map((p) => [p.model, p]));
  for (const m of ['A1_MINI', 'P1S', 'X1C', 'P3C', 'H2D', 'H3C']) {
    assert(byModel.has(m), `Missing expected cloud model ${m} in harness printers`);
  }

  browser = await chromium.launch({
    headless: true,
    args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-webgl'],
  });
  const ctx = await browser.newContext({
    viewport: { width: 1280, height: 800 },
    deviceScaleFactor: 2,
  });
  const page = await ctx.newPage();

  page.on('console', (msg) => {
    if (msg.type() === 'error') consoleErrors.push(msg.text());
  });
  page.on('pageerror', (err) => {
    pageErrors.push(err.message || String(err));
  });
  page.on('response', (resp) => {
    if (resp.status() >= 500) {
      http5xxErrors.push(`${resp.status()} ${resp.url()}`);
    }
  });

  // ------------------------------------------------------------------
  // 1. Open app, open Printer Switcher, verify all 6 cloud printers + avatars + live badges
  // ------------------------------------------------------------------
  await page.goto(BASE_URL, { waitUntil: 'networkidle' });
  await page.waitForSelector('#loading-overlay', { state: 'hidden', timeout: 20000 });
  await page.waitForSelector('#btn-top-print:not(.hidden):not([disabled])', { timeout: 20000 });
  await verifyLoadedImages(page, '#btn-sb-printer-picker img', 'sidebar_printer_avatar');

  await openPrinterSwitcherFromSidebar(page);
  await page.waitForFunction(
    () => document.querySelectorAll('#print-drawer .pd-pr-card').length === 6,
    { timeout: 10000 }
  );
  await verifyLoadedImages(page, '#print-drawer .pd-pr-card img.pd-hw-img', 'printer_switcher_6_models');

  const switcherCards = await page.locator('#print-drawer .pd-pr-card').evaluateAll((cards) =>
    cards.map((c) => ({
      id: c.getAttribute('data-pr-card'),
      name: c.querySelector('.pd-pr-name-row strong')?.textContent?.trim() || '',
      status: c.querySelector('.pd-pr-status')?.textContent?.trim() || '',
      sub: c.querySelector('.pd-tray-sub')?.textContent?.trim() || '',
      hasDashBtn: Boolean(c.querySelector('.pd-dash-btn')),
    }))
  );
  assert(switcherCards.length === 6, `Expected 6 switcher cards, got ${switcherCards.length}`);
  for (const pr of initialPrinters) {
    const card = switcherCards.find((c) => c.id === pr.id);
    assert(card, `Switcher missing card for ${pr.model} (${pr.id})`);
    assert(card.sub.includes('Cloud'), `[${pr.model}] Expected Cloud badge in subtitle, got "${card.sub}"`);
    assert(
      card.status === 'Ready',
      `[${pr.model}] Expected live status badge "Ready", got "${card.status}"`
    );
    assert(card.hasDashBtn, `[${pr.model}] Missing Dashboard button on switcher card`);
  }
  checks.push('switcher_all_6_cloud_printers_avatars_and_badges');

  // ------------------------------------------------------------------
  // 2. Dashboard sweep across ALL 6 distinct model families
  // ------------------------------------------------------------------
  const expectedRanges = (prefix, count) =>
    Array.from({ length: count }, (_, i) => `${prefix}${i + 1}`);

  // 2a. A1_MINI: open-frame (no Aux/Chamber fans), bogus 5°C stripped (no Chamber tile), AMS Lite slots
  {
    const pr = byModel.get('A1_MINI');
    await openDashboardForPrinter(page, pr.id, pr.name);
    await verifyLoadedImages(page, '#printer-dashboard img.db-head-avatar', 'dashboard_A1_MINI');
    await ensureMaintExpanded(page);
    const info = await inspectDashboardModelDom(page);

    assert(info.fanSliders.includes('part'), `[A1_MINI] Expected Part Cooling fan slider`);
    assert(
      !info.fanSliders.includes('aux') && !info.fanSliders.includes('chamber'),
      `[A1_MINI] Open-frame printer must NOT render Aux/Chamber fans; got ${JSON.stringify(info.fanSliders)}`
    );
    const chmTile = info.tempTiles.find((t) => t.liveKey === 'temp-opt-chamber' || t.title === 'Chamber');
    assert(!chmTile, `[A1_MINI] Fake 5°C chamber must NOT render Chamber tile; got ${JSON.stringify(info.tempTiles)}`);
    assert(
      !info.ribbonText.includes('Chamber'),
      `[A1_MINI] Fake 5°C chamber must NOT appear in temp ribbon; got "${info.ribbonText}"`
    );
    for (const s of expectedRanges('A', 4)) {
      assert(info.traySlots.includes(s), `[A1_MINI] Missing AMS Lite slot ${s}; got ${JSON.stringify(info.traySlots)}`);
    }
    assert(
      info.unitHeaders.some((h) => /AMS Lite/i.test(h)),
      `[A1_MINI] Expected AMS Lite unit header, got ${JSON.stringify(info.unitHeaders)}`
    );
    checks.push('dashboard_A1_MINI');
  }

  // 2b. P1S: enclosed (Aux + Chamber fans rendered), bogus 5°C stripped (no Chamber tile), 4 AMS trays
  {
    const pr = byModel.get('P1S');
    await openDashboardForPrinter(page, pr.id, pr.name);
    await verifyLoadedImages(page, '#printer-dashboard img.db-head-avatar', 'dashboard_P1S');
    await ensureMaintExpanded(page);
    const info = await inspectDashboardModelDom(page);

    assert(
      ['part', 'aux', 'chamber'].every((k) => info.fanSliders.includes(k)),
      `[P1S] Enclosed printer must render part/aux/chamber fan sliders; got ${JSON.stringify(info.fanSliders)}`
    );
    const chmTile = info.tempTiles.find((t) => t.liveKey === 'temp-opt-chamber' || t.title === 'Chamber');
    assert(!chmTile, `[P1S] Fake 5°C chamber must NOT render Chamber tile; got ${JSON.stringify(info.tempTiles)}`);
    for (const s of expectedRanges('A', 4)) {
      assert(info.traySlots.includes(s), `[P1S] Missing AMS tray ${s}; got ${JSON.stringify(info.traySlots)}`);
    }
    // Verify live loopback TLS JPEG camera renders frames onto canvas
    await page.waitForFunction(
      () => {
        const c = document.querySelector('#printer-dashboard canvas.db-cam-img');
        return Boolean(c && c.classList.contains('loaded') && c.width > 0 && c.height > 0);
      },
      { timeout: 10000 }
    );
    checks.push('dashboard_P1S');
  }

  // 2c. X1C: passive chamber temp (~34°C, static read-only tile with no target/Off control), Aux+Chamber fans
  {
    const pr = byModel.get('X1C');
    await openDashboardForPrinter(page, pr.id, pr.name);
    await verifyLoadedImages(page, '#printer-dashboard img.db-head-avatar', 'dashboard_X1C');
    await ensureMaintExpanded(page);
    const info = await inspectDashboardModelDom(page);

    assert(
      ['part', 'aux', 'chamber'].every((k) => info.fanSliders.includes(k)),
      `[X1C] Expected part/aux/chamber fan sliders; got ${JSON.stringify(info.fanSliders)}`
    );
    const chmTile = info.tempTiles.find((t) => t.liveKey === 'temp-opt-chamber');
    assert(chmTile, `[X1C] Expected passive Chamber temp tile; got ${JSON.stringify(info.tempTiles)}`);
    assert(
      chmTile.isStatic && chmTile.tag === 'DIV' && chmTile.key === null,
      `[X1C] Passive Chamber tile must be read-only (.static DIV without data-og-key); got ${JSON.stringify(chmTile)}`
    );
    assert(
      chmTile.summary.includes('34°C') && !/Off/i.test(chmTile.summary),
      `[X1C] Passive Chamber tile must display ~34°C without target/Off control; got "${chmTile.summary}"`
    );
    for (const s of expectedRanges('A', 4)) {
      assert(info.traySlots.includes(s), `[X1C] Missing AMS tray ${s}; got ${JSON.stringify(info.traySlots)}`);
    }
    checks.push('dashboard_X1C');
  }

  // 2d. P3C: 7-slot rack R1..R7 + 2-camera switcher (liveview + birdseye)
  {
    const pr = byModel.get('P3C');
    await openDashboardForPrinter(page, pr.id, pr.name);
    await verifyLoadedImages(page, '#printer-dashboard img.db-head-avatar', 'dashboard_P3C');
    await ensureMaintExpanded(page);
    const info = await inspectDashboardModelDom(page);

    for (const s of expectedRanges('R', 7)) {
      assert(info.traySlots.includes(s), `[P3C] Missing rack slot ${s}; got ${JSON.stringify(info.traySlots)}`);
    }
    assert(
      JSON.stringify(info.camAngles) === JSON.stringify(['liveview', 'birdseye']),
      `[P3C] Expected camera switcher [liveview, birdseye], got ${JSON.stringify(info.camAngles)}`
    );
    await page.click('#printer-dashboard .db-cam-angles [data-cam-angle="birdseye"]');
    await page.waitForSelector('#printer-dashboard .db-cam-angles [data-cam-angle="birdseye"].active', { timeout: 4000 });
    checks.push('dashboard_P3C');
  }

  // 2e. H2D: Dual-nozzle (L+R), Active Chamber Heater (controllable), multi-AMS + HT1, 3-cam switcher
  {
    const pr = byModel.get('H2D');
    await openDashboardForPrinter(page, pr.id, pr.name);
    await verifyLoadedImages(page, '#printer-dashboard img.db-head-avatar', 'dashboard_H2D');
    await ensureMaintExpanded(page);
    const info = await inspectDashboardModelDom(page);

    const nozL = info.tempTiles.find((t) => t.key === 'nozzle');
    const nozR = info.tempTiles.find((t) => t.key === 'nozzle_right');
    const chmTile = info.tempTiles.find((t) => t.key === 'chamber');
    assert(
      nozL && nozL.title === 'Nozzle L' && nozR && nozR.title === 'Nozzle R',
      `[H2D] Expected dual-nozzle tiles Nozzle L & Nozzle R; got ${JSON.stringify(info.tempTiles)}`
    );
    assert(
      chmTile && chmTile.tag === 'BUTTON' && !chmTile.isStatic,
      `[H2D] Expected interactive Active Chamber Heater button; got ${JSON.stringify(chmTile)}`
    );
    // Click Chamber tile and verify active heater presets appear
    await page.click('#printer-dashboard [data-og-grid="temps"] [data-og-key="chamber"]');
    await page.waitForSelector('#printer-dashboard [data-og-panel="chamber"] [data-set-temp^="chamber:"]', { timeout: 5000 });
    const h2dChmPresets = await page.locator('#printer-dashboard [data-og-panel="chamber"] [data-set-temp^="chamber:"]').evaluateAll(
      (btns) => btns.map((b) => Number(b.dataset.setTemp.split(':')[1]))
    );
    assert(
      h2dChmPresets.includes(0) && h2dChmPresets.some((v) => v >= 45 && v <= 65),
      `[H2D] Expected active Chamber heater presets (Off + 45..65°C), got ${JSON.stringify(h2dChmPresets)}`
    );
    // Live round-trip Active Chamber Heater control over VirtualBambuCloud TLS MQTT
    await page.click('#printer-dashboard [data-og-panel="chamber"] [data-set-temp="chamber:55"]');
    await page.waitForFunction(
      async (pid) => {
        const d = await (await fetch(`/api/printers/${encodeURIComponent(pid)}/dashboard`, { cache: 'no-store' })).json();
        return Number(d?.status?.temperatures?.chamber_target) === 55;
      },
      pr.id,
      { timeout: 8000 }
    );
    await page.click('#printer-dashboard [data-og-panel="chamber"] [data-set-temp="chamber:0"]');
    await page.waitForFunction(
      async (pid) => {
        const d = await (await fetch(`/api/printers/${encodeURIComponent(pid)}/dashboard`, { cache: 'no-store' })).json();
        return Number(d?.status?.temperatures?.chamber_target) === 0;
      },
      pr.id,
      { timeout: 8000 }
    );
    // Live round-trip Right Nozzle control over VirtualBambuCloud TLS MQTT
    await page.click('#printer-dashboard [data-og-grid="temps"] [data-og-key="nozzle_right"]');
    await page.waitForSelector('#printer-dashboard [data-og-panel="nozzle_right"] [data-set-temp="nozzle_right:220"]', { timeout: 5000 });
    await page.click('#printer-dashboard [data-og-panel="nozzle_right"] [data-set-temp="nozzle_right:220"]');
    await page.waitForFunction(
      async (pid) => {
        const d = await (await fetch(`/api/printers/${encodeURIComponent(pid)}/dashboard`, { cache: 'no-store' })).json();
        return Number(d?.status?.temperatures?.nozzle_right_target) === 220;
      },
      pr.id,
      { timeout: 8000 }
    );
    await page.click('#printer-dashboard [data-og-panel="nozzle_right"] [data-set-temp="nozzle_right:0"]');
    await page.waitForFunction(
      async (pid) => {
        const d = await (await fetch(`/api/printers/${encodeURIComponent(pid)}/dashboard`, { cache: 'no-store' })).json();
        return Number(d?.status?.temperatures?.nozzle_right_target) === 0;
      },
      pr.id,
      { timeout: 8000 }
    );

    for (const s of [...expectedRanges('A', 4), ...expectedRanges('B', 4), 'HT1']) {
      assert(info.traySlots.includes(s), `[H2D] Missing AMS/HT slot ${s}; got ${JSON.stringify(info.traySlots)}`);
    }
    assert(
      JSON.stringify(info.camAngles) === JSON.stringify(['liveview', 'nozzle', 'birdseye']),
      `[H2D] Expected 3-camera switcher [liveview, nozzle, birdseye], got ${JSON.stringify(info.camAngles)}`
    );
    // Verify live loopback RTSPS camera renders frames onto canvas, then switch angle to nozzle
    await page.waitForFunction(
      () => {
        const c = document.querySelector('#printer-dashboard canvas.db-cam-img');
        return Boolean(c && c.classList.contains('loaded') && c.width > 0 && c.height > 0);
      },
      { timeout: 12000 }
    );
    await page.click('#printer-dashboard .db-cam-angles [data-cam-angle="nozzle"]');
    await page.waitForSelector('#printer-dashboard .db-cam-angles [data-cam-angle="nozzle"].active', { timeout: 4000 });
    checks.push('dashboard_H2D');
  }

  // 2f. H3C: Dual-nozzle (L+R), 9-slot rack R1..R9, Active Chamber Heater, 3-cam switcher
  {
    const pr = byModel.get('H3C');
    await openDashboardForPrinter(page, pr.id, pr.name);
    await verifyLoadedImages(page, '#printer-dashboard img.db-head-avatar', 'dashboard_H3C');
    await ensureMaintExpanded(page);
    const info = await inspectDashboardModelDom(page);

    const nozL = info.tempTiles.find((t) => t.key === 'nozzle');
    const nozR = info.tempTiles.find((t) => t.key === 'nozzle_right');
    const chmTile = info.tempTiles.find((t) => t.key === 'chamber');
    assert(
      nozL && nozL.title === 'Nozzle L' && nozR && nozR.title === 'Nozzle R',
      `[H3C] Expected dual-nozzle tiles Nozzle L & Nozzle R; got ${JSON.stringify(info.tempTiles)}`
    );
    assert(
      chmTile && chmTile.tag === 'BUTTON' && !chmTile.isStatic,
      `[H3C] Expected interactive Active Chamber Heater button; got ${JSON.stringify(chmTile)}`
    );
    for (const s of expectedRanges('R', 9)) {
      assert(info.traySlots.includes(s), `[H3C] Missing 9-slot rack slot ${s}; got ${JSON.stringify(info.traySlots)}`);
    }
    assert(
      JSON.stringify(info.camAngles) === JSON.stringify(['liveview', 'nozzle', 'birdseye']),
      `[H3C] Expected 3-camera switcher [liveview, nozzle, birdseye], got ${JSON.stringify(info.camAngles)}`
    );
    checks.push('dashboard_H3C');
  }

  // Close Dashboard cleanly before Print Drawer sweep
  await page.click('#printer-dashboard [data-act="close"]');
  await page.waitForSelector('#printer-dashboard.hidden', { state: 'attached', timeout: 6000 });

  // ------------------------------------------------------------------
  // 3. Switch between models inside the Print Drawer
  // ------------------------------------------------------------------
  await page.waitForSelector('#btn-top-print:not(.hidden):not([disabled])', { timeout: 15000 });
  await page.click('#btn-top-print');
  await page.waitForSelector('#print-drawer.open:not(.hidden) #pd-printer-card', { timeout: 12000 });

  for (const targetModel of ['A1_MINI', 'H2D', 'H3C']) {
    const pr = byModel.get(targetModel);
    await page.click('#pd-printer-card');
    await page.waitForSelector(`#print-drawer .pd-pr-card[data-pr-card="${pr.id}"]`, { timeout: 10000 });
    await page.click(`#print-drawer .pd-pr-card[data-pr-card="${pr.id}"]`);
    await page.waitForFunction(
      async ({ expectedId, expectedName }) => {
        const cardName = document.querySelector('#pd-printer-card .pd-hw-meta strong')?.textContent?.trim() || '';
        if (!cardName.startsWith(expectedName)) return false;
        const st = await (await fetch('/api/state', { cache: 'no-store' })).json();
        return st.selected_printer_id === expectedId;
      },
      { expectedId: pr.id, expectedName: pr.name },
      { timeout: 12000 }
    );
    const st = await apiGet(BASE_URL, '/api/state');
    assert(
      st.selected_printer_id === pr.id,
      `[PrintDrawer/${targetModel}] Expected selected_printer_id=${pr.id}, got ${st.selected_printer_id}`
    );
    assert(
      Math.round(st.bed_mm[0]) === Math.round(pr.bed_mm[0]) && Math.round(st.bed_mm[1]) === Math.round(pr.bed_mm[1]),
      `[PrintDrawer/${targetModel}] Expected bed_mm=${JSON.stringify(pr.bed_mm)}, got ${JSON.stringify(st.bed_mm)}`
    );
    if (targetModel === 'A1_MINI') {
      await page.click('#pd-opt-preheat');
      await page.waitForSelector('.pd-chk-pop.heat .pg-chip[data-htemp]', { timeout: 6000 });
      const bedTemps = await page.locator('.pd-chk-pop.heat .pg-chip[data-htemp]').evaluateAll((els) =>
        els.map((e) => Number(e.dataset.htemp))
      );
      const chmCnt = await page.locator('.pd-chk-pop.heat [data-chmtemp]').count();
      assert(bedTemps.length > 0 && bedTemps.every((t) => t <= 80), `[PrintDrawer/A1_MINI] Bed preheat not clamped <=80°C: ${JSON.stringify(bedTemps)}`);
      assert(chmCnt === 0, `[PrintDrawer/A1_MINI] Must NOT show Active Chamber Heater chips, got ${chmCnt}`);
      await page.click('#pd-opt-preheat');
    } else if (targetModel === 'H2D') {
      await page.click('#pd-opt-preheat');
      await page.waitForSelector('.pd-chk-pop.heat [data-chmtemp]', { timeout: 6000 });
      const chmTemps = await page.locator('.pd-chk-pop.heat [data-chmtemp]').evaluateAll((els) =>
        els.map((e) => Number(e.dataset.chmtemp))
      );
      assert(chmTemps.includes(55), `[PrintDrawer/H2D] Expected active chamber preheat presets incl. 55°C, got ${JSON.stringify(chmTemps)}`);
      await page.click('#pd-opt-preheat');
    } else if (targetModel === 'H3C') {
      await page.waitForSelector('#print-drawer [data-ams-toggle]', { timeout: 8000 });
      await page.locator('#print-drawer [data-ams-toggle]').first().click();
      await page.waitForSelector('#print-drawer .pd-ams-dd', { timeout: 6000 });
      const ddText = (await page.locator('#print-drawer .pd-ams-dd').textContent()) || '';
      for (const s of expectedRanges('R', 9)) {
        assert(ddText.includes(s), `[PrintDrawer/H3C] Missing rack slot ${s} in AMS dropdown`);
      }
    }
  }
  await page.click('#pd-close');
  await page.waitForSelector('#print-drawer.hidden', { state: 'attached', timeout: 6000 });
  checks.push('print_drawer_model_switching');

  // ------------------------------------------------------------------
  // 4. Dynamic Hot-Add: bind a 7th cloud printer (A2L / N9) without restarting server
  // ------------------------------------------------------------------
  const hotAddRes = await apiPost(CTL_URL, '/ctl/hot-add', { model: 'A2L', name: 'Cloud A2L' });
  assert(hotAddRes.ok && hotAddRes.model === 'A2L', `Hot-add A2L failed: ${JSON.stringify(hotAddRes)}`);

  await openPrinterSwitcherFromSidebar(page);
  await page.click('#pr-sync-cloud');
  await page.waitForFunction(
    () => {
      const cards = [...document.querySelectorAll('#print-drawer .pd-pr-card')];
      return cards.length === 7 && cards.some((c) => /Cloud A2L/.test(c.textContent || ''));
    },
    { timeout: 12000 }
  );
  await verifyLoadedImages(page, '#print-drawer .pd-pr-card img.pd-hw-img', 'printer_switcher_after_hot_add_A2L');

  // Confirm /api/printers reflects all 7 cloud printers including A2L
  const apiPrinters = await apiGet(BASE_URL, '/api/printers');
  const a2lPr = (apiPrinters.printers || []).find((p) => p.model === 'A2L');
  assert(
    (apiPrinters.printers || []).length === 7 && a2lPr,
    `Expected 7 printers including A2L in /api/printers, got ${JSON.stringify((apiPrinters.printers || []).map((p) => p.model))}`
  );
  assert(
    Math.round(a2lPr.bed_mm[0]) === 330 && Math.round(a2lPr.bed_mm[1]) === 320,
    `Expected A2L bed_mm=[330,320], got ${JSON.stringify(a2lPr.bed_mm)}`
  );

  // Open hot-added A2L Dashboard and confirm open-frame DOM (no Aux/Chamber fans, no Chamber temp tile)
  await openDashboardForPrinter(page, a2lPr.id, a2lPr.name);
  await verifyLoadedImages(page, '#printer-dashboard img.db-head-avatar', 'dashboard_A2L');
  await ensureMaintExpanded(page);
  const a2lInfo = await inspectDashboardModelDom(page);
  assert(
    a2lInfo.fanSliders.includes('part') && !a2lInfo.fanSliders.includes('aux') && !a2lInfo.fanSliders.includes('chamber'),
    `[A2L] Open-frame A2L must NOT render Aux/Chamber fans; got ${JSON.stringify(a2lInfo.fanSliders)}`
  );
  assert(
    !a2lInfo.tempTiles.some((t) => t.liveKey === 'temp-opt-chamber' || t.title === 'Chamber'),
    `[A2L] Open-frame A2L must NOT render Chamber tile; got ${JSON.stringify(a2lInfo.tempTiles)}`
  );
  checks.push('dynamic_hot_add_A2L');

  await ctx.close();

  // Strict zero-error gates
  assert(consoleErrors.length === 0, `Console errors (${consoleErrors.length}): ${consoleErrors.join(' | ')}`);
  assert(pageErrors.length === 0, `Page errors (${pageErrors.length}): ${pageErrors.join(' | ')}`);
  assert(http5xxErrors.length === 0, `HTTP 5xx errors (${http5xxErrors.length}): ${http5xxErrors.join(' | ')}`);

  console.log(JSON.stringify({
    ok: true,
    models_verified: ['A1_MINI', 'P1S', 'X1C', 'P3C', 'H2D', 'H3C', 'A2L'],
    checks,
    console_errors: 0,
    page_errors: 0,
    http_5xx: 0,
  }, null, 2));
} finally {
  await cleanupResources();
}
