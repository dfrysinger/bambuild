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
