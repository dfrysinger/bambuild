// Shared pure, DOM-free CAD (Z-up mm) <-> Three.js (Y-up scene) coordinate & radial snap helpers.

function cleanZero(n) {
  return n === 0 ? 0 : n;
}

function unpackOrigin(origin) {
  if (!origin) return [0, 0, 0];
  return [
    Number(origin.cx ?? origin.x ?? 0) || 0,
    Number(origin.cy ?? origin.y ?? 0) || 0,
    Number(origin.cz ?? origin.z ?? 0) || 0,
  ];
}

/**
 * Convert CAD Z-up mm coordinates (or deltas when origin is omitted) to Three.js Y-up scene coordinates.
 * Mapping: Three (x, y, z) = CAD (x - cx, z - cz, -(y - cy)).
 */
export function cadToWorld(x, y, z = 0, origin = null) {
  const [cx, cy, cz] = unpackOrigin(origin);
  return {
    x: cleanZero((Number(x) || 0) - cx),
    y: cleanZero((Number(z) || 0) - cz),
    z: cleanZero(-((Number(y) || 0) - cy)),
  };
}

/**
 * Convert Three.js Y-up scene coordinates (or direction vectors when origin is omitted) back to CAD Z-up mm.
 * Inverse mapping: CAD (x, y, z) = Three (x + cx, -z + cy, y + cz).
 */
export function worldToCad(x, y, z = 0, origin = null) {
  const [cx, cy, cz] = unpackOrigin(origin);
  return {
    x: cleanZero((Number(x) || 0) + cx),
    y: cleanZero(-(Number(z) || 0) + cy),
    z: cleanZero((Number(y) || 0) + cz),
  };
}

/**
 * Map a CAD Z-up quaternion (qx, qy, qz, qw) into a normalized Three.js Y-up quaternion.
 * Conjugation under Rx(-90°): (qx, qy, qz, qw) -> (qx, qz, -qy, qw).
 */
export function cadQuatToThree(qx, qy, qz, qw) {
  const x = Number(qx) || 0;
  const y = Number(qz) || 0;
  const z = -(Number(qy) || 0);
  const w = Number(qw) || 0;
  const len = Math.hypot(x, y, z, w);
  if (len < 1e-12) return { x: 0, y: 0, z: 0, w: 1 };
  return {
    x: cleanZero(x / len),
    y: cleanZero(y / len),
    z: cleanZero(z / len),
    w: cleanZero(w / len),
  };
}

/**
 * Outward-precision radial snap step matching #z-rot-rings pixel radii:
 * inner < 70px -> 45°, mid 70..130px -> 15°, outer >= 130px -> 1°.
 */
export function radialSnapStepDeg(radiusPx) {
  const r = Number(radiusPx) || 0;
  return r < 70 ? 45 : (r < 130 ? 15 : 1);
}

/**
 * Snap a raw angle in degrees to the nearest multiple of stepDeg.
 * When normalize is true, wraps the result into (-180, 180].
 */
export function snapAngleDeg(rawDeg, stepDeg = 1, { normalize = false } = {}) {
  const step = Number(stepDeg) > 0 ? Number(stepDeg) : 1;
  const snapped = cleanZero(Math.round((Number(rawDeg) || 0) / step) * step);
  if (!normalize) return snapped;
  const norm = ((snapped + 180) % 360 + 360) % 360 - 180;
  return cleanZero(norm);
}

/**
 * Comfortable touch-drag vertical screen lift (~1 cm above fingertip, down from 78px)
 * with a smooth ease-out-cubic ramp from the original surface position.
 */
export const TOUCH_DRAG_LIFT_PX = 40;
export const TOUCH_DRAG_LIFT_MS = 160;

export function touchDragLiftPx(elapsedMs, targetPx = TOUCH_DRAG_LIFT_PX, durMs = TOUCH_DRAG_LIFT_MS) {
  const target = Math.max(0, Number(targetPx) || 0);
  if (target <= 0) return 0;
  const dur = Number(durMs) || 0;
  if (dur <= 0) return target;
  const u = Math.max(0, Math.min(1, (Number(elapsedMs) || 0) / dur));
  const eased = 1 - Math.pow(1 - u, 3);
  return cleanZero(target * eased);
}

/**
 * Snap a measurement probe candidate in CAD coordinates (Z-up mm) to plate-axis alignment
 * (X, Y, and/or Z) with the other placed probe (`otherCad`).
 * - When sliding along a snapped straight edge (`edgeCadA`..`edgeCadB`), intersects the edge
 *   with `X = ox`, `Y = oy`, and `Z = oz` planes inside [0, 1] and locks to the closest hit within `tolMm`.
 * - On a free surface (given `normalCad`), aligns matching axes while keeping the point on the hit face plane.
 * Returns `{ pointCad: [x,y,z], alignedAxes: string[] }` or `null` when no axis aligns within `tolMm`.
 */
