#!/usr/bin/env node
// BamBuild — Comprehensive UI-Driven Playwright E2E User Journey Catalog + H.264 Walkthrough Video Suite
//
// Launches tests/e2e_user_journeys_harness.py (isolated temp storage + 3 seeded .3mf projects +
// 3 real in-process virtual Bambu printers speaking TLS MQTT + implicit FTPS + LAN cameras)
// and drives the real BamBuild Web UI in headless Chromium (1280x800, WebGL enabled) through
// 7 distinct end-to-end user journeys.
//
// Usage:
//   node tests/e2e_user_journeys.mjs                       # fast headless CI/local run (no video)
//   VIDEO_DIR=/path/outside/repo node tests/e2e_user_journeys.mjs   # records & verifies 7 H.264 MP4s

import { spawn, spawnSync } from 'node:child_process';
import crypto from 'node:crypto';
import fs from 'node:fs';
import { createRequire } from 'node:module';
import os from 'node:os';
import path from 'node:path';
import readline from 'node:readline';
import { pathToFileURL } from 'node:url';

const HOME = os.homedir();
const REPO_ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), '..');
const HARNESS_PATH = path.join(REPO_ROOT, 'tests', 'e2e_user_journeys_harness.py');

const DEFAULT_VENV_PY = path.join(HOME, 'venvs', 'bsgui', 'bin', 'python');
const PYTHON_BIN = process.env.PYTHON_BIN || (fs.existsSync(DEFAULT_VENV_PY) ? DEFAULT_VENV_PY : 'python3');
const VIDEO_DIR = process.env.VIDEO_DIR ? path.resolve(process.env.VIDEO_DIR) : '';
const JOURNEY_FILTER = process.env.JOURNEYS
  ? new Set(process.env.JOURNEYS.split(',').map((s) => s.trim()).filter(Boolean))
  : null;
const matchedJourneyFilters = new Set();

function canonicalizePath(targetPath) {
  let cur = path.resolve(targetPath);
  const tail = [];
  while (!fs.existsSync(cur)) {
    const parent = path.dirname(cur);
    if (parent === cur) break;
    tail.unshift(path.basename(cur));
    cur = parent;
  }
  const realBase = fs.existsSync(cur) ? fs.realpathSync(cur) : cur;
  return tail.length ? path.join(realBase, ...tail) : realBase;
}

if (VIDEO_DIR) {
  const realRepo = fs.realpathSync(REPO_ROOT);
  const realVideoDir = canonicalizePath(VIDEO_DIR);
  const rel = path.relative(realRepo, realVideoDir);
  if (rel === '' || (rel !== '..' && !rel.startsWith(`..${path.sep}`) && !path.isAbsolute(rel))) {
    throw new Error(`VIDEO_DIR must be outside repository (${realRepo}); got ${realVideoDir}`);
  }
}

function resolveExecutable(preferred, fallback) {
  if (preferred && fs.existsSync(preferred)) return preferred;
  return fallback;
}

const FFMPEG_BIN = process.env.FFMPEG_BIN || resolveExecutable('/opt/homebrew/bin/ffmpeg', 'ffmpeg');
const FFPROBE_BIN = process.env.FFPROBE_BIN || resolveExecutable('/opt/homebrew/bin/ffprobe', 'ffprobe');

function discoverWalkthroughVerifier() {
  if (process.env.WALKTHROUGH_VERIFIER && fs.existsSync(process.env.WALKTHROUGH_VERIFIER)) {
    return process.env.WALKTHROUGH_VERIFIER;
  }
  const pluginsDir = path.join(HOME, '.gemini', 'config', 'plugins');
  if (fs.existsSync(pluginsDir)) {
    for (const entry of fs.readdirSync(pluginsDir)) {
      const cand = path.join(pluginsDir, entry, 'skills', 'walkthrough-video', 'scripts', 'verify-walkthrough-video.py');
      if (fs.existsSync(cand)) return cand;
    }
  }
  return '';
}

const VERIFIER_SCRIPT = discoverWalkthroughVerifier();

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

function sha256Hex(buf) {
  return crypto.createHash('sha256').update(buf).digest('hex');
}

function rgbCssFromHex(hex) {
  const h = String(hex || '').replace(/^#/, '').trim();
  const r = parseInt(h.slice(0, 2), 16);
  const g = parseInt(h.slice(2, 4), 16);
  const b = parseInt(h.slice(4, 6), 16);
  return `rgb(${r}, ${g}, ${b})`;
}

// ==================== START ISOLATED HARNESS ====================

if (VIDEO_DIR) {
  fs.mkdirSync(VIDEO_DIR, { recursive: true });
  fs.mkdirSync(path.join(VIDEO_DIR, 'frames'), { recursive: true });
}

const tmpWebmDir = VIDEO_DIR ? fs.mkdtempSync(path.join(os.tmpdir(), 'bam-e2e-webm-')) : '';

let harnessProc = null;
let browser = null;
let BASE_URL = '';
let CTL_URL = '';
let PROJ_ALPINE = null;
let PROJ_HUMMINGBIRD = null;
let PROJ_CRANE = null;
let ALPINE_P1 = '';
let ALPINE_P2 = '';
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
        await new Promise((r) => {
          const t = setTimeout(() => {
            try { if (p.exitCode === null) p.kill('SIGKILL'); } catch (_) {}
            r();
          }, 4000);
          p.once('exit', () => { clearTimeout(t); r(); });
        });
      }
    }
    if (tmpWebmDir) {
      try { fs.rmSync(tmpWebmDir, { recursive: true, force: true }); } catch (_) {}
    }
  })();
  return cleanupPromise;
}

for (const sig of ['SIGTERM', 'SIGINT']) {
  process.once(sig, () => {
    cleanupResources().finally(() => {
      process.exit(sig === 'SIGINT' ? 130 : 143);
    });
  });
}

async function apiGet(urlPath) {
  const r = await fetch(`${BASE_URL}${urlPath}`, { cache: 'no-store' });
  if (!r.ok) throw new Error(`GET ${urlPath} -> HTTP ${r.status}`);
  return r.json();
}

async function ctlStats() {
  const r = await fetch(`${CTL_URL}/stats`, { cache: 'no-store' });
  if (!r.ok) throw new Error(`GET /stats -> HTTP ${r.status}`);
  return r.json();
}

async function fetchBytes(urlPath) {
  const abs = urlPath.startsWith('http') ? urlPath : `${BASE_URL}${urlPath}`;
  const r = await fetch(abs, { cache: 'no-store' });
  if (!r.ok) throw new Error(`GET ${abs} -> HTTP ${r.status}`);
  return Buffer.from(await r.arrayBuffer());
}

// Wait until all 3 virtual printers report connected=true so UI cards have real live status
async function waitAllPrintersOnline() {
  const deadline = Date.now() + 20000;
  while (Date.now() < deadline) {
    const ov = await apiGet('/api/printers/overview');
    const printers = ov.printers || [];
    if (printers.length >= 3 && printers.every((p) => p.connected === true)) {
      return printers;
    }
    await new Promise((r) => setTimeout(r, 350));
  }
  const last = await apiGet('/api/printers/overview');
  throw new Error(`Virtual printers did not all connect in time: ${JSON.stringify(last.printers)}`);
}

// ==================== BROWSER & VIDEO HELPERS ====================

async function assertCanvasNonBlank(page, canvasSelector, label) {
  const loc = page.locator(canvasSelector).first();
  await loc.waitFor({ state: 'visible', timeout: 10000 });
  const box = await loc.boundingBox();
  assert(box && box.width >= 200 && box.height >= 200, `[${label}] Canvas too small or missing: ${JSON.stringify(box)}`);
  const pngBuf = await loc.screenshot({ type: 'png' });
  assert(pngBuf.length > 2000, `[${label}] Canvas PNG unexpectedly tiny (${pngBuf.length} bytes)`);

  // Decode the actual composited PNG inside the page to count distinct RGB buckets & pixel variance
  const stats = await page.evaluate(async (b64) => {
    const img = new Image();
    img.src = `data:image/png;base64,${b64}`;
    await img.decode();
    const w = Math.min(img.width, 320);
    const h = Math.min(img.height, 200);
    const c = document.createElement('canvas');
    c.width = w;
    c.height = h;
    const ctx = c.getContext('2d');
    ctx.drawImage(img, 0, 0, w, h);
    const data = ctx.getImageData(0, 0, w, h).data;
    const buckets = new Set();
    let nonDark = 0;
    let total = 0;
    for (let i = 0; i < data.length; i += 16) {
      const r = data[i];
      const g = data[i + 1];
      const b = data[i + 2];
      buckets.add(`${r >> 4},${g >> 4},${b >> 4}`);
      if (r + g + b > 120) nonDark += 1;
      total += 1;
    }
    return { width: img.width, height: img.height, buckets: buckets.size, nonDarkRatio: nonDark / Math.max(1, total) };
  }, pngBuf.toString('base64'));

  assert(
    stats.buckets >= 8 && stats.nonDarkRatio > 0.02,
    `[${label}] 3D canvas appears blank or single-color: ${JSON.stringify(stats)}`
  );
  return stats;
}

