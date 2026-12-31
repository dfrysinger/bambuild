// Pure procedural extruded filament bead geometry builders, miter tangent packing,
// and CAD crease-edge geometry builder. Zero DOM/WebGL/importmap coupling so pure
// math helpers (computeLayerMitersFromCoords, heatRgb, pointToSegDistSq2D) can be
// directly unit-tested in Node.

export function heatRgb(t) {
  const clamped = Math.max(0, Math.min(1, t));
  const stops = [[40, 95, 245], [30, 215, 235], [65, 220, 95], [245, 215, 45], [245, 55, 45]];
  const pos = clamped * (stops.length - 1);
  const i = Math.min(stops.length - 2, Math.floor(pos));
  const f = pos - i;
  const a = stops[i], b = stops[i + 1];
  return [
    (a[0] + (b[0] - a[0]) * f) / 255,
    (a[1] + (b[1] - a[1]) * f) / 255,
    (a[2] + (b[2] - a[2]) * f) / 255,
  ];
}

export function pointToSegDistSq2D(px, py, x0, y0, x1, y1) {
  const vx = x1 - x0, vy = y1 - y0;
  const lenSq = vx * vx + vy * vy;
  if (lenSq < 1e-8) {
    const dx = px - x0, dy = py - y0;
    return dx * dx + dy * dy;
  }
  const t = Math.max(0, Math.min(1, ((px - x0) * vx + (py - y0) * vy) / lenSq));
  const cx = x0 + t * vx, cy = y0 + t * vy;
  const dx = px - cx, dy = py - cy;
  return dx * dx + dy * dy;
}

/**
 * Length-adaptive eye-trackable duration for G-code step animation:
 * - Tiny arc facets (< 0.35mm) stay instant (0ms) so curved walls remain snappy.
 * - Straight runs & travel moves follow a sub-linear sqrt curve (150ms .. 760ms) so
 *   both 2mm tabs and 50mm straight walls glide comfortably with the eye.
 */
export function computeStepAnimDurationMs(distMm) {
  if (!Number.isFinite(distMm) || distMm < 0.35) return 0;
  return Math.round(Math.max(150, Math.min(760, 120 + 78 * Math.sqrt(distMm))));
}

/** Single steady hold-to-step timing constants (ms); never accelerates the longer a button is held. */
export const HOLD_STEP_INITIAL_DELAY_MS = 280;
export const HOLD_STEP_INTERVAL_MS = 180;

/**
 * Compute wait time before the next held-arrow step: waits at least `baseMs` (single steady speed)
 * and never cuts off an in-flight straight-run animation (finishes `animRemainingMs` + 20ms settle).
 */
export function computeHoldStepWaitMs(animRemainingMs, baseMs = HOLD_STEP_INTERVAL_MS) {
  const rem = Number.isFinite(animRemainingMs) && animRemainingMs > 0 ? Math.ceil(animRemainingMs) + 20 : 0;
  return Math.max(baseMs, rem);
}

/**
 * Synchronized smoothstep camera-pan duration when reframing to follow a moving nozzle:
 * matches any active step animation (`minDurMs`) and scales gently with pan distance (280..820ms).
 */
export function computeNozzlePanDurationMs(panDistMm, minDurMs = 0) {
  const d = Number.isFinite(panDistMm) && panDistMm > 0 ? panDistMm : 0;
  const base = Math.min(820, Math.round(280 + 38 * Math.sqrt(d)));
  return Math.max(Number.isFinite(minDurMs) ? minDurMs : 0, base);
}

/**
 * Sample a multi-segment cumulative arc-length polyline [0, l0, l0+l1, ...] at distance `dist`,
 * returning { segOffset, frac } for O(1)/O(log N) forward or reverse extrusion playback.
 */
export function samplePolylineProgress(cumLen, totalLen, dist) {
  const segCount = Math.max(0, (cumLen?.length || 1) - 1);
  if (segCount <= 0 || !(totalLen > 1e-6)) return { segOffset: 0, frac: 1 };
  const d = Math.max(0, Math.min(totalLen, dist));
  let lo = 0, hi = segCount - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (cumLen[mid + 1] < d) lo = mid + 1;
    else hi = mid;
  }
  const segLen = cumLen[lo + 1] - cumLen[lo];
  const frac = segLen > 1e-6 ? Math.max(0, Math.min(1, (d - cumLen[lo]) / segLen)) : 1;
  return { segOffset: lo, frac };
}

// Closed 3D extruded filament stadium bead with gently arched crown, baked inter-bead groove AO,
// and bisector-split round-miter end rings (3 arc steps per corner half -> 6 smooth facets per corner).
// Unit X encodes end & arc parameter k = clamp((|x| - 0.30) / 0.20, 0, 1):
//   -0.50 (start bisector, k=1) .. -0.30 (start shoulder, k=0) -> +0.30 (end shoulder, k=0) .. +0.50 (end bisector, k=1).
// Y height [-0.5..0.5], Z width [-0.5..0.5].
export const _ROUND_MITER_SHOULDER_X = 0.30;
export const _ROUND_MITER_HALF_SPAN_X = 0.20;
export const _ROUND_MITER_TAN_CLAMP = 1.44;
export const _ROUND_MITER_BOWTIE_HALF_GAP = 0.0005;

