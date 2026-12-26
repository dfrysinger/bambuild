// Mated-plane geometry extraction and magnetic edge/centerline snapping for Face-to-Face Snap.
// Works purely on loaded Three.js BufferGeometries in CAD Z-up coordinates.

import * as THREE from 'three';

export function computeDefaultTangentBasisCad(nCad) {
  const n = nCad.clone().normalize();
  const uAxis = new THREE.Vector3();
  const vAxis = new THREE.Vector3();
  if (Math.abs(n.z) > 0.85) {
    // Near-horizontal face: align uAxis near +X, vAxis = n x uAxis (near ±Y)
    uAxis.set(1, 0, 0).addScaledVector(n, -n.x);
    if (uAxis.lengthSq() < 1e-6) uAxis.set(0, 1, 0).addScaledVector(n, -n.y);
    uAxis.normalize();
    vAxis.crossVectors(n, uAxis).normalize();
  } else {
    // Side/vertical face: keep vAxis pointing near +Z (up), uAxis = vAxis x n
    vAxis.set(0, 0, 1).addScaledVector(n, -n.z).normalize();
    uAxis.crossVectors(vAxis, n).normalize();
    // Re-orthogonalize vAxis = n x uAxis for guaranteed right-handed (u, v, n)
    vAxis.crossVectors(n, uAxis).normalize();
  }
  return { uAxis, vAxis };
}

export function buildBasisFromDominantDirCad(nCad, domDirCad) {
  const n = nCad.clone().normalize();
  if (domDirCad) {
    const u = domDirCad.clone().addScaledVector(n, -domDirCad.dot(n));
    if (u.lengthSq() > 1e-6) {
      u.normalize();
      const v = new THREE.Vector3().crossVectors(n, u).normalize();
      return { uAxis: u, vAxis: v, edgeAligned: true };
    }
  }
  return { ...computeDefaultTangentBasisCad(n), edgeAligned: false };
}

function cross2D(o, a, b) {
  return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0]);
}

export function convexHull2D(rawPts) {
  if (!rawPts || rawPts.length < 3) return rawPts ? rawPts.slice() : [];
  let pts = rawPts;
  // Linear-time 256-column min/max prefilter when point clouds are dense (>600 verts)
  if (pts.length > 600) {
    let minX = Infinity, maxX = -Infinity;
    for (let i = 0; i < pts.length; i++) {
      const x = pts[i][0];
      if (x < minX) minX = x;
      if (x > maxX) maxX = x;
    }
    const span = maxX - minX;
    if (span > 1e-6) {
      const B = 256;
      const mins = new Array(B);
      const maxs = new Array(B);
      const inv = (B - 1) / span;
      for (let i = 0; i < pts.length; i++) {
        const p = pts[i];
        const bi = Math.max(0, Math.min(B - 1, Math.floor((p[0] - minX) * inv)));
        if (!mins[bi] || p[1] < mins[bi][1]) mins[bi] = p;
        if (!maxs[bi] || p[1] > maxs[bi][1]) maxs[bi] = p;
      }
      pts = [];
      for (let i = 0; i < B; i++) {
        if (mins[i]) pts.push(mins[i]);
        if (maxs[i] && maxs[i] !== mins[i]) pts.push(maxs[i]);
      }
    }
  }
  const sorted = pts.slice().sort((a, b) => (a[0] - b[0]) || (a[1] - b[1]));
  const lower = [];
  for (let i = 0; i < sorted.length; i++) {
    const p = sorted[i];
    while (lower.length >= 2 && cross2D(lower[lower.length - 2], lower[lower.length - 1], p) <= 1e-9) {
      lower.pop();
    }
    lower.push(p);
  }
  const upper = [];
  for (let i = sorted.length - 1; i >= 0; i--) {
    const p = sorted[i];
    while (upper.length >= 2 && cross2D(upper[upper.length - 2], upper[upper.length - 1], p) <= 1e-9) {
      upper.pop();
    }
    upper.push(p);
  }
  lower.pop();
  upper.pop();
  return lower.concat(upper);
}

/**
 * Analyze a picked flat face and its parent rigid object(s) from Three.js meshes.
 * Extracts:
 * - dominantDirCad: dominant straight boundary edge direction of the coplanar face (or null if curved/round)
 * - faceHullCad: 2D convex hull of the coplanar mated face boundary in CAD space
 * - partHullCad: 2D convex hull of the whole object projected onto the face plane in CAD space
 */