async function openFreshApp(page) {
  await page.goto(BASE_URL, { waitUntil: 'networkidle' });
  await page.waitForSelector('#loading-overlay', { state: 'hidden', timeout: 20000 });
  await page.waitForSelector('#left-panel', { state: 'visible', timeout: 10000 });
  await page.waitForSelector('.proj-group', { timeout: 10000 });
  await page.waitForSelector('#canvas-progress', { state: 'hidden', timeout: 15000 });
  await page.waitForTimeout(450);
}

async function clickPlateCard(page, plateId) {
  const sel = `.pl-card:not(.pl-asm-card)[data-plate-id="${plateId}"] .pl-card-main`;
  await page.waitForSelector(sel, { timeout: 10000 });
  await page.click(sel);
}

async function clickAssemblyCard(page, projId) {
  const sel = `.pl-asm-card[data-project-id="${projId}"] .pl-info`;
  await page.waitForSelector(sel, { timeout: 10000 });
  await page.click(sel);
}

async function selectPrinterViaSidebar(page, printerId) {
  await page.waitForSelector('#btn-sb-printer-picker', { timeout: 10000 });
  const ovWait = page.waitForResponse(
    (r) => r.url().includes('/api/printers/overview') && r.status() === 200,
    { timeout: 8000 }
  ).catch(() => null);
  await page.click('#btn-sb-printer-picker');
  await page.waitForSelector('#print-drawer.open:not(.hidden) .pd-pr-card', { timeout: 10000 });
  await ovWait;
  await page.waitForTimeout(350);
  await page.click(`.pd-pr-card[data-pr-card="${printerId}"]`);
  await page.waitForSelector('#print-drawer.hidden', { state: 'attached', timeout: 15000 });
  await page.waitForFunction(
    async (expected) => {
      const st = await (await fetch('/api/state', { cache: 'no-store' })).json();
      return st.selected_printer_id === expected;
    },
    printerId,
    { timeout: 10000 }
  );
}

function transcodeVerifyAndExtractFrames(journeyId, webmPath) {
  const mp4Path = path.join(VIDEO_DIR, `${journeyId}.mp4`);
  const receiptPath = path.join(VIDEO_DIR, `${journeyId}.receipt.json`);
  const framesDir = path.join(VIDEO_DIR, 'frames');

  // 1. Transcode WebM -> broadly compatible H.264 MP4
  const ff = spawnSync(
    FFMPEG_BIN,
    [
      '-y', '-v', 'error', '-nostdin',
      '-i', webmPath,
      '-c:v', 'libx264',
      '-preset', 'medium',
      '-crf', '20',
      '-pix_fmt', 'yuv420p',
      '-movflags', '+faststart',
      mp4Path,
    ],
    { encoding: 'utf8' }
  );
  if (ff.status !== 0) {
    throw new Error(`ffmpeg transcode failed for ${journeyId}: ${ff.stderr || ff.stdout}`);
  }

  // Delete raw .webm immediately after successful transcode
  try { fs.unlinkSync(webmPath); } catch (_) {}

  // 2. Verify with walkthrough-video verifier script (full decode + sha256 + metadata receipt)
  assert(VERIFIER_SCRIPT && fs.existsSync(VERIFIER_SCRIPT), `walkthrough-video verifier not found (set WALKTHROUGH_VERIFIER)`);
  const verEnv = {
    ...process.env,
    PATH: `/opt/homebrew/bin:${process.env.PATH || ''}`,
  };
  const ver = spawnSync(
    PYTHON_BIN,
    [VERIFIER_SCRIPT, mp4Path, '--output', receiptPath],
    { encoding: 'utf8', env: verEnv }
  );
  if (ver.status !== 0) {
    throw new Error(`verify-walkthrough-video.py failed for ${journeyId}: ${ver.stderr || ver.stdout}`);
  }
  const receipt = JSON.parse(fs.readFileSync(receiptPath, 'utf8'));
  assert(receipt.fullDecode === 'PASS', `Verifier did not return fullDecode=PASS for ${journeyId}: ${JSON.stringify(receipt)}`);
  assert(receipt.codec === 'h264', `Expected h264 codec for ${journeyId}, got ${receipt.codec}`);

  // 3. Extract 3 crisp PNG inspection frames (start, mid, end)
  const dur = Math.max(0.5, Number(receipt.durationSeconds || 1.0));
  const stamps = [
    ['start', Math.min(0.6, dur * 0.12)],
    ['mid', dur * 0.5],
    ['end', Math.max(0.2, dur - 0.35)],
  ];
  const framePaths = {};
  for (const [tag, sec] of stamps) {
    const outPng = path.join(framesDir, `${journeyId}_${tag}.png`);
    const ex = spawnSync(
      FFMPEG_BIN,
      [
        '-y', '-v', 'error', '-nostdin',
        '-ss', sec.toFixed(3),
        '-i', mp4Path,
        '-frames:v', '1',
        outPng,
      ],
      { encoding: 'utf8' }
    );
    if (ex.status !== 0 || !fs.existsSync(outPng) || fs.statSync(outPng).size === 0) {
      throw new Error(`Frame extraction (${tag}) failed for ${journeyId}: ${ex.stderr || ex.stdout}`);
    }
    framePaths[tag] = outPng;
  }

  return { mp4Path, receiptPath, receipt, framePaths };
}

function matchesJourneyFilter(journeyId) {
  if (!JOURNEY_FILTER) return true;
  let matched = false;
  for (const token of JOURNEY_FILTER) {
    if (journeyId === token || journeyId.startsWith(`${token}_`)) {
      matchedJourneyFilters.add(token);
      matched = true;
    }
  }
  return matched;
}

async function runJourney(journeyId, fn) {
  if (!matchesJourneyFilter(journeyId)) {
    return null;
  }
  const startedAt = Date.now();
  const consoleErrors = [];
  const pageErrors = [];
  const failedResponses = [];
  const ctxOpts = {
    viewport: { width: 1280, height: 800 },
    ...(VIDEO_DIR ? { recordVideo: { dir: tmpWebmDir, size: { width: 1280, height: 800 } } } : {}),
  };
  const ctx = await browser.newContext(ctxOpts);
  const page = await ctx.newPage();
  page.on('response', (res) => {
    if (res.status() >= 400) failedResponses.push(`${res.status()} ${res.url()}`);
  });
  page.on('console', (msg) => {
    if (msg.type() === 'error') consoleErrors.push(msg.text());
  });
  page.on('pageerror', (err) => {
    pageErrors.push(err.message || String(err));
  });

  let details = {};
  let videoHandle = null;
  let passed = false;
  try {
    details = (await fn(page)) || {};
    assert(
      consoleErrors.length === 0,
      `[${journeyId}] console.error encountered: ${consoleErrors.join(' | ')}${failedResponses.length ? ` (HTTP >=400: ${failedResponses.join(', ')})` : ''}`
    );
    assert(pageErrors.length === 0, `[${journeyId}] uncaught pageerror encountered: ${pageErrors.join(' | ')}`);
    passed = true;
  } finally {
    if (VIDEO_DIR) {
      videoHandle = page.video();
    }
    await ctx.close();
  }

  let videoArtifacts = null;
  if (VIDEO_DIR && videoHandle) {
    const webmPath = await videoHandle.path();
    if (passed) {
      videoArtifacts = transcodeVerifyAndExtractFrames(journeyId, webmPath);
    } else {
      try { fs.unlinkSync(webmPath); } catch (_) {}
    }
  }

  const elapsedMs = Date.now() - startedAt;
  const summary = {
    id: journeyId,
    passed: true,
    elapsedMs,
    details,
    ...(videoArtifacts ? { video: videoArtifacts } : {}),
  };
  process.stderr.write(`[PASS] ${journeyId} (${(elapsedMs / 1000).toFixed(2)}s)\n`);
  return summary;
}

// ==================== 7 END-TO-END USER JOURNEYS ====================

const journeyResults = [];

harnessProc = spawn(PYTHON_BIN, [HARNESS_PATH], {
  stdio: ['ignore', 'pipe', 'pipe'],
  env: { ...process.env },
});
harnessProc.stderr.on('data', (chunk) => process.stderr.write(`[harness] ${chunk}`));