export function makeBeadGeometry(THREE) {
  const pos = [];
  const norm = [];
  const col = [];
  const pushTri = (a, b, c, na, nb, nc, ca, cb, cc) => {
    pos.push(a[0], a[1], a[2], b[0], b[1], b[2], c[0], c[1], c[2]);
    norm.push(na[0], na[1], na[2], nb[0], nb[1], nb[2], nc[0], nc[1], nc[2]);
    col.push(ca, ca, ca, cb, cb, cb, cc, cc, cc);
  };
  const pushBandQuad = (xA, xB, p0, p1) => {
    const a = [xA, p0[0], p0[1]], b = [xA, p1[0], p1[1]];
    const c = [xB, p1[0], p1[1]], d = [xB, p0[0], p0[1]];
    const n0 = [0, p0[2], p0[3]], n1 = [0, p1[2], p1[3]];
    pushTri(a, b, c, n0, n1, n1, p0[4], p1[4], p1[4]);
    pushTri(a, c, d, n0, n1, n0, p0[4], p1[4], p0[4]);
  };

  // Clockwise profile in (y, z): [y, z, ny, nz, linearAO]
  // Both top crown AND flat first-layer underside have bright centers + dark inter-bead weld valleys
  // so looking up from underneath the build plate is just as crisp and legible as looking from above!
  const ring = [
    [ 0.49, -0.28,  0.94, -0.34, 0.86], // left inner shoulder
    [ 0.54,  0.00,  1.00,  0.00, 1.00], // arched crown center
    [ 0.49,  0.28,  0.94,  0.34, 0.86], // right inner shoulder
    [ 0.34,  0.44,  0.62,  0.78, 0.52], // right outer shoulder
    [ 0.00,  0.50,  0.00,  1.00, 0.22], // right inter-bead weld valley
    [-0.44,  0.48, -0.36,  0.93, 0.24], // right bottom weld valley
    [-0.50,  0.32, -0.90,  0.44, 0.94], // right bottom shoulder
    [-0.50,  0.00, -1.00,  0.00, 0.98], // flat bottom center
    [-0.50, -0.32, -0.90, -0.44, 0.94], // left bottom shoulder
    [-0.44, -0.48, -0.36, -0.93, 0.24], // left bottom weld valley
    [ 0.00, -0.50,  0.00, -1.00, 0.22], // left inter-bead weld valley
    [ 0.34, -0.44,  0.62, -0.78, 0.52], // left outer shoulder
  ];

  // 8 axial rings: 3 smooth round-miter steps at start + straight body + 3 smooth round-miter steps at end
  const xRings = [-0.50, -0.433333, -0.366667, -0.30, 0.30, 0.366667, 0.433333, 0.50];
  for (let r = 0; r < xRings.length - 1; r++) {
    const xA = xRings[r], xB = xRings[r + 1];
    for (let i = 0; i < ring.length; i++) {
      pushBandQuad(xA, xB, ring[i], ring[(i + 1) % ring.length]);
    }
  }

  // Solid closed end caps at x = +0.5 and x = -0.5
  const c0 = ring[0];
  for (let i = 1; i < ring.length - 1; i++) {
    const c1 = ring[i], c2 = ring[i + 1];
    pushTri(
      [0.5, c0[0], c0[1]], [0.5, c1[0], c1[1]], [0.5, c2[0], c2[1]],
      [1, 0, 0], [1, 0, 0], [1, 0, 0],
      c0[4], c1[4], c2[4]
    );
    pushTri(
      [-0.5, c0[0], c0[1]], [-0.5, c2[0], c2[1]], [-0.5, c1[0], c1[1]],
      [-1, 0, 0], [-1, 0, 0], [-1, 0, 0],
      c0[4], c2[4], c1[4]
    );
  }

  const geo = new THREE.BufferGeometry();
  geo.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3));
  geo.setAttribute('normal', new THREE.Float32BufferAttribute(norm, 3));
  geo.setAttribute('color', new THREE.Float32BufferAttribute(col, 3));
  return geo;
}

// Lean indexed closed hexagonal bead with bisector-split round-miter end rings
// (2 arc steps per corner half -> 4 smooth facets per corner, zero overlap, 100% cutaway-safe).
// Used for base stacks and close-up hiResPatch — gives BOTH top crown AND first-layer underside
// crisp bright centers + dark inter-bead weld valleys so inspecting Layer 1 from underneath
// resolves every individual extruded bead just as sharply as looking from above!
export function makeLeanBeadGeometry(THREE) {
  const xRings = [-0.50, -0.40, -0.30, 0.30, 0.40, 0.50];
  const nR = xRings.length;
  // Top + side shaft profile [y, z, ny, nz, ao]
  const topProf = [
    [-0.44, -0.48,  0.00, -1.00, 0.24],
    [ 0.48, -0.36,  0.88, -0.47, 0.94],
    [ 0.48,  0.36,  0.88,  0.47, 0.94],
    [-0.44,  0.48,  0.00,  1.00, 0.24],
  ];
  // Contoured 3-strip underside profile [y, z, ny, nz, ao]
  const botProf = [
    [-0.44,  0.48, -0.36,  0.93, 0.24],
    [-0.50,  0.34, -0.90,  0.44, 0.96],
    [-0.50, -0.34, -0.90, -0.44, 0.96],
    [-0.44, -0.48, -0.36, -0.93, 0.24],
  ];
  // 6-point closed cap ring [y, z, ao]
  const capRing = [
    [-0.44, -0.48, 0.24],
    [ 0.48, -0.36, 0.94],
    [ 0.48,  0.36, 0.94],
    [-0.44,  0.48, 0.24],
    [-0.50,  0.34, 0.92],
    [-0.50, -0.34, 0.92],
  ];

  const pos = [];
  const norm = [];
  const aoVals = [];
  const idx = [];

  // Emit 6 axial rings for top+side shaft (verts 0 .. nR*4 - 1)
  const topBase = 0;
  for (let r = 0; r < nR; r++) {
    const xr = xRings[r];
    for (let j = 0; j < 4; j++) {
      const p = topProf[j];
      pos.push(xr, p[0], p[1]);
      norm.push(0, p[2], p[3]);
      aoVals.push(p[4]);
    }
  }
  for (let r = 0; r < nR - 1; r++) {
    const a0 = topBase + r * 4;
    const b0 = topBase + (r + 1) * 4;
    for (let j = 0; j < 3; j++) {
      idx.push(a0 + j, a0 + j + 1, b0 + j + 1, a0 + j, b0 + j + 1, b0 + j);
    }
  }

  // Emit 6 axial rings for contoured 3-strip underside (verts nR*4 .. nR*8 - 1)
  const botBase = nR * 4;
  for (let r = 0; r < nR; r++) {
    const xr = xRings[r];
    for (let j = 0; j < 4; j++) {
      const p = botProf[j];
      pos.push(xr, p[0], p[1]);
      norm.push(0, p[2], p[3]);
      aoVals.push(p[4]);
    }
  }
  for (let r = 0; r < nR - 1; r++) {
    const a0 = botBase + r * 4;
    const b0 = botBase + (r + 1) * 4;
    for (let j = 0; j < 3; j++) {
      idx.push(a0 + j, a0 + j + 1, b0 + j + 1, a0 + j, b0 + j + 1, b0 + j);
    }
  }

  // +X end cap (6-point watertight fan at x = +0.50)
  const capPlusBase = nR * 8;
  for (let j = 0; j < 6; j++) {
    const c = capRing[j];
    pos.push(0.5, c[0], c[1]);
    norm.push(1, 0, 0);
    aoVals.push(c[2]);
  }
  idx.push(
    capPlusBase, capPlusBase + 1, capPlusBase + 2,
    capPlusBase, capPlusBase + 2, capPlusBase + 3,
    capPlusBase, capPlusBase + 3, capPlusBase + 4,
    capPlusBase, capPlusBase + 4, capPlusBase + 5,
  );

  // -X end cap (6-point watertight fan at x = -0.50)
  const capMinusBase = capPlusBase + 6;
  for (let j = 0; j < 6; j++) {
    const c = capRing[j];
    pos.push(-0.5, c[0], c[1]);
    norm.push(-1, 0, 0);
    aoVals.push(c[2]);
  }
  idx.push(
    capMinusBase, capMinusBase + 2, capMinusBase + 1,
    capMinusBase, capMinusBase + 3, capMinusBase + 2,
    capMinusBase, capMinusBase + 4, capMinusBase + 3,
    capMinusBase, capMinusBase + 5, capMinusBase + 4,
  );

  const col = new Float32Array(aoVals.length * 3);
  for (let i = 0; i < aoVals.length; i++) {
    col[i * 3] = aoVals[i];
    col[i * 3 + 1] = aoVals[i];
    col[i * 3 + 2] = aoVals[i];
  }
  const capXArr = new Float32Array(aoVals.length);
  // Tag +X and -X flat end caps with tiny sign sentinel for cut-face shading & internal cap culling
  capXArr.fill( 0.0001, capPlusBase, capPlusBase + 6);
  capXArr.fill(-0.0001, capMinusBase, capMinusBase + 6);

  const geo = new THREE.BufferGeometry();
  geo.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3));
  geo.setAttribute('normal', new THREE.Float32BufferAttribute(norm, 3));
  geo.setAttribute('color', new THREE.BufferAttribute(col, 3));
  geo.setAttribute('aCapX', new THREE.Float32BufferAttribute(capXArr, 1));
  geo.setIndex(idx);
  return geo;
}