export function analyzeMeshSnapFace(meshes, pointWorld, normalWorld, originOffset = { cx: 0, cy: 0, cz: 0 }) {
  const { cx = 0, cy = 0, cz = 0 } = originOffset || {};
  const nW = normalWorld.clone().normalize();
  const nCad = new THREE.Vector3(nW.x, -nW.z, nW.y).normalize();
  const pCad = new THREE.Vector3(pointWorld.x + cx, -pointWorld.z + cy, pointWorld.y + cz);
  const { uAxis: refU, vAxis: refV } = computeDefaultTangentBasisCad(nCad);
  const refUW = new THREE.Vector3(refU.x, refU.z, -refU.y).normalize();
  const refVW = new THREE.Vector3(refV.x, refV.z, -refV.y).normalize();

  const COPLANAR_TOL = 0.35; // mm from clicked plane
  const NORMAL_DOT_MIN = 0.96; // ~16 deg

  // Quantized boundary-edge accumulator (keyed by undirected 0.05mm quantized vertex pair)
  const edgeMap = new Map();
  const qKey = (u, v) => `${Math.round(u * 20)},${Math.round(v * 20)}`;
  const addEdge = (u0, v0, u1, v1) => {
    const k0 = qKey(u0, v0);
    const k1 = qKey(u1, v1);
    if (k0 === k1) return;
    const key = k0 < k1 ? `${k0}|${k1}` : `${k1}|${k0}`;
    const existing = edgeMap.get(key);
    if (existing) {
      existing.count += 1;
    } else {
      edgeMap.set(key, { u0, v0, u1, v1, count: 1 });
    }
  };

  const partPts2D = [];
  const invMat = new THREE.Matrix4();
  const mat3T = new THREE.Matrix3();
  const pLoc = new THREE.Vector3();
  const nLoc = new THREE.Vector3();
  const v0 = new THREE.Vector3();
  const v1 = new THREE.Vector3();
  const v2 = new THREE.Vector3();
  const e1 = new THREE.Vector3();
  const e2 = new THREE.Vector3();
  const triN = new THREE.Vector3();
  const tmpW = new THREE.Vector3();

  for (const mesh of meshes || []) {
    const geom = mesh?.geometry;
    const pos = geom?.attributes?.position;
    if (!pos || pos.count < 3) continue;
    mesh.updateWorldMatrix(true, false);
    const mw = mesh.matrixWorld;
    invMat.copy(mw).invert();
    pLoc.copy(pointWorld).applyMatrix4(invMat);
    // Normal in local space: M^T * nW (exact even with non-uniform scale)
    mat3T.setFromMatrix4(mw).transpose();
    nLoc.copy(nW).applyMatrix3(mat3T);
    const nLocLen = nLoc.length();
    if (nLocLen < 1e-8) continue;
    nLoc.divideScalar(nLocLen);
    // Scale-adjusted plane distance tolerance in local units
    const locTol = COPLANAR_TOL / Math.max(1e-4, nLocLen);

    // 1. Sample whole-part silhouette points projected onto the face plane
    const stride = pos.count > 4000 ? Math.floor(pos.count / 2500) : 1;
    for (let i = 0; i < pos.count; i += stride) {
      tmpW.fromBufferAttribute(pos, i).applyMatrix4(mw).sub(pointWorld);
      partPts2D.push([tmpW.dot(refUW), tmpW.dot(refVW)]);
    }

    // 2. Scan triangles for coplanar mated-face boundary edges
    const idx = geom.index;
    const triCount = idx ? Math.floor(idx.count / 3) : Math.floor(pos.count / 3);
    // Safety cap on ultra-dense organic sculpts (coplanar flat faces are still captured cleanly)
    const triStep = triCount > 180000 ? Math.ceil(triCount / 180000) : 1;
    for (let t = 0; t < triCount; t += triStep) {
      const i0 = idx ? idx.getX(t * 3) : t * 3;
      const i1 = idx ? idx.getX(t * 3 + 1) : t * 3 + 1;
      const i2 = idx ? idx.getX(t * 3 + 2) : t * 3 + 2;
      v0.fromBufferAttribute(pos, i0);
      if (Math.abs((v0.x - pLoc.x) * nLoc.x + (v0.y - pLoc.y) * nLoc.y + (v0.z - pLoc.z) * nLoc.z) > locTol) continue;
      v1.fromBufferAttribute(pos, i1);
      if (Math.abs((v1.x - pLoc.x) * nLoc.x + (v1.y - pLoc.y) * nLoc.y + (v1.z - pLoc.z) * nLoc.z) > locTol) continue;
      v2.fromBufferAttribute(pos, i2);
      if (Math.abs((v2.x - pLoc.x) * nLoc.x + (v2.y - pLoc.y) * nLoc.y + (v2.z - pLoc.z) * nLoc.z) > locTol) continue;
      e1.subVectors(v1, v0);
      e2.subVectors(v2, v0);
      triN.crossVectors(e1, e2);
      const triLen = triN.length();
      if (triLen < 1e-9) continue;
      if (triN.dot(nLoc) / triLen < NORMAL_DOT_MIN) continue;

      v0.applyMatrix4(mw).sub(pointWorld);
      v1.applyMatrix4(mw).sub(pointWorld);
      v2.applyMatrix4(mw).sub(pointWorld);
      const u0 = v0.dot(refUW), w0 = v0.dot(refVW);
      const u1 = v1.dot(refUW), w1 = v1.dot(refVW);
      const u2 = v2.dot(refUW), w2 = v2.dot(refVW);
      addEdge(u0, w0, u1, w1);
      addEdge(u1, w1, u2, w2);
      addEdge(u2, w2, u0, w0);
    }
  }

  // Collect open boundary edges (count === 1) -> dominant straight edge direction + coplanar hull
  const facePts2D = [];
  const bins = new Float64Array(90); // 1-degree bins modulo 90°
  let totalEdgeLen = 0;
  for (const ed of edgeMap.values()) {
    if (ed.count !== 1) continue;
    facePts2D.push([ed.u0, ed.v0], [ed.u1, ed.v1]);
    const du = ed.u1 - ed.u0;
    const dv = ed.v1 - ed.v0;
    const len = Math.hypot(du, dv);
    if (len < 0.25) continue;
    totalEdgeLen += len;
    let deg = (Math.atan2(dv, du) * 180) / Math.PI;
    deg = ((deg % 90) + 90) % 90;
    const bi = Math.floor(deg) % 90;
    bins[bi] += len;
  }

  let dominantDirCad = null;
  if (totalEdgeLen >= 4.0) {
    let bestBin = 0;
    let bestScore = 0;
    for (let i = 0; i < 90; i++) {
      const score = bins[(i + 89) % 90] * 0.5 + bins[i] + bins[(i + 1) % 90] * 0.5;
      if (score > bestScore) {
        bestScore = score;
        bestBin = i;
      }
    }
    // Only lock to an edge angle when straight edges genuinely dominate (avoids noise on pure circles)
    if (bestScore / totalEdgeLen >= 0.24) {
      // Refine sub-degree angle using circular mean inside ±2° of bestBin
      let sumSin = 0;
      let sumCos = 0;
      for (const ed of edgeMap.values()) {
        if (ed.count !== 1) continue;
        const du = ed.u1 - ed.u0;
        const dv = ed.v1 - ed.v0;
        const len = Math.hypot(du, dv);
        if (len < 0.25) continue;
        let deg = (Math.atan2(dv, du) * 180) / Math.PI;
        deg = ((deg % 90) + 90) % 90;
        let diff = deg - bestBin;
        if (diff > 45) diff -= 90;
        if (diff < -45) diff += 90;
        if (Math.abs(diff) <= 2.5) {
          const rad4 = (deg * 4 * Math.PI) / 180;
          sumCos += Math.cos(rad4) * len;
          sumSin += Math.sin(rad4) * len;
        }
      }
      const refinedDeg = (Math.atan2(sumSin, sumCos) * 180) / (4 * Math.PI);
      const rad = (refinedDeg * Math.PI) / 180;
      dominantDirCad = refU.clone().multiplyScalar(Math.cos(rad)).addScaledVector(refV, Math.sin(rad)).normalize();
    }
  }

  const liftHullToCad = (hull2d) => {
    if (!hull2d || hull2d.length < 3) return null;
    let minU = Infinity, maxU = -Infinity, minV = Infinity, maxV = -Infinity;
    const out = [];
    for (const [u, v] of hull2d) {
      if (u < minU) minU = u;
      if (u > maxU) maxU = u;
      if (v < minV) minV = v;
      if (v > maxV) maxV = v;
      out.push([
        pCad.x + refU.x * u + refV.x * v,
        pCad.y + refU.y * u + refV.y * v,
        pCad.z + refU.z * u + refV.z * v,
      ]);
    }
    const span = Math.max(maxU - minU, maxV - minV);
    return span >= 0.5 ? { pts: out, span } : null;
  };

  const faceHullInfo = liftHullToCad(convexHull2D(facePts2D));
  const partHullInfo = liftHullToCad(convexHull2D(partPts2D));

  return {
    dominantDirCad,
    faceHullCad: faceHullInfo?.pts || null,
    faceSpanMm: faceHullInfo?.span || 0,
    partHullCad: partHullInfo?.pts || null,
    partSpanMm: partHullInfo?.span || 0,
  };
}

