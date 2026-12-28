#!/usr/bin/env node
/**
 * Deterministic 60fps 1080p launch film renderer for BamBuild.
 *
 * Serves the repository root over an ephemeral loopback HTTP server, drives
 * scripts/promo_stage.html via window.__setTime(tSec) in headless Chromium,
 * pipes raw PNG frames directly into ffmpeg, and produces:
 *   - docs/media/bambuild-launch.mp4   (H.264, yuv420p, faststart)
 *   - docs/media/bambuild-launch.webm  (VP9, compact web fallback)
 *   - docs/shots/video-poster.webp     (t=5.6s mid-wipe poster, Pillow WebP q=90)
 */

import http from 'node:http';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawn, spawnSync } from 'node:child_process';
import { fileURLToPath, pathToFileURL } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const REPO_ROOT = path.resolve(__dirname, '..');

const WIDTH = 1920;
const HEIGHT = 1080;
const FPS = 60;
const DURATION_SEC = 24;
const TOTAL_FRAMES = FPS * DURATION_SEC; // 1440 frames
const POSTER_TIME_SEC = 5.6;
const POSTER_FRAME = Math.round(POSTER_TIME_SEC * FPS); // frame 336

const OUT_MEDIA_DIR = path.join(REPO_ROOT, 'docs', 'media');
const OUT_MP4 = path.join(OUT_MEDIA_DIR, 'bambuild-launch.mp4');
const OUT_WEBM = path.join(OUT_MEDIA_DIR, 'bambuild-launch.webm');
const OUT_POSTER = path.join(REPO_ROOT, 'docs', 'shots', 'video-poster.webp');

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.webp': 'image/webp',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.json': 'application/json; charset=utf-8',
  '.mp4': 'video/mp4',
  '.webm': 'video/webm',
};

function resolveFfmpeg() {
  if (process.env.FFMPEG_BIN) return process.env.FFMPEG_BIN;
  if (fs.existsSync('/opt/homebrew/bin/ffmpeg')) return '/opt/homebrew/bin/ffmpeg';
  return 'ffmpeg';
}

function resolvePython() {
  if (process.env.PYTHON_BIN) return process.env.PYTHON_BIN;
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
    // Fallback to npx cache if Playwright was previously installed via npx
    const npxRoot = path.join(os.homedir(), '.npm', '_npx');
    if (fs.existsSync(npxRoot)) {
      for (const entry of fs.readdirSync(npxRoot)) {
        const candidate = path.join(npxRoot, entry, 'node_modules', 'playwright', 'index.mjs');
        if (fs.existsSync(candidate)) {
          return import(pathToFileURL(candidate).href);
        }
      }
    }
    throw new Error('Playwright module not found. Set PLAYWRIGHT_MODULE or install playwright.');
  }
}

function startStaticServer(rootDir) {
  return new Promise((resolve, reject) => {
    const server = http.createServer((req, res) => {
      try {
        const urlPath = decodeURIComponent((req.url || '/').split('?')[0]);
        const safePath = path.normalize(urlPath).replace(/^(\.\.[/\\])+/, '');
        const fullPath = path.join(rootDir, safePath);
        if (!fullPath.startsWith(rootDir) || !fs.existsSync(fullPath) || fs.statSync(fullPath).isDirectory()) {
          res.writeHead(404);
          res.end('Not found');
          return;
        }
        const ext = path.extname(fullPath).toLowerCase();
        res.writeHead(200, { 'Content-Type': MIME[ext] || 'application/octet-stream' });
        fs.createReadStream(fullPath).pipe(res);
      } catch (err) {
        res.writeHead(500);
        res.end(String(err));
      }
    });
    server.on('error', reject);
    server.listen(0, '127.0.0.1', () => {
      const addr = server.address();
      resolve({ server, baseUrl: `http://127.0.0.1:${addr.port}` });
    });
  });
}

function writeChunk(stream, buf) {
  return new Promise((resolve, reject) => {
    const onError = (err) => {
      stream.off('drain', onDrain);
      reject(err);
    };
    const onDrain = () => {
      stream.off('error', onError);
      resolve();
    };
    stream.once('error', onError);
    if (stream.write(buf)) {
      stream.off('error', onError);
      resolve();
    } else {
      stream.once('drain', onDrain);
    }
  });
}

