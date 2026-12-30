#!/usr/bin/env node
/**
 * Tier 4 Visual Archetype Renderer (Playwright Headless Chromium + real BamBuild 3D Sliced View).
 * Reads manifest JSON on stdin:
 *   { engine_id, out_dir, cases: [{ id, key, fixture, baseline_path, mutated_path, detail }] }
 * Spins up an isolated ephemeral BamBuild workspace server, renders each baseline & mutated
 * .gcode.3mf in the real Three.js slice_engine.js, computes exact pixel diff %, saves PNGs,
 * and generates a self-contained HTML contact sheet (`gallery.html`).
 */
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, '../..');

function pickPython() {
  const venvPy = path.join(os.homedir(), 'venvs', 'bsgui', 'bin', 'python');
  if (fs.existsSync(venvPy)) return venvPy;
  return 'python3';
}

async function loadPlaywright() {
  if (process.env.PLAYWRIGHT_MODULE) {
    return import(pathToFileURL(process.env.PLAYWRIGHT_MODULE).href);
  }
  try {
    return await import('playwright');
  } catch (_) {
    const npxRoot = path.join(os.homedir(), '.npm', '_npx');
    if (fs.existsSync(npxRoot)) {
      for (const entry of fs.readdirSync(npxRoot)) {
        const cand = path.join(npxRoot, entry, 'node_modules', 'playwright', 'index.mjs');
        if (fs.existsSync(cand)) return import(pathToFileURL(cand).href);
      }
    }
    throw new Error('Playwright not found. Set PLAYWRIGHT_MODULE or install playwright.');
  }
}

function getFreePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.listen(0, '127.0.0.1', () => {
      const { port } = srv.address();
      srv.close(() => resolve(port));
    });
    srv.on('error', reject);
  });
}

async function waitForHealth(baseUrl, timeoutMs = 20000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const r = await fetch(`${baseUrl}/api/state`);
      if (r.ok) return true;
    } catch (_) {}
    await new Promise((r) => setTimeout(r, 200));
  }
  throw new Error(`Ephemeral workspace server did not respond at ${baseUrl}`);
}