/**
 * Pure JS reference evaluator matching GLSL `_bamEvalRoundMiter` in slice_engine.js.
 * Used by unit tests to prove exact vertex & normal continuity across the shared bisector plane,
 * exact R = W/2 outer curvature, zero overlap, and flat cutaway collapse.
 */
export function evalRoundMiterLocal({
  posX, posZ, normZ = 0,
  xEnd0, xEnd1, segW,
  a0 = 0, a1 = 0,
  cut0 = false, cut1 = false,
  open0 = false, open1 = false,
  roundCap0 = false, roundCap1 = false,
  weldOv = 0,
}) {
  const lz = posZ * segW;
  const isStart = posX < 0;
  const endSign = isStart ? -1 : 1;
  const a = isStart ? a0 : a1;
  const isCut = isStart ? cut0 : cut1;
  const isOpen = isStart ? open0 : open1;
  const isRoundCap = isStart ? roundCap0 : roundCap1;
  const k = Math.max(0, Math.min(1, (Math.abs(posX) - _ROUND_MITER_SHOULDER_X) / _ROUND_MITER_HALF_SPAN_X));
  const xEnd = isStart ? xEnd0 : xEnd1;
  const outPush = endSign * a * lz;

  if (isOpen && isRoundCap && !isCut) {
    // Open extruded nozzle stop: revolve the existing end-arc rings through 90° around the
    // exact G-code endpoint (radius r = |lz| -> R = W/2 semicircular nozzle cap, 100% cutaway-safe).
    const r = Math.abs(lz);
    const sZ = lz >= 0 ? 1 : -1;
    const phi = k * (Math.PI * 0.5);
    const sp = Math.sin(phi);
    const cp = Math.cos(phi);
    return {
      lx: xEnd + endSign * r * sp,
      lz: sZ * r * cp,
      normX: endSign * sZ * sp * normZ,
      normZ: cp * normZ,
    };
  }
  if (outPush > 1e-6 && Math.abs(a) > 1e-4 && !isCut && !isOpen) {
    const r = Math.abs(lz);
    const sZ = lz >= 0 ? 1 : -1;
    const phi = k * Math.abs(a);
    const sp = Math.sin(phi);
    const cp = Math.cos(phi);
    let lx = xEnd + endSign * r * sp;
    let outLz = sZ * r * cp;
    if (k > 0.99 && weldOv > 0) {
      lx += endSign * weldOv * cp;
      outLz += -sZ * weldOv * sp;
    }
    return {
      lx,
      lz: outLz,
      normX: endSign * sZ * sp * normZ,
      normZ: cp * normZ,
    };
  }
  const m0 = (cut0 || open0) ? 0 : Math.tan(Math.max(-_ROUND_MITER_TAN_CLAMP, Math.min(_ROUND_MITER_TAN_CLAMP, a0)));
  const m1 = (cut1 || open1) ? 0 : Math.tan(Math.max(-_ROUND_MITER_TAN_CLAMP, Math.min(_ROUND_MITER_TAN_CLAMP, a1)));
  let x0 = Math.max(xEnd0, Math.min(xEnd1, xEnd0 + m0 * lz));
  let x1 = Math.max(xEnd0, Math.min(xEnd1, xEnd1 + m1 * lz));
  if (x0 > x1) {
    const xm = 0.5 * (x0 + x1);
    x0 = Math.max(xEnd0, xm - _ROUND_MITER_BOWTIE_HALF_GAP);
    x1 = Math.min(xEnd1, xm + _ROUND_MITER_BOWTIE_HALF_GAP);
  }
  const ov = (!isCut && !isOpen && k > 0.99) ? (endSign * weldOv) : 0;
  return {
    lx: (isStart ? x0 : x1) + ov,
    lz,
    normX: 0,
    normZ,
  };
}

// Compute packed signed-int8 half-turn angles (a0, a1) in [-pi/2, +pi/2] for a layer's XZ segments so
// touching same-feature beads weld vertex-for-vertex along their exact half-angle bisector with bounded
// R=W/2 circular outer round-miters all the way up to ~175 deg turns (5 deg needle tips!):
//   - Strictly READ-ONLY on input coordinates: never moves, stretches, or tilts any G-code bead!
//   - Fast sequential check handles >96% of extrusion steps in O(1) without allocations
//   - Per-layer 0.03mm spatial grid (3x3 lookup) joins non-sequential closed loops & brick boundaries
//     whose endpoints genuinely touch (<=0.025mm); real physical Z-seam / travel gaps (>0.025mm) stay
//     honestly open-capped (+127 / _MITER_OPEN_I8) at their exact G-code coordinates.
//   - Encodes a0 = +theta/2 at start (x=-0.5) and a1 = -theta/2 at end (x=+0.5) in [-124..+124], and
//     reserves +127 (_MITER_OPEN_I8) for rounded open nozzle caps and +126 (_MITER_OPEN_FLAT_I8)
//     for flat open ends (e.g. buried scarf ramp starts/ends so they never poke through outer walls).
export const _MITER_MAX = Math.PI * 0.5;
export const _MITER_I8_MAX = 124; // Even: 90° (q=62) and 45° (q=31) quantize with zero error!
export const _MITER_OPEN_FLAT_I8 = 126;
export const _MITER_OPEN_I8 = 127;
export const _MITER_COS_LIMIT = -0.996; // Exact round-miter weld up to ~175 deg turns; exact 180 deg reversals stay open-capped
function _packMiterI8(a) {
  const q = Math.round((Math.abs(a) / _MITER_MAX) * _MITER_I8_MAX);
  const clamped = q > _MITER_I8_MAX ? _MITER_I8_MAX : q;
  return a < 0 ? -clamped : clamped;
}
// Visual-priority tier contract (Float32 shader-side 4-micron top/bottom offsets, zero Int16 drift):
//   4: Outer wall
//   3: Inner / Overhang wall
//   2: Ironing
//   1: Top / Bottom surface, Bridge, Gap infill, Internal solid infill, Floating vertical shell
//   0: Sparse infill, Support, Skirt, Brim, Prime tower, default
export const FEAT_TOP_TIER_MAX = 4;
export const FEAT_TOP_BIAS_STEP = 0.004;
export const _FEAT_HY_BIAS_DEFAULT = -FEAT_TOP_TIER_MAX * FEAT_TOP_BIAS_STEP;

