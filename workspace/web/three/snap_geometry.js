// Mated-plane geometry extraction and magnetic edge/centerline/hole snapping for Face-to-Face Snap.
// Works purely on loaded Three.js BufferGeometries in CAD Z-up coordinates.

import * as THREE from 'three';

export function computeDefaultTangentBasisCad(nCad) {
  const n = nCad.clone().normalize();
  const uAxis = new THREE.Vector3();
  const vAxis = new THREE.Vector3();
  if (Math.abs(n.z) > 0.85) {
    uAxis.set(1, 0, 0).addScaledVector(n, -n.x);
    if (uAxis.lengthSq() < 1e-6) uAxis.set(0, 1, 0).addScaledVector(n, -n.y);
    uAxis.normalize();
    vAxis.crossVectors(n, uAxis).normalize();
  } else {
    vAxis.set(0, 0, 1).addScaledVector(n, -n.z).normalize();
    uAxis.crossVectors(vAxis, n).normalize();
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
 * - dominantDirCad: dominant straight boundary edge direction of the coplanar face (or null)
 * - faceHullCad: 2D convex hull of the filtered coplanar mated face boundary in CAD space
 * - partHullCad: 2D convex hull of the whole object projected onto the face plane in CAD space
 * - circlesCad: detected circular hole/pin/boss loops on the mated face [{ centerCad, radius }]
 * - boundaryEdgesCad: straight open boundary segments on the mated face [{ aCad, bCad, len }]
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

  const qKey = (u, v) => `${Math.round(u * 20)},${Math.round(v * 20)}`;

  // Collect coplanar triangles so we can filter out tiny disconnected stray islands
  const coplanarTris = [];
  const edgeToTris = new Map();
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
    mat3T.setFromMatrix4(mw).transpose();
    nLoc.copy(nW).applyMatrix3(mat3T);
    const nLocLen = nLoc.length();
    if (nLocLen < 1e-8) continue;
    nLoc.divideScalar(nLocLen);
    const locTol = COPLANAR_TOL / Math.max(1e-4, nLocLen);

    // 1. Sample whole-part silhouette points projected onto the face plane
    const stride = pos.count > 4000 ? Math.floor(pos.count / 2500) : 1;
    for (let i = 0; i < pos.count; i += stride) {
      tmpW.fromBufferAttribute(pos, i).applyMatrix4(mw).sub(pointWorld);
      partPts2D.push([tmpW.dot(refUW), tmpW.dot(refVW)]);
    }

    // 2. Collect coplanar triangles on the clicked plane
    const idx = geom.index;
    const triCount = idx ? Math.floor(idx.count / 3) : Math.floor(pos.count / 3);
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
      const area = 0.5 * Math.abs((u1 - u0) * (w2 - w0) - (u2 - u0) * (w1 - w0));
      const ti = coplanarTris.length;
      const k0 = qKey(u0, w0), k1 = qKey(u1, w1), k2 = qKey(u2, w2);
      const eKeys = [];
      for (const [ka, kb] of [[k0, k1], [k1, k2], [k2, k0]]) {
        if (ka === kb) continue;
        const ek = ka < kb ? `${ka}|${kb}` : `${kb}|${ka}`;
        eKeys.push(ek);
        let list = edgeToTris.get(ek);
        if (!list) {
          list = [];
          edgeToTris.set(ek, list);
        }
        list.push(ti);
      }
      coplanarTris.push({ u0, w0, u1, w1, u2, w2, k0, k1, k2, area, eKeys });
    }
  }

  // Group coplanar triangles into edge-connected patches to filter tiny disconnected stray islands
  const triCountC = coplanarTris.length;
  const visitedTri = new Uint8Array(triCountC);
  const patches = [];
  let totalArea = 0;
  for (let i = 0; i < triCountC; i++) {
    if (visitedTri[i]) continue;
    visitedTri[i] = 1;
    const stack = [i];
    const trisIdx = [];
    let area = 0;
    let minU = Infinity, maxU = -Infinity, minV = Infinity, maxV = -Infinity;
    let minDistSq = Infinity;
    while (stack.length) {
      const ti = stack.pop();
      const tr = coplanarTris[ti];
      trisIdx.push(ti);
      area += tr.area;
      for (const [u, w] of [[tr.u0, tr.w0], [tr.u1, tr.w1], [tr.u2, tr.w2]]) {
        if (u < minU) minU = u;
        if (u > maxU) maxU = u;
        if (w < minV) minV = w;
        if (w > maxV) maxV = w;
        const d2 = u * u + w * w;
        if (d2 < minDistSq) minDistSq = d2;
      }
      for (const ek of tr.eKeys) {
        const nbrs = edgeToTris.get(ek);
        if (!nbrs) continue;
        for (let j = 0; j < nbrs.length; j++) {
          const ni = nbrs[j];
          if (!visitedTri[ni]) {
            visitedTri[ni] = 1;
            stack.push(ni);
          }
        }
      }
    }
    totalArea += area;
    const span = Math.max(maxU - minU, maxV - minV);
    const containsClick = (minU - 0.5 <= 0 && maxU + 0.5 >= 0 && minV - 0.5 <= 0 && maxV + 0.5 >= 0);
    patches.push({ trisIdx, area, span, minU, maxU, minV, maxV, minDistSq, containsClick });
  }

  // Pick anchor patch (contains or closest to clicked point) + keep significant neighbor patches (e.g. split rims across slots)
  let anchorPatch = null;
  for (const p of patches) {
    if (!anchorPatch) {
      anchorPatch = p;
    } else if (p.containsClick && !anchorPatch.containsClick) {
      anchorPatch = p;
    } else if (p.containsClick === anchorPatch.containsClick && p.minDistSq < anchorPatch.minDistSq) {
      anchorPatch = p;
    }
  }

  const keptPatches = [];
  if (anchorPatch) {
    const aMinU = anchorPatch.minU, aMaxU = anchorPatch.maxU;
    const aMinV = anchorPatch.minV, aMaxV = anchorPatch.maxV;
    const minKeepArea = Math.max(6.0, totalArea * 0.06);
    for (const p of patches) {
      if (p === anchorPatch) {
        keptPatches.push(p);
        continue;
      }
      const gapU = Math.max(0, Math.max(p.minU - aMaxU, aMinU - p.maxU));
      const gapV = Math.max(0, Math.max(p.minV - aMaxV, aMinV - p.maxV));
      const gap = Math.hypot(gapU, gapV);
      if ((p.area >= minKeepArea || p.span >= 6.0) && gap <= 24.0) {
        keptPatches.push(p);
      }
    }
  }

  // Build open boundary edge map strictly from kept coplanar patches
  const edgeMap = new Map();
  const addEdge = (u0, v0, u1, v1, k0, k1) => {
    if (k0 === k1) return;
    const key = k0 < k1 ? `${k0}|${k1}` : `${k1}|${k0}`;
    const existing = edgeMap.get(key);
    if (existing) {
      existing.count += 1;
    } else {
      edgeMap.set(key, { u0, v0, u1, v1, k0, k1, count: 1 });
    }
  };
  for (const p of keptPatches) {
    for (let i = 0; i < p.trisIdx.length; i++) {
      const tr = coplanarTris[p.trisIdx[i]];
      addEdge(tr.u0, tr.w0, tr.u1, tr.w1, tr.k0, tr.k1);
      addEdge(tr.u1, tr.w1, tr.u2, tr.w2, tr.k1, tr.k2);
      addEdge(tr.u2, tr.w2, tr.u0, tr.w0, tr.k2, tr.k0);
    }
  }

  const lift2DToCad = (u, v) => [
    pCad.x + refU.x * u + refV.x * v,
    pCad.y + refU.y * u + refV.y * v,
    pCad.z + refU.z * u + refV.z * v,
  ];

  // Collect open boundary edges (count === 1) -> dominant straight edge direction, straight edge rails, & circular loops
  const facePts2D = [];
  const boundaryEdgesCad = [];
  const adj = new Map();
  const k2pt = new Map();
  const bins = new Float64Array(90);
  let totalEdgeLen = 0;

  for (const ed of edgeMap.values()) {
    if (ed.count !== 1) continue;
    facePts2D.push([ed.u0, ed.v0], [ed.u1, ed.v1]);
    if (!k2pt.has(ed.k0)) k2pt.set(ed.k0, [ed.u0, ed.v0]);
    if (!k2pt.has(ed.k1)) k2pt.set(ed.k1, [ed.u1, ed.v1]);
    if (!adj.has(ed.k0)) adj.set(ed.k0, []);
    if (!adj.has(ed.k1)) adj.set(ed.k1, []);
    adj.get(ed.k0).push(ed.k1);
    adj.get(ed.k1).push(ed.k0);

    const du = ed.u1 - ed.u0;
    const dv = ed.v1 - ed.v0;
    const len = Math.hypot(du, dv);
    if (len < 0.25) continue;
    if (len >= 1.2) {
      boundaryEdgesCad.push({ aCad: lift2DToCad(ed.u0, ed.v0), bCad: lift2DToCad(ed.u1, ed.v1), len });
    }
    totalEdgeLen += len;
    let deg = (Math.atan2(dv, du) * 180) / Math.PI;
    deg = ((deg % 90) + 90) % 90;
    const bi = Math.floor(deg) % 90;
    bins[bi] += len;
  }

  // Extract circular hole/pin/boss boundary loops from connected open-edge components
  const circlesCad = [];
  const visNode = new Set();
  for (const startNode of adj.keys()) {
    if (visNode.has(startNode)) continue;
    const compNodes = [];
    const stack = [startNode];
    visNode.add(startNode);
    while (stack.length) {
      const u = stack.pop();
      compNodes.push(u);
      const nbrs = adj.get(u);
      if (!nbrs) continue;
      for (let i = 0; i < nbrs.length; i++) {
        const w = nbrs[i];
        if (!visNode.has(w)) {
          visNode.add(w);
          stack.push(w);
        }
      }
    }
    if (compNodes.length < 8) continue;
    let deg2Count = 0;
    let minU = Infinity, maxU = -Infinity, minV = Infinity, maxV = -Infinity;
    for (let i = 0; i < compNodes.length; i++) {
      const n = compNodes[i];
      if ((adj.get(n)?.length || 0) === 2) deg2Count += 1;
      const pt = k2pt.get(n);
      if (pt[0] < minU) minU = pt[0];
      if (pt[0] > maxU) maxU = pt[0];
      if (pt[1] < minV) minV = pt[1];
      if (pt[1] > maxV) maxV = pt[1];
    }
    if (deg2Count / compNodes.length < 0.85) continue;
    const sx = maxU - minU;
    const sy = maxV - minV;
    const maxS = Math.max(sx, sy);
    if (maxS < 0.8 || Math.abs(sx - sy) / maxS > 0.14) continue;
    const cu = 0.5 * (minU + maxU);
    const cv = 0.5 * (minV + maxV);
    let rSum = 0;
    const rs = new Float64Array(compNodes.length);
    for (let i = 0; i < compNodes.length; i++) {
      const pt = k2pt.get(compNodes[i]);
      const r = Math.hypot(pt[0] - cu, pt[1] - cv);
      rs[i] = r;
      rSum += r;
    }
    const rMean = rSum / compNodes.length;
    if (rMean < 0.4) continue;
    let varSum = 0;
    for (let i = 0; i < rs.length; i++) {
      const dr = rs[i] - rMean;
      varSum += dr * dr;
    }
    const rStd = Math.sqrt(varSum / rs.length);
    if (rStd / rMean >= 0.08) continue;

    // Deduplicate identical circle centers+radii
    const cCad = lift2DToCad(cu, cv);
    const dup = circlesCad.some((c) => (
      Math.hypot(c.centerCad[0] - cCad[0], c.centerCad[1] - cCad[1], c.centerCad[2] - cCad[2]) < 0.35
      && Math.abs(c.radius - rMean) < 0.35
    ));
    if (!dup) {
      circlesCad.push({ centerCad: cCad, radius: Number(rMean.toFixed(3)) });
    }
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
    if (bestScore / totalEdgeLen >= 0.24) {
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
      out.push(lift2DToCad(u, v));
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
    circlesCad,
    boundaryEdgesCad,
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
 * Project detected circular hole/pin centers onto Target Face B's (uAxis, vAxis) plane.
 */
export function projectCirclesCad(circlesCad, originCad, uAxis, vAxis, quatCad = null, pivotCad = null) {
  if (!circlesCad || !circlesCad.length) return [];
  const out = [];
  const v = new THREE.Vector3();
  for (let i = 0; i < circlesCad.length; i++) {
    const c = circlesCad[i];
    const p = c.centerCad;
    if (quatCad && pivotCad) {
      v.set(p[0] - pivotCad.x, p[1] - pivotCad.y, p[2] - pivotCad.z).applyQuaternion(quatCad);
    } else {
      v.set(p[0] - originCad.x, p[1] - originCad.y, p[2] - originCad.z);
    }
    out.push({ u: v.dot(uAxis), v: v.dot(vAxis), r: c.radius });
  }
  return out;
}

/**
 * Extract significant interior & outer straight boundary edge rails along U (constant u) and V (constant v).
 */
export function extractAxisEdgeRailsCad(boundaryEdgesCad, originCad, uAxis, vAxis) {
  if (!boundaryEdgesCad || !boundaryEdgesCad.length) return { railsU: [], railsV: [] };
  const bucketsU = new Map();
  const bucketsV = new Map();
  const a = new THREE.Vector3();
  const b = new THREE.Vector3();

  const addBucket = (map, coord, segMin, segMax, segLen) => {
    const k = Math.round(coord * 5); // 0.2mm clustering
    const prev = map.get(k);
    if (!prev) {
      map.set(k, { sum: coord * segLen, len: segLen, min: segMin, max: segMax });
    } else {
      prev.sum += coord * segLen;
      prev.len += segLen;
      if (segMin < prev.min) prev.min = segMin;
      if (segMax > prev.max) prev.max = segMax;
    }
  };

  for (let i = 0; i < boundaryEdgesCad.length; i++) {
    const ed = boundaryEdgesCad[i];
    a.set(ed.aCad[0] - originCad.x, ed.aCad[1] - originCad.y, ed.aCad[2] - originCad.z);
    b.set(ed.bCad[0] - originCad.x, ed.bCad[1] - originCad.y, ed.bCad[2] - originCad.z);
    const au = a.dot(uAxis), av = a.dot(vAxis);
    const bu = b.dot(uAxis), bv = b.dot(vAxis);
    const du = Math.abs(bu - au);
    const dv = Math.abs(bv - av);
    const len = Math.hypot(du, dv);
    if (len < 1.2) continue;
    // Nearly constant U (runs along V within ~3.5°)
    if (du <= len * 0.06) {
      addBucket(bucketsU, 0.5 * (au + bu), Math.min(av, bv), Math.max(av, bv), len);
    } else if (dv <= len * 0.06) {
      addBucket(bucketsV, 0.5 * (av + bv), Math.min(au, bu), Math.max(au, bu), len);
    }
  }

  const finalize = (map) => {
    const rails = [];
    for (const r of map.values()) {
      if (r.len >= 3.5) {
        rails.push({ coord: r.sum / r.len, len: r.len, min: r.min, max: r.max });
      }
    }
    return rails;
  };
  return { railsU: finalize(bucketsU), railsV: finalize(bucketsV) };
}

function radiiCompatible(rA, rB) {
  const lo = Math.max(0.2, Math.min(rA, rB));
  const hi = Math.max(rA, rB);
  return (hi / lo) <= 3.0;
}

/**
 * Find exact in-plane spinDeg and (slideX, slideY) alignments that lock circular pins/holes
 * between Face A and Face B. Supports both 2+ hole keyed patterns (solving exact rotation + XY!)
 * and single-hole concentric alignment. Uses mated-face overlap to rank symmetric 0°/180° fits
 * so the physically seated orientation always comes first.
 */
export function findHoleAlignments(
  circlesA_atZeroSpin,
  circlesB,
  curSpinDeg = 0,
  curX = 0,
  curY = 0,
  overlapCtx = null,
) {
  if (!circlesA_atZeroSpin?.length || !circlesB?.length) return [];
  const results = [];

  const scoreFaceOverlap = (dRad, sx, sy) => {
    if (!overlapCtx?.movingPts2D?.length || !overlapCtx?.targetBounds) return 0;
    const tb = overlapCtx.targetBounds;
    const cR = Math.cos(dRad), sR = Math.sin(dRad);
    let minU = Infinity, maxU = -Infinity, minV = Infinity, maxV = -Infinity;
    for (let i = 0; i < overlapCtx.movingPts2D.length; i++) {
      const p = overlapCtx.movingPts2D[i];
      const u = p[0] * cR - p[1] * sR + sx;
      const v = p[0] * sR + p[1] * cR + sy;
      if (u < minU) minU = u;
      if (u > maxU) maxU = u;
      if (v < minV) minV = v;
      if (v > maxV) maxV = v;
    }
    const mArea = Math.max(1e-4, (maxU - minU) * (maxV - minV));
    const ovU = Math.max(0, Math.min(maxU, tb.maxU) - Math.max(minU, tb.minU));
    const ovV = Math.max(0, Math.min(maxV, tb.maxV) - Math.max(minV, tb.minV));
    return (ovU * ovV) / mArea; // 1.0 = moving face sits 100% inside target face
  };

  // Multi-hole keyed lock (solves exact rotation + translation!)
  if (circlesA_atZeroSpin.length >= 2 && circlesB.length >= 2) {
    for (let i = 0; i < circlesA_atZeroSpin.length; i++) {
      for (let j = i + 1; j < circlesA_atZeroSpin.length; j++) {
        const a1 = circlesA_atZeroSpin[i];
        const a2 = circlesA_atZeroSpin[j];
        const dA = Math.hypot(a2.u - a1.u, a2.v - a1.v);
        if (dA < 1.0) continue;
        const angA = Math.atan2(a2.v - a1.v, a2.u - a1.u);
        for (let p = 0; p < circlesB.length; p++) {
          for (let q = 0; q < circlesB.length; q++) {
            if (p === q) continue;
            const b1 = circlesB[p];
            const b2 = circlesB[q];
            if (!radiiCompatible(a1.r, b1.r) || !radiiCompatible(a2.r, b2.r)) continue;
            const dB = Math.hypot(b2.u - b1.u, b2.v - b1.v);
            if (Math.abs(dA - dB) > 0.45) continue;
            const angB = Math.atan2(b2.v - b1.v, b2.u - b1.u);
            const dRad = angB - angA;
            const cR = Math.cos(dRad), sR = Math.sin(dRad);
            const rot = (pt) => ({ u: pt.u * cR - pt.v * sR, v: pt.u * sR + pt.v * cR });
            const ra1 = rot(a1);
            const ra2 = rot(a2);
            const sx = 0.5 * ((b1.u - ra1.u) + (b2.u - ra2.u));
            const sy = 0.5 * ((b1.v - ra1.v) + (b2.v - ra2.v));
            const matched = [];
            let errSum = 0;
            for (let k = 0; k < circlesA_atZeroSpin.length; k++) {
              const rk = rot(circlesA_atZeroSpin[k]);
              const ku = rk.u + sx, kv = rk.v + sy;
              let bestErr = 0.55;
              let bestB = null;
              for (let m = 0; m < circlesB.length; m++) {
                if (!radiiCompatible(circlesA_atZeroSpin[k].r, circlesB[m].r)) continue;
                const er = Math.hypot(circlesB[m].u - ku, circlesB[m].v - kv);
                if (er < bestErr) {
                  bestErr = er;
                  bestB = circlesB[m];
                }
              }
              if (bestB) {
                matched.push({ u: bestB.u, v: bestB.v, r: Math.max(circlesA_atZeroSpin[k].r, bestB.r) });
                errSum += bestErr;
              }
            }
            let spinDeg = (dRad * 180) / Math.PI;
            spinDeg = ((spinDeg + 180) % 360 + 360) % 360 - 180;
            const dup = results.some((r) => {
              let da = Math.abs(r.spinDeg - spinDeg);
              if (da > 180) da = 360 - da;
              return da < 1.5 && Math.hypot(r.x - sx, r.y - sy) < 0.5;
            });
            if (!dup && matched.length >= 2) {
              results.push({
                count: matched.length,
                spinDeg: Number(spinDeg.toFixed(2)),
                x: Number(sx.toFixed(2)),
                y: Number(sy.toFixed(2)),
                err: errSum / matched.length,
                overlap: scoreFaceOverlap(dRad, sx, sy),
                rings: matched,
              });
            }
          }
        }
      }
    }
  }

  if (results.length) {
    results.sort((a, b) => {
      if (b.count !== a.count) return b.count - a.count;
      // Treat hole errors within 0.15mm as tied so face overlap chooses the physically seated orientation!
      if (Math.abs(a.err - b.err) > 0.15) return a.err - b.err;
      if (Math.abs((b.overlap || 0) - (a.overlap || 0)) > 0.04) return (b.overlap || 0) - (a.overlap || 0);
      return Math.abs(a.spinDeg - curSpinDeg) - Math.abs(b.spinDeg - curSpinDeg);
    });
    return results;
  }

  // Fallback: single-hole concentric alignment (keeps current spinDeg)
  const radCur = (curSpinDeg * Math.PI) / 180;
  const cR = Math.cos(radCur), sR = Math.sin(radCur);
  for (const a of circlesA_atZeroSpin) {
    const ru = a.u * cR - a.v * sR;
    const rv = a.u * sR + a.v * cR;
    for (const b of circlesB) {
      if (!radiiCompatible(a.r, b.r)) continue;
      const sx = b.u - ru;
      const sy = b.v - rv;
      const rDiff = Math.abs(a.r - b.r);
      const distMove = Math.hypot(sx - curX, sy - curY);
      const ov = scoreFaceOverlap(radCur, sx, sy);
      results.push({
        count: 1,
        spinDeg: Number(curSpinDeg.toFixed(2)),
        x: Number(sx.toFixed(2)),
        y: Number(sy.toFixed(2)),
        err: rDiff * 2 + distMove * 0.02 - ov * 1.5,
        overlap: ov,
        rings: [{ u: b.u, v: b.v, r: Math.max(a.r, b.r) }],
      });
    }
  }
  results.sort((a, b) => a.err - b.err);
  return results.slice(0, 8);
}

/**
 * Magnetic concentric-hole, outer-edge, interior-rail, centerline, and flush-butt solver on a mated 2D plane.
 */
export function solveMatedPlaneSnap(
  rawX,
  rawY,
  { movingFace, movingPart, targetFace, targetPart, movingCircles = [], targetCircles = [], targetRailsU = [], targetRailsV = [] } = {},
  opts = {},
) {
  const holeTol = opts.holeTol ?? 3.8;
  const edgeTol = opts.edgeTol ?? 2.8;
  const buttTol = opts.buttTol ?? 2.2;

  // Tier 0 (Highest priority): Concentric Pin / Hole Lock (1-hole or 2+ simultaneous holes!)
  if (movingCircles.length && targetCircles.length) {
    let bestHole = null;
    for (let i = 0; i < movingCircles.length; i++) {
      const mc = movingCircles[i];
      for (let j = 0; j < targetCircles.length; j++) {
        const tc = targetCircles[j];
        if (!radiiCompatible(mc.r, tc.r)) continue;
        const tx = tc.u - mc.u;
        const ty = tc.v - mc.v;
        const dist = Math.hypot(tx - rawX, ty - rawY);
        if (dist > holeTol) continue;
        const rings = [];
        for (let k = 0; k < movingCircles.length; k++) {
          const mk = movingCircles[k];
          const ku = mk.u + tx, kv = mk.v + ty;
          for (let m = 0; m < targetCircles.length; m++) {
            const tm = targetCircles[m];
            if (!radiiCompatible(mk.r, tm.r)) continue;
            if (Math.hypot(tm.u - ku, tm.v - kv) <= 0.45) {
              rings.push({ u: tm.u, v: tm.v, r: Math.max(mk.r, tm.r) });
              break;
            }
          }
        }
        const count = Math.max(1, rings.length);
        const score = dist - (count - 1) * 4.5;
        if (!bestHole || score < bestHole.score) {
          bestHole = { tx, ty, count, rings, score };
        }
      }
    }
    if (bestHole) {
      return {
        x: bestHole.tx,
        y: bestHole.ty,
        guideU: null,
        guideV: null,
        rings: bestHole.rings,
        label: bestHole.count >= 2 ? `Snap: ${bestHole.count} Holes Locked` : 'Snap: Hole Center',
        snapKey: `H${bestHole.count}:${bestHole.tx.toFixed(1)},${bestHole.ty.toFixed(1)}`,
      };
    }
  }

  const pairs = [];
  if (movingFace && targetFace) pairs.push({ m: movingFace, t: targetFace, penalty: 0.0, src: 'face' });
  if (movingPart && targetPart) pairs.push({ m: movingPart, t: targetPart, penalty: 0.35, src: 'part' });
  if (movingPart && targetFace) pairs.push({ m: movingPart, t: targetFace, penalty: 0.55, src: 'cross' });
  if (movingFace && targetPart) pairs.push({ m: movingFace, t: targetPart, penalty: 0.55, src: 'cross' });

  if (!pairs.length) {
    const snapX = Math.abs(rawX) <= 1.5;
    const snapY = Math.abs(rawY) <= 1.5;
    const x = snapX ? 0 : rawX;
    const y = snapY ? 0 : rawY;
    return {
      x,
      y,
      guideU: snapX ? { coord: 0, spanMin: -55, spanMax: 55, kind: 'center' } : null,
      guideV: snapY ? { coord: 0, spanMin: -55, spanMax: 55, kind: 'center' } : null,
      rings: [],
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

  // Interior straight-edge rails on Target Face B (catches stepped ledges & recessed walls!)
  const mRef = movingFace || movingPart;
  if (mRef && targetRailsU.length) {
    for (let i = 0; i < targetRailsU.length; i++) {
      const rail = targetRailsU[i];
      for (const mEdge of [mRef.minU, mRef.maxU]) {
        const target = rail.coord - mEdge;
        const err = Math.abs(target - rawX);
        if (err <= edgeTol) {
          const score = err + 0.18;
          if (!bestU || score < bestU.score) {
            bestU = {
              target,
              rail: rail.coord,
              kind: 'edge',
              err,
              score,
              m: mRef,
              t: { minV: rail.min, maxV: rail.max },
              src: 'rail',
            };
          }
        }
      }
    }
  }
  if (mRef && targetRailsV.length) {
    for (let i = 0; i < targetRailsV.length; i++) {
      const rail = targetRailsV[i];
      for (const mEdge of [mRef.minV, mRef.maxV]) {
        const target = rail.coord - mEdge;
        const err = Math.abs(target - rawY);
        if (err <= edgeTol) {
          const score = err + 0.18;
          if (!bestV || score < bestV.score) {
            bestV = {
              target,
              rail: rail.coord,
              kind: 'edge',
              err,
              score,
              m: mRef,
              t: { minU: rail.min, maxU: rail.max },
              src: 'rail',
            };
          }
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

  return { x, y, guideU, guideV, rings: [], label, snapKey };
}