export function applyPlateAxisAlignment({
  candidateCad,
  otherCad,
  edgeCadA = null,
  edgeCadB = null,
  normalCad = null,
  tolMm = 2.0,
} = {}) {
  if (!Array.isArray(candidateCad) || candidateCad.length < 3 || !Array.isArray(otherCad) || otherCad.length < 3) {
    return null;
  }
  const tol = Math.max(0.15, Number(tolMm) || 0);
  const cx = Number(candidateCad[0]), cy = Number(candidateCad[1]), cz = Number(candidateCad[2]);
  const ox = Number(otherCad[0]), oy = Number(otherCad[1]), oz = Number(otherCad[2]);
  if (![cx, cy, cz, ox, oy, oz].every(Number.isFinite)) return null;

  const axisNames = ['X', 'Y', 'Z'];
  const cand = [cx, cy, cz];
  const other = [ox, oy, oz];

  // Case 1: Sliding along a snapped straight edge — intersect edge segment with X=ox, Y=oy, Z=oz
  if (Array.isArray(edgeCadA) && edgeCadA.length >= 3 && Array.isArray(edgeCadB) && edgeCadB.length >= 3) {
    const ea = [Number(edgeCadA[0]), Number(edgeCadA[1]), Number(edgeCadA[2])];
    const eb = [Number(edgeCadB[0]), Number(edgeCadB[1]), Number(edgeCadB[2])];
    const d = [eb[0] - ea[0], eb[1] - ea[1], eb[2] - ea[2]];
    let bestPt = null;
    let bestDist = Infinity;
    for (let k = 0; k < 3; k += 1) {
      if (Math.abs(d[k]) < 1e-4) continue;
      const t = (other[k] - ea[k]) / d[k];
      if (t < -1e-4 || t > 1 + 1e-4) continue;
      const tc = Math.max(0, Math.min(1, t));
      const pt = [ea[0] + d[0] * tc, ea[1] + d[1] * tc, ea[2] + d[2] * tc];
      const dist = Math.hypot(pt[0] - cx, pt[1] - cy, pt[2] - cz);
      if (dist <= tol && dist < bestDist) {
        bestDist = dist;
        bestPt = pt;
      }
    }
    if (!bestPt) return null;
    // Collect every axis that now matches `other` cleanly (e.g. an X-parallel edge on the same Z locks both X & Z)
    const aligned = [];
    for (let k = 0; k < 3; k += 1) {
      if (Math.abs(bestPt[k] - other[k]) <= 0.05) {
        bestPt[k] = other[k];
        aligned.push(axisNames[k]);
      }
    }
    if (!aligned.length) return null;
    return {
      pointCad: [+bestPt[0].toFixed(3), +bestPt[1].toFixed(3), +bestPt[2].toFixed(3)],
      alignedAxes: aligned,
    };
  }

  // Case 2: Free surface — align axes within tolMm while staying on the hit surface plane
  const rawN = Array.isArray(normalCad) && normalCad.length >= 3
    ? [Number(normalCad[0]), Number(normalCad[1]), Number(normalCad[2])]
    : [0, 0, 1];
  const nLen = Math.hypot(rawN[0], rawN[1], rawN[2]);
  const n = nLen > 1e-6 ? [rawN[0] / nLen, rawN[1] / nLen, rawN[2] / nLen] : [0, 0, 1];

  // Candidate axes sorted by closest delta to other probe
  const closeAxes = [];
  for (let k = 0; k < 3; k += 1) {
    const delta = Math.abs(cand[k] - other[k]);
    if (delta <= tol) closeAxes.push({ k, delta });
  }
  if (!closeAxes.length) return null;
  closeAxes.sort((a, b) => a.delta - b.delta);

  const pt = [...cand];
  const locked = new Set();
  for (const { k } of closeAxes) {
    // Only lock an axis if the surface plane isn't strictly perpendicular to it (otherwise it's already fixed by the plane)
    if (Math.abs(n[k]) > 0.985) {
      if (Math.abs(pt[k] - other[k]) <= 0.05) {
        pt[k] = other[k];
        locked.add(k);
      }
      continue;
    }
    const trial = [...pt];
    trial[k] = other[k];
    // Project back onto the hit plane along the unlocked axis with the largest normal component
    const planeErr = (trial[0] - cx) * n[0] + (trial[1] - cy) * n[1] + (trial[2] - cz) * n[2];
    if (Math.abs(planeErr) > 1e-5) {
      let adjAxis = -1;
      let bestAbsN = 0.2;
      for (let j = 0; j < 3; j += 1) {
        if (j === k || locked.has(j)) continue;
        if (Math.abs(n[j]) > bestAbsN) {
          bestAbsN = Math.abs(n[j]);
          adjAxis = j;
        }
      }
      if (adjAxis < 0) continue;
      trial[adjAxis] -= planeErr / n[adjAxis];
    }
    const shift = Math.hypot(trial[0] - cx, trial[1] - cy, trial[2] - cz);
    if (shift <= tol * 1.45) {
      pt[0] = trial[0];
      pt[1] = trial[1];
      pt[2] = trial[2];
      locked.add(k);
    }
  }
  if (!locked.size) return null;
  // Require meaningful separation from `other` on at least one non-locked axis so we don't collapse A onto B
  const sep = Math.hypot(pt[0] - ox, pt[1] - oy, pt[2] - oz);
  if (sep < 0.25) return null;
  const alignedAxes = [0, 1, 2].filter((k) => locked.has(k)).map((k) => axisNames[k]);
  return {
    pointCad: [+pt[0].toFixed(3), +pt[1].toFixed(3), +pt[2].toFixed(3)],
    alignedAxes,
  };
}