/**
 * Compute shortest in-plane rotation (in [-45°, +45°]) around nB that aligns
 * qAlign(domDirA) parallel or perpendicular to uAxisB.
 */
export function computeAutoSquareAngleRad(domDirA, qAlign, nB, uAxisB) {
  if (!domDirA || !qAlign || !nB || !uAxisB) return 0;
  const dirOnB = domDirA.clone().applyQuaternion(qAlign);
  dirOnB.addScaledVector(nB, -dirOnB.dot(nB));
  if (dirOnB.lengthSq() < 1e-6) return 0;
  dirOnB.normalize();
  const cosA = THREE.MathUtils.clamp(dirOnB.dot(uAxisB), -1, 1);
  const sinA = nB.dot(new THREE.Vector3().crossVectors(dirOnB, uAxisB));
  const ang = Math.atan2(sinA, cosA);
  const k = Math.round(ang / (Math.PI * 0.5));
  return ang - k * (Math.PI * 0.5);
}

/**
 * Project a CAD hull onto Target Face B's (uAxis, vAxis) plane centered at originCad.
 * If quatCad + pivotCad are provided, rotates each point around pivotCad and shifts pivotCad -> originCad.
 */
export function projectHullBoundsCad(hullCad, originCad, uAxis, vAxis, quatCad = null, pivotCad = null) {
  if (!hullCad || !hullCad.length) return null;
  let minU = Infinity, maxU = -Infinity, minV = Infinity, maxV = -Infinity;
  const v = new THREE.Vector3();
  for (let i = 0; i < hullCad.length; i++) {
    const p = hullCad[i];
    if (quatCad && pivotCad) {
      v.set(p[0] - pivotCad.x, p[1] - pivotCad.y, p[2] - pivotCad.z).applyQuaternion(quatCad);
    } else {
      v.set(p[0] - originCad.x, p[1] - originCad.y, p[2] - originCad.z);
    }
    const u = v.dot(uAxis);
    const w = v.dot(vAxis);
    if (u < minU) minU = u;
    if (u > maxU) maxU = u;
    if (w < minV) minV = w;
    if (w > maxV) maxV = w;
  }
  if (!Number.isFinite(minU)) return null;
  return {
    minU, maxU, midU: (minU + maxU) * 0.5, spanU: maxU - minU,
    minV, maxV, midV: (minV + maxV) * 0.5, spanV: maxV - minV,
  };
}

