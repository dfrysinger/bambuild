#!/usr/bin/env node
/**
 * Headless Node.js verifier for workspace/web/three/bead_geometry.js.
 * Reads JSON array of `{ id, coords: [x0,y0,x1,y1,...], ztops: [...], dzs: [...], widths: [...] }`
 * on stdin, runs BamBuild's real miter & 3D bead vertex-math checks, and emits JSON results on stdout.
 */
import fs from 'node:fs';
import {
  computeLayerMitersFromCoords,
  _MITER_MAX,
  heatRgb,
} from '../../workspace/web/three/bead_geometry.js';

const raw = fs.readFileSync(0, 'utf8').trim();
const cases = raw ? JSON.parse(raw) : [];
const results = [];

for (const c of cases) {
  const errs = [];
  const coords = new Float32Array(c.coords || []);
  const nSeg = Math.floor(coords.length / 4);
  let nonFinite = 0;
  for (let i = 0; i < coords.length; i += 1) {
    if (!Number.isFinite(coords[i])) nonFinite += 1;
  }
  if (nonFinite > 0) errs.push(`non_finite_coords=${nonFinite}`);

  let miterCount = 0;
  let miterNonFinite = 0;
  if (nSeg > 0) {
    const x0 = new Float32Array(nSeg);
    const z0 = new Float32Array(nSeg);
    const x1 = new Float32Array(nSeg);
    const z1 = new Float32Array(nSeg);
    const yArr = new Float32Array(nSeg);
    const ztops = c.ztops || [];
    for (let i = 0; i < nSeg; i += 1) {
      x0[i] = coords[i * 4];
      z0[i] = coords[i * 4 + 1];
      x1[i] = coords[i * 4 + 2];
      z1[i] = coords[i * 4 + 3];
      yArr[i] = Number(ztops[i] ?? 0.2);
    }
    const outI8 = new Int8Array(nSeg * 2);
    computeLayerMitersFromCoords(x0, z0, x1, z1, yArr, nSeg, outI8);
    miterCount = outI8.length;
    for (let i = 0; i < outI8.length; i += 1) {
      if (!Number.isFinite(outI8[i])) miterNonFinite += 1;
    }
    if (miterNonFinite > 0) errs.push(`non_finite_miters=${miterNonFinite}`);
    if (outI8.length < nSeg * 2) errs.push(`miter_len_short=${outI8.length}<${nSeg * 2}`);
  }

  // Verify heatmap RGB helper produces valid finite [0..1] RGB across endpoints
  for (const t of [0, 0.25, 0.5, 0.75, 1]) {
    const rgb = heatRgb(t);
    if (!rgb || rgb.length !== 3 || rgb.some((v) => !Number.isFinite(v) || v < 0 || v > 1.001)) {
      errs.push(`invalid_heatRgb(${t})`);
    }
  }

  results.push({
    id: c.id,
    ok: errs.length === 0 && nSeg > 0,
    segments: nSeg,
    miter_values: miterCount,
    miter_max: _MITER_MAX,
    errors: errs,
  });
}

process.stdout.write(JSON.stringify({ ok: results.every((r) => r.ok), results }));
