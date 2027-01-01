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
//   5. Mobile iPhone (390×844, touch) viewport sweep across all 6 core models on Dashboard + Print Drawer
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
    const raw = process.env.PLAYWRIGHT_MODULE;
    const target = fs.existsSync(raw) && fs.statSync(raw).isDirectory()
      ? path.join(raw, 'index.js')
      : raw;
    if (path.isAbsolute(target) || target.startsWith('.')) {
      try {
        const req = createRequire(import.meta.url);
        const loaded = req(target);
        if (loaded && loaded.chromium) return loaded;
      } catch (_) {}
      const loaded = await import(pathToFileURL(path.resolve(target)).href);
      return loaded?.chromium ? loaded : (loaded?.default || loaded);
    }
    const loaded = await import(target);
    return loaded?.chromium ? loaded : (loaded?.default || loaded);
  }
  const cachedPkg = path.join(HOME, '.cache', 'copilot-skills', 'authenticated-browse', 'package.json');
  if (fs.existsSync(cachedPkg)) {
    const req = createRequire(cachedPkg);
    return req('playwright');
  }
  const loaded = await import('playwright');
  return loaded?.chromium ? loaded : (loaded?.default || loaded);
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
  const isMobMenuVisible = await page.locator('#btn-mob-left').isVisible().catch(() => false);
  const leftOpen = await page.locator('#left-panel').evaluate((el) => {
    const cs = getComputedStyle(el);
    const r = el.getBoundingClientRect();
    return cs.display !== 'none' && cs.visibility !== 'hidden' && r.right > 40 && r.width > 40;
  }).catch(() => false);
  if (isMobMenuVisible && !leftOpen) {
    await page.click('#btn-mob-left');
  }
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