export function buildFeatPriorityLut(featNames) {
  const names = Array.isArray(featNames) ? featNames : [];
  const lut = new Uint8Array(Math.max(256, names.length));
  for (let i = 0; i < names.length; i++) {
    const key = String(names[i] || '').trim().toLowerCase();
    if (key === 'outer wall') {
      lut[i] = 4;
    } else if (key.includes('wall')) {
      lut[i] = 3;
    } else if (key.includes('ironing')) {
      lut[i] = 2;
    } else if (
      key.includes('surface')
      || key.includes('bridge')
      || key.includes('gap')
      || key.includes('solid')
      || key.includes('shell')
    ) {
      lut[i] = 1;
    } else {
      lut[i] = 0;
    }
  }
  return lut;
}

/**
 * Pack feature visual-priority tier (0..4) + ironing flag (0..1) into normalized aCol.a byte:
 *   code = tier * 2 + isIron (0..9), byte = code * 16 + 8 (dead-center of each 1/16 bucket)
 * Decoded in GLSL via: _fCode = floor(aCol.a * 16.0); _fTier = floor(_fCode * 0.5); _isIron = mod(_fCode, 2.0);
 */
export function buildFeatAlphaLut(featNames) {
  const names = Array.isArray(featNames) ? featNames : [];
  const prio = buildFeatPriorityLut(names);
  const lut = new Uint8Array(prio.length);
  for (let i = 0; i < lut.length; i++) {
    const isIron = i < names.length && String(names[i] || '').trim().toLowerCase().includes('ironing') ? 1 : 0;
    lut[i] = (prio[i] * 2 + isIron) * 16 + 8;
  }
  return lut;
}

export function buildFeatHyBiasLut(featNames) {
  const prio = buildFeatPriorityLut(featNames);
  const lut = new Float64Array(prio.length);
  for (let i = 0; i < prio.length; i++) {
    lut[i] = (prio[i] - FEAT_TOP_TIER_MAX) * FEAT_TOP_BIAS_STEP;
  }
  return lut;
}

/**
 * Pure JS reference evaluator mirroring `topMat`'s exact cap-flag truth table in slice_engine.js.
 * Accepts raw Int8 miter codes (`aMiter0`/`aMiter1` in [-128..127], where 126 = flat open,
 * 127 = round open) and partner indices (`< -1.5` encodes flat-cap partner `-(partnerIdx + 2)`).
 * Gating partner-missing round caps on `!wasOpen` ensures open-ended flat scarf segments never
 * bulge into rounded caps while partially animating.
 */
export function evalTopCapFlags({
  aMiter0 = 0,
  aMiter1 = 0,
  partner0 = -1,
  partner1 = -1,
  segLimit = 1e9,
  activeSegIdx = -1,
  activeSegFrac = 1.0,
  isPartial = false,
} = {}) {
  const openThresh = (_MITER_OPEN_FLAT_I8 - 1) / 127;
  const roundCapThresh = (_MITER_OPEN_I8 - 0.5) / 127;
  const mNorm0 = aMiter0 / 127;
  const mNorm1 = aMiter1 / 127;
  const hasActiveAnim = activeSegIdx >= 0 && activeSegFrac < 0.999;
  const flatP0 = partner0 < -1.5;
  const flatP1 = partner1 < -1.5;
  const p0 = flatP0 ? (-partner0 - 2) : partner0;
  const p1 = flatP1 ? (-partner1 - 2) : partner1;
  const partnerGrowing0 = hasActiveAnim && Math.abs(p0 - activeSegIdx) < 0.5;
  const partnerGrowing1 = hasActiveAnim && Math.abs(p1 - activeSegIdx) < 0.5;
  const missing0 = (p0 >= segLimit) || Boolean(isPartial) || partnerGrowing0;
  const missing1 = (p1 >= segLimit) || Boolean(isPartial) || partnerGrowing1;
  const wasOpen0 = mNorm0 > openThresh;
  const wasOpen1 = mNorm1 > openThresh;
  const open0 = wasOpen0 || missing0;
  const open1 = wasOpen1 || missing1;
  const roundCap0 = (mNorm0 > roundCapThresh) || (!wasOpen0 && missing0 && !flatP0);
  const roundCap1 = (mNorm1 > roundCapThresh) || (!wasOpen1 && missing1 && !flatP1);
  return { open0, open1, roundCap0, roundCap1, wasOpen0, wasOpen1, missing0, missing1 };
}

/**
 * Single SSOT scarf-seam ramp gradient encoder shared by full-stack base chunks,
 * unsimplified active top layers, and close-up high-res region patches.
 * Returns a Uint8Array(count) where 0 = non-scarf and 1..255 = normalized 0..1 progress
 * along each contiguous scarf floor (0x8000) or scarf top (0x4000) ramp run per layer.
 */
