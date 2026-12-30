#!/usr/bin/env node
/**
 * Headless Node.js verifier for workspace/web/three/bead_geometry.js.
 * Reads JSON array of `{ id, coords: [x0,y0,x1,y1,...], ztops: [...], widths: [...] }`
 * on stdin, runs BamBuild's real bead template geometry, miter weld, and round-miter
 * non-inversion (including short-segment S-curve) checks, and emits JSON results on stdout.
 */
import fs from 'node:fs';
import {
  computeLayerMitersFromCoords,
  evalRoundMiterLocal,
  makeBeadGeometry,
  makeLeanBeadGeometry,
  _MITER_MAX,
  _MITER_I8_MAX,
  _MITER_OPEN_I8,
  _ROUND_MITER_SHOULDER_X,
  heatRgb,
} from '../../workspace/web/three/bead_geometry.js';

class MiniAttr {
  constructor(arr, itemSize) {
    this.array = arr;
    this.itemSize = itemSize;
    this.count = arr.length / itemSize;
  }
}
class MiniGeo {
  constructor() {
    this.attributes = {};
    this.index = null;
  }
  setAttribute(name, attr) {
    this.attributes[name] = attr;
  }
  setIndex(idx) {
    this.index = idx;
  }
}
const FAKE_THREE = {
  BufferGeometry: MiniGeo,
  Float32BufferAttribute: MiniAttr,
  BufferAttribute: MiniAttr,
};

function checkTemplateGeometries() {
  const errs = [];
  for (const [name, fn, indexed] of [
    ['makeBeadGeometry', makeBeadGeometry, false],
    ['makeLeanBeadGeometry', makeLeanBeadGeometry, true],
  ]) {
    const g = fn(FAKE_THREE);
    const pos = g.attributes.position;
    const norm = g.attributes.normal;
    const col = g.attributes.color;
    if (!pos || pos.count <= 0) {
      errs.push(`${name}:empty_position`);
      continue;
    }
    if (!norm || norm.count !== pos.count) errs.push(`${name}:normal_count_mismatch`);
    if (!col || col.count !== pos.count) errs.push(`${name}:color_count_mismatch`);
    for (let i = 0; i < pos.array.length; i += 1) {
      if (!Number.isFinite(pos.array[i])) {
        errs.push(`${name}:non_finite_position`);
        break;
      }
    }
    if (norm) {
      for (let i = 0; i < norm.array.length; i += 1) {
        if (!Number.isFinite(norm.array[i])) {
          errs.push(`${name}:non_finite_normal`);
          break;
        }
      }
    }
    if (indexed) {
      if (!g.index || g.index.length === 0 || g.index.length % 3 !== 0) {
        errs.push(`${name}:invalid_index`);
      } else {
        for (let i = 0; i < g.index.length; i += 1) {
          const vi = g.index[i];
          if (!Number.isInteger(vi) || vi < 0 || vi >= pos.count) {
            errs.push(`${name}:index_oob=${vi}`);
            break;
          }
        }
      }
    }
  }
  return errs;
}

function checkShortSCurveNonInversion() {
  const errs = [];
  const segLen = 0.20;
  const segW = 0.42;
  const xEnd0 = -0.5 * segLen;
  const xEnd1 = 0.5 * segLen;
  const sx = _ROUND_MITER_SHOULDER_X;
  for (const a of [-Math.PI / 4, Math.PI / 4]) {
    for (const posZ of [-0.5, 0.5]) {
      const sPt = evalRoundMiterLocal({ posX: -sx, posZ, normZ: posZ > 0 ? 1 : -1, xEnd0, xEnd1, segW, a0: a, a1: a });
      const ePt = evalRoundMiterLocal({ posX: sx, posZ, normZ: posZ > 0 ? 1 : -1, xEnd0, xEnd1, segW, a0: a, a1: a });
      if (!Number.isFinite(sPt.lx) || !Number.isFinite(ePt.lx) || !Number.isFinite(sPt.lz) || !Number.isFinite(ePt.lz)) {
        errs.push(`scurve_non_finite(a=${a.toFixed(3)},posZ=${posZ})`);
      } else if (ePt.lx < sPt.lx - 1e-6) {
        errs.push(`scurve_bowtie_inversion(a=${a.toFixed(3)},posZ=${posZ}:${ePt.lx.toFixed(4)}<${sPt.lx.toFixed(4)})`);
      }
    }
  }
  return errs;
}