try {
  const readyInfo = await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('Harness startup timed out after 30s')), 30000);
    const rl = readline.createInterface({ input: harnessProc.stdout });
    rl.on('line', (line) => {
      try {
        const parsed = JSON.parse(line);
        if (parsed.ok && parsed.ws_port) {
          clearTimeout(timer);
          resolve(parsed);
        }
      } catch (_) {}
    });
    harnessProc.on('exit', (code) => {
      clearTimeout(timer);
      reject(new Error(`Harness exited early with code ${code}`));
    });
  });

  BASE_URL = `http://127.0.0.1:${readyInfo.ws_port}`;
  CTL_URL = `http://127.0.0.1:${readyInfo.ctl_port}`;

  const projectsByName = new Map(readyInfo.projects.map((p) => [p.name, p]));
  PROJ_ALPINE = projectsByName.get('Alpine Helmet');
  PROJ_HUMMINGBIRD = projectsByName.get('Hummingbird Sculpt');
  PROJ_CRANE = projectsByName.get('Crane Base');

  assert(PROJ_ALPINE && PROJ_ALPINE.plates.length === 2, `Expected Alpine Helmet with 2 plates: ${JSON.stringify(readyInfo.projects)}`);
  assert(PROJ_HUMMINGBIRD && PROJ_HUMMINGBIRD.plates.length >= 1, 'Expected Hummingbird Sculpt project');
  assert(PROJ_CRANE && PROJ_CRANE.plates.length >= 1, 'Expected Crane Base project');

  ALPINE_P1 = PROJ_ALPINE.plates.find((p) => p.plate_num === 1).id;
  ALPINE_P2 = PROJ_ALPINE.plates.find((p) => p.plate_num === 2).id;

  await waitAllPrintersOnline();

  browser = await chromium.launch({
    headless: true,
    args: [
      '--use-gl=angle',
      '--use-angle=swiftshader',
      '--enable-webgl',
      '--ignore-gpu-blocklist',
    ],
  });
  // ---------------------------------------------------------------------------
  // J1: Rapid Assembly / Project / Plate Switching (Mid-load Interrupts)
  // ---------------------------------------------------------------------------
  const r1 = await runJourney('J1_rapid_assembly_project_plate_switching', async (page) => {
    await openFreshApp(page);
    await clickPlateCard(page, ALPINE_P1);
    await page.waitForFunction(
      (pid) => document.querySelector(`.pl-card[data-plate-id="${pid}"]`)?.classList.contains('active'),
      ALPINE_P1,
      { timeout: 10000 }
    );
    await page.waitForSelector('#canvas-progress', { state: 'hidden', timeout: 12000 });
    await page.waitForTimeout(500);

    // Rapid back-to-back clicks deliberately interrupting mid-load:
    // Alpine Helmet P1 -> Hummingbird Sculpt Assembly -> Crane Base Assembly -> Alpine Helmet P2 -> Hummingbird Sculpt Assembly
    await clickAssemblyCard(page, PROJ_HUMMINGBIRD.id);
    await page.waitForTimeout(110);
    await clickAssemblyCard(page, PROJ_CRANE.id);
    await page.waitForTimeout(110);
    await clickPlateCard(page, ALPINE_P2);
    await page.waitForTimeout(130);
    await clickAssemblyCard(page, PROJ_HUMMINGBIRD.id);

    // Assert full convergence on Hummingbird Sculpt Assembly
    await page.waitForFunction(
      async (targetProjId) => {
        const asmCard = document.querySelector(`.pl-asm-card[data-project-id="${targetProjId}"]`);
        const activeCards = [...document.querySelectorAll('.pl-card.active')];
        const cpHidden = document.getElementById('canvas-progress')?.classList.contains('hidden');
        const lbl = document.getElementById('file-label')?.textContent || '';
        const asmVisible = !document.getElementById('assembly-host')?.classList.contains('hidden');
        if (!asmCard?.classList.contains('active') || activeCards.length !== 1 || !cpHidden || !asmVisible) {
          return false;
        }
        if (!lbl.includes('Hummingbird')) return false;
        const st = await (await fetch('/api/state', { cache: 'no-store' })).json();
        return st.world === 'assembly' && (st.active_project_id === targetProjId || st.assembly_project_id === targetProjId);
      },
      PROJ_HUMMINGBIRD.id,
      { timeout: 15000 }
    );
    await page.waitForTimeout(600);

    // Verify 3D canvas has non-blank rendered geometry and progress bar settles hidden
    const canvasStats = await assertCanvasNonBlank(page, '#assembly-host canvas', 'J1_hummingbird_3d');
    await page.waitForSelector('#canvas-progress', { state: 'hidden', timeout: 10000 });
    const finalLabel = (await page.locator('#file-label').textContent())?.trim() || '';
    const cpHidden = await page.locator('#canvas-progress').evaluate((el) => el.classList.contains('hidden'));
    assert(cpHidden, 'J1: #canvas-progress must be hidden after convergence');
    await page.waitForTimeout(500);
    return { convergedLabel: finalLabel, canvasStats };
  });
  if (r1) journeyResults.push(r1);

  // ---------------------------------------------------------------------------
  // J2: Background Slice & Free Navigation (No Dual-Bar Conflict & No Yank)
  // ---------------------------------------------------------------------------
  const r2 = await runJourney('J2_background_slice_and_free_navigation', async (page) => {
    await openFreshApp(page);
    await clickPlateCard(page, ALPINE_P1);
    await page.waitForFunction(
      async (pid) => {
        const st = await (await fetch('/api/state', { cache: 'no-store' })).json();
        return st.world === 'print' && st.active_plate_id === pid;
      },
      ALPINE_P1,
      { timeout: 12000 }
    );
    await page.waitForSelector('#canvas-progress', { state: 'hidden', timeout: 12000 });
    await page.waitForTimeout(500);

    // Install continuous monitor checking that #canvas-progress and #autoslice-pill NEVER
    // appear simultaneously for the slicing plate (no dual-bar / conflicting percentages)!
    await page.evaluate((slicingPlateId) => {
      window.__j2Monitor = { conflicts: [], sawCenterCard: false, sawPill: false, samples: 0 };
      const sample = () => {
        const cp = document.getElementById('canvas-progress');
        const pill = document.getElementById('autoslice-pill');
        const cpVis = Boolean(cp && !cp.classList.contains('hidden'));
        const pillVis = Boolean(pill && !pill.classList.contains('hidden'));
        const cpPct = document.getElementById('cp-pct')?.textContent?.trim() || '';
        const cpTitle = document.getElementById('cp-title')?.textContent?.trim() || '';
        const cpOwner = cp?.dataset?.owner || '';
        const pillPct = pill?.querySelector('.as-pct')?.textContent?.trim() || '';
        const pillText = document.getElementById('as-jump')?.textContent?.trim() || '';
        const activePlId = document.querySelector('.pl-card:not(.pl-asm-card).active')?.dataset?.plateId || null;
        window.__j2Monitor.samples += 1;
        if (cpVis && cpOwner === 'slice') window.__j2Monitor.sawCenterCard = true;
        if (pillVis) window.__j2Monitor.sawPill = true;
        // Conflict if center card shows slice progress OR loads the SAME slicing plate while pill is visible
        const samePlateLoad = cpOwner === 'load' && activePlId === slicingPlateId;
        if (cpVis && pillVis && (cpOwner === 'slice' || samePlateLoad)) {
          window.__j2Monitor.conflicts.push({ cpOwner, cpTitle, cpPct, pillText, pillPct, activePlId, t: performance.now() });
        }
      };
      const obs = new MutationObserver(sample);
      const cp = document.getElementById('canvas-progress');
      const pill = document.getElementById('autoslice-pill');
      if (cp) obs.observe(cp, { attributes: true, subtree: true, childList: true, characterData: true });
      if (pill) obs.observe(pill, { attributes: true, subtree: true, childList: true, characterData: true });
      const iv = setInterval(sample, 40);
      window.__j2Stop = () => { obs.disconnect(); clearInterval(iv); return window.__j2Monitor; };
    }, ALPINE_P1);

    // Click Sliced tab on unsliced Alpine Helmet Plate 1 -> starts ~2.8s background slice
    await page.click('#top-plate-mode [data-pview="3d_sliced"]');
    await page.waitForSelector('#canvas-progress:not(.hidden)', { timeout: 6000 });
    await page.waitForTimeout(350);

    // While slicing is actively running: Model -> back to Sliced (mid-slice handoff!) -> Plate 2 -> Hummingbird Assembly!
    await page.click('#top-plate-mode [data-pview="3d_model"]');
    await page.waitForSelector('#autoslice-pill:not(.hidden)', { timeout: 5000 });
    await page.waitForTimeout(350);

    await page.click('#top-plate-mode [data-pview="3d_sliced"]');
    await page.waitForSelector('#canvas-progress:not(.hidden)', { timeout: 5000 });
    await page.waitForTimeout(350);

    await clickPlateCard(page, ALPINE_P2);
    await page.waitForFunction(
      (pid) => document.querySelector(`.pl-card[data-plate-id="${pid}"]`)?.classList.contains('active'),
      ALPINE_P2,
      { timeout: 8000 }
    );
    await page.waitForTimeout(350);

    await clickAssemblyCard(page, PROJ_HUMMINGBIRD.id);
    await page.waitForFunction(
      (projId) => document.querySelector(`.pl-asm-card[data-project-id="${projId}"]`)?.classList.contains('active'),
      PROJ_HUMMINGBIRD.id,
      { timeout: 8000 }
    );

    // Wait for background slice of Alpine Helmet Plate 1 to complete while we remain on Hummingbird Assembly
    await page.waitForFunction(
      async (p1Id) => {
        const pillHidden = document.getElementById('autoslice-pill')?.classList.contains('hidden');
        if (!pillHidden) return false;
        const st = await (await fetch('/api/state', { cache: 'no-store' })).json();
        const p1 = (st.plates || []).find((x) => x.id === p1Id);
        const sq = st.slice_queue || {};
        return !sq.running && Number(sq.queued_count || 0) === 0 && Boolean(p1?.has_gcode);
      },
      ALPINE_P1,
      { timeout: 15000 }
    );
    await page.waitForTimeout(600);

    // Assert NO YANK: we MUST still be on Hummingbird Sculpt Assembly!
    const afterDone = await page.evaluate(async () => {
      const st = await (await fetch('/api/state', { cache: 'no-store' })).json();
      const asmActive = document.querySelector('.pl-asm-card.active')?.dataset?.projectId || null;
      return {
        world: st.world,
        activeProjectId: st.active_project_id || st.assembly_project_id,
        asmActive,
        asmVisible: !document.getElementById('assembly-host')?.classList.contains('hidden'),
      };
    });
    assert(
      afterDone.world === 'assembly' && afterDone.asmActive === PROJ_HUMMINGBIRD.id && afterDone.asmVisible,
      `J2: View was yanked when background slice completed! State: ${JSON.stringify(afterDone)}`
    );

    const monitor = await page.evaluate(() => window.__j2Stop());
    assert(monitor.sawCenterCard, `J2: Expected to observe center #canvas-progress during foreground slice: ${JSON.stringify(monitor)}`);
    assert(monitor.sawPill, `J2: Expected to observe #autoslice-pill during background navigation: ${JSON.stringify(monitor)}`);
    assert(
      monitor.conflicts.length === 0,
      `J2: #canvas-progress and #autoslice-pill appeared simultaneously! Conflicts: ${JSON.stringify(monitor.conflicts.slice(0, 5))}`
    );

    // Now manually return to Alpine Helmet Plate 1 and verify Sliced 3D preview renders cleanly!
    await clickPlateCard(page, ALPINE_P1);
    await page.waitForSelector('#top-plate-mode:not(.hidden)', { timeout: 10000 });
    const slicedActive = await page.locator('#top-plate-mode [data-pview="3d_sliced"]').evaluate((el) => el.classList.contains('active'));
    if (!slicedActive) {
      await page.click('#top-plate-mode [data-pview="3d_sliced"]');
    }
    await page.waitForFunction(
      () => document.querySelector('#top-plate-mode [data-pview="3d_sliced"]')?.classList.contains('active')
        && !document.getElementById('slice-v-rail')?.classList.contains('hidden')
        && document.getElementById('canvas-progress')?.classList.contains('hidden'),
      { timeout: 12000 }
    );
    await page.waitForTimeout(600);
    const slicedCanvasStats = await assertCanvasNonBlank(page, '#print-host canvas', 'J2_sliced_3d');
    await page.waitForTimeout(450);
    return { monitor: { samples: monitor.samples, conflicts: monitor.conflicts.length }, slicedCanvasStats };
  });
  if (r2) journeyResults.push(r2);

  // ---------------------------------------------------------------------------
  // J3: Edit, Thumbnail Refresh, Fast Undo (<1500ms), Redo, & Cached Slice Restore
  // ---------------------------------------------------------------------------
  const r3 = await runJourney('J3_edit_fast_undo_redo_and_cached_slice', async (page) => {
    await openFreshApp(page);
    await clickPlateCard(page, ALPINE_P1);
    await page.waitForFunction(
      async (pid) => {
        const st = await (await fetch('/api/state', { cache: 'no-store' })).json();
        return st.world === 'print' && st.active_plate_id === pid;
      },
      ALPINE_P1,
      { timeout: 12000 }
    );
    await page.waitForSelector('#canvas-progress', { state: 'hidden', timeout: 12000 });

    // If J3 is run standalone without J2, ensure Plate 1 is sliced first so cached-slice stash applies
    const preSt = await apiGet('/api/state');
    const p1Pre = (preSt.plates || []).find((p) => p.id === ALPINE_P1);
    if (!p1Pre?.has_gcode) {
      await page.click('#top-plate-mode [data-pview="3d_sliced"]');
      await page.waitForFunction(
        () => !document.getElementById('slice-v-rail')?.classList.contains('hidden')
          && document.getElementById('canvas-progress')?.classList.contains('hidden'),
        { timeout: 15000 }
      );
    }

    // Switch to Model view so we can perform a 3D part transform edit via UI
    await page.click('#top-plate-mode [data-pview="3d_model"]');
    await page.waitForFunction(
      () => document.querySelector('#top-plate-mode [data-pview="3d_model"]')?.classList.contains('active')
        && document.getElementById('canvas-progress')?.classList.contains('hidden'),
      { timeout: 10000 }
    );
    await page.waitForTimeout(450);

    // Confirm pre-edit thumbnail matches embedded Metadata/plate_no_light_1.png
    const statsBefore = await ctlStats();
    const p1ThumbImgSel = `.pl-card[data-plate-id="${ALPINE_P1}"] .pl-thumb-box img`;
    await page.waitForSelector(p1ThumbImgSel, { timeout: 10000 });
    const preThumbSrc = await page.locator(p1ThumbImgSel).getAttribute('src');
    const preThumbSha = sha256Hex(await fetchBytes(preThumbSrc));
    assert(
      preThumbSha === statsBefore.embedded_p1_sha256,
      `J3: Expected pre-edit Plate 1 thumbnail to serve embedded plate_no_light_1.png (${statsBefore.embedded_p1_sha256}), got ${preThumbSha}`
    );

    // Expand Plate 1 parts, select "Helmet Shell", open Scale dock via UI, scale to 125% & Apply!
    const expBtnSel = `.pl-card[data-plate-id="${ALPINE_P1}"] .pl-exp-btn`;
    const isExpanded = await page.locator(`.pl-card[data-plate-id="${ALPINE_P1}"] .pl-part-row`).count();
    if (isExpanded === 0) {
      await page.click(expBtnSel);
      await page.waitForSelector(`.pl-card[data-plate-id="${ALPINE_P1}"] .pl-part-row`, { timeout: 6000 });
    }
    await page.locator(`.pl-card[data-plate-id="${ALPINE_P1}"] .pl-part-nm`).first().click();
    await page.waitForSelector('#sel-float-chip:not(.hidden)', { timeout: 6000 });
    await page.waitForTimeout(400);

    await page.click('#btn-chip-more');
    await page.waitForSelector('#part-ctx-menu:not(.hidden) [data-act="scale"]', { timeout: 5000 });
    await page.waitForTimeout(300);
    await page.click('#part-ctx-menu [data-act="scale"]');
    await page.waitForSelector('#scale-dock:not(.hidden)', { timeout: 5000 });
    await page.click('#scale-dock .scale-qchip[data-pct="125"]');
    await page.waitForTimeout(450);
    await page.click('#scale-apply');

    // Wait for edit commit + refreshed Plate 1 thumbnail URL
    await page.waitForFunction(
      ({ sel, oldSrc }) => {
        const undoBtn = document.getElementById('btn-undo');
        const img = document.querySelector(sel);
        return Boolean(undoBtn && !undoBtn.disabled && img && img.getAttribute('src') && img.getAttribute('src') !== oldSrc && img.complete && img.naturalWidth > 0);
      },
      { sel: p1ThumbImgSel, oldSrc: preThumbSrc },
      { timeout: 12000 }
    );
    await page.waitForTimeout(450);

    const postEditThumbSrc = await page.locator(p1ThumbImgSel).getAttribute('src');
    const postEditThumbSha = sha256Hex(await fetchBytes(postEditThumbSrc));
    assert(
      postEditThumbSha !== statsBefore.embedded_p1_sha256,
      `J3: Plate 1 thumbnail stayed stale pre-edit embedded bytes after scale edit! (${postEditThumbSha})`
    );

    // Record slicer invocation count BEFORE Undo
    const statsPreUndo = await ctlStats();

    // Click Undo via UI and measure UI settle latency (MUST be < 1500ms!)
    const undoStart = performance.now();
    await page.click('#btn-undo');
    await page.waitForFunction(
      () => {
        const undoBtn = document.getElementById('btn-undo');
        const redoBtn = document.getElementById('btn-redo');
        const hasSpin = Boolean(undoBtn?.querySelector('.pd-mini-spin'));
        return Boolean(redoBtn && !redoBtn.disabled && !hasSpin);
      },
      { timeout: 8000 }
    );
    const undoLatencyMs = Math.round(performance.now() - undoStart);
    assert(undoLatencyMs < 1500, `J3: Undo UI settle latency ${undoLatencyMs}ms exceeded 1500ms budget!`);
    await page.waitForTimeout(450);

    // Click Redo via UI -> settle
    await page.click('#btn-redo');
    await page.waitForFunction(
      () => {
        const undoBtn = document.getElementById('btn-undo');
        const redoBtn = document.getElementById('btn-redo');
        const hasSpin = Boolean(redoBtn?.querySelector('.pd-mini-spin'));
        return Boolean(undoBtn && !undoBtn.disabled && !hasSpin);
      },
      { timeout: 8000 }
    );
    await page.waitForTimeout(450);

    // Click Undo via UI again -> settle
    await page.click('#btn-undo');
    await page.waitForFunction(
      () => {
        const undoBtn = document.getElementById('btn-undo');
        const redoBtn = document.getElementById('btn-redo');
        const hasSpin = Boolean(undoBtn?.querySelector('.pd-mini-spin'));
        return Boolean(redoBtn && !redoBtn.disabled && !hasSpin);
      },
      { timeout: 8000 }
    );
    await page.waitForTimeout(450);

    // Switch to Sliced view -> MUST restore cached slice instantly with ZERO reslice!
    await page.click('#top-plate-mode [data-pview="3d_sliced"]');
    await page.waitForFunction(
      () => document.querySelector('#top-plate-mode [data-pview="3d_sliced"]')?.classList.contains('active')
        && !document.getElementById('slice-v-rail')?.classList.contains('hidden')
        && document.getElementById('canvas-progress')?.classList.contains('hidden'),
      { timeout: 10000 }
    );
    await page.waitForTimeout(550);

    const statsPostSliced = await ctlStats();
    assert(
      statsPostSliced.slice_call_count === statsPreUndo.slice_call_count,
      `J3: Expected ZERO reslice on Undo -> Sliced cached restore, but slice_call_count increased from ${statsPreUndo.slice_call_count} to ${statsPostSliced.slice_call_count}`
    );
    const slicedStats = await assertCanvasNonBlank(page, '#print-host canvas', 'J3_cached_sliced_3d');
    await page.waitForTimeout(450);
    return {
      preThumbSha: preThumbSha.slice(0, 12),
      postEditThumbSha: postEditThumbSha.slice(0, 12),
      undoLatencyMs,
      sliceCallsBefore: statsPreUndo.slice_call_count,
      sliceCallsAfter: statsPostSliced.slice_call_count,
      slicedStats,
    };
  });
  if (r3) journeyResults.push(r3);

  // ---------------------------------------------------------------------------
  // J4: Printer Switching (Hamburger Picker + Per-Plate Stickiness + Print Dialog Bug U1 Guard)
  // ---------------------------------------------------------------------------
  const r4 = await runJourney('J4_printer_switching_hamburger_and_print_dialog', async (page) => {
    await openFreshApp(page);
    await clickPlateCard(page, ALPINE_P1);
    await page.waitForSelector('#canvas-progress', { state: 'hidden', timeout: 12000 });
    await selectPrinterViaSidebar(page, 'sim-p1s');
    await page.waitForTimeout(450);

    // 1. Switch P1S -> H2D via left hamburger/sidebar printer picker
    await selectPrinterViaSidebar(page, 'sim-h2d');
    const pickerNameH2d = (await page.locator('#btn-sb-printer-picker .sb-pr-name').textContent())?.trim() || '';
    assert(pickerNameH2d.includes('H2D'), `J4: Expected sidebar picker to show H2D, got "${pickerNameH2d}"`);
    await page.waitForTimeout(450);

    // 2. Verify selection sticks per plate: assign P1S on Plate 2, switch back to Plate 1 -> H2D returns!
    await clickPlateCard(page, ALPINE_P2);
    await page.waitForFunction(
      async (pid) => (await (await fetch('/api/state', { cache: 'no-store' })).json()).active_plate_id === pid,
      ALPINE_P2,
      { timeout: 10000 }
    );
    await selectPrinterViaSidebar(page, 'sim-p1s');
    await page.waitForTimeout(400);

    await clickPlateCard(page, ALPINE_P1);
    await page.waitForFunction(
      async (pid) => {
        const st = await (await fetch('/api/state', { cache: 'no-store' })).json();
        return st.active_plate_id === pid && st.selected_printer_id === 'sim-h2d';
      },
      ALPINE_P1,
      { timeout: 10000 }
    );
    await page.waitForFunction(
      () => (document.querySelector('#btn-sb-printer-picker .sb-pr-name')?.textContent || '').includes('H2D'),
      { timeout: 8000 }
    );
    await page.waitForTimeout(450);

    // 3. Bug U1 Guard: Open Print Dialog -> click printer card -> select 3rd printer (A1 mini) ->
    //    MUST immediately return to Print Dialog main view showing A1 mini & persist as active printer!
    await page.click('#btn-top-print');
    await page.waitForSelector('#print-drawer.open:not(.hidden) #pd-printer-card', { timeout: 10000 });
    const cardBefore = (await page.locator('#pd-printer-card').textContent()) || '';
    assert(cardBefore.includes('H2D'), `J4: Expected Print Dialog printer card to show H2D, got "${cardBefore}"`);
    await page.waitForTimeout(500);

    await page.click('#pd-printer-card');
    await page.waitForSelector('#print-drawer.open:not(.hidden) #pr-back', { timeout: 8000 });
    await page.waitForSelector('#print-drawer .pd-pr-card[data-pr-card="sim-a1m"]', { timeout: 8000 });
    await page.waitForTimeout(500);

    await page.click('#print-drawer .pd-pr-card[data-pr-card="sim-a1m"]');

    // Assert immediate clean return to Print Dialog main view showing [Sim] A1 mini!
    await page.waitForFunction(
      () => {
        const drawer = document.getElementById('print-drawer');
        const prCard = document.getElementById('pd-printer-card');
        const startBtn = document.getElementById('pd-start-print');
        return Boolean(
          drawer && !drawer.classList.contains('hidden')
          && prCard && prCard.textContent.includes('A1 mini')
          && startBtn
        );
      },
      { timeout: 12000 }
    );
    await page.waitForTimeout(550);

    const stAfterU1 = await apiGet('/api/state');
    assert(stAfterU1.selected_printer_id === 'sim-a1m', `J4: Expected selected_printer_id=sim-a1m, got ${stAfterU1.selected_printer_id}`);

    // Close Print Dialog and verify sidebar picker also persisted [Sim] A1 mini
    await page.click('#pd-close');
    await page.waitForSelector('#print-drawer.hidden', { state: 'attached', timeout: 6000 });
    await page.waitForFunction(
      () => (document.querySelector('#btn-sb-printer-picker .sb-pr-name')?.textContent || '').includes('A1 mini'),
      { timeout: 8000 }
    );
    await page.waitForTimeout(450);

    // Restore sim-p1s on Plate 1 for clean subsequent journeys
    await selectPrinterViaSidebar(page, 'sim-p1s');
    return { verifiedPerPlateStickiness: true, verifiedPrintDialogSwitchToA1m: true };
  });
  if (r4) journeyResults.push(r4);

  // ---------------------------------------------------------------------------
  // J5: Printer & Print Preferences Persistence Across Full Page Reload
  // ---------------------------------------------------------------------------
  const r5 = await runJourney('J5_printer_preferences_persistence', async (page) => {
    await openFreshApp(page);
    await clickPlateCard(page, ALPINE_P1);
    await page.waitForSelector('#canvas-progress', { state: 'hidden', timeout: 12000 });
    await selectPrinterViaSidebar(page, 'sim-p1s');
    await page.waitForTimeout(450);

    // 1. Open Print Dialog -> change Plate Type + Video mode (All Prints) + Auto Off (90m delay)
    await page.click('#btn-top-print');
    await page.waitForSelector('#print-drawer.open:not(.hidden) #pd-plate-card', { timeout: 10000 });
    await page.waitForTimeout(450);

    // Pick a different Build Plate type
    await page.click('#pd-plate-card');
    await page.waitForSelector('[data-pick-bed]', { timeout: 6000 });
    const pickedBed = await page.evaluate(() => {
      const btns = [...document.querySelectorAll('[data-pick-bed]')];
      const next = btns.find((b) => !b.classList.contains('sel')) || btns[0];
      return {
        key: next.dataset.pickBed,
        label: next.querySelector('.pd-spool-nm')?.textContent?.trim() || next.dataset.pickBed,
      };
    });
    await page.click(`[data-pick-bed="${pickedBed.key}"]`);
    await page.waitForFunction(
      (lbl) => (document.getElementById('pd-plate-card')?.textContent || '').includes(lbl),
      pickedBed.label,
      { timeout: 10000 }
    );
    await page.waitForTimeout(450);

    // Change Host Video Recording mode -> All Prints (persisted per printer)
    await page.click('#pd-opt-video');
    await page.waitForSelector('[data-og-vmode="hifps"]', { timeout: 5000 });
    await page.click('[data-og-vmode="hifps"]');
    await page.waitForFunction(
      () => (document.querySelector('#pd-opt-video > span')?.textContent || '').includes('All Prints'),
      { timeout: 6000 }
    );
    await page.waitForTimeout(450);

    // Change Auto Power-Off -> 90m delay (persisted per printer)
    await page.click('#pd-opt-autopower');
    await page.waitForSelector('[data-og-ap-delay="90"]', { timeout: 5000 });
    await page.click('[data-og-ap-delay="90"]');
    await page.waitForFunction(
      () => (document.querySelector('#pd-opt-autopower > span')?.textContent || '').includes('90m'),
      { timeout: 6000 }
    );
    await page.waitForTimeout(450);

    await page.click('#pd-close');
    await page.waitForSelector('#print-drawer.hidden', { state: 'attached', timeout: 6000 });

    // 2. Open Printer Dashboard -> toggle Chamber Light
    await page.click('#btn-sb-printer-dash');
    await page.waitForSelector('#printer-dashboard.open:not(.hidden) [data-act="toggle-light"]', { timeout: 10000 });
    await page.waitForTimeout(450);
    const lightBefore = await page.locator('#printer-dashboard [data-act="toggle-light"]').getAttribute('aria-pressed');
    const expectedLight = lightBefore === 'true' ? 'false' : 'true';
    await page.click('#printer-dashboard [data-act="toggle-light"]');
    await page.waitForFunction(
      (exp) => document.querySelector('#printer-dashboard [data-act="toggle-light"]')?.getAttribute('aria-pressed') === exp,
      expectedLight,
      { timeout: 8000 }
    );
    await page.waitForTimeout(500);
    await page.click('#printer-dashboard [data-act="close"]');
    await page.waitForSelector('#printer-dashboard.hidden', { state: 'attached', timeout: 6000 });

    // 3. Navigate away to Crane Base Assembly, then do a FULL page.reload()!
    await clickAssemblyCard(page, PROJ_CRANE.id);
    await page.waitForFunction(
      (projId) => document.querySelector(`.pl-asm-card[data-project-id="${projId}"]`)?.classList.contains('active'),
      PROJ_CRANE.id,
      { timeout: 10000 }
    );
    await page.waitForTimeout(450);

    await page.reload({ waitUntil: 'networkidle' });
    await page.waitForSelector('#loading-overlay', { state: 'hidden', timeout: 20000 });
    await page.waitForSelector('.proj-group', { timeout: 10000 });
    await page.waitForTimeout(450);

    // 4. Return to Alpine Helmet Plate 1 -> reopen Print Dialog & assert ALL persisted!
    await clickPlateCard(page, ALPINE_P1);
    await page.waitForSelector('#canvas-progress', { state: 'hidden', timeout: 12000 });
    await page.click('#btn-top-print');
    await page.waitForSelector('#print-drawer.open:not(.hidden) #pd-plate-card', { timeout: 10000 });
    await page.waitForTimeout(500);

    const persistedDialog = await page.evaluate(() => ({
      plateCard: document.getElementById('pd-plate-card')?.textContent?.trim() || '',
      videoSummary: document.querySelector('#pd-opt-video > span')?.textContent?.trim() || '',
      autoOffSummary: document.querySelector('#pd-opt-autopower > span')?.textContent?.trim() || '',
    }));
    assert(
      persistedDialog.plateCard.includes(pickedBed.label),
      `J5: Plate type did not persist after reload! Expected "${pickedBed.label}", got "${persistedDialog.plateCard}"`
    );
    assert(
      persistedDialog.videoSummary.includes('All Prints'),
      `J5: Video mode did not persist after reload! Got "${persistedDialog.videoSummary}"`
    );
    assert(
      persistedDialog.autoOffSummary.includes('90m'),
      `J5: Auto Power-Off did not persist after reload! Got "${persistedDialog.autoOffSummary}"`
    );
    await page.click('#pd-close');
    await page.waitForSelector('#print-drawer.hidden', { state: 'attached', timeout: 6000 });

    // 5. Reopen Printer Dashboard -> assert Chamber Light + Presets persisted!
    await page.click('#btn-sb-printer-dash');
    await page.waitForSelector('#printer-dashboard.open:not(.hidden) [data-act="toggle-light"]', { timeout: 10000 });
    await page.waitForTimeout(500);
    const lightAfterReload = await page.locator('#printer-dashboard [data-act="toggle-light"]').getAttribute('aria-pressed');
    assert(
      lightAfterReload === expectedLight,
      `J5: Dashboard chamber light did not persist after reload! Expected ${expectedLight}, got ${lightAfterReload}`
    );
    const dashPresetsText = await page.locator('#printer-dashboard [data-og-grid="presets"]').textContent();
    assert(
      dashPresetsText.includes('All Prints') && dashPresetsText.includes('90m'),
      `J5: Dashboard presets did not reflect persisted Video/Auto-Off: "${dashPresetsText}"`
    );
    await page.waitForTimeout(500);
    await page.click('#printer-dashboard [data-act="close"]');
    await page.waitForSelector('#printer-dashboard.hidden', { state: 'attached', timeout: 6000 });

    return {
      pickedBed: pickedBed.label,
      persistedDialog,
      lightBefore,
      lightAfterReload,
    };
  });
  if (r5) journeyResults.push(r5);

  // ---------------------------------------------------------------------------
  // J6: AMS Filament Color & Material Editing + Cross-View & Reload Persistence
  // ---------------------------------------------------------------------------
  const r6 = await runJourney('J6_ams_filament_color_editing', async (page) => {
    const TARGET_SLOT = 'A3';
    const TARGET_HEX = '#D93838';
    const TARGET_RGB = rgbCssFromHex(TARGET_HEX);
    const TARGET_MAT = 'PETG';

    await openFreshApp(page);
    await clickPlateCard(page, ALPINE_P2);
    await page.waitForSelector('#canvas-progress', { state: 'hidden', timeout: 12000 });
    await selectPrinterViaSidebar(page, 'sim-p1s');
    await page.waitForTimeout(450);

    // 1. Open Printer Dashboard -> click AMS tray A3 -> edit material to PETG & color to #D93838 -> Save
    await page.click('#btn-sb-printer-dash');
    await page.waitForSelector(`#printer-dashboard.open:not(.hidden) [data-db-edit-slot="${TARGET_SLOT}"]`, { timeout: 10000 });
    await page.waitForTimeout(450);

    await page.click(`#printer-dashboard [data-db-edit-slot="${TARGET_SLOT}"]`);
    await page.waitForSelector('#db-ams-editor #ed-mat-chips', { timeout: 8000 });
    await page.waitForTimeout(400);

    // Select PETG material chip
    await page.click(`#db-ams-editor #ed-mat-chips [data-mat="${TARGET_MAT}"]`);
    await page.waitForFunction(
      (mat) => document.querySelector(`#db-ams-editor #ed-mat-chips [data-mat="${mat}"]`)?.classList.contains('on')
        && document.querySelectorAll('#db-ams-editor [data-prof-id]').length > 0,
      TARGET_MAT,
      { timeout: 10000 }
    );
    await page.waitForTimeout(350);

    // Pick crimson swatch #D93838 (non-RFID slot shows .pd-swatch-grid)
    await page.waitForSelector(`#db-ams-editor [data-hx="${TARGET_HEX}"]`, { timeout: 5000 });
    await page.click(`#db-ams-editor [data-hx="${TARGET_HEX}"]`);
    await page.waitForTimeout(450);

    await page.click('#db-ams-editor #ed-save');
    await page.waitForSelector('#db-ams-editor', { state: 'detached', timeout: 10000 });

    // Verify updated swatch color & material render in Dashboard immediately
    await page.waitForFunction(
      ({ slot, rgb, mat }) => {
        const tray = document.querySelector(`#printer-dashboard [data-db-edit-slot="${slot}"]`);
        if (!tray) return false;
        const sw = tray.querySelector('.db-tray-sw, .pd-sw, [style*="background"]');
        const bg = sw ? getComputedStyle(sw).backgroundColor : '';
        return bg === rgb && tray.textContent.toUpperCase().includes(mat);
      },
      { slot: TARGET_SLOT, rgb: TARGET_RGB, mat: TARGET_MAT },
      { timeout: 10000 }
    );
    await page.waitForTimeout(500);
    await page.click('#printer-dashboard [data-act="close"]');
    await page.waitForSelector('#printer-dashboard.hidden', { state: 'attached', timeout: 6000 });

    // 2. Open Print Dialog -> open filament mapping dropdown -> verify A3 shows #D93838 + PETG!
    await page.click('#btn-top-print');
    await page.waitForSelector('#print-drawer.open:not(.hidden) [data-ams-toggle]', { timeout: 10000 });
    await page.locator('#print-drawer [data-ams-toggle]').first().click();
    await page.waitForSelector('#print-drawer .pd-ams-dd', { timeout: 6000 });
    await page.waitForTimeout(450);

    const ddCheck = await page.evaluate(({ slot, rgb, mat }) => {
      const btn = document.querySelector(`#print-drawer .pd-ams-dd [data-pick-slot="${slot}"]`);
      if (!btn) return { found: false };
      const sw = btn.querySelector('.pd-sw-sm, .pd-sw');
      const bg = sw ? getComputedStyle(sw).backgroundColor : '';
      return { found: true, bg, text: btn.textContent.trim(), matchRgb: bg === rgb, matchMat: btn.textContent.toUpperCase().includes(mat) };
    }, { slot: TARGET_SLOT, rgb: TARGET_RGB, mat: TARGET_MAT });
    assert(ddCheck.found && ddCheck.matchRgb && ddCheck.matchMat, `J6: Print Dialog filament mapping did not reflect A3 update: ${JSON.stringify(ddCheck)}`);

    await page.click('#pd-close');
    await page.waitForSelector('#print-drawer.hidden', { state: 'attached', timeout: 6000 });

    // 3. Full page.reload() -> verify persistence in BOTH Dashboard & Print Dialog!
    await page.reload({ waitUntil: 'networkidle' });
    await page.waitForSelector('#loading-overlay', { state: 'hidden', timeout: 20000 });
    await page.waitForSelector('.proj-group', { timeout: 10000 });
    await page.waitForTimeout(400);

    await page.click('#btn-sb-printer-dash');
    await page.waitForSelector(`#printer-dashboard.open:not(.hidden) [data-db-edit-slot="${TARGET_SLOT}"]`, { timeout: 10000 });
    await page.waitForTimeout(450);
    const dashReload = await page.evaluate(({ slot, rgb, mat }) => {
      const tray = document.querySelector(`#printer-dashboard [data-db-edit-slot="${slot}"]`);
      const sw = tray?.querySelector('.db-tray-sw, .pd-sw, [style*="background"]');
      const bg = sw ? getComputedStyle(sw).backgroundColor : '';
      return { bg, text: tray?.textContent?.trim() || '', matchRgb: bg === rgb, matchMat: (tray?.textContent || '').toUpperCase().includes(mat) };
    }, { slot: TARGET_SLOT, rgb: TARGET_RGB, mat: TARGET_MAT });
    assert(dashReload.matchRgb && dashReload.matchMat, `J6: Dashboard A3 edit did not persist after reload: ${JSON.stringify(dashReload)}`);
    await page.click('#printer-dashboard [data-act="close"]');
    await page.waitForSelector('#printer-dashboard.hidden', { state: 'attached', timeout: 6000 });

    await page.click('#btn-top-print');
    await page.waitForSelector('#print-drawer.open:not(.hidden) [data-ams-toggle]', { timeout: 10000 });
    await page.locator('#print-drawer [data-ams-toggle]').first().click();
    await page.waitForSelector('#print-drawer .pd-ams-dd', { timeout: 6000 });
    await page.waitForTimeout(500);
    const ddReload = await page.evaluate(({ slot, rgb, mat }) => {
      const btn = document.querySelector(`#print-drawer .pd-ams-dd [data-pick-slot="${slot}"]`);
      const sw = btn?.querySelector('.pd-sw-sm, .pd-sw');
      const bg = sw ? getComputedStyle(sw).backgroundColor : '';
      return { bg, text: btn?.textContent?.trim() || '', matchRgb: bg === rgb, matchMat: (btn?.textContent || '').toUpperCase().includes(mat) };
    }, { slot: TARGET_SLOT, rgb: TARGET_RGB, mat: TARGET_MAT });
    assert(ddReload.matchRgb && ddReload.matchMat, `J6: Print Dialog A3 edit did not persist after reload: ${JSON.stringify(ddReload)}`);
    await page.click('#pd-close');

    return { slot: TARGET_SLOT, colorHex: TARGET_HEX, material: TARGET_MAT, dashReload, ddReload };
  });
  if (r6) journeyResults.push(r6);

  // ---------------------------------------------------------------------------
  // J7: End-to-End Print Send to Real Virtual Printer & Cancel via Dashboard
  // ---------------------------------------------------------------------------
  const r7 = await runJourney('J7_end_to_end_print_send_and_cancel', async (page) => {
    await openFreshApp(page);
    await clickPlateCard(page, ALPINE_P2);
    await page.waitForFunction(
      async (pid) => (await (await fetch('/api/state', { cache: 'no-store' })).json()).active_plate_id === pid,
      ALPINE_P2,
      { timeout: 12000 }
    );
    await selectPrinterViaSidebar(page, 'sim-p1s');
    // Ensure Plate 2 is showing its Sliced 3D preview
    await page.waitForSelector('#top-plate-mode:not(.hidden)', { timeout: 10000 });
    const isSliced = await page.locator('#top-plate-mode [data-pview="3d_sliced"]').evaluate((el) => el.classList.contains('active'));
    if (!isSliced) {
      await page.click('#top-plate-mode [data-pview="3d_sliced"]');
    }
    await page.waitForFunction(
      () => !document.getElementById('slice-v-rail')?.classList.contains('hidden')
        && document.getElementById('canvas-progress')?.classList.contains('hidden'),
      { timeout: 12000 }
    );
    await page.waitForTimeout(450);

    // 1. Open Print Dialog -> verify filament mapping to AMS trays & Print CTA ready
    await page.click('#btn-top-print');
    await page.waitForSelector('#print-drawer.open:not(.hidden) #pd-start-print:not([disabled])', { timeout: 12000 });
    const mappingCount = await page.locator('#print-drawer .pd-map-list [data-ams-toggle]').count();
    assert(mappingCount >= 1, `J7: Expected >= 1 filament mapping row in Print Dialog, got ${mappingCount}`);
    await page.waitForTimeout(600);

    // 2. Click Print CTA -> real implicit FTPS upload + TLS MQTT project_file to [Sim] P1S!
    //    BamBuild automatically closes Print Drawer and opens the live Printer Dashboard
    //    when the print job transitions to printing.
    await page.click('#pd-start-print');

    // 3. Wait for real virtual printer [Sim] P1S to enter PREPARE/RUNNING and BamBuild's
    //    automatic handoff to live Printer Dashboard with active Stop control!
    await page.waitForSelector('#printer-dashboard.open:not(.hidden) .db-prog-card [data-confirm="stop"]', { timeout: 25000 });
    await page.waitForTimeout(900);
    const livePrinting = await page.evaluate(() => ({
      headState: document.querySelector('#printer-dashboard [data-db-live="head-state"]')?.textContent?.trim() || '',
      progPct: document.querySelector('#printer-dashboard [data-db-live="prog-pct"]')?.textContent?.trim() || '',
      layer: document.querySelector('#printer-dashboard [data-db-live="layer"]')?.textContent?.trim() || '',
    }));
    assert(
      livePrinting.headState.length > 0 && livePrinting.headState !== 'Ready',
      `J7: Expected active printing/preparing telemetry on Dashboard, got ${JSON.stringify(livePrinting)}`
    );

    // 4. Click Stop -> Confirm via UI -> assert clean return to IDLE!
    await page.click('#printer-dashboard [data-confirm="stop"]');
    await page.waitForSelector('#printer-dashboard .db-confirm-card [data-act="do-confirm"]', { timeout: 6000 });
    await page.waitForTimeout(450);
    await page.click('#printer-dashboard .db-confirm-card [data-act="do-confirm"]');

    await page.waitForFunction(
      async () => {
        const head = document.querySelector('#printer-dashboard [data-db-live="head-state"]')?.textContent?.trim() || '';
        const hasStop = Boolean(document.querySelector('#printer-dashboard [data-confirm="stop"]'));
        if (head !== 'Ready' || hasStop) return false;
        const d = await (await fetch('/api/printers/sim-p1s/dashboard', { cache: 'no-store' })).json();
        return String(d?.status?.state || '').toUpperCase() === 'IDLE';
      },
      { timeout: 15000 }
    );
    await page.waitForTimeout(650);
    const finalHeadState = (await page.locator('#printer-dashboard [data-db-live="head-state"]').textContent())?.trim() || '';
    assert(finalHeadState === 'Ready', `J7: Expected Dashboard head-state "Ready" after cancel, got "${finalHeadState}"`);

    return { mappingCount, livePrinting, finalHeadState };
  });
  if (r7) journeyResults.push(r7);

  // ---------------------------------------------------------------------------
  // J8: Multi-Printer Switch Bleed + Calibration & Preheat Isolation + Reload
  // ---------------------------------------------------------------------------
  const r8 = await runJourney('J8_multi_printer_switch_isolation_and_calib_reload', async (page) => {
    await openFreshApp(page);
    await clickPlateCard(page, ALPINE_P1);
    await page.waitForSelector('#canvas-progress', { state: 'hidden', timeout: 12000 });

    // 1. Select Printer A (sim-h2d) and open Print Dialog
    await selectPrinterViaSidebar(page, 'sim-h2d');
    await page.waitForTimeout(400);
    await page.click('#btn-top-print');
    await page.waitForSelector('#print-drawer.open:not(.hidden) #pd-opt-calib', { timeout: 10000 });
    await page.waitForTimeout(350);

    // Toggle Calibration on H2D: bed_leveling_mode = off, flow_calibration_mode = on
    await page.click('#pd-opt-calib');
    await page.waitForSelector('[data-copt-mode="bed_leveling_mode"][data-cval="off"]', { timeout: 6000 });
    await page.click('[data-copt-mode="bed_leveling_mode"][data-cval="off"]');
    await page.waitForFunction(
      () => document.querySelector('[data-copt-mode="bed_leveling_mode"][data-cval="off"]')?.classList.contains('on'),
      { timeout: 6000 }
    );
    await page.click('[data-copt-mode="flow_calibration_mode"][data-cval="on"]');
    await page.waitForFunction(
      () => document.querySelector('[data-copt-mode="flow_calibration_mode"][data-cval="on"]')?.classList.contains('on'),
      { timeout: 6000 }
    );
    await page.waitForTimeout(300);

    // Toggle Preheat on H2D: enabled + 110C bed + 55C chamber
    await page.click('#pd-opt-preheat');
    await page.waitForSelector('#pd-heat-tog', { timeout: 5000 });
    const h2dHeatAlreadyOn = await page.locator('#pd-heat-tog').evaluate((el) => el.classList.contains('on'));
    if (!h2dHeatAlreadyOn) {
      await page.click('#pd-heat-tog');
    }
    await page.waitForFunction(() => document.getElementById('pd-heat-tog')?.classList.contains('on'), { timeout: 5000 });
    await page.click('[data-htemp="110"]');
    await page.waitForFunction(() => document.querySelector('[data-htemp="110"]')?.classList.contains('on'), { timeout: 5000 });
    if (await page.locator('[data-chmtemp="55"]').count()) {
      await page.click('[data-chmtemp="55"]');
      await page.waitForFunction(() => document.querySelector('[data-chmtemp="55"]')?.classList.contains('on'), { timeout: 5000 });
    }
    await page.waitForTimeout(300);

    // Toggle Printer Timelapse ON for H2D
    await page.click('#pd-opt-video');
    await page.waitForSelector('[data-og-timelapse="1"]', { timeout: 5000 });
    const h2dTlAlreadyOn = await page.locator('[data-og-timelapse="1"] .pl-chk').evaluate((el) => el.classList.contains('on'));
    if (!h2dTlAlreadyOn) {
      await page.click('[data-og-timelapse="1"]');
    }
    await page.waitForFunction(() => document.querySelector('[data-og-timelapse="1"] .pl-chk')?.classList.contains('on'), { timeout: 5000 });
    await page.waitForTimeout(300);

    await page.click('#pd-close');
    await page.waitForSelector('#print-drawer.hidden', { state: 'attached', timeout: 6000 });

    // 2. Switch to Printer B (sim-a1m) -> verify ZERO bleed from H2D's timelapse, preheat, or calibration!
    await selectPrinterViaSidebar(page, 'sim-a1m');
    await page.waitForTimeout(400);
    await page.click('#btn-top-print');
    await page.waitForSelector('#print-drawer.open:not(.hidden) #pd-opt-calib', { timeout: 10000 });
    await page.waitForTimeout(350);

    // Check Timelapse on A1m: MUST NOT inherit H2D's timelapse=true
    await page.click('#pd-opt-video');
    await page.waitForSelector('[data-og-timelapse="1"]', { timeout: 5000 });
    const a1mTimelapseOn = await page.locator('[data-og-timelapse="1"] .pl-chk').evaluate((el) => el.classList.contains('on'));
    assert(!a1mTimelapseOn, 'J8: Printer B (sim-a1m) inherited Printer A (sim-h2d) timelapse=true!');

    // Check Preheat on A1m: MUST NOT inherit H2D's preheat enabled=true
    await page.click('#pd-opt-preheat');
    await page.waitForSelector('#pd-heat-tog', { timeout: 5000 });
    const a1mPreheatOn = await page.locator('#pd-heat-tog').evaluate((el) => el.classList.contains('on'));
    assert(!a1mPreheatOn, 'J8: Printer B (sim-a1m) inherited Printer A (sim-h2d) preheat enabled=true!');

    // Check Calibration on A1m: MUST NOT inherit H2D's bed_leveling_mode=off (A1m default bed_leveling=true)
    await page.click('#pd-opt-calib');
    await page.waitForSelector('[data-copt="bed_leveling"]', { timeout: 6000 });
    const a1mBedLevelOn = await page.locator('[data-copt="bed_leveling"] .pl-chk').evaluate((el) => el.classList.contains('on'));
    assert(a1mBedLevelOn, 'J8: Printer B (sim-a1m) inherited Printer A (sim-h2d) bed_leveling=off!');

    await page.click('#pd-close');
    await page.waitForSelector('#print-drawer.hidden', { state: 'attached', timeout: 6000 });

    // 3. Switch back to Printer A (sim-h2d) -> verify H2D preheat (110C) & timelapse stayed intact (unclamped by A1m's 80C!)
    await selectPrinterViaSidebar(page, 'sim-h2d');
    await page.waitForTimeout(400);
    await page.click('#btn-top-print');
    await page.waitForSelector('#print-drawer.open:not(.hidden) #pd-opt-preheat', { timeout: 10000 });
    await page.click('#pd-opt-preheat');
    await page.waitForSelector('#pd-heat-tog', { timeout: 5000 });
    const h2dPreheatKept = await page.evaluate(() => ({
      on: Boolean(document.getElementById('pd-heat-tog')?.classList.contains('on')),
      temp110: Boolean(document.querySelector('[data-htemp="110"]')?.classList.contains('on')),
    }));
    assert(h2dPreheatKept.on && h2dPreheatKept.temp110, `J8: H2D preheat bled or clamped after visiting A1m: ${JSON.stringify(h2dPreheatKept)}`);

    await page.click('#pd-opt-video');
    await page.waitForSelector('[data-og-timelapse="1"]', { timeout: 5000 });
    const h2dTimelapseKept = await page.locator('[data-og-timelapse="1"] .pl-chk').evaluate((el) => el.classList.contains('on'));
    assert(h2dTimelapseKept, 'J8: H2D timelapse did not stay enabled after switching to A1m and back!');
    await page.click('#pd-close');
    await page.waitForSelector('#print-drawer.hidden', { state: 'attached', timeout: 6000 });

    // 4. Full page.reload() -> verify H2D calibration persisted intact!
    await page.reload({ waitUntil: 'networkidle' });
    await page.waitForSelector('#loading-overlay', { state: 'hidden', timeout: 20000 });
    await page.waitForSelector('.proj-group', { timeout: 10000 });
    await clickPlateCard(page, ALPINE_P1);
    await page.waitForSelector('#canvas-progress', { state: 'hidden', timeout: 12000 });
    await selectPrinterViaSidebar(page, 'sim-h2d');
    await page.waitForTimeout(400);

    await page.click('#btn-top-print');
    await page.waitForSelector('#print-drawer.open:not(.hidden) #pd-opt-calib', { timeout: 10000 });
    await page.click('#pd-opt-calib');
    await page.waitForSelector('[data-copt-mode="bed_leveling_mode"][data-cval="off"]', { timeout: 6000 });
    const h2dCalibAfterReload = await page.evaluate(() => ({
      bedLevelOff: Boolean(document.querySelector('[data-copt-mode="bed_leveling_mode"][data-cval="off"]')?.classList.contains('on')),
      flowOn: Boolean(document.querySelector('[data-copt-mode="flow_calibration_mode"][data-cval="on"]')?.classList.contains('on')),
    }));
    assert(
      h2dCalibAfterReload.bedLevelOff && h2dCalibAfterReload.flowOn,
      `J8: H2D calibration did not persist after reload: ${JSON.stringify(h2dCalibAfterReload)}`
    );
    await page.click('#pd-close');
    await page.waitForSelector('#print-drawer.hidden', { state: 'attached', timeout: 6000 });

    // Restore sim-p1s for cleanliness
    await selectPrinterViaSidebar(page, 'sim-p1s');
    return {
      a1mTimelapseOn,
      a1mPreheatOn,
      a1mBedLevelOn,
      h2dPreheatKept,
      h2dTimelapseKept,
      h2dCalibAfterReload,
    };
  });
  if (r8) journeyResults.push(r8);

  if (JOURNEY_FILTER) {
    const unmatched = [...JOURNEY_FILTER].filter((t) => !matchedJourneyFilters.has(t));
    assert(unmatched.length === 0, `JOURNEYS filter matched nothing for: ${unmatched.join(', ')}`);
  }
  assert(journeyResults.length > 0, 'No journeys executed');

  console.log(JSON.stringify({
    ok: true,
    passed_count: journeyResults.length,
    video_dir: VIDEO_DIR || null,
    journeys: journeyResults,
  }, null, 2));
} finally {
  await cleanupResources();
}