async function main() {
  fs.mkdirSync(OUT_MEDIA_DIR, { recursive: true });
  fs.mkdirSync(path.dirname(OUT_POSTER), { recursive: true });

  const ffmpegBin = resolveFfmpeg();
  const pythonBin = resolvePython();
  const { chromium } = await loadPlaywright();
  const { server, baseUrl } = await startStaticServer(REPO_ROOT);

  console.log(`[promo] Serving ${REPO_ROOT} at ${baseUrl}`);
  console.log(`[promo] Rendering ${TOTAL_FRAMES} frames (${WIDTH}x${HEIGHT} @ ${FPS}fps, ${DURATION_SEC}s)`);

  const t0 = Date.now();
  let browser;
  const posterTmpPng = path.join(os.tmpdir(), `bambuild-poster-${process.pid}.png`);

  try {
    browser = await chromium.launch({
      headless: true,
      args: [
        '--disable-gpu-vsync',
        '--font-render-hinting=none',
        '--force-color-profile=srgb',
      ],
    });

    const context = await browser.newContext({
      viewport: { width: WIDTH, height: HEIGHT },
      deviceScaleFactor: 1,
    });
    const page = await context.newPage();

    page.on('pageerror', (err) => {
      console.error('[promo] Page error:', err);
    });

    await page.goto(`${baseUrl}/scripts/promo_stage.html`, { waitUntil: 'networkidle' });

    // Wait for fonts and all images to decode cleanly
    await page.evaluate(async () => {
      if (document.fonts && document.fonts.ready) {
        await document.fonts.ready;
      }
      const imgs = Array.from(document.querySelectorAll('img'));
      await Promise.all(
        imgs.map((img) => {
          if (img.complete && img.naturalWidth > 0) return Promise.resolve();
          return new Promise((res, rej) => {
            img.addEventListener('load', res, { once: true });
            img.addEventListener('error', () => rej(new Error(`Failed to load ${img.src}`)), { once: true });
          });
        })
      );
      if (typeof window.__setTime !== 'function') {
        throw new Error('window.__setTime is not defined on promo_stage.html');
      }
    });

    // Spawn ffmpeg for H.264 MP4 piped directly from raw PNG frames
    const ffMp4 = spawn(
      ffmpegBin,
      [
        '-y',
        '-f', 'image2pipe',
        '-vcodec', 'png',
        '-r', String(FPS),
        '-i', '-',
        '-c:v', 'libx264',
        '-preset', 'medium',
        '-crf', '20',
        '-pix_fmt', 'yuv420p',
        '-movflags', '+faststart',
        OUT_MP4,
      ],
      { stdio: ['pipe', 'inherit', 'pipe'] }
    );

    let ffStderr = '';
    ffMp4.stderr.on('data', (d) => { ffStderr += d.toString(); });

    const mp4Done = new Promise((resolve, reject) => {
      ffMp4.on('error', reject);
      ffMp4.on('close', (code) => {
        if (code === 0) resolve();
        else reject(new Error(`ffmpeg MP4 exited ${code}:\n${ffStderr.slice(-1500)}`));
      });
    });

    for (let i = 0; i < TOTAL_FRAMES; i += 1) {
      const tSec = i / FPS;
      await page.evaluate((ts) => window.__setTime(ts), tSec);
      const pngBuf = await page.screenshot({ type: 'png', animations: 'disabled' });
      if (i === POSTER_FRAME) {
        fs.writeFileSync(posterTmpPng, pngBuf);
      }
      await writeChunk(ffMp4.stdin, pngBuf);

      if ((i + 1) % 180 === 0 || i === TOTAL_FRAMES - 1) {
        const elapsed = ((Date.now() - t0) / 1000).toFixed(1);
        console.log(`[promo] Frame ${i + 1}/${TOTAL_FRAMES} (t=${tSec.toFixed(2)}s) — ${elapsed}s elapsed`);
      }
    }

    ffMp4.stdin.end();
    await mp4Done;
    console.log(`[promo] MP4 written: ${OUT_MP4} (${(fs.statSync(OUT_MP4).size / 1e6).toFixed(2)} MB)`);

    // Encode poster WebP via Pillow quality=90
    const pyRes = spawnSync(
      pythonBin,
      [
        '-c',
        'import sys; from PIL import Image; im = Image.open(sys.argv[1]).convert("RGB"); im.save(sys.argv[2], "WEBP", quality=90, method=6)',
        posterTmpPng,
        OUT_POSTER,
      ],
      { encoding: 'utf8' }
    );
    if (pyRes.status !== 0) {
      throw new Error(`Pillow poster encode failed: ${pyRes.stderr}`);
    }
    if (fs.existsSync(posterTmpPng)) fs.unlinkSync(posterTmpPng);
    console.log(`[promo] Poster written: ${OUT_POSTER} (${(fs.statSync(OUT_POSTER).size / 1e3).toFixed(1)} KB)`);

    // Transcode compact VP9 WebM from MP4
    const tWebm0 = Date.now();
    console.log('[promo] Encoding WebM (VP9)...');
    const webmRes = spawnSync(
      ffmpegBin,
      [
        '-y',
        '-i', OUT_MP4,
        '-c:v', 'libvpx-vp9',
        '-b:v', '0',
        '-crf', '32',
        '-cpu-used', '4',
        '-row-mt', '1',
        '-deadline', 'good',
        '-pix_fmt', 'yuv420p',
        '-an',
        OUT_WEBM,
      ],
      { encoding: 'utf8' }
    );
    if (webmRes.status !== 0) {
      throw new Error(`ffmpeg WebM failed:\n${webmRes.stderr.slice(-1500)}`);
    }
    console.log(
      `[promo] WebM written: ${OUT_WEBM} (${(fs.statSync(OUT_WEBM).size / 1e6).toFixed(2)} MB, ${((Date.now() - tWebm0) / 1000).toFixed(1)}s)`
    );

    const totalSec = ((Date.now() - t0) / 1000).toFixed(1);
    console.log(`[promo] Done in ${totalSec}s.`);
  } finally {
    if (browser) await browser.close();
    server.close();
    if (fs.existsSync(posterTmpPng)) {
      try { fs.unlinkSync(posterTmpPng); } catch (_) {}
    }
  }
}

main().catch((err) => {
  console.error('[promo] FATAL:', err);
  process.exit(1);
});
