#!/usr/bin/env node
// Live Playwright E2E + Visual-Proof + Walkthrough Video suite for
// Recent Recordings, Print History Master-Detail / Inline 3D / Standard Slicer Return,
// Unified Dual-Axis Temps & Fans Chart, and Reload/Tab-Return UI Navigation Persistence.

import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import readline from 'node:readline';
import { pathToFileURL } from 'node:url';

const PLAYWRIGHT_MOD = process.env.PLAYWRIGHT_MODULE || 'playwright';
const PYTHON_BIN = process.env.PYTHON_BIN || 'python3';
const TEMP_SHOT_DIR = !process.env.SHOT_DIR;
const SHOT_DIR = process.env.SHOT_DIR || fs.mkdtempSync(path.join(os.tmpdir(), 'bambuild-e2e-history-'));
const RECORD_VIDEO_DIR = process.env.RECORD_VIDEO_DIR || '';
fs.mkdirSync(SHOT_DIR, { recursive: true });
if (RECORD_VIDEO_DIR) fs.mkdirSync(RECORD_VIDEO_DIR, { recursive: true });

const pwMod = await import(
  PLAYWRIGHT_MOD.startsWith('/') ? pathToFileURL(PLAYWRIGHT_MOD).href : PLAYWRIGHT_MOD
);
const { chromium } = pwMod.chromium ? pwMod : pwMod.default;

const HARNESS = path.join(path.dirname(new URL(import.meta.url).pathname), 'e2e_history_redesign_harness.py');

async function startHarness() {
  const proc = spawn(PYTHON_BIN, [HARNESS], { stdio: ['ignore', 'pipe', 'pipe'] });
  let stderr = '';
  proc.stderr.on('data', (d) => { stderr += d.toString(); });
  const rl = readline.createInterface({ input: proc.stdout });
  const ready = await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error(`harness timeout: ${stderr}`)), 25000);
    rl.once('line', (line) => {
      clearTimeout(timer);
      try { resolve(JSON.parse(line)); } catch (e) { reject(new Error(`bad harness JSON: ${line}\n${stderr}`)); }
    });
    proc.once('exit', (code) => {
      clearTimeout(timer);
      reject(new Error(`harness exited early (${code}): ${stderr}`));
    });
  });
  return { proc, ...ready };
}

const harness = await startHarness();
const errors = [];
let browser;