const raw = fs.readFileSync(0, 'utf8').trim();
const cases = raw ? JSON.parse(raw) : [];
const globalErrs = [...checkTemplateGeometries(), ...checkShortSCurveNonInversion()];
const results = [];

for (const c of cases) {
  const errs = [...globalErrs];
  const coords = new Float32Array(c.coords || []);
  const nSeg = Math.floor(coords.length / 4);
  let nonFinite = 0;
  for (let i = 0; i < coords.length; i += 1) {
    if (!Number.isFinite(coords[i])) nonFinite += 1;
  }
  if (nonFinite > 0) errs.push(`non_finite_coords=${nonFinite}`);

  let miterCount = 0;
  let weldedEnds = 0;
  let weldRate = 0;
  let invalidMiterCode = 0;
  let invertedSegs = 0;

  if (nSeg > 0) {
    const x0 = new Float32Array(nSeg);
    const z0 = new Float32Array(nSeg);
    const x1 = new Float32Array(nSeg);
    const z1 = new Float32Array(nSeg);
    const yArr = new Float32Array(nSeg);
    const ztops = c.ztops || [];
    const widths = c.widths || [];
    for (let i = 0; i < nSeg; i += 1) {
      x0[i] = coords[i * 4];
      z0[i] = coords[i * 4 + 1];
      x1[i] = coords[i * 4 + 2];
      z1[i] = coords[i * 4 + 3];
      yArr[i] = Number(ztops[i] ?? 0.2);
    }
    const outI8 = new Int8Array(nSeg * 2);
    const matchedStart = new Uint8Array(nSeg);
    const matchedEnd = new Uint8Array(nSeg);
    computeLayerMitersFromCoords(x0, z0, x1, z1, yArr, nSeg, outI8, matchedStart, matchedEnd);
    miterCount = outI8.length;

    for (let i = 0; i < outI8.length; i += 1) {
      const q = outI8[i];
      if (q !== _MITER_OPEN_I8 && Math.abs(q) > _MITER_I8_MAX) {
        invalidMiterCode += 1;
      }
    }
    if (invalidMiterCode > 0) errs.push(`invalid_miter_codes=${invalidMiterCode}`);

    for (let i = 0; i < nSeg; i += 1) {
      weldedEnds += matchedStart[i] + matchedEnd[i];
    }
    weldRate = weldedEnds / (2 * nSeg);
    if (nSeg >= 4 && weldedEnds === 0) {
      errs.push(`zero_welded_joints(segs=${nSeg})`);
    }

    // Evaluate real round-miter local geometry on segments to assert non-inversion & finiteness
    const sx = _ROUND_MITER_SHOULDER_X;
    for (let i = 0; i < nSeg; i += 1) {
      const segLen = Math.hypot(x1[i] - x0[i], z1[i] - z0[i]);
      if (segLen < 1e-4) continue;
      const segW = Math.max(0.15, Number(widths[i] ?? 0.42));
      const q0 = outI8[i * 2];
      const q1 = outI8[i * 2 + 1];
      const open0 = q0 === _MITER_OPEN_I8;
      const open1 = q1 === _MITER_OPEN_I8;
      const a0 = open0 ? 0 : (q0 / _MITER_I8_MAX) * _MITER_MAX;
      const a1 = open1 ? 0 : (q1 / _MITER_I8_MAX) * _MITER_MAX;
      const xEnd0 = -0.5 * segLen;
      const xEnd1 = 0.5 * segLen;
      for (const posZ of [-0.5, 0.5]) {
        const pS = evalRoundMiterLocal({ posX: -sx, posZ, normZ: posZ > 0 ? 1 : -1, xEnd0, xEnd1, segW, a0, a1, open0, open1 });
        const pE = evalRoundMiterLocal({ posX: sx, posZ, normZ: posZ > 0 ? 1 : -1, xEnd0, xEnd1, segW, a0, a1, open0, open1 });
        if (!Number.isFinite(pS.lx) || !Number.isFinite(pE.lx) || pE.lx < pS.lx - 1e-6) {
          invertedSegs += 1;
          break;
        }
      }
    }
    if (invertedSegs > 0) errs.push(`inverted_round_miter_segs=${invertedSegs}`);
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
    welded_ends: weldedEnds,
    weld_rate: Number(weldRate.toFixed(4)),
    miter_max: _MITER_MAX,
    errors: errs,
  });
}

process.stdout.write(JSON.stringify({ ok: results.every((r) => r.ok), results }));