function escHtml(s) {
  return String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

async function main() {
  const manifest = JSON.parse(fs.readFileSync(0, 'utf8'));
  const outDir = path.resolve(manifest.out_dir);
  fs.mkdirSync(outDir, { recursive: true });
  const cases = manifest.cases || [];

  const port = await getFreePort();
  const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), 'bam-vis-state-'));
  const baseUrl = `http://127.0.0.1:${port}`;
  const py = pickPython();
  const srvProc = spawn(
    py,
    ['-m', 'workspace.server', '--host', '127.0.0.1', '--port', String(port)],
    {
      cwd: REPO_ROOT,
      env: {
        ...process.env,
        PYTHONPATH: REPO_ROOT,
        BAM_STATE_DIR: stateDir,
        BAM_WORK_DIR: path.join(stateDir, 'work'),
        BAM_SESSION_FILE: path.join(stateDir, 'session.json'),
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    },
  );

  let browser = null;
  try {
    await waitForHealth(baseUrl);
    const { chromium } = await loadPlaywright();
    browser = await chromium.launch({
      headless: true,
      args: [
        '--use-gl=angle',
        '--use-angle=swiftshader',
        '--enable-unsafe-swiftshader',
        '--ignore-gpu-blocklist',
      ],
    });
    const ctx = await browser.newContext({ viewport: { width: 960, height: 640 }, deviceScaleFactor: 1 });
    const page = await ctx.newPage();
    // Hide side panels from frame 0 so auto-fit framing is 100% deterministic across Baseline & Mutated renders
    await page.addInitScript(() => {
      const style = document.createElement('style');
      style.textContent = '#left-panel, #right-panel { display: none !important; }';
      (document.head || document.documentElement).appendChild(style);
    });

    const captureSlice = async (filePath, outPng, colorMode = 'feature') => {
      const openRes = await fetch(`${baseUrl}/api/open`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ file: filePath, mode: 'slice', world: 'print' }),
      });
      if (!openRes.ok) {
        throw new Error(`POST /api/open failed (${openRes.status}) for ${filePath}`);
      }
      await page.goto(baseUrl, { waitUntil: 'domcontentloaded', timeout: 25000 });
      await page.waitForFunction(() => {
        const cur = document.getElementById('loading-overlay');
        const c = document.querySelector('#print-host canvas');
        return (!cur || cur.classList.contains('hidden')) && c && c.width > 100;
      }, { timeout: 25000 });
      await page.evaluate(() => {
        document.querySelector('#top-plate-mode [data-pview="3d_sliced"]')?.click();
      });
      await page.waitForTimeout(900);
      if (colorMode && colorMode !== 'feature') {
        await page.evaluate((cm) => {
          document.getElementById('btn-color-menu')?.click();
          document.querySelector(`#color-menu-pop [data-cm="${cm}"]`)?.click();
        }, colorMode);
      }
      await page.evaluate(() => {
        for (const id of ['topbar', 'slice-v-rail', 'slice-prog-bar', 'canvas-top-left-hud', 'canvas-top-right-hud', 'canvas-hud', 'canvas-top-stack', 'canvas-bottom-dock', 'color-menu-pop', 'slice-legend']) {
          const el = document.getElementById(id);
          if (el) el.style.visibility = 'hidden';
        }
      });
      await page.waitForTimeout(1400);
      await page.screenshot({ path: outPng, type: 'png' });
    };

    const computeDiffPct = async (pngA, pngB) => {
      const b64A = fs.readFileSync(pngA).toString('base64');
      const b64B = fs.readFileSync(pngB).toString('base64');
      return page.evaluate(async ([a, b]) => {
        const load = (src) => new Promise((res, rej) => {
          const img = new Image();
          img.onload = () => res(img);
          img.onerror = rej;
          img.src = `data:image/png;base64,${src}`;
        });
        const [ia, ib] = await Promise.all([load(a), load(b)]);
        const w = Math.min(ia.width, ib.width);
        const h = Math.min(ia.height, ib.height);
        const c1 = document.createElement('canvas'); c1.width = w; c1.height = h;
        const c2 = document.createElement('canvas'); c2.width = w; c2.height = h;
        const x1 = c1.getContext('2d'); x1.drawImage(ia, 0, 0, w, h);
        const x2 = c2.getContext('2d'); x2.drawImage(ib, 0, 0, w, h);
        const d1 = x1.getImageData(0, 0, w, h).data;
        const d2 = x2.getImageData(0, 0, w, h).data;
        let diffPx = 0;
        let nonBgPx = 0;
        const total = w * h;
        for (let i = 0; i < d1.length; i += 4) {
          const dr = Math.abs(d1[i] - d2[i]);
          const dg = Math.abs(d1[i + 1] - d2[i + 1]);
          const db = Math.abs(d1[i + 2] - d2[i + 2]);
          if (dr + dg + db > 18) diffPx += 1;
          if (d2[i] + d2[i + 1] + d2[i + 2] > 90) nonBgPx += 1;
        }
        return {
          diff_pct: Number(((diffPx * 100) / Math.max(1, total)).toFixed(3)),
          non_bg_pct: Number(((nonBgPx * 100) / Math.max(1, total)).toFixed(2)),
        };
      }, [b64A, b64B]);
    };

    const baselineCache = new Map();
    const results = [];
    for (const c of cases) {
      const colorMode = c.id.includes('speed') ? 'speed' : 'feature';
      const baseKey = `${c.baseline_path}|${colorMode}`;
      let basePng = baselineCache.get(baseKey);
      if (!basePng) {
        basePng = path.join(outDir, `base_${c.fixture}_${colorMode}.png`);
        await captureSlice(c.baseline_path, basePng, colorMode);
        baselineCache.set(baseKey, basePng);
      }
      const mutPng = path.join(outDir, `${c.id}.png`);
      await captureSlice(c.mutated_path, mutPng, colorMode);
      const metrics = await computeDiffPct(basePng, mutPng);
      const expectMode = c.visual_expect || 'diff';
      const ok = expectMode === 'preserve'
        ? (metrics.non_bg_pct > 1.0 && metrics.diff_pct < 2.0)
        : (metrics.non_bg_pct > 1.0 && metrics.diff_pct > 0.01);
      results.push({
        id: c.id,
        key: c.key,
        fixture: c.fixture,
        color_mode: colorMode,
        ok,
        diff_pct: metrics.diff_pct,
        non_bg_pct: metrics.non_bg_pct,
        baseline_png: path.basename(basePng),
        mutated_png: path.basename(mutPng),
        detail: c.detail || '',
      });
    }

    // Generate clean self-contained HTML contact sheet
    const cardsHtml = results.map((r) => (
      `<div class="card ${r.ok ? 'pass' : 'fail'}">`
      + `<div class="head"><strong>${escHtml(r.id)}</strong><span class="tag">${escHtml(r.key)}</span><span class="stat">${r.ok ? 'PASS' : 'FAIL'} · diff ${r.diff_pct}%</span></div>`
      + `<div class="sub">${escHtml(r.detail)} (${escHtml(r.fixture)}, mode=${escHtml(r.color_mode)})</div>`
      + `<div class="pair">`
      + `<figure><img src="${escHtml(r.baseline_png)}" alt="Baseline"/><figcaption>Baseline</figcaption></figure>`
      + `<figure><img src="${escHtml(r.mutated_png)}" alt="${escHtml(r.id)}"/><figcaption>${escHtml(r.id)}</figcaption></figure>`
      + `</div></div>`
    )).join('\n');

    const html = (
      `<!doctype html><html lang="en"><head><meta charset="utf-8"/><title>BamBuild Visual Archetypes — ${escHtml(manifest.engine_id)}</title>`
      + `<style>body{margin:0;padding:20px;background:#0e121a;color:#e5e7eb;font-family:-apple-system,BlinkMacSystemFont,sans-serif}`
      + `h1{margin:0 0 14px;font-size:20px}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(520px,1fr));gap:14px}`
      + `.card{background:#161c27;border:1px solid #2a3345;border-radius:12px;padding:12px}.card.fail{border-color:#ef4444}`
      + `.head{display:flex;align-items:center;gap:8px;margin-bottom:4px}.tag{font-size:11px;background:#243044;padding:2px 7px;border-radius:99px;color:#93c5fd}`
      + `.stat{margin-left:auto;font-size:12px;font-weight:700}.card.pass .stat{color:#4ade80}.card.fail .stat{color:#f87171}`
      + `.sub{font-size:12px;color:#9ca3af;margin-bottom:8px}.pair{display:grid;grid-template-columns:1fr 1fr;gap:8px}`
      + `figure{margin:0}img{width:100%;border-radius:8px;border:1px solid #2a3345;display:block}figcaption{font-size:11px;color:#9ca3af;margin-top:4px;text-align:center}</style>`
      + `</head><body><h1>BamBuild Visual Archetypes — ${escHtml(manifest.engine_id)}</h1><div class="grid">${cardsHtml}</div></body></html>`
    );
    const galleryPath = path.join(outDir, 'gallery.html');
    fs.writeFileSync(galleryPath, html, 'utf8');

    const passed = results.filter((r) => r.ok).length;
    const failed = results.length - passed;
    process.stdout.write(JSON.stringify({
      ok: failed === 0,
      tested: results.length,
      passed,
      failed,
      gallery_html: galleryPath,
      results,
    }));
  } finally {
    if (browser) { try { await browser.close(); } catch (_) {} }
    try { srvProc.kill('SIGTERM'); } catch (_) {}
    try { fs.rmSync(stateDir, { recursive: true, force: true }); } catch (_) {}
  }
}

main().catch((err) => {
  process.stderr.write(String(err?.stack || err) + '\n');
  process.exit(1);
});