export function computeScarfProgressU8(coords, dims, count, {
  layers = null,
  layerIdx = null,
  coordScale = 0,
  coordOx = 0,
  coordOy = 0,
} = {}) {
  const scarfU8 = new Uint8Array(count);
  if (count <= 0 || !coords || !dims) return scarfU8;
  const markRange = (start, end, flagMask) => {
    let i = start;
    while (i < end) {
      if ((dims[i * 2] & flagMask) === 0) { i += 1; continue; }
      const run = [];
      let cumLen = 0;
      let prevX = null, prevY = null;
      const runLay = layerIdx ? layerIdx[i] : -1;
      while (i < end && (dims[i * 2] & flagMask) !== 0 && (!layerIdx || layerIdx[i] === runLay)) {
        const c4 = i * 4;
        const x0 = coordScale ? (coordOx + coords[c4] * coordScale) : coords[c4];
        const y0 = coordScale ? (coordOy + coords[c4 + 1] * coordScale) : coords[c4 + 1];
        const x1 = coordScale ? (coordOx + coords[c4 + 2] * coordScale) : coords[c4 + 2];
        const y1 = coordScale ? (coordOy + coords[c4 + 3] * coordScale) : coords[c4 + 3];
        if (prevX !== null && Math.hypot(x0 - prevX, y0 - prevY) > 2.5) break;
        const sl = Math.hypot(x1 - x0, y1 - y0);
        run.push({ idx: i, mid: cumLen + sl * 0.5 });
        cumLen += sl;
        prevX = x1;
        prevY = y1;
        i += 1;
      }
      const denom = cumLen > 1e-4 ? cumLen : 1;
      for (let k = 0; k < run.length; k++) {
        const item = run[k];
        const t = run.length === 1 ? 0.5 : Math.max(0, Math.min(1, item.mid / denom));
        scarfU8[item.idx] = 1 + Math.round(t * 254);
      }
    }
  };
  for (const flagMask of [0x8000, 0x4000]) {
    if (layers && layers.length) {
      for (let li = 0; li < layers.length; li++) {
        const lay = layers[li];
        const st = lay.start || 0;
        const en = Math.min(count, st + (lay.count || 0));
        if (en > st) markRange(st, en, flagMask);
      }
    } else {
      markRange(0, count, flagMask);
    }
  }
  return scarfU8;
}

function _miterHalfAngleFromDirs(u0x, u0z, u1x, u1z) {
  const cos = u0x * u1x + u0z * u1z;
  if (cos <= _MITER_COS_LIMIT) return null;
  const sin = u0x * u1z - u0z * u1x;
  const a = 0.5 * Math.atan2(sin, cos);
  return a < -_MITER_MAX ? -_MITER_MAX : (a > _MITER_MAX ? _MITER_MAX : a);
}
export function computeLayerMitersFromCoords(x0Arr, z0Arr, x1Arr, z1Arr, yArr, cnt, outI8, outMatchedStart = null, outMatchedEnd = null, featArr = null, flatOpenArr = null, outPartner = null) {
  if (flatOpenArr) {
    for (let i = 0; i < cnt; i++) {
      const sentinel = flatOpenArr[i] ? _MITER_OPEN_FLAT_I8 : _MITER_OPEN_I8;
      outI8[i * 2] = sentinel;
      outI8[i * 2 + 1] = sentinel;
    }
  } else {
    outI8.fill(_MITER_OPEN_I8, 0, cnt * 2);
  }
  if (outPartner) outPartner.fill(-1, 0, cnt * 2);
  if (outMatchedStart) outMatchedStart.fill(0, 0, cnt);
  if (outMatchedEnd) outMatchedEnd.fill(0, 0, cnt);
  if (cnt <= 1) return;
  const encodePartner = (ownerIdx, partnerIdx) => (
    (flatOpenArr && flatOpenArr[ownerIdx]) ? -(partnerIdx + 2) : partnerIdx
  );
  const ux = new Float32Array(cnt);
  const uz = new Float32Array(cnt);
  const valid = new Uint8Array(cnt);
  const matchedStart = outMatchedStart || new Uint8Array(cnt);
  const matchedEnd = outMatchedEnd || new Uint8Array(cnt);
  for (let i = 0; i < cnt; i++) {
    const dx = x1Arr[i] - x0Arr[i];
    const dz = z1Arr[i] - z0Arr[i];
    const l = Math.hypot(dx, dz);
    if (l >= 0.01) {
      ux[i] = dx / l;
      uz[i] = dz / l;
      valid[i] = 1;
    }
  }
  // Tight polyline-touch tolerance (0.025mm covers exact float32 & i16_001 0.01mm rounding without
  // ever joining across real Z-seam or travel gaps). Input coordinate arrays are NEVER mutated.
  const tolSq = 0.025 * 0.025;
  // Pass 1: fast sequential polyline neighbor check (covers >96% of joints with zero Map lookups)
  for (let i = 1; i < cnt; i++) {
    if (!valid[i - 1] || !valid[i]) continue;
    if (featArr && featArr[i] !== featArr[i - 1]) continue;
    if (yArr && Math.abs(yArr[i] - yArr[i - 1]) > 0.04) continue;
    const dx = x0Arr[i] - x1Arr[i - 1];
    const dz = z0Arr[i] - z1Arr[i - 1];
    const d2 = dx * dx + dz * dz;
    if (d2 <= tolSq) {
      const t = _miterHalfAngleFromDirs(ux[i - 1], uz[i - 1], ux[i], uz[i]);
      if (t !== null) {
        outI8[(i - 1) * 2 + 1] = _packMiterI8(-t);
        outI8[i * 2] = _packMiterI8(t);
        if (outPartner) {
          outPartner[(i - 1) * 2 + 1] = encodePartner(i - 1, i);
          outPartner[i * 2] = encodePartner(i, i - 1);
        }
      }
      matchedEnd[i - 1] = 1;
      matchedStart[i] = 1;
    }
  }
  // Pass 2: spatial endpoint hash with 0.03mm grid & 3x3 lookup for non-sequential touching ends
  // (closes same-feature closed loops & brick boundaries within 0.025mm strictly read-only; real
  // physical Z-seam / travel gaps >0.025mm remain solid open-capped at their exact G-code endpoints!)
  const invCell = 1.0 / 0.03;
  const startsMap = new Map();
  const cellKey = (gx, gz) => (gx + 65536) * 131072 + (gz + 65536);
  for (let i = 0; i < cnt; i++) {
    if (!valid[i] || matchedStart[i]) continue;
    const gx = Math.floor(x0Arr[i] * invCell);
    const gz = Math.floor(z0Arr[i] * invCell);
    const k = cellKey(gx, gz);
    const cur = startsMap.get(k);
    if (cur === undefined) startsMap.set(k, i);
    else if (typeof cur === 'number') startsMap.set(k, [cur, i]);
    else cur.push(i);
  }
  if (startsMap.size === 0) return;
  for (let i = 0; i < cnt; i++) {
    if (!valid[i] || matchedEnd[i]) continue;
    const ex = x1Arr[i];
    const ez = z1Arr[i];
    const gx = Math.floor(ex * invCell);
    const gz = Math.floor(ez * invCell);
    let bestJ = -1;
    let bestD2 = tolSq;
    for (let ox = -1; ox <= 1; ox++) {
      for (let oz = -1; oz <= 1; oz++) {
        const cur = startsMap.get(cellKey(gx + ox, gz + oz));
        if (cur === undefined) continue;
        if (typeof cur === 'number') {
          if (cur !== i && !matchedStart[cur]
              && (!featArr || featArr[cur] === featArr[i])
              && (!yArr || Math.abs(yArr[cur] - yArr[i]) <= 0.04)) {
            const dx = x0Arr[cur] - ex;
            const dz = z0Arr[cur] - ez;
            const d2 = dx * dx + dz * dz;
            if (d2 <= bestD2) {
              bestD2 = d2; bestJ = cur;
            }
          }
        } else {
          for (let b = 0; b < cur.length; b++) {
            const j = cur[b];
            if (j === i || matchedStart[j]) continue;
            if (featArr && featArr[j] !== featArr[i]) continue;
            if (yArr && Math.abs(yArr[j] - yArr[i]) > 0.04) continue;
            const dx = x0Arr[j] - ex;
            const dz = z0Arr[j] - ez;
            const d2 = dx * dx + dz * dz;
            if (d2 <= bestD2) {
              bestD2 = d2; bestJ = j;
            }
          }
        }
      }
    }
    if (bestJ >= 0) {
      const t = _miterHalfAngleFromDirs(ux[i], uz[i], ux[bestJ], uz[bestJ]);
      if (t !== null) {
        outI8[i * 2 + 1] = _packMiterI8(-t);
        outI8[bestJ * 2] = _packMiterI8(t);
        if (outPartner) {
          outPartner[i * 2 + 1] = encodePartner(i, bestJ);
          outPartner[bestJ * 2] = encodePartner(bestJ, i);
        }
      }
      matchedEnd[i] = 1;
      matchedStart[bestJ] = 1;
    }
  }
}