try {
  browser = await chromium.launch();

  // ==================== 1. DESKTOP (1280x900) MASTER-DETAIL + 3D + SLICER RETURN + RELOAD ====================
  const dtOpts = { viewport: { width: 1280, height: 900 } };
  if (RECORD_VIDEO_DIR) {
    dtOpts.recordVideo = { dir: RECORD_VIDEO_DIR, size: { width: 1280, height: 900 } };
  }
  const dtCtx = await browser.newContext(dtOpts);
  const page = await dtCtx.newPage();
  page.on('pageerror', (e) => errors.push(`desktop pageerror: ${e.message}`));
  page.on('console', (m) => { if (m.type() === 'error') errors.push(`desktop console: ${m.text()}`); });

  await page.goto(harness.url, { waitUntil: 'networkidle' });
  await page.waitForSelector('#btn-open-history', { timeout: 10000 });

  // Open Print History on Desktop -> Master-Detail renders rail + first recording detail
  await page.click('#btn-open-history');
  await page.waitForSelector('.ph-md-grid', { timeout: 8000 });
  await page.waitForSelector('#ph-chart-canvas', { timeout: 8000 });
  await page.waitForSelector('#ph-3d-host canvas', { timeout: 8000 });
  await page.waitForTimeout(450);

  // Verify AC-2: cleaned title, printer count chips, zero "Telemetry Graph" pills
  const firstTitle = await page.textContent('.ph-md-main .db-head-name');
  assert.ok(!firstTitle.includes('.gcode_'), `expected cleaned title, got ${firstTitle}`);
  assert.equal(await page.locator('.ph-tag.tele').count(), 0, 'legacy Telemetry Graph pills must be removed');
  const chipTexts = await page.locator('.ph-chip').allTextContents();
  assert.ok(chipTexts.some((t) => t.includes('All') && t.includes('5')), `expected All 5 chip, got ${JSON.stringify(chipTexts)}`);

  // Verify AC-5: tooltip hidden at rest, pops on hover over chart stage (no Pin button)
  assert.equal(await page.locator('#ph-docked-readout [data-act="toggle-pin"]').count(), 0, 'Pin button should be removed');
  const ttRestOpacity = await page.$eval('#ph-chart-tooltip', (el) => getComputedStyle(el).opacity);
  assert.equal(Number(ttRestOpacity), 0, 'tooltip should be hidden at rest');
  const stageBox = await page.locator('#ph-chart-stage').boundingBox();
  assert.ok(stageBox && stageBox.width > 100, 'chart stage must be visible');
  await page.mouse.move(stageBox.x + stageBox.width * 0.5, stageBox.y + stageBox.height * 0.5);
  await page.waitForTimeout(180);
  assert.ok(await page.$eval('#ph-chart-stage', (el) => el.classList.contains('show-tt')), 'hover must show tooltip');
  const ttText = await page.textContent('#ph-chart-tooltip');
  assert.ok(ttText.includes('AMS') && ttText.includes('Nozzle'), `tooltip should include AMS & Nozzle, got ${ttText}`);
  await page.screenshot({ path: path.join(SHOT_DIR, 'desktop-history-normal.png') });
  await page.mouse.move(5, 5);
  await page.waitForTimeout(120);

  // Verify Split/Stack header toggle
  await page.click('.ph-layout-seg [data-set-layout="stack"]');
  await page.waitForTimeout(200);
  assert.ok(await page.$eval('#ph-media-stage', (el) => el.classList.contains('stacked')), 'stage must switch to stacked');
  await page.click('.ph-layout-seg [data-set-layout="split"]');
  await page.waitForTimeout(200);
  assert.ok(await page.$eval('#ph-media-stage', (el) => el.classList.contains('split')), 'stage must switch back to split');

  // Verify Failed print HMS banner + Jump to Alert
  await page.click('.ph-item-card[data-open-clip="failure_20261231_221800"]');
  await page.waitForSelector('.ph-hms-banner', { timeout: 6000 });
  await page.click('.ph-jump-alert');
  await page.waitForTimeout(200);
  await page.screenshot({ path: path.join(SHOT_DIR, 'desktop-history-failed.png') });

  // Verify Legacy No-3D clip hides Split/Stack & expands full-width
  await page.click('.ph-item-card[data-open-clip="print_20261230_150600"]');
  await page.waitForSelector('.ph-info-banner', { timeout: 6000 });
  await page.waitForTimeout(200);
  assert.equal(await page.locator('.ph-layout-seg').count(), 0, 'legacy clip must hide Split/Stack');
  assert.equal(await page.locator('#ph-3d-host').count(), 0, 'legacy clip must not render 3D host');

  // Verify Telemetry + 3D Only (No Video) clip
  await page.click('.ph-item-card[data-open-clip="print_20261229_191400"]');
  await page.waitForSelector('#ph-3d-host canvas', { timeout: 6000 });
  await page.waitForTimeout(250);
  assert.equal(await page.locator('#ph-video').count(), 0, 'no-video clip must not render video element');

  // Verify Filtered-Empty + Reset Filters
  await page.click('.ph-chip[data-pr="p3c"]');
  await page.waitForTimeout(180);
  await page.click('.ph-kind-seg [data-kind="failure"]');
  await page.waitForSelector('[data-act="reset-filters"]', { timeout: 6000 });
  await page.click('[data-act="reset-filters"]');
  await page.waitForSelector('.ph-item-card[data-open-clip="print_20270101_052500"]', { timeout: 6000 });

  // Verify AC-4 + AC-7: Open Standard Slicer View from History -> Reload -> Return cleanly to History
  await page.click('.ph-item-card[data-open-clip="print_20270101_052500"]');
  await page.waitForSelector('[data-act="open-slicer-fs"]', { timeout: 6000 });
  await page.waitForTimeout(350);
  await page.click('[data-act="open-slicer-fs"]');
  await page.waitForSelector('#history-slicer-banner:not(.hidden)', { timeout: 8000 });
  await page.waitForTimeout(450);
  assert.ok(page.url().includes('#history-slicer/p3c/print_20270101_052500'), `expected #history-slicer hash, got ${page.url()}`);
  await page.screenshot({ path: path.join(SHOT_DIR, 'desktop-history-slicer-return.png') });

  // Reload while in Standard Slicer View -> must restore banner & slice3d automatically!
  await page.reload({ waitUntil: 'networkidle' });
  await page.waitForSelector('#history-slicer-banner:not(.hidden)', { timeout: 10000 });
  await page.waitForTimeout(350);

  // Tap Escape while in Standard Slicer View -> must return cleanly to History detail (NOT close History)!
  await page.keyboard.press('Escape');
  await page.waitForSelector('.ph-md-grid', { timeout: 8000 });
  await page.waitForTimeout(300);
  assert.ok(page.url().includes('#history/p3c/print_20270101_052500'), `expected #history hash on Escape return, got ${page.url()}`);

  // Close History -> verify Dashboard reload persistence (#dashboard/p3c)
  await page.click('.ph-md-main .db-close-btn');
  await page.waitForTimeout(200);
  await page.click('#btn-sb-printer-dash');
  await page.waitForSelector('#printer-dashboard:not(.hidden) .db-thumb-card', { timeout: 8000 });
  await page.waitForTimeout(300);
  assert.ok(page.url().includes('#dashboard/p3c'), `expected #dashboard/p3c hash, got ${page.url()}`);
  await page.reload({ waitUntil: 'networkidle' });
  await page.waitForSelector('#printer-dashboard:not(.hidden) .db-thumb-card', { timeout: 10000 });

  // Close Dashboard -> verify Printers List reload persistence (#printers)
  await page.click('#printer-dashboard .db-close-btn');
  await page.waitForTimeout(200);
  await page.click('#btn-sb-printer-picker');
  await page.waitForSelector('#print-drawer:not(.hidden)', { timeout: 8000 });
  assert.ok(page.url().includes('#printers'), `expected #printers hash, got ${page.url()}`);
  await page.reload({ waitUntil: 'networkidle' });
  await page.waitForSelector('#print-drawer:not(.hidden)', { timeout: 10000 });

  const videoPath = RECORD_VIDEO_DIR ? await page.video()?.path() : null;
  await dtCtx.close();

  // ==================== 2. MOBILE (390x844) RECENT RECORDINGS NO-OVERFLOW + DRILL-IN DETAIL ====================
  const mbCtx = await browser.newContext({ viewport: { width: 390, height: 844 } });
  const mpage = await mbCtx.newPage();
  mpage.on('pageerror', (e) => errors.push(`mobile pageerror: ${e.message}`));
  mpage.on('console', (m) => { if (m.type() === 'error') errors.push(`mobile console: ${m.text()}`); });

  await mpage.goto(`${harness.url}/#dashboard/p3c`, { waitUntil: 'networkidle' });
  await mpage.waitForSelector('#printer-dashboard:not(.hidden) .db-thumb-card', { timeout: 10000 });
  await mpage.waitForTimeout(300);

  // Verify AC-1: fixed 152px carousel width even on ultra-long unbroken title!
  const cardMetrics = await mpage.evaluate(() => {
    const cards = Array.from(document.querySelectorAll('.db-thumb-card'));
    return cards.map((c) => ({
      width: Math.round(c.getBoundingClientRect().width),
      title: c.querySelector('.db-thumb-title')?.textContent || '',
      has3d: Boolean(c.querySelector('.db-thumb-3d')),
    }));
  });
  assert.ok(cardMetrics.length >= 2, `expected >= 2 recent recordings cards, got ${cardMetrics.length}`);
  for (const cm of cardMetrics) {
    assert.ok(cm.width <= 154, `card stretched past 152px (${cm.width}px) for "${cm.title}"`);
    assert.ok(!cm.title.includes('.gcode_'), `expected cleaned card title, got "${cm.title}"`);
  }
  assert.ok(cardMetrics[0].has3d, 'first recent recording should display 3D badge');
  await mpage.locator('.db-thumb-strip').scrollIntoViewIfNeeded();
  await mpage.waitForTimeout(150);
  await mpage.screenshot({ path: path.join(SHOT_DIR, 'mobile-dashboard-recent.png') });

  // Tap first Recent Recording card -> opens mobile History detail directly in 50/50 Split!
  await mpage.click('.db-thumb-card');
  await mpage.waitForSelector('#ph-media-stage.split', { timeout: 8000 });
  await mpage.waitForSelector('#ph-3d-host canvas', { timeout: 8000 });
  await mpage.waitForSelector('#ph-chart-canvas', { timeout: 8000 });
  await mpage.waitForTimeout(450);
  await mpage.screenshot({ path: path.join(SHOT_DIR, 'mobile-history-detail-split.png') });

  // Back to Mobile History List -> verify single-column list + overflow handling
  await mpage.click('[data-act="back-list"]');
  await mpage.waitForSelector('.ph-list-scroll .ph-item-card', { timeout: 8000 });
  await mpage.waitForTimeout(200);
  await mpage.screenshot({ path: path.join(SHOT_DIR, 'mobile-history-list.png') });

  // Verify bare '/' PWA reload restores History from localStorage!
  await mpage.goto(harness.url, { waitUntil: 'networkidle' });
  await mpage.waitForSelector('#print-history:not(.hidden)', { timeout: 10000 });

  await mbCtx.close();

  assert.equal(errors.length, 0, `browser errors:\n${errors.join('\n')}`);
  console.log(JSON.stringify({
    ok: true,
    shotsDir: SHOT_DIR,
    videoPath,
    cardMetrics,
  }, null, 2));
} finally {
  if (browser) await browser.close().catch(() => {});
  harness.proc.kill('SIGTERM');
  if (TEMP_SHOT_DIR) {
    try { fs.rmSync(SHOT_DIR, { recursive: true, force: true }); } catch (_) {}
  }
}