async function inspectMobileViewportLayout(page, containerSelector, mode) {
  return page.evaluate(({ containerSel, m }) => {
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const docScrollW = document.documentElement.scrollWidth;
    const bodyScrollW = document.body ? document.body.scrollWidth : docScrollW;
    const root = document.querySelector(containerSel);
    if (!root) return { vw, vh, docScrollW, bodyScrollW, missingRoot: true };

    const isHorizScrollable = (el) => {
      let cur = el.parentElement;
      while (cur && cur !== root && cur !== document.body) {
        const ox = getComputedStyle(cur).overflowX;
        if (ox === 'auto' || ox === 'scroll') return true;
        cur = cur.parentElement;
      }
      return false;
    };

    const isVisible = (el) => {
      const cs = getComputedStyle(el);
      if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity) === 0) return false;
      const r = el.getBoundingClientRect();
      return r.width > 0.5 && r.height > 0.5;
    };

    const describeEl = (el) => {
      const id = el.id ? `#${el.id}` : '';
      const cls = typeof el.className === 'string' && el.className.trim()
        ? '.' + el.className.trim().split(/\s+/).slice(0, 3).join('.')
        : '';
      const txt = (el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 40);
      return `${el.tagName.toLowerCase()}${id}${cls}("${txt}")`;
    };

    const rRoot = root.getBoundingClientRect();
    const overflowingButtons = [];
    for (const btn of root.querySelectorAll('button, input[type="range"], [role="button"]')) {
      if (!isVisible(btn)) continue;
      if (isHorizScrollable(btn)) continue;
      const r = btn.getBoundingClientRect();
      if (r.left < -2 || r.right > vw + 2) {
        overflowingButtons.push({
          el: describeEl(btn),
          left: Math.round(r.left * 10) / 10,
          right: Math.round(r.right * 10) / 10,
          width: Math.round(r.width * 10) / 10,
        });
      }
    }

    const out = {
      vw,
      vh,
      docScrollW,
      bodyScrollW,
      rootRect: {
        left: Math.round(rRoot.left * 10) / 10,
        right: Math.round(rRoot.right * 10) / 10,
        width: Math.round(rRoot.width * 10) / 10,
      },
      rootScrollW: root.scrollWidth,
      rootClientW: root.clientWidth,
      overflowingButtons,
    };

    if (m === 'dashboard') {
      const shell = root.querySelector('.db-shell');
      const scroll = root.querySelector('.db-scroll');
      const header = root.querySelector('.db-header');
      const headLeft = root.querySelector('.db-head-left');
      const headRight = root.querySelector('.db-head-right');
      const ribbon = root.querySelector('.db-temp-ribbon');
      const ribbonItems = root.querySelector('.db-temp-ribbon-items');
      const ribbonCta = root.querySelector('.db-tr-cta');
      const camAngles = root.querySelector('.db-cam-angles');
      const camFsBtn = root.querySelector('.db-cam-fs-btn');

      const sr = shell ? shell.getBoundingClientRect() : null;
      const hr = header ? header.getBoundingClientRect() : null;
      const hlr = headLeft ? headLeft.getBoundingClientRect() : null;
      const hrr = headRight ? headRight.getBoundingClientRect() : null;
      const rr = ribbon ? ribbon.getBoundingClientRect() : null;
      const rir = ribbonItems ? ribbonItems.getBoundingClientRect() : null;
      const rcr = ribbonCta ? ribbonCta.getBoundingClientRect() : null;

      const trays = [...root.querySelectorAll('.db-tray')].filter(isVisible).map((el) => {
        const r = el.getBoundingClientRect();
        return {
          slot: el.getAttribute('data-db-tray-slot') || '',
          left: Math.round(r.left * 10) / 10,
          right: Math.round(r.right * 10) / 10,
          width: Math.round(r.width * 10) / 10,
          scrollW: el.scrollWidth,
          clientW: el.clientWidth,
        };
      });

      const fanRows = [...root.querySelectorAll('.db-fans-list .db-fan-row')].filter(isVisible).map((el) => {
        const r = el.getBoundingClientRect();
        return {
          label: el.querySelector('.db-fan-lbl')?.textContent?.trim() || '',
          left: Math.round(r.left * 10) / 10,
          right: Math.round(r.right * 10) / 10,
          scrollW: el.scrollWidth,
          clientW: el.clientWidth,
        };
      });

      let camAnglesInfo = null;
      if (camAngles && isVisible(camAngles)) {
        const cr = camAngles.getBoundingClientRect();
        const cs = getComputedStyle(camAngles);
        const fsr = camFsBtn && isVisible(camFsBtn) ? camFsBtn.getBoundingClientRect() : null;
        const pills = [...camAngles.querySelectorAll('[data-cam-angle]')].map((p) => {
          const pr = p.getBoundingClientRect();
          return {
            angle: p.getAttribute('data-cam-angle'),
            left: Math.round(pr.left * 10) / 10,
            right: Math.round(pr.right * 10) / 10,
            height: Math.round(pr.height * 10) / 10,
          };
        });
        camAnglesInfo = {
          left: Math.round(cr.left * 10) / 10,
          right: Math.round(cr.right * 10) / 10,
          height: Math.round(cr.height * 10) / 10,
          overflowX: cs.overflowX,
          scrollW: camAngles.scrollWidth,
          clientW: camAngles.clientWidth,
          fsBtnLeft: fsr ? Math.round(fsr.left * 10) / 10 : null,
          pills,
        };
      }

      out.dashboard = {
        shellRect: sr ? { left: Math.round(sr.left * 10) / 10, right: Math.round(sr.right * 10) / 10, width: Math.round(sr.width * 10) / 10 } : null,
        shellScrollW: shell ? shell.scrollWidth : 0,
        shellClientW: shell ? shell.clientWidth : 0,
        scrollScrollW: scroll ? scroll.scrollWidth : 0,
        scrollClientW: scroll ? scroll.clientWidth : 0,
        header: hr ? {
          height: Math.round(hr.height * 10) / 10,
          right: Math.round(hr.right * 10) / 10,
          leftRightGap: hlr && hrr ? Math.round((hrr.left - hlr.right) * 10) / 10 : null,
          headRightRight: hrr ? Math.round(hrr.right * 10) / 10 : null,
        } : null,
        ribbon: rr ? {
          height: Math.round(rr.height * 10) / 10,
          right: Math.round(rr.right * 10) / 10,
          scrollW: ribbon.scrollWidth,
          clientW: ribbon.clientWidth,
          text: (ribbon.textContent || '').replace(/\s+/g, ' ').trim(),
          itemsRight: rir ? Math.round(rir.right * 10) / 10 : null,
          itemsHeight: rir ? Math.round(rir.height * 10) / 10 : null,
          ctaLeft: rcr ? Math.round(rcr.left * 10) / 10 : null,
          ctaRight: rcr ? Math.round(rcr.right * 10) / 10 : null,
        } : null,
        trays,
        fanRows,
        camAngles: camAnglesInfo,
      };
    }

    return out;
  }, { containerSel: containerSelector, m: mode });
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

  // ------------------------------------------------------------------
  // 5. Mobile iPhone Viewport (390×844, touch) Sweep across all 6 core cloud models
  //    (Dashboard + Print Drawer: zero horizontal overflow, header/temp-ribbon bounds,
  //     AMS/rack cards, multi-cam pills, and fan controls)
  // ------------------------------------------------------------------
  const mobCtx = await browser.newContext({
    viewport: { width: 390, height: 844 },
    deviceScaleFactor: 2,
    isMobile: true,
    hasTouch: true,
  });
  const mobPage = await mobCtx.newPage();
  mobPage.on('console', (msg) => {
    if (msg.type() === 'error') consoleErrors.push(`[mobile] ${msg.text()}`);
  });
  mobPage.on('pageerror', (err) => {
    pageErrors.push(`[mobile] ${err.message || String(err)}`);
  });
  mobPage.on('response', (resp) => {
    if (resp.status() >= 500) {
      http5xxErrors.push(`[mobile] ${resp.status()} ${resp.url()}`);
    }
  });

  await mobPage.goto(BASE_URL, { waitUntil: 'networkidle' });
  await mobPage.waitForSelector('#loading-overlay', { state: 'hidden', timeout: 20000 });
  await mobPage.waitForSelector('#btn-top-print:not(.hidden):not([disabled])', { timeout: 20000 });

  const landingOverflow = await mobPage.evaluate(() => ({
    vw: window.innerWidth,
    docScrollW: document.documentElement.scrollWidth,
  }));
  assert(
    landingOverflow.docScrollW <= landingOverflow.vw + 2,
    `[Mobile/Landing] Horizontal overflow: scrollWidth=${landingOverflow.docScrollW} > innerWidth=${landingOverflow.vw}`
  );

  const MOBILE_MODELS = ['A1_MINI', 'P1S', 'X1C', 'P3C', 'H2D', 'H3C'];
  const mobileMetrics = {};

  // 5a. Mobile Dashboard Sweep across all 6 core models
  for (const modelKey of MOBILE_MODELS) {
    const pr = byModel.get(modelKey);
    await openDashboardForPrinter(mobPage, pr.id, pr.name);
    await ensureMaintExpanded(mobPage);

    const m = await inspectMobileViewportLayout(mobPage, '#printer-dashboard', 'dashboard');
    assert(!m.missingRoot, `[Mobile/Dashboard/${modelKey}] Missing #printer-dashboard`);
    assert(
      m.docScrollW <= m.vw + 2,
      `[Mobile/Dashboard/${modelKey}] Page horizontal overflow: scrollWidth=${m.docScrollW} > innerWidth=${m.vw}`
    );
    const db = m.dashboard;
    assert(
      db.shellRect && db.shellRect.left >= -2 && db.shellRect.right <= m.vw + 2,
      `[Mobile/Dashboard/${modelKey}] .db-shell outside 390px viewport: ${JSON.stringify(db.shellRect)}`
    );
    assert(
      db.shellScrollW <= db.shellClientW + 2,
      `[Mobile/Dashboard/${modelKey}] .db-shell horizontal overflow: scrollW=${db.shellScrollW} > clientW=${db.shellClientW}`
    );
    assert(
      db.scrollScrollW <= db.scrollClientW + 2,
      `[Mobile/Dashboard/${modelKey}] .db-scroll horizontal overflow: scrollW=${db.scrollScrollW} > clientW=${db.scrollClientW}`
    );
    // Header checks: fits container, compact height, no right-edge clipping or left/right overlap
    assert(
      db.header && db.header.right <= db.shellRect.right + 2 && db.header.headRightRight <= db.shellRect.right + 2,
      `[Mobile/Dashboard/${modelKey}] .db-header clips right edge: ${JSON.stringify(db.header)} shell=${JSON.stringify(db.shellRect)}`
    );
    assert(
      db.header.height <= 88,
      `[Mobile/Dashboard/${modelKey}] .db-header wrapped too tall (${db.header.height}px > 88px): ${JSON.stringify(db.header)}`
    );
    assert(
      db.header.leftRightGap === null || db.header.leftRightGap >= -2,
      `[Mobile/Dashboard/${modelKey}] .db-head-left overlaps .db-head-right: ${JSON.stringify(db.header)}`
    );
    // Temp ribbon checks: fits container, no clipping, no runaway multi-line vertical wrap
    assert(db.ribbon, `[Mobile/Dashboard/${modelKey}] Missing .db-temp-ribbon`);
    assert(
      db.ribbon.right <= db.shellRect.right + 2 && db.ribbon.scrollW <= db.ribbon.clientW + 2,
      `[Mobile/Dashboard/${modelKey}] .db-temp-ribbon overflows horizontally: ${JSON.stringify(db.ribbon)}`
    );
    assert(
      db.ribbon.height <= 68,
      `[Mobile/Dashboard/${modelKey}] .db-temp-ribbon wrapped awkwardly (${db.ribbon.height}px > 68px): ${JSON.stringify(db.ribbon)}`
    );
    if (db.ribbon.ctaRight !== null) {
      assert(
        db.ribbon.ctaRight <= db.shellRect.right + 2 && db.ribbon.itemsRight <= db.ribbon.ctaLeft + 2,
        `[Mobile/Dashboard/${modelKey}] .db-temp-ribbon CTA clipped or overlapping items: ${JSON.stringify(db.ribbon)}`
      );
    }
    // AMS / Rack cards fit cleanly inside viewport & shell
    assert(db.trays.length > 0, `[Mobile/Dashboard/${modelKey}] Expected visible AMS/rack tray cards`);
    for (const tr of db.trays) {
      assert(
        tr.left >= -2 && tr.right <= m.vw + 2 && tr.right <= db.shellRect.right + 2,
        `[Mobile/Dashboard/${modelKey}] Tray card ${tr.slot} overflows 390px viewport: ${JSON.stringify(tr)}`
      );
      assert(
        tr.scrollW <= tr.clientW + 2,
        `[Mobile/Dashboard/${modelKey}] Tray card ${tr.slot} has internal horizontal overflow: ${JSON.stringify(tr)}`
      );
    }
    if (modelKey === 'P3C') {
      for (const s of expectedRanges('R', 7)) {
        assert(db.trays.some((t) => t.slot === s), `[Mobile/Dashboard/P3C] Missing rack card ${s}`);
      }
    } else if (modelKey === 'H3C') {
      for (const s of expectedRanges('R', 9)) {
        assert(db.trays.some((t) => t.slot === s), `[Mobile/Dashboard/H3C] Missing rack card ${s}`);
      }
    }
    // Multi-camera switcher pills fit inside shell or cleanly scroll inside overflow-x: auto strip
    if (['P3C', 'H2D', 'H3C'].includes(modelKey)) {
      assert(db.camAngles, `[Mobile/Dashboard/${modelKey}] Missing .db-cam-angles switcher`);
      assert(
        db.camAngles.left >= db.shellRect.left - 2 && db.camAngles.right <= db.shellRect.right + 2 && db.camAngles.right <= m.vw + 2,
        `[Mobile/Dashboard/${modelKey}] .db-cam-angles overflows viewport: ${JSON.stringify(db.camAngles)}`
      );
      if (db.camAngles.fsBtnLeft !== null) {
        assert(
          db.camAngles.right <= db.camAngles.fsBtnLeft + 2,
          `[Mobile/Dashboard/${modelKey}] .db-cam-angles overlaps fullscreen button: ${JSON.stringify(db.camAngles)}`
        );
      }
      const isScrollableStrip = db.camAngles.overflowX === 'auto' || db.camAngles.overflowX === 'scroll';
      for (const pill of db.camAngles.pills) {
        assert(
          isScrollableStrip || (pill.left >= -2 && pill.right <= m.vw + 2),
          `[Mobile/Dashboard/${modelKey}] Cam pill ${pill.angle} overflows without scroll strip: ${JSON.stringify(db.camAngles)}`
        );
      }
    }
    // Fan rows fit cleanly inside viewport & shell
    assert(db.fanRows.length > 0, `[Mobile/Dashboard/${modelKey}] Expected visible fan rows`);
    for (const fr of db.fanRows) {
      assert(
        fr.left >= -2 && fr.right <= m.vw + 2 && fr.right <= db.shellRect.right + 2 && fr.scrollW <= fr.clientW + 2,
        `[Mobile/Dashboard/${modelKey}] Fan row "${fr.label}" overflows 390px viewport: ${JSON.stringify(fr)}`
      );
    }
    // No visible interactive button outside non-scroll containers overflows 390px viewport
    assert(
      m.overflowingButtons.length === 0,
      `[Mobile/Dashboard/${modelKey}] Interactive controls overflow 390px viewport: ${JSON.stringify(m.overflowingButtons)}`
    );

    mobileMetrics[modelKey] = {
      headerH: db.header.height,
      ribbonH: db.ribbon.height,
      trays: db.trays.length,
      fans: db.fanRows.length,
      camPills: db.camAngles ? db.camAngles.pills.length : 0,
    };
  }

  // Close Dashboard cleanly before Mobile Print Drawer Sweep
  await mobPage.click('#printer-dashboard [data-act="close"]');
  await mobPage.waitForSelector('#printer-dashboard.hidden', { state: 'attached', timeout: 6000 });

  // 5b. Mobile Print Drawer Sweep across all 6 core models
  await mobPage.waitForSelector('#btn-top-print:not(.hidden):not([disabled])', { timeout: 15000 });
  await mobPage.click('#btn-top-print');
  await mobPage.waitForSelector('#print-drawer.open:not(.hidden) #pd-printer-card', { timeout: 12000 });

  for (const modelKey of MOBILE_MODELS) {
    const pr = byModel.get(modelKey);
    await mobPage.click('#pd-printer-card');
    await mobPage.waitForSelector(`#print-drawer .pd-pr-card[data-pr-card="${pr.id}"]`, { timeout: 10000 });
    const swLayout = await inspectMobileViewportLayout(mobPage, '#print-drawer', 'drawer');
    assert(
      swLayout.docScrollW <= swLayout.vw + 2 && swLayout.rootScrollW <= swLayout.rootClientW + 2,
      `[Mobile/PrinterSwitcher/${modelKey}] Horizontal overflow: ${JSON.stringify(swLayout)}`
    );

    await mobPage.click(`#print-drawer .pd-pr-card[data-pr-card="${pr.id}"]`);
    await mobPage.waitForFunction(
      async ({ expectedId, expectedName }) => {
        const cardName = document.querySelector('#pd-printer-card .pd-hw-meta strong')?.textContent?.trim() || '';
        if (!cardName.startsWith(expectedName)) return false;
        const st = await (await fetch('/api/state', { cache: 'no-store' })).json();
        return st.selected_printer_id === expectedId;
      },
      { expectedId: pr.id, expectedName: pr.name },
      { timeout: 12000 }
    );

    const pdLayout = await inspectMobileViewportLayout(mobPage, '#print-drawer', 'drawer');
    assert(
      pdLayout.docScrollW <= pdLayout.vw + 2,
      `[Mobile/PrintDrawer/${modelKey}] Page horizontal overflow: scrollWidth=${pdLayout.docScrollW} > innerWidth=${pdLayout.vw}`
    );
    assert(
      pdLayout.rootRect.left >= -2 && pdLayout.rootRect.right <= pdLayout.vw + 2,
      `[Mobile/PrintDrawer/${modelKey}] #print-drawer outside 390px viewport: ${JSON.stringify(pdLayout.rootRect)}`
    );
    assert(
      pdLayout.rootScrollW <= pdLayout.rootClientW + 2,
      `[Mobile/PrintDrawer/${modelKey}] #print-drawer horizontal overflow: scrollW=${pdLayout.rootScrollW} > clientW=${pdLayout.rootClientW}`
    );
    assert(
      pdLayout.overflowingButtons.length === 0,
      `[Mobile/PrintDrawer/${modelKey}] Interactive controls overflow 390px viewport: ${JSON.stringify(pdLayout.overflowingButtons)}`
    );

    // Also open AMS dropdown on H2D (multi-AMS + HT1) and H3C (9-slot rack) to check mobile bounds
    if (modelKey === 'H2D' || modelKey === 'H3C') {
      const toggle = mobPage.locator('#print-drawer [data-ams-toggle]').first();
      if (await toggle.count()) {
        await toggle.click();
        await mobPage.waitForSelector('#print-drawer .pd-ams-dd', { timeout: 6000 });
        const ddLayout = await inspectMobileViewportLayout(mobPage, '#print-drawer', 'drawer');
        assert(
          ddLayout.docScrollW <= ddLayout.vw + 2 && ddLayout.rootScrollW <= ddLayout.rootClientW + 2,
          `[Mobile/PrintDrawer/${modelKey}/AMS-Dropdown] Horizontal overflow: ${JSON.stringify(ddLayout)}`
        );
        await toggle.click();
      }
    }
  }

  await mobPage.click('#pd-close');
  await mobPage.waitForSelector('#print-drawer.hidden', { state: 'attached', timeout: 6000 });
  await mobCtx.close();
  checks.push('mobile_390x844_sweep_all_6_models');

  // Strict zero-error gates
  assert(consoleErrors.length === 0, `Console errors (${consoleErrors.length}): ${consoleErrors.join(' | ')}`);
  assert(pageErrors.length === 0, `Page errors (${pageErrors.length}): ${pageErrors.join(' | ')}`);
  assert(http5xxErrors.length === 0, `HTTP 5xx errors (${http5xxErrors.length}): ${http5xxErrors.join(' | ')}`);

  console.log(JSON.stringify({
    ok: true,
    models_verified: ['A1_MINI', 'P1S', 'X1C', 'P3C', 'H2D', 'H3C', 'A2L'],
    mobile_390x844_metrics: mobileMetrics,
    checks,
    console_errors: 0,
    page_errors: 0,
    http_5xx: 0,
  }, null, 2));
} finally {
  await cleanupResources();
}