// Revolved circular 3D joint cap sharing the EXACT radial cross-section profile, normals, and groove AO
// of makeBeadGeometry() (unit diameter 1.0 in X/Z, height [-0.495..+0.54] in Y).
// Placed at every segment endpoint (and disconnected polyline start) with scale (w, hy, w):
// - Inside straight beads, Y_puck(r) < Y_bead(|z|) strictly -> zero Z-fighting!
// - Along each perpendicular bead endplane, position, normal, and AO match continuously ->
//   crisp self-mitered inner corners and silky-smooth rounded outer turns like real extruded filament!
export function makeJointCapGeometry(THREE, radialSegs = 12) {
  const pos = [];
  const norm = [];
  const col = [];
  const pushTri = (a, b, c, na, nb, nc, ca, cb, cc) => {
    pos.push(a[0], a[1], a[2], b[0], b[1], b[2], c[0], c[1], c[2]);
    norm.push(na[0], na[1], na[2], nb[0], nb[1], nb[2], nc[0], nc[1], nc[2]);
    col.push(ca, ca, ca, cb, cb, cb, cc, cc, cc);
  };

  // Profile [r, y, nr, ny, linearAO] matching makeBeadGeometry() ring identically.
  // Bottom sits 0.005 inside -0.50 to prevent coplanar bottom-face Z-fighting when viewing from below.
  const prof = [
    [0.00,  0.54,  0.00,  1.00, 1.00], // arched crown apex
    [0.28,  0.49,  0.34,  0.94, 0.86], // inner shoulder
    [0.44,  0.34,  0.78,  0.62, 0.52], // outer shoulder
    [0.50,  0.00,  1.00,  0.00, 0.22], // inter-bead weld valley
    [0.30, -0.495, 0.50, -0.86, 0.72], // bottom shoulder
  ];

  // Circumscribe polygon slightly (1 / cos(pi / radialSegs)) so even facet midpoints match or exceed
  // makeBeadGeometry()'s full radius R, eliminating undersized corner step-ins & exposed end-cap slivers up close.
  const circumScale = 1 / Math.cos(Math.PI / Math.max(8, radialSegs));
  const cosA = new Float32Array(radialSegs + 1);
  const sinA = new Float32Array(radialSegs + 1);
  for (let s = 0; s <= radialSegs; s++) {
    const a = (s / radialSegs) * Math.PI * 2;
    cosA[s] = Math.cos(a) * circumScale;
    sinA[s] = Math.sin(a) * circumScale;
  }

  // Crown fan from apex prof[0] to prof[1]
  const ap = prof[0], r1 = prof[1];
  const apexP = [0, ap[1], 0], apexN = [0, 1, 0];
  for (let s = 0; s < radialSegs; s++) {
    const c0 = cosA[s], s0 = sinA[s], c1 = cosA[s + 1], s1 = sinA[s + 1];
    const p10 = [r1[0] * c0, r1[1], r1[0] * s0];
    const p11 = [r1[0] * c1, r1[1], r1[0] * s1];
    const n10 = [r1[2] * c0, r1[3], r1[2] * s0];
    const n11 = [r1[2] * c1, r1[3], r1[2] * s1];
    // Outward (+Y) winding: (apex, p11, p10)
    pushTri(apexP, p11, p10, apexN, n11, n10, ap[4], r1[4], r1[4]);
  }

  // Revolved side bands between prof[k] and prof[k+1]
  for (let k = 1; k < prof.length - 1; k++) {
    const u = prof[k], v = prof[k + 1];
    for (let s = 0; s < radialSegs; s++) {
      const c0 = cosA[s], s0 = sinA[s], c1 = cosA[s + 1], s1 = sinA[s + 1];
      const p00 = [u[0] * c0, u[1], u[0] * s0];
      const p01 = [u[0] * c1, u[1], u[0] * s1];
      const p10 = [v[0] * c0, v[1], v[0] * s0];
      const p11 = [v[0] * c1, v[1], v[0] * s1];
      const n00 = [u[2] * c0, u[3], u[2] * s0];
      const n01 = [u[2] * c1, u[3], u[2] * s1];
      const n10 = [v[2] * c0, v[3], v[2] * s0];
      const n11 = [v[2] * c1, v[3], v[2] * s1];
      pushTri(p00, p01, p11, n00, n01, n11, u[4], u[4], v[4]);
      pushTri(p00, p11, p10, n00, n11, n10, u[4], v[4], v[4]);
    }
  }

  // Bottom cap closing prof[last] (bright center AO matching makeBeadGeometry() flat underside!)
  const bot = prof[prof.length - 1];
  const botC = [0, bot[1], 0], botN = [0, -1, 0];
  for (let s = 0; s < radialSegs; s++) {
    const c0 = cosA[s], s0 = sinA[s], c1 = cosA[s + 1], s1 = sinA[s + 1];
    const p0 = [bot[0] * c0, bot[1], bot[0] * s0];
    const p1 = [bot[0] * c1, bot[1], bot[0] * s1];
    pushTri(botC, p0, p1, botN, botN, botN, 0.92, bot[4], bot[4]);
  }

  const geo = new THREE.BufferGeometry();
  geo.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3));
  geo.setAttribute('normal', new THREE.Float32BufferAttribute(norm, 3));
  geo.setAttribute('color', new THREE.Float32BufferAttribute(col, 3));
  return geo;
}