/**
 * Magnetic outer-edge, centerline, and flush-butt solver on a mated 2D plane.
 * Evaluates U and V independently, prioritizing mated-face rims over full-part silhouettes.
 */
export function solveMatedPlaneSnap(rawX, rawY, { movingFace, movingPart, targetFace, targetPart } = {}, opts = {}) {
  const edgeTol = opts.edgeTol ?? 2.8;
  const buttTol = opts.buttTol ?? 2.2;

  const pairs = [];
  if (movingFace && targetFace) pairs.push({ m: movingFace, t: targetFace, penalty: 0.0, src: 'face' });
  if (movingPart && targetPart) pairs.push({ m: movingPart, t: targetPart, penalty: 0.35, src: 'part' });
  if (movingPart && targetFace) pairs.push({ m: movingPart, t: targetFace, penalty: 0.55, src: 'cross' });
  if (movingFace && targetPart) pairs.push({ m: movingFace, t: targetPart, penalty: 0.55, src: 'cross' });

  if (!pairs.length) {
    // Fallback when neither part has analyzable flat bounds: gentle tap-origin crosshair snap
    const snapX = Math.abs(rawX) <= 1.5;
    const snapY = Math.abs(rawY) <= 1.5;
    const x = snapX ? 0 : rawX;
    const y = snapY ? 0 : rawY;
    return {
      x,
      y,
      guideU: snapX ? { coord: 0, spanMin: -55, spanMax: 55, kind: 'center' } : null,
      guideV: snapY ? { coord: 0, spanMin: -55, spanMax: 55, kind: 'center' } : null,
      label: (snapX || snapY) ? 'Snap: Origin' : '',
      snapKey: `${snapX ? 'O0' : ''}|${snapY ? 'O0' : ''}`,
    };
  }

  let bestU = null;
  let bestV = null;

  for (const { m, t, penalty, src } of pairs) {
    const uCands = [
      { target: t.minU - m.minU, rail: t.minU, kind: 'edge', lim: edgeTol },
      { target: t.maxU - m.maxU, rail: t.maxU, kind: 'edge', lim: edgeTol },
      { target: t.midU - m.midU, rail: t.midU, kind: 'center', lim: edgeTol },
      { target: t.minU - m.maxU, rail: t.minU, kind: 'butt', lim: buttTol },
      { target: t.maxU - m.minU, rail: t.maxU, kind: 'butt', lim: buttTol },
    ];
    for (const c of uCands) {
      const err = Math.abs(c.target - rawX);
      if (err <= c.lim) {
        const score = err + penalty + (c.kind === 'butt' ? 0.25 : 0);
        if (!bestU || score < bestU.score) {
          bestU = { ...c, err, score, m, t, src };
        }
      }
    }

    const vCands = [
      { target: t.minV - m.minV, rail: t.minV, kind: 'edge', lim: edgeTol },
      { target: t.maxV - m.maxV, rail: t.maxV, kind: 'edge', lim: edgeTol },
      { target: t.midV - m.midV, rail: t.midV, kind: 'center', lim: edgeTol },
      { target: t.minV - m.maxV, rail: t.minV, kind: 'butt', lim: buttTol },
      { target: t.maxV - m.minV, rail: t.maxV, kind: 'butt', lim: buttTol },
    ];
    for (const c of vCands) {
      const err = Math.abs(c.target - rawY);
      if (err <= c.lim) {
        const score = err + penalty + (c.kind === 'butt' ? 0.25 : 0);
        if (!bestV || score < bestV.score) {
          bestV = { ...c, err, score, m, t, src };
        }
      }
    }
  }

  const x = bestU ? bestU.target : rawX;
  const y = bestV ? bestV.target : rawY;

  const guideU = bestU ? {
    coord: bestU.rail,
    spanMin: Math.min(bestU.m.minV + y, bestU.t.minV) - 6,
    spanMax: Math.max(bestU.m.maxV + y, bestU.t.maxV) + 6,
    kind: bestU.kind,
  } : null;

  const guideV = bestV ? {
    coord: bestV.rail,
    spanMin: Math.min(bestV.m.minU + x, bestV.t.minU) - 6,
    spanMax: Math.max(bestV.m.maxU + x, bestV.t.maxU) + 6,
    kind: bestV.kind,
  } : null;

  const kindLabel = (k) => (k === 'center' ? 'Center' : (k === 'butt' ? 'Flush' : 'Edge'));
  const tags = [];
  if (bestU) tags.push(kindLabel(bestU.kind));
  if (bestV) tags.push(kindLabel(bestV.kind));
  const label = tags.length === 2
    ? `Snap: ${tags[0]} + ${tags[1]}`
    : (tags.length === 1 ? `Snap: ${tags[0]}` : '');
  const snapKey = `${bestU ? `${bestU.kind}:${bestU.rail.toFixed(1)}` : ''}|${bestV ? `${bestV.kind}:${bestV.rail.toFixed(1)}` : ''}`;

  return { x, y, guideU, guideV, label, snapKey };
}