// IEC 61966-2-1 sRGB [0..255] -> Linear [0..255] LUT so normalized Uint8 vertex colors match
// Three.js r163 linear working color space (identical to THREE.Color(hex) under ACES tone mapping).
const SRGB_TO_LINEAR_U8 = (() => {
  const lut = new Uint8Array(256);
  for (let i = 0; i < 256; i++) {
    const c = i / 255;
    const lin = c <= 0.04045 ? (c / 12.92) : Math.pow((c + 0.055) / 1.055, 2.4);
    lut[i] = Math.max(0, Math.min(255, Math.round(lin * 255)));
  }
  return lut;
})();

/**
 * Measure the physical step-over spacing (mm) per contiguous ironing run in a layer directly from
 * G-code coordinates. Splitting runs whenever ironing breaks or jumps > 3mm handles multi-object
 * plates where different objects use different ironing line spacings on the same layer.
 *
 * Returns a Float32Array(cnt) where each ironing segment stores its run's median spacing in
 * [0.06, fallbackWidth] mm (falling back to layer-wide median for single-pass runs, or 0 if none).
 */
export function computeIroningPassWidths(
  x0Arr, z0Arr, x1Arr, z1Arr, featArr, cnt, ironingFeatIdx, fallbackWidth = 0.42
) {
  const n = Math.max(0, Number(cnt) || 0);
  const out = new Float32Array(n);
  if (!featArr || ironingFeatIdx < 0 || n <= 1) return out;
  const maxStep = Math.max(0.10, Number(fallbackWidth || 0.42)) * 0.95;
  const jumpSq = 3.0 * 3.0;
  const allSpacings = [];
  const runs = [];

  let runStart = -1;
  let lastX1 = 0, lastZ1 = 0;
  const flushRun = (runEnd) => {
    if (runStart < 0 || runEnd <= runStart) {
      runStart = -1;
      return;
    }
    const spacings = [];
    let hasPrev = false;
    let pUx = 0, pUz = 0, pMx = 0, pMz = 0;
    for (let i = runStart; i < runEnd; i++) {
      const dx = x1Arr[i] - x0Arr[i];
      const dz = z1Arr[i] - z0Arr[i];
      const len = Math.hypot(dx, dz);
      if (len < 0.25) continue;
      const ux = dx / len;
      const uz = dz / len;
      const mx = (x0Arr[i] + x1Arr[i]) * 0.5;
      const mz = (z0Arr[i] + z1Arr[i]) * 0.5;
      if (hasPrev) {
        const dot = Math.abs(pUx * ux + pUz * uz);
        if (dot >= 0.96) {
          const dPerp = Math.abs((mx - pMx) * (-pUz) + (mz - pMz) * pUx);
          if (dPerp >= 0.04 && dPerp < maxStep) {
            spacings.push(dPerp);
            allSpacings.push(dPerp);
          }
        }
      }
      hasPrev = true;
      pUx = ux; pUz = uz; pMx = mx; pMz = mz;
    }
    let runMed = 0;
    if (spacings.length) {
      spacings.sort((a, b) => a - b);
      runMed = Math.max(0.06, Math.min(fallbackWidth, spacings[Math.floor(spacings.length * 0.5)]));
    }
    runs.push([runStart, runEnd, runMed]);
    runStart = -1;
  };

  for (let i = 0; i < n; i++) {
    if (featArr[i] !== ironingFeatIdx) {
      flushRun(i);
      continue;
    }
    if (runStart < 0) {
      runStart = i;
    } else {
      const jx = x0Arr[i] - lastX1;
      const jz = z0Arr[i] - lastZ1;
      if (jx * jx + jz * jz > jumpSq) {
        flushRun(i);
        runStart = i;
      }
    }
    lastX1 = x1Arr[i];
    lastZ1 = z1Arr[i];
  }
  flushRun(n);

  let globalMed = 0;
  if (allSpacings.length) {
    allSpacings.sort((a, b) => a - b);
    globalMed = Math.max(0.06, Math.min(fallbackWidth, allSpacings[Math.floor(allSpacings.length * 0.5)]));
  }
  for (let r = 0; r < runs.length; r++) {
    const [rs, re, med] = runs[r];
    const w = med > 0 ? med : globalMed;
    if (w > 0) out.fill(w, rs, re);
  }
  return out;
}

/**
 * Resolve final physical display width (mm) for an ironing segment from its G-code header width,
 * per-run measured step-over spacing, and optional cached per-layer fallback (for cropped patches).
 */
export function resolveIroningBeadWidth(rawW, runW, layerFallbackW = 0) {
  const spaced = runW > 0 ? runW : (layerFallbackW > 0 ? layerFallbackW : 0);
  if (spaced > 0) {
    return Math.max(0.06, Math.min(rawW > 0 ? rawW : 0.40, spaced));
  }
  return Math.max(0.06, rawW > 0 ? rawW : 0.15);
}

/**
 * Build exact G-code extrusion centerlines and travel/wipe/Z-hop connector segments for the
 * active layer, plus per-segment cumulative vertex end indices so segment scrubbing updates
 * LineSegments drawRange in O(1).
 */
export function buildActiveLayerNozzlePaths(
  x0Arr, z0Arr, x1Arr, z1Arr, yTopArr, cnt,
  { travelGapMm = 0.08, yLiftMm = 0.015 } = {}
) {
  const n = Math.max(0, Number(cnt) || 0);
  const extTmp = new Float32Array(n * 6);
  const travList = [];
  const segExtVertEnd = new Int32Array(n);
  const segTravelVertEnd = new Int32Array(n);
  const gapSq = travelGapMm * travelGapMm;
  let extVerts = 0;
  let travVerts = 0;
  let hasPrev = false;
  let prevX = 0, prevY = 0, prevZ = 0;

  for (let si = 0; si < n; si++) {
    const x0 = x0Arr[si], z0 = z0Arr[si];
    const x1 = x1Arr[si], z1 = z1Arr[si];
    const y = (yTopArr ? yTopArr[si] : 0) + yLiftMm;
    const len = Math.hypot(x1 - x0, z1 - z0);
    if (len >= 1e-4) {
      if (hasPrev) {
        const gdx = x0 - prevX;
        const gdz = z0 - prevZ;
        if (gdx * gdx + gdz * gdz > gapSq) {
          travList.push(prevX, prevY + 0.008, prevZ, x0, y + 0.008, z0);
          travVerts += 2;
        }
      }
      const o = extVerts * 3;
      extTmp[o + 0] = x0; extTmp[o + 1] = y; extTmp[o + 2] = z0;
      extTmp[o + 3] = x1; extTmp[o + 4] = y; extTmp[o + 5] = z1;
      extVerts += 2;
      prevX = x1; prevY = y; prevZ = z1;
      hasPrev = true;
    }
    segExtVertEnd[si] = extVerts;
    segTravelVertEnd[si] = travVerts;
  }

  return {
    extPos: extTmp.subarray(0, extVerts * 3),
    travelPos: new Float32Array(travList),
    segExtVertEnd,
    segTravelVertEnd,
  };
}

// Compute smooth normals on curves while keeping CAD edges sharper than `creaseDeg` razor-sharp.
export function buildCreaseGeometry(THREE, posArr, idxArr, creaseDeg = 35, _edgeDeg = 28, triRgb = null) {
  const cosThresh = Math.cos((creaseDeg * Math.PI) / 180);
  const nTris = idxArr ? (idxArr.length / 3) : (posArr.length / 9);
  const fNormals = new Float32Array(nTris * 3);

  // Compute unit face normal for each triangle
  for (let t = 0; t < nTris; t++) {
    const i0 = idxArr ? idxArr[t * 3] * 3 : t * 9;
    const i1 = idxArr ? idxArr[t * 3 + 1] * 3 : t * 9 + 3;
    const i2 = idxArr ? idxArr[t * 3 + 2] * 3 : t * 9 + 6;
    const ax = posArr[i1] - posArr[i0], ay = posArr[i1 + 1] - posArr[i0 + 1], az = posArr[i1 + 2] - posArr[i0 + 2];
    const bx = posArr[i2] - posArr[i0], by = posArr[i2 + 1] - posArr[i0 + 1], bz = posArr[i2 + 2] - posArr[i0 + 2];
    let nx = ay * bz - az * by, ny = az * bx - ax * bz, nz = ax * by - ay * bx;
    const len = Math.hypot(nx, ny, nz);
    if (len > 1e-10) { nx /= len; ny /= len; nz /= len; }
    else { nx = 0; ny = 1; nz = 0; }
    fNormals[t * 3] = nx; fNormals[t * 3 + 1] = ny; fNormals[t * 3 + 2] = nz;
  }

  const outPos = new Float32Array(nTris * 9);
  const outNorm = new Float32Array(nTris * 9);

  if (idxArr) {
    // Build vertex -> incident triangle list using compact CSR arrays (fast even for 100k+ tris)
    const nVerts = posArr.length / 3;
    const counts = new Uint32Array(nVerts);
    for (let k = 0; k < idxArr.length; k++) counts[idxArr[k]]++;
    const offsets = new Uint32Array(nVerts + 1);
    for (let v = 0; v < nVerts; v++) offsets[v + 1] = offsets[v] + counts[v];
    const adj = new Uint32Array(idxArr.length);
    const cur = new Uint32Array(offsets);
    for (let t = 0; t < nTris; t++) {
      adj[cur[idxArr[t * 3]]++] = t;
      adj[cur[idxArr[t * 3 + 1]]++] = t;
      adj[cur[idxArr[t * 3 + 2]]++] = t;
    }

    for (let t = 0; t < nTris; t++) {
      const fnx = fNormals[t * 3], fny = fNormals[t * 3 + 1], fnz = fNormals[t * 3 + 2];
      for (let c = 0; c < 3; c++) {
        const vi = idxArr[t * 3 + c];
        const o = (t * 3 + c) * 3;
        outPos[o] = posArr[vi * 3];
        outPos[o + 1] = posArr[vi * 3 + 1];
        outPos[o + 2] = posArr[vi * 3 + 2];

        let sx = 0, sy = 0, sz = 0;
        const start = offsets[vi], end = offsets[vi + 1];
        for (let j = start; j < end; j++) {
          const nt = adj[j];
          const nx = fNormals[nt * 3], ny = fNormals[nt * 3 + 1], nz = fNormals[nt * 3 + 2];
          if (fnx * nx + fny * ny + fnz * nz >= cosThresh) {
            sx += nx; sy += ny; sz += nz;
          }
        }
        const sl = Math.hypot(sx, sy, sz);
        if (sl > 1e-10) { outNorm[o] = sx / sl; outNorm[o + 1] = sy / sl; outNorm[o + 2] = sz / sl; }
        else { outNorm[o] = fnx; outNorm[o + 1] = fny; outNorm[o + 2] = fnz; }
      }
    }
  } else {
    // Non-indexed STL/OBJ: flat face normals keep CAD edges crisp
    outPos.set(posArr);
    for (let t = 0; t < nTris; t++) {
      const fnx = fNormals[t * 3], fny = fNormals[t * 3 + 1], fnz = fNormals[t * 3 + 2];
      for (let c = 0; c < 3; c++) {
        const o = (t * 3 + c) * 3;
        outNorm[o] = fnx; outNorm[o + 1] = fny; outNorm[o + 2] = fnz;
      }
    }
  }

  const geo = new THREE.BufferGeometry();
  geo.setAttribute('position', new THREE.BufferAttribute(outPos, 3));
  geo.setAttribute('normal', new THREE.BufferAttribute(outNorm, 3));
  if (triRgb && triRgb.length >= nTris * 3) {
    const outCol = new Uint8Array(nTris * 9);
    for (let t = 0; t < nTris; t++) {
      const r = SRGB_TO_LINEAR_U8[triRgb[t * 3]];
      const g = SRGB_TO_LINEAR_U8[triRgb[t * 3 + 1]];
      const b = SRGB_TO_LINEAR_U8[triRgb[t * 3 + 2]];
      const o = t * 9;
      outCol[o] = r; outCol[o + 1] = g; outCol[o + 2] = b;
      outCol[o + 3] = r; outCol[o + 4] = g; outCol[o + 5] = b;
      outCol[o + 6] = r; outCol[o + 7] = g; outCol[o + 8] = b;
    }
    geo.setAttribute('color', new THREE.BufferAttribute(outCol, 3, true));
  }
  geo.computeBoundingBox();
  return { geo, edgesGeo: null };
}
