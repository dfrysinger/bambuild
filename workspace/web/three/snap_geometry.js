// General 2D Mated-Plane Feature Registration Engine for Face-to-Face Snap.
// Works purely on loaded Three.js BufferGeometries in CAD Z-up coordinates:
//   1. Extracts connected coplanar face patches (filtering stray disconnected slivers)
//   2. Merges collinear open boundary edges into real straight seams at ANY angle
//   3. Detects circular pin/hole/boss boundary loops
//   4. Computes optimal initial mate rotation via pin-constellation + multi-seam consensus
//   5. Live drag solver:
//      - Tier 0: 2+ pin constellation lock WITH ±8° rotation micro-snap (or 1-hole concentric)
//      - Tier 1: True parallel seam-to-seam snap at ANY angle + 2x2 non-parallel seam corner lock
//      - Tier 2: Fallback face/part centerline & outer-edge snap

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

function normAngleDeg(deg) {
  let a = ((Number(deg) || 0) + 180) % 360;
  if (a < 0) a += 360;
  return a - 180;
}

function angleDiffDeg(a, b) {
  return normAngleDeg(a - b);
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
 * Merge collinear open boundary edges in 2D into clean, maximal physical straight seam segments
 * at arbitrary angles (works equally well on rectangles, trapezoids, wedges, hexagons, chamfers).
 */
function mergeBoundarySeams2D(rawEdges, minSeamLen = 2.2) {
  if (!rawEdges || !rawEdges.length) return [];
  // Normalize each segment direction to [0, π) so collinear edges share a canonical (dir, normal, lineOffset)
  const segs = [];
  for (let i = 0; i < rawEdges.length; i++) {
    const e = rawEdges[i];
    let du = e.u1 - e.u0;
    let dv = e.v1 - e.v0;
    const len = Math.hypot(du, dv);
    if (len < 0.35) continue;
    du /= len; dv /= len;
    if (dv < -1e-6 || (Math.abs(dv) <= 1e-6 && du < 0)) {
      du = -du; dv = -dv;
    }
    const nu = -dv, nv = du;
    const dLine = e.u0 * nu + e.v0 * nv;
    const t0 = e.u0 * du + e.v0 * dv;
    const t1 = e.u1 * du + e.v1 * dv;
    segs.push({
      du, dv, nu, nv, dLine,
      tMin: Math.min(t0, t1),
      tMax: Math.max(t0, t1),
      len,
    });
  }
  // Cluster collinear segments (angle <= 2.5 deg, perpendicular offset <= 0.16mm)
  const cosAngTol = Math.cos((2.5 * Math.PI) / 180);
  const clusters = [];
  for (let i = 0; i < segs.length; i++) {
    const s = segs[i];
    let matched = null;
    for (let j = 0; j < clusters.length; j++) {
      const c = clusters[j];
      const dot = s.du * c.du + s.dv * c.dv;
      if (Math.abs(dot) < cosAngTol) continue;
      const sign = dot >= 0 ? 1 : -1;
      const perpDiff = Math.abs(s.dLine * sign - c.dLine);
      if (perpDiff <= 0.16) {
        matched = { c, sign };
        break;
      }
    }
    if (!matched) {
      clusters.push({
        du: s.du, dv: s.dv, nu: s.nu, nv: s.nv, dLine: s.dLine,
        wSum: s.len,
        intervals: [[s.tMin, s.tMax]],
      });
    } else {
      const { c } = matched;
      // Re-project segment onto cluster's canonical (du, dv)
      const aU = s.du * s.tMin + s.nu * s.dLine;
      const aV = s.dv * s.tMin + s.nv * s.dLine;
      const bU = s.du * s.tMax + s.nu * s.dLine;
      const bV = s.dv * s.tMax + s.nv * s.dLine;
      const ta = aU * c.du + aV * c.dv;
      const tb = bU * c.du + bV * c.dv;
      c.intervals.push([Math.min(ta, tb), Math.max(ta, tb)]);
      c.wSum += s.len;
    }
  }

  // Merge contiguous/nearly-touching intervals (gap <= 0.45mm) on each collinear line
  const seams = [];
  for (let j = 0; j < clusters.length; j++) {
    const c = clusters[j];
    const ivs = c.intervals.sort((a, b) => a[0] - b[0]);
    const merged = [ivs[0].slice()];
    for (let k = 1; k < ivs.length; k++) {
      const cur = ivs[k];
      const last = merged[merged.length - 1];
      if (cur[0] <= last[1] + 0.45) {
        if (cur[1] > last[1]) last[1] = cur[1];
      } else {
        merged.push(cur.slice());
      }
    }
    for (let k = 0; k < merged.length; k++) {
      const [t0, t1] = merged[k];
      const len = t1 - t0;
      if (len < minSeamLen) continue;
      const u0 = c.du * t0 + c.nu * c.dLine;
      const v0 = c.dv * t0 + c.nv * c.dLine;
      const u1 = c.du * t1 + c.nu * c.dLine;
      const v1 = c.dv * t1 + c.nv * c.dLine;
      seams.push({ u0, v0, u1, v1, len });
    }
  }
  seams.sort((a, b) => b.len - a.len);
  return seams.slice(0, 32);
}

/**
 * Analyze a picked flat face and its parent rigid object(s) from Three.js meshes.
 */
export function analyzeMeshSnapFace(meshes, pointWorld, normalWorld, originOffset = { cx: 0, cy: 0, cz: 0 }) {
  const { cx = 0, cy = 0, cz = 0 } = originOffset || {};
  const nW = normalWorld.clone().normalize();
  const nCad = new THREE.Vector3(nW.x, -nW.z, nW.y).normalize();
  const pCad = new THREE.Vector3(pointWorld.x + cx, -pointWorld.z + cy, pointWorld.y + cz);
  const { uAxis: refU, vAxis: refV } = computeDefaultTangentBasisCad(nCad);
  const refUW = new THREE.Vector3(refU.x, refU.z, -refU.y).normalize();
  const refVW = new THREE.Vector3(refV.x, refV.z, -refV.y).normalize();

  const COPLANAR_TOL = 0.35;
  const NORMAL_DOT_MIN = 0.96;
  // 0.02 mm grid (matching mesh_subparts.js) avoids collapsing adjacent vertices on high-res bolt holes
  const qKey = (u, v) => `${Math.round(u * 50)},${Math.round(v * 50)}`;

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

    const stride = pos.count > 4000 ? Math.floor(pos.count / 2500) : 1;
    for (let i = 0; i < pos.count; i += stride) {
      tmpW.fromBufferAttribute(pos, i).applyMatrix4(mw).sub(pointWorld);
      partPts2D.push([tmpW.dot(refUW), tmpW.dot(refVW)]);
    }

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

  let anchorPatch = null;
  for (const p of patches) {
    if (!anchorPatch) anchorPatch = p;
    else if (p.containsClick && !anchorPatch.containsClick) anchorPatch = p;
    else if (p.containsClick === anchorPatch.containsClick && p.minDistSq < anchorPatch.minDistSq) anchorPatch = p;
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

  const edgeMap = new Map();
  const addEdge = (u0, v0, u1, v1, k0, k1) => {
    if (k0 === k1) return;
    const key = k0 < k1 ? `${k0}|${k1}` : `${k1}|${k0}`;
    const existing = edgeMap.get(key);
    if (existing) existing.count += 1;
    else edgeMap.set(key, { u0, v0, u1, v1, k0, k1, count: 1 });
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

  const facePts2D = [];
  const openEdges2D = [];
  const adj = new Map();
  const k2pt = new Map();
  const bins = new Float64Array(90);
  let totalEdgeLen = 0;

  for (const ed of edgeMap.values()) {
    if (ed.count !== 1) continue;
    facePts2D.push([ed.u0, ed.v0], [ed.u1, ed.v1]);
    openEdges2D.push(ed);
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
    totalEdgeLen += len;
    let deg = (Math.atan2(dv, du) * 180) / Math.PI;
    deg = ((deg % 90) + 90) % 90;
    bins[Math.floor(deg) % 90] += len;
  }

  // Extract circular hole/pin/boss boundary loops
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
    if (Math.sqrt(varSum / rs.length) / rMean >= 0.08) continue;

    const cCad = lift2DToCad(cu, cv);
    const dup = circlesCad.some((c) => (
      Math.hypot(c.centerCad[0] - cCad[0], c.centerCad[1] - cCad[1], c.centerCad[2] - cCad[2]) < 0.35
      && Math.abs(c.radius - rMean) < 0.35
    ));
    if (!dup) {
      circlesCad.push({ centerCad: cCad, radius: Number(rMean.toFixed(3)) });
    }
  }

  // Merge collinear open edges into real physical straight seams at ANY angle
  const seams2D = mergeBoundarySeams2D(openEdges2D, 2.2);
  const seamsCad = seams2D.map((s) => ({
    aCad: lift2DToCad(s.u0, s.v0),
    bCad: lift2DToCad(s.u1, s.v1),
    len: Number(s.len.toFixed(3)),
  }));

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
      for (const ed of openEdges2D) {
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
    seamsCad,
  };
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
 * Project merged straight seam segments onto Target Face B's (uAxis, vAxis) plane.
 */
export function projectSeamsCad(seamsCad, originCad, uAxis, vAxis, quatCad = null, pivotCad = null) {
  if (!seamsCad || !seamsCad.length) return [];
  const out = [];
  const va = new THREE.Vector3();
  const vb = new THREE.Vector3();
  for (let i = 0; i < seamsCad.length; i++) {
    const s = seamsCad[i];
    if (quatCad && pivotCad) {
      va.set(s.aCad[0] - pivotCad.x, s.aCad[1] - pivotCad.y, s.aCad[2] - pivotCad.z).applyQuaternion(quatCad);
      vb.set(s.bCad[0] - pivotCad.x, s.bCad[1] - pivotCad.y, s.bCad[2] - pivotCad.z).applyQuaternion(quatCad);
    } else {
      va.set(s.aCad[0] - originCad.x, s.aCad[1] - originCad.y, s.aCad[2] - originCad.z);
      vb.set(s.bCad[0] - originCad.x, s.bCad[1] - originCad.y, s.bCad[2] - originCad.z);
    }
    const u0 = va.dot(uAxis), v0 = va.dot(vAxis);
    const u1 = vb.dot(uAxis), v1 = vb.dot(vAxis);
    const du = u1 - u0, dv = v1 - v0;
    const len = Math.hypot(du, dv);
    if (len < 1.5) continue;
    const ux = du / len, uy = dv / len;
    out.push({
      u0, v0, u1, v1, len,
      dx: ux, dy: uy,
      nx: -uy, ny: ux,
      ang: Math.atan2(uy, ux),
    });
  }
  return out;
}

function radiiCompatible(rA, rB) {
  const lo = Math.max(0.2, Math.min(rA, rB));
  const hi = Math.max(rA, rB);
  return (hi / lo) <= 3.0;
}

/**
 * Find exact in-plane spinDeg and (slideX, slideY) alignments that lock circular pins/holes
 * between Face A and Face B. Ranks symmetric fits by face overlap so the physically seated
 * orientation wins first.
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
    return (ovU * ovV) / mArea;
  };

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
            const spinDeg = normAngleDeg((dRad * 180) / Math.PI);
            const dup = results.some((r) => (
              Math.abs(angleDiffDeg(r.spinDeg, spinDeg)) < 1.5
              && Math.hypot(r.x - sx, r.y - sy) < 0.5
            ));
            if (!dup && matched.length >= 2) {
              results.push({
                count: matched.length,
                spinDeg: Number(spinDeg.toFixed(3)),
                x: Number(sx.toFixed(3)),
                y: Number(sy.toFixed(3)),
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
      if (Math.abs(a.err - b.err) > 0.15) return a.err - b.err;
      if (Math.abs((b.overlap || 0) - (a.overlap || 0)) > 0.04) return (b.overlap || 0) - (a.overlap || 0);
      return Math.abs(angleDiffDeg(a.spinDeg, curSpinDeg)) - Math.abs(angleDiffDeg(b.spinDeg, curSpinDeg));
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
 * Smart initial mate rotation around nB (replaces single-edge auto-square!).
 * Priority 1: Multi-pin constellation match (2+ pins with high overlap -> dead-exact alignment).
 * Priority 2: Multi-seam consensus across ALL straight boundary seams at ANY angle (handles trapezoids,
 *             wedges, hexagons, and rectangles cleanly without twisting onto one mismatched diagonal!).
 */
export function computeSmartMateRotationRad(profA, profB, qAlign, pACad, pBCad, uAxis, vAxis) {
  if (!profA || !profB || !qAlign) return 0;

  // Priority 1: 2+ circular pin/hole constellation
  if (profA.circlesCad?.length >= 2 && profB.circlesCad?.length >= 2) {
    const cA = projectCirclesCad(profA.circlesCad, pBCad, uAxis, vAxis, qAlign, pACad);
    const cB = projectCirclesCad(profB.circlesCad, pBCad, uAxis, vAxis);
    const targetBounds = projectHullBoundsCad(profB.faceHullCad || profB.partHullCad, pBCad, uAxis, vAxis);
    const hullA = profA.faceHullCad || profA.partHullCad || [];
    const tv = new THREE.Vector3();
    const movingPts2D = hullA.map((p) => {
      tv.set(p[0] - pACad.x, p[1] - pACad.y, p[2] - pACad.z).applyQuaternion(qAlign);
      return [tv.dot(uAxis), tv.dot(vAxis)];
    });
    const alns = findHoleAlignments(cA, cB, 0, 0, 0, { movingPts2D, targetBounds });
    if (alns.length && alns[0].count >= 2 && alns[0].err <= 0.15 && (alns[0].overlap ?? 0) >= 0.45) {
      return THREE.MathUtils.degToRad(alns[0].spinDeg);
    }
  }

  // Priority 2: Multi-seam directional consensus across ALL straight seams of A and B
  const seamsA = projectSeamsCad(profA.seamsCad, pBCad, uAxis, vAxis, qAlign, pACad).slice(0, 12);
  const seamsB = projectSeamsCad(profB.seamsCad, pBCad, uAxis, vAxis).slice(0, 16);
  if (!seamsA.length || !seamsB.length) return 0;

  const candDegs = [0];
  const addCand = (deg) => {
    const nd = normAngleDeg(deg);
    if (!candDegs.some((d) => Math.abs(angleDiffDeg(d, nd)) < 1.2)) {
      candDegs.push(nd);
    }
  };
  for (let i = 0; i < Math.min(6, seamsA.length); i++) {
    for (let j = 0; j < Math.min(8, seamsB.length); j++) {
      const diff = ((seamsB[j].ang - seamsA[i].ang) * 180) / Math.PI;
      addCand(diff);
      addCand(diff + 180);
    }
  }

  const cosTol = Math.cos((2.0 * Math.PI) / 180);
  let bestDeg = 0;
  let bestScore = -1;
  for (let c = 0; c < candDegs.length; c++) {
    const deg = candDegs[c];
    const rad = (deg * Math.PI) / 180;
    const cR = Math.cos(rad), sR = Math.sin(rad);
    let score = 0;
    let matchedCount = 0;
    for (let i = 0; i < seamsA.length; i++) {
      const sa = seamsA[i];
      const rdx = sa.dx * cR - sa.dy * sR;
      const rdy = sa.dx * sR + sa.dy * cR;
      let bestMatchLen = 0;
      for (let j = 0; j < seamsB.length; j++) {
        const sb = seamsB[j];
        if (Math.abs(rdx * sb.dx + rdy * sb.dy) >= cosTol) {
          const ml = Math.min(sa.len, sb.len);
          if (ml > bestMatchLen) bestMatchLen = ml;
        }
      }
      if (bestMatchLen > 0) {
        score += bestMatchLen;
        matchedCount += 1;
      }
    }
    // Bonus for matching multiple distinct seams; tiny preference for minimal rotation when tied (e.g. 0° vs 180°)
    const total = score + matchedCount * 3.0 - Math.abs(deg) * 0.015;
    if (total > bestScore) {
      bestScore = total;
      bestDeg = deg;
    }
  }
  return THREE.MathUtils.degToRad(bestDeg);
}

function buildSeamSegment2D(sA, sB, sx, sy) {
  // Union of sA shifted by (sx, sy) and sB projected onto sB's line for crisp gold highlight
  const a0u = sA.u0 + sx, a0v = sA.v0 + sy;
  const a1u = sA.u1 + sx, a1v = sA.v1 + sy;
  const tB0 = sB.u0 * sB.dx + sB.v0 * sB.dy;
  const tB1 = sB.u1 * sB.dx + sB.v1 * sB.dy;
  const tA0 = a0u * sB.dx + a0v * sB.dy;
  const tA1 = a1u * sB.dx + a1v * sB.dy;
  const tMin = Math.min(tB0, tB1, tA0, tA1) - 3;
  const tMax = Math.max(tB0, tB1, tA0, tA1) + 3;
  const dLine = sB.u0 * sB.nx + sB.v0 * sB.ny;
  return {
    a: [sB.dx * tMin + sB.nx * dLine, sB.dy * tMin + sB.ny * dLine],
    b: [sB.dx * tMax + sB.nx * dLine, sB.dy * tMax + sB.ny * dLine],
    kind: 'edge',
  };
}

function extractMajorFlatFacesWorld(meshes, maxFaces = 14) {
  const buckets = new Map();
  const a = new THREE.Vector3();
  const b = new THREE.Vector3();
  const c = new THREE.Vector3();
  const e1 = new THREE.Vector3();
  const e2 = new THREE.Vector3();
  const n = new THREE.Vector3();

  for (const mesh of meshes || []) {
    const geom = mesh?.geometry;
    const pos = geom?.attributes?.position;
    if (!pos || pos.count < 3) continue;
    mesh.updateWorldMatrix(true, false);
    const mw = mesh.matrixWorld;
    const idx = geom.index;
    const triCount = idx ? Math.floor(idx.count / 3) : Math.floor(pos.count / 3);
    const step = triCount > 60000 ? Math.ceil(triCount / 60000) : 1;
    for (let t = 0; t < triCount; t += step) {
      const i0 = idx ? idx.getX(t * 3) : t * 3;
      const i1 = idx ? idx.getX(t * 3 + 1) : t * 3 + 1;
      const i2 = idx ? idx.getX(t * 3 + 2) : t * 3 + 2;
      a.fromBufferAttribute(pos, i0).applyMatrix4(mw);
      b.fromBufferAttribute(pos, i1).applyMatrix4(mw);
      c.fromBufferAttribute(pos, i2).applyMatrix4(mw);
      e1.subVectors(b, a);
      e2.subVectors(c, a);
      n.crossVectors(e1, e2);
      const ln = n.length();
      if (ln < 1e-8) continue;
      n.divideScalar(ln);
      const area = 0.5 * ln * step;
      const d = a.dot(n);
      // Coarse quantize normal (~3 deg) and plane offset (0.5mm) to cluster flat faces fast
      const key = `${Math.round(n.x * 20)},${Math.round(n.y * 20)},${Math.round(n.z * 20)}|${Math.round(d * 2)}`;
      let st = buckets.get(key);
      if (!st) {
        st = {
          area: 0,
          nx: 0, ny: 0, nz: 0,
          cx: 0, cy: 0, cz: 0,
          minX: Infinity, maxX: -Infinity,
          minY: Infinity, maxY: -Infinity,
          minZ: Infinity, maxZ: -Infinity,
        };
        buckets.set(key, st);
      }
      st.area += area;
      st.nx += n.x * area;
      st.ny += n.y * area;
      st.nz += n.z * area;
      const mx = (a.x + b.x + c.x) / 3;
      const my = (a.y + b.y + c.y) / 3;
      const mz = (a.z + b.z + c.z) / 3;
      st.cx += mx * area;
      st.cy += my * area;
      st.cz += mz * area;
      for (const p of [a, b, c]) {
        if (p.x < st.minX) st.minX = p.x; if (p.x > st.maxX) st.maxX = p.x;
        if (p.y < st.minY) st.minY = p.y; if (p.y > st.maxY) st.maxY = p.y;
        if (p.z < st.minZ) st.minZ = p.z; if (p.z > st.maxZ) st.maxZ = p.z;
      }
    }
  }

  const out = [];
  for (const st of buckets.values()) {
    if (st.area < 6.0) continue;
    const nw = new THREE.Vector3(st.nx, st.ny, st.nz);
    if (nw.lengthSq() < 1e-8) continue;
    nw.normalize();
    const pt = new THREE.Vector3(st.cx / st.area, st.cy / st.area, st.cz / st.area);
    out.push({
      area: st.area,
      normalWorld: nw,
      pointWorld: pt,
      box: new THREE.Box3(
        new THREE.Vector3(st.minX, st.minY, st.minZ),
        new THREE.Vector3(st.maxX, st.maxY, st.maxZ),
      ),
    });
  }
  out.sort((x, y) => y.area - x.area);
  return out.slice(0, maxFaces);
}

/**
 * Automatically detect the strongest contacting opposing flat face pair between a grabbed part
 * and any nearby/touching neighbor part in 3D space (works on both flat and sloped pockets!).
 * Returns { faceA, faceB, neighborMeshes, gapMm } or null if the part is not resting on a neighbor face.
 */
export function findContactingFacePair(dragMeshes, neighborGroups, { maxGapMm = 1.2, minOppDot = -0.985 } = {}) {
  if (!dragMeshes?.length || !neighborGroups?.length) return null;
  const facesA = extractMajorFlatFacesWorld(dragMeshes, 14);
  if (!facesA.length) return null;

  let best = null;
  const expandBox = new THREE.Box3();
  for (const nb of neighborGroups) {
    if (!nb?.meshes?.length) continue;
    const facesB = extractMajorFlatFacesWorld(nb.meshes, 14);
    if (!facesB.length) continue;
    for (let i = 0; i < facesA.length; i++) {
      const fa = facesA[i];
      for (let j = 0; j < facesB.length; j++) {
        const fb = facesB[j];
        const dot = fa.normalWorld.dot(fb.normalWorld);
        if (dot > minOppDot) continue;
        // Signed separation along fb's outward normal: must be front-to-front (rejects
        // back-to-back / floor-brim overlaps where face A sits behind face B's outward normal)
        const signedSep = fa.pointWorld.clone().sub(fb.pointWorld).dot(fb.normalWorld);
        if (signedSep < -0.08 || signedSep > maxGapMm) continue;
        const sep = Math.abs(signedSep);
        // Require 3D face bounding boxes to overlap (within 2.5mm tolerance)
        expandBox.copy(fb.box).expandByScalar(2.5);
        if (!expandBox.intersectsBox(fa.box)) continue;
        const ovX = Math.max(0, Math.min(fa.box.max.x, fb.box.max.x) - Math.max(fa.box.min.x, fb.box.min.x));
        const ovY = Math.max(0, Math.min(fa.box.max.y, fb.box.max.y) - Math.max(fa.box.min.y, fb.box.min.y));
        const ovZ = Math.max(0, Math.min(fa.box.max.z, fb.box.max.z) - Math.max(fa.box.min.z, fb.box.min.z));
        // Surface overlap proxy: product of the two largest overlap dimensions
        const dims = [ovX, ovY, ovZ].sort((x, y) => y - x);
        const ovArea = dims[0] * dims[1];
        if (ovArea < 4.0) continue;
        const score = ovArea / (1 + sep * 4.0) + Math.min(fa.area, fb.area) * 0.15;
        if (!best || score > best.score) {
          best = { faceA: fa, faceB: fb, neighborMeshes: nb.meshes, gapMm: sep, score };
        }
      }
    }
  }
  return best;
}

/**
 * Measure whether a face (pointWorld, normalWorld) on `meshes` has an opposing parallel wall
 * directly in front of it (a slot/clevis cheek pair -> `slotWidth`) and/or directly behind it
 * (a solid tongue/tab thickness -> `solidWidth`).
 */
function measureOpposingParallelWidths(meshes, pointWorld, normalWorld) {
  if (!meshes?.length || !pointWorld || !normalWorld) return { slotWidth: null, solidWidth: null };
  const n0 = normalWorld.clone().normalize();
  const ref = Math.abs(n0.x) < 0.9 ? new THREE.Vector3(1, 0, 0) : new THREE.Vector3(0, 1, 0);
  const uW = new THREE.Vector3().crossVectors(n0, ref).normalize();
  const vW = new THREE.Vector3().crossVectors(n0, uW).normalize();

  // First find the 2D tangent bounds of the tapped face patch itself so we only match overlapping opposing walls!
  const faces = extractMajorFlatFacesWorld(meshes, 24);
  if (!faces.length) return { slotWidth: null, solidWidth: null };

  const projectBox2D = (box) => {
    let minU = Infinity, maxU = -Infinity, minV = Infinity, maxV = -Infinity;
    const pt = new THREE.Vector3();
    for (const bx of [box.min.x, box.max.x]) {
      for (const by of [box.min.y, box.max.y]) {
        for (const bz of [box.min.z, box.max.z]) {
          pt.set(bx - pointWorld.x, by - pointWorld.y, bz - pointWorld.z);
          const u = pt.dot(uW);
          const v = pt.dot(vW);
          if (u < minU) minU = u; if (u > maxU) maxU = u;
          if (v < minV) minV = v; if (v > maxV) maxV = v;
        }
      }
    }
    return { minU, maxU, minV, maxV };
  };

  let selfFace = null;
  let bestSelfDist = Infinity;
  for (const f of faces) {
    if (f.normalWorld.dot(n0) < 0.985) continue;
    const dPlane = Math.abs(f.pointWorld.clone().sub(pointWorld).dot(n0));
    if (dPlane > 0.35) continue;
    const dPt = f.pointWorld.distanceTo(pointWorld);
    if (dPt < bestSelfDist) {
      bestSelfDist = dPt;
      selfFace = f;
    }
  }
  const self2D = selfFace ? projectBox2D(selfFace.box) : null;

  let slotWidth = null;
  let solidWidth = null;
  for (const f of faces) {
    if (f.normalWorld.dot(n0) > -0.985) continue;
    const signedD = f.pointWorld.clone().sub(pointWorld).dot(n0);
    const absD = Math.abs(signedD);
    if (absD < 0.8 || absD > 35.0) continue;
    if (self2D) {
      const f2D = projectBox2D(f.box);
      const ovU = Math.min(self2D.maxU, f2D.maxU) - Math.max(self2D.minU, f2D.minU);
      const ovV = Math.min(self2D.maxV, f2D.maxV) - Math.max(self2D.minV, f2D.minV);
      if (ovU < 2.0 || ovV < 2.0) continue;
    }
    if (signedD > 0) {
      if (slotWidth == null || absD < slotWidth) slotWidth = absD;
    } else if (solidWidth == null || absD < solidWidth) {
      solidWidth = absD;
    }
  }
  return { slotWidth, solidWidth };
}

/**
 * Generalizable Width-Mate / Tongue-in-Cheek centering:
 * If one part has an inner fork/slot (`slotWidth`) and the mating part has a solid tongue (`solidWidth`)
 * with tight print clearance (`0.02 .. 2.5 mm`), return `+0.5 * (slotWidth - solidWidth)` along target
 * normal `nB` so BOTH cheek gaps are dead-even! Otherwise returns `0`.
 */
export function computeSlotCenterGap(meshesA, pointWorldA, normalWorldA, meshesB, pointWorldB, normalWorldB) {
  const wA = measureOpposingParallelWidths(meshesA, pointWorldA, normalWorldA);
  const wB = measureOpposingParallelWidths(meshesB, pointWorldB, normalWorldB);
  // Case 1: Fork/cheeks on A straddling solid tongue on B
  if (wA.slotWidth != null && wB.solidWidth != null && wB.slotWidth == null) {
    const clr = wA.slotWidth - wB.solidWidth;
    if (clr >= 0.02 && clr <= 2.5) return 0.5 * clr;
  }
  // Case 2: Solid tongue on A entering fork/cheeks on B
  if (wA.solidWidth != null && wA.slotWidth == null && wB.slotWidth != null) {
    const clr = wB.slotWidth - wA.solidWidth;
    if (clr >= 0.02 && clr <= 2.5) return 0.5 * clr;
  }
  return 0;
}

/**
 * Automatic 1-DOF Revolute Hinge detector:
 * Inspects contacting faces between a grabbed part/group (`dragMeshes`) and EACH touching
 * non-selected neighbor (`neighborGroups`). For every neighbor sharing EXACTLY ONE locked
 * concentric circular hole/pin (within 0.85 mm center error and 0.45 mm radius tolerance),
 * returns its exact hinge `{ pivotCad, pivotWorld, axisCad, axisWorld, radius }`.
 */
export function findSharedHingePivots(dragMeshes, neighborGroups, originOffset = { cx: 0, cy: 0, cz: 0 }) {
  if (!dragMeshes?.length || !neighborGroups?.length) return [];
  const { cx = 0, cy = 0, cz = 0 } = originOffset || {};
  const out = [];
  for (const nb of neighborGroups) {
    if (!nb?.meshes?.length) continue;
    const contact = findContactingFacePair(dragMeshes, [nb], { maxGapMm: 1.5, minOppDot: -0.985 });
    if (!contact) continue;
    const profA = analyzeMeshSnapFace(dragMeshes, contact.faceA.pointWorld, contact.faceA.normalWorld, originOffset);
    const profB = analyzeMeshSnapFace(contact.neighborMeshes, contact.faceB.pointWorld, contact.faceB.normalWorld, originOffset);
    if (!profA?.circlesCad?.length || !profB?.circlesCad?.length) continue;

    const nBCad = new THREE.Vector3(
      contact.faceB.normalWorld.x,
      -contact.faceB.normalWorld.z,
      contact.faceB.normalWorld.y,
    ).normalize();
    const pBCad = new THREE.Vector3(
      contact.faceB.pointWorld.x + cx,
      -contact.faceB.pointWorld.z + cy,
      contact.faceB.pointWorld.y + cz,
    );
    const { uAxis, vAxis } = buildBasisFromDominantDirCad(nBCad, profB.dominantDirCad);
    const cA = projectCirclesCad(profA.circlesCad, pBCad, uAxis, vAxis);
    const cB = projectCirclesCad(profB.circlesCad, pBCad, uAxis, vAxis);

    const matches = [];
    for (let i = 0; i < cA.length; i++) {
      let bestJ = -1;
      let bestDist = 0.85;
      for (let j = 0; j < cB.length; j++) {
        if (Math.abs(cA[i].r - cB[j].r) > 0.45) continue;
        const d = Math.hypot(cA[i].u - cB[j].u, cA[i].v - cB[j].v);
        if (d <= bestDist) {
          bestDist = d;
          bestJ = j;
        }
      }
      if (bestJ >= 0) {
        matches.push({ a: cA[i], b: cB[bestJ], dist: bestDist });
      }
    }
    // Only treat as a 1-DOF hinge when there is exactly ONE shared concentric hole/pin
    // (2+ matched pins is a rigid multi-pin lock, not a single-axis hinge!)
    if (matches.length !== 1) continue;
    const m = matches[0];
    const midU = (m.a.u + m.b.u) * 0.5;
    const midV = (m.a.v + m.b.v) * 0.5;
    const pivCadV = pBCad.clone().addScaledVector(uAxis, midU).addScaledVector(vAxis, midV);
    const pivotWorld = new THREE.Vector3(pivCadV.x - cx, pivCadV.z - cz, -(pivCadV.y - cy));
    if (out.some((h) => h.pivotWorld.distanceTo(pivotWorld) < 1.5)) continue;
    const pivotCad = [
      Number(pivCadV.x.toFixed(4)),
      Number(pivCadV.y.toFixed(4)),
      Number(pivCadV.z.toFixed(4)),
    ];
    const axisWorld = new THREE.Vector3(nBCad.x, nBCad.z, -nBCad.y).normalize();
    out.push({
      pivotCad,
      pivotWorld,
      axisCad: nBCad,
      axisWorld,
      radius: (m.a.r + m.b.r) * 0.5,
    });
  }
  return out;
}

export function findSharedHingePivot(dragMeshes, neighborGroups, originOffset = { cx: 0, cy: 0, cz: 0 }) {
  return findSharedHingePivots(dragMeshes, neighborGroups, originOffset)[0] || null;
}

/**
 * Build a complete unified mated-plane drag & snap context from a pair of contacting/mated faces.
 * Shared identically by normal Assembly drag (when touching a neighbor face) and Face-to-Face Snap!
 */
export function buildPlaneSnapContext(
  dragMeshes,
  targetMeshes,
  pointWorldA,
  normalWorldA,
  pointWorldB,
  normalWorldB,
  originOffset = { cx: 0, cy: 0, cz: 0 },
  { preQuatCad = null, curSpinDeg = 0 } = {},
) {
  const { cx = 0, cy = 0, cz = 0 } = originOffset || {};
  const profA = analyzeMeshSnapFace(dragMeshes, pointWorldA, normalWorldA, originOffset);
  const profB = analyzeMeshSnapFace(targetMeshes, pointWorldB, normalWorldB, originOffset);
  const nACad = new THREE.Vector3(normalWorldA.x, -normalWorldA.z, normalWorldA.y).normalize();
  const nBCad = new THREE.Vector3(normalWorldB.x, -normalWorldB.z, normalWorldB.y).normalize();
  const pACad = new THREE.Vector3(pointWorldA.x + cx, -pointWorldA.z + cy, pointWorldA.y + cz);
  const pBCad = new THREE.Vector3(pointWorldB.x + cx, -pointWorldB.z + cy, pointWorldB.y + cz);
  const { uAxis, vAxis } = buildBasisFromDominantDirCad(nBCad, profB.dominantDirCad);

  // If no explicit pre-rotation is supplied (normal drag on a slightly tilted touching face),
  // compute the tiny flattening quaternion qFlat that seats nA strictly onto -nB!
  let qBase = preQuatCad ? preQuatCad.clone() : new THREE.Quaternion();
  if (!preQuatCad) {
    const targetN = nBCad.clone().negate();
    const dot = nACad.dot(targetN);
    if (dot < 0.999999 && dot > -0.9999) {
      qBase.setFromUnitVectors(nACad, targetN);
    }
  }
  const qCur = Math.abs(curSpinDeg) > 1e-4
    ? new THREE.Quaternion().setFromAxisAngle(nBCad, THREE.MathUtils.degToRad(curSpinDeg)).multiply(qBase.clone())
    : qBase.clone();

  const targetFace = projectHullBoundsCad(profB.faceHullCad, pBCad, uAxis, vAxis);
  const targetPart = projectHullBoundsCad(profB.partHullCad, pBCad, uAxis, vAxis);
  const movingFace = projectHullBoundsCad(profA.faceHullCad, pBCad, uAxis, vAxis, qCur, pACad);
  const movingPart = projectHullBoundsCad(profA.partHullCad, pBCad, uAxis, vAxis, qCur, pACad);
  const targetCircles = projectCirclesCad(profB.circlesCad, pBCad, uAxis, vAxis);
  const movingCircles = projectCirclesCad(profA.circlesCad, pBCad, uAxis, vAxis, qCur, pACad);
  const movingCirclesZero = projectCirclesCad(profA.circlesCad, pBCad, uAxis, vAxis, qBase, pACad);
  const targetSeams = projectSeamsCad(profB.seamsCad, pBCad, uAxis, vAxis);
  const movingSeams = projectSeamsCad(profA.seamsCad, pBCad, uAxis, vAxis, qCur, pACad);

  const hullSrcA = profA.faceHullCad || profA.partHullCad || [];
  const movingPts2DZero = [];
  const tv = new THREE.Vector3();
  for (let i = 0; i < hullSrcA.length; i++) {
    const p = hullSrcA[i];
    tv.set(p[0] - pACad.x, p[1] - pACad.y, p[2] - pACad.z).applyQuaternion(qBase);
    movingPts2DZero.push([tv.dot(uAxis), tv.dot(vAxis)]);
  }
  const ovCtx = { movingPts2D: movingPts2DZero, targetBounds: targetFace || targetPart };
  const multiHoleAlns = findHoleAlignments(
    movingCirclesZero,
    targetCircles,
    curSpinDeg,
    0,
    0,
    ovCtx,
  ).filter((a) => a.count >= 2);

  // Offset of pA projected onto plane B relative to pB (so rawX=0, rawY=0 means ZERO jump on drag start!)
  const pADelta = pACad.clone().sub(pBCad);
  const initU = pADelta.dot(uAxis);
  const initV = pADelta.dot(vAxis);
  const initGap = pADelta.dot(nBCad);
  const centerGap = computeSlotCenterGap(dragMeshes, pointWorldA, normalWorldA, targetMeshes, pointWorldB, normalWorldB);

  const cadVecToThree = (v) => new THREE.Vector3(v.x, v.z, -v.y).normalize();
  const planePointWorld = pointWorldB.clone();
  const planeNormalWorld = cadVecToThree(nBCad);
  const uAxisWorld = cadVecToThree(uAxis);
  const vAxisWorld = cadVecToThree(vAxis);

  return {
    profA,
    profB,
    pACad,
    pBCad,
    nBCad,
    uAxis,
    vAxis,
    qBase,
    initU,
    initV,
    initGap,
    centerGap,
    planePointWorld,
    planeNormalWorld,
    uAxisWorld,
    vAxisWorld,
    solveSnap: (slideU, slideV, baseSpinDeg = curSpinDeg) => solveMatedPlaneSnap(slideU, slideV, {
      targetFace,
      targetPart,
      movingFace,
      movingPart,
      targetCircles,
      movingCircles,
      multiHoleAlns,
      targetSeams,
      movingSeams,
      curSpinDeg: baseSpinDeg,
    }),
  };
}

/**
 * Unified 2D mated-plane drag snapper:
 *   Tier 0: 2+ pin constellation lock WITH ±8° rotation micro-snap (or 1-hole concentric)
 *   Tier 1: True parallel seam-to-seam snap at ANY angle + 2x2 non-parallel seam corner intersection
 *   Tier 2: Fallback face/part centerline & outer-edge snap
 */
export function solveMatedPlaneSnap(
  rawX,
  rawY,
  {
    movingFace,
    movingPart,
    targetFace,
    targetPart,
    movingCircles = [],
    targetCircles = [],
    multiHoleAlns = [],
    movingSeams = [],
    targetSeams = [],
    curSpinDeg = 0,
  } = {},
  opts = {},
) {
  const holeTol = opts.holeTol ?? 4.0;
  const holeAngleTolDeg = opts.holeAngleTolDeg ?? 8.0;
  const seamTol = opts.seamTol ?? 2.8;
  const cornerTol = opts.cornerTol ?? 3.6;
  const edgeTol = opts.edgeTol ?? 2.6;

  // Tier 0A: Multi-pin constellation lock WITH gentle rotation micro-snap (corrects ±8° manual twist!)
  if (multiHoleAlns.length) {
    let bestConst = null;
    for (let i = 0; i < multiHoleAlns.length; i++) {
      const aln = multiHoleAlns[i];
      if (aln.count < 2) continue;
      const dAng = Math.abs(angleDiffDeg(aln.spinDeg, curSpinDeg));
      if (dAng > holeAngleTolDeg) continue;
      const dist = Math.hypot(aln.x - rawX, aln.y - rawY);
      if (dist > holeTol) continue;
      const score = dist + dAng * 0.25 - (aln.count - 2) * 3.0;
      if (!bestConst || score < bestConst.score) {
        bestConst = { aln, dAng, score };
      }
    }
    if (bestConst) {
      const { aln, dAng } = bestConst;
      const rotNote = dAng >= 0.25 ? ` · ↻ ${angleDiffDeg(aln.spinDeg, curSpinDeg) > 0 ? '+' : ''}${angleDiffDeg(aln.spinDeg, curSpinDeg).toFixed(1)}°` : '';
      return {
        x: aln.x,
        y: aln.y,
        spinDeg: aln.spinDeg,
        segments: [],
        rings: aln.rings || [],
        label: `Snap: ${aln.count} Holes Locked${rotNote}`,
        snapKey: `HC${aln.count}:${aln.x.toFixed(1)},${aln.y.toFixed(1)},${aln.spinDeg.toFixed(1)}`,
      };
    }
  }

  // Tier 0B: Single-hole concentric snap (at current rotation)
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
        if (dist > holeTol * 0.9) continue;
        if (!bestHole || dist < bestHole.dist) {
          bestHole = { tx, ty, dist, ring: { u: tc.u, v: tc.v, r: Math.max(mc.r, tc.r) } };
        }
      }
    }
    if (bestHole) {
      return {
        x: bestHole.tx,
        y: bestHole.ty,
        spinDeg: null,
        segments: [],
        rings: [bestHole.ring],
        label: 'Snap: Hole Center',
        snapKey: `H1:${bestHole.tx.toFixed(1)},${bestHole.ty.toFixed(1)}`,
      };
    }
  }

  // Tier 1: True Seam-to-Seam Magnetic Snapping at ANY angle (0°, 90°, -29° diagonal, etc.)
  if (movingSeams.length && targetSeams.length) {
    const cosPar = Math.cos((3.0 * Math.PI) / 180);
    const seamCands = [];
    for (let i = 0; i < movingSeams.length; i++) {
      const sA = movingSeams[i];
      for (let j = 0; j < targetSeams.length; j++) {
        const sB = targetSeams[j];
        if (Math.abs(sA.dx * sB.dx + sA.dy * sB.dy) < cosPar) continue;
        // Check along-seam interval overlap (within 10mm so distant non-adjacent seams don't interfere)
        const a0t = (sA.u0 + rawX) * sB.dx + (sA.v0 + rawY) * sB.dy;
        const a1t = (sA.u1 + rawX) * sB.dx + (sA.v1 + rawY) * sB.dy;
        const aMin = Math.min(a0t, a1t), aMax = Math.max(a0t, a1t);
        const b0t = sB.u0 * sB.dx + sB.v0 * sB.dy;
        const b1t = sB.u1 * sB.dx + sB.v1 * sB.dy;
        const bMin = Math.min(b0t, b1t), bMax = Math.max(b0t, b1t);
        const alongGap = Math.max(0, Math.max(aMin - bMax, bMin - aMax));
        if (alongGap > 10.0) continue;

        // Linear constraint: sB.nx * x + sB.ny * y = c
        const c = sB.nx * (sB.u0 - sA.u0) + sB.ny * (sB.v0 - sA.v0);
        const curDot = sB.nx * rawX + sB.ny * rawY;
        const perpErr = Math.abs(c - curDot);
        if (perpErr > seamTol) continue;

        const overlapLen = Math.max(0, Math.min(aMax, bMax) - Math.max(aMin, bMin));
        const score = perpErr - Math.min(1.2, overlapLen * 0.04) + alongGap * 0.08;
        seamCands.push({ sA, sB, nx: sB.nx, ny: sB.ny, c, perpErr, score });
      }
    }

    if (seamCands.length) {
      seamCands.sort((a, b) => a.score - b.score);
      const c1 = seamCands[0];
      // Try finding a second non-parallel seam (angle >= 15 deg) for an exact 2x2 corner lock!
      let bestPair = null;
      for (let k = 1; k < seamCands.length; k++) {
        const c2 = seamCands[k];
        const det = c1.nx * c2.ny - c1.ny * c2.nx;
        if (Math.abs(det) < 0.25) continue;
        const ix = (c1.c * c2.ny - c2.c * c1.ny) / det;
        const iy = (c1.nx * c2.c - c2.nx * c1.c) / det;
        const moveDist = Math.hypot(ix - rawX, iy - rawY);
        if (moveDist > cornerTol) continue;
        const pScore = moveDist + c2.score * 0.5;
        if (!bestPair || pScore < bestPair.pScore) {
          bestPair = { c2, ix, iy, pScore };
        }
      }
      if (bestPair) {
        const { c2, ix, iy } = bestPair;
        return {
          x: ix,
          y: iy,
          spinDeg: null,
          segments: [
            buildSeamSegment2D(c1.sA, c1.sB, ix, iy),
            buildSeamSegment2D(c2.sA, c2.sB, ix, iy),
          ],
          rings: [],
          label: 'Snap: 2 Seams',
          snapKey: `S2:${ix.toFixed(1)},${iy.toFixed(1)}`,
        };
      }
      // Single seam lock: project (rawX, rawY) orthogonally onto seam line c1
      const delta = c1.c - (c1.nx * rawX + c1.ny * rawY);
      const sx = rawX + c1.nx * delta;
      const sy = rawY + c1.ny * delta;
      return {
        x: sx,
        y: sy,
        spinDeg: null,
        segments: [buildSeamSegment2D(c1.sA, c1.sB, sx, sy)],
        rings: [],
        label: 'Snap: Seam',
        snapKey: `S1:${c1.c.toFixed(1)}:${c1.nx.toFixed(2)}`,
      };
    }
  }

  // Tier 2: Fallback face/part centerline & outer-edge snap (for curved/organic parts without straight seams)
  const pairs = [];
  if (movingFace && targetFace) pairs.push({ m: movingFace, t: targetFace, penalty: 0.0 });
  if (movingPart && targetPart) pairs.push({ m: movingPart, t: targetPart, penalty: 0.35 });

  let bestU = null;
  let bestV = null;
  for (const { m, t, penalty } of pairs) {
    for (const c of [
      { target: t.midU - m.midU, rail: t.midU, kind: 'center' },
      { target: t.minU - m.minU, rail: t.minU, kind: 'edge' },
      { target: t.maxU - m.maxU, rail: t.maxU, kind: 'edge' },
    ]) {
      const err = Math.abs(c.target - rawX);
      if (err <= edgeTol && (!bestU || err + penalty < bestU.score)) {
        bestU = { ...c, score: err + penalty, m, t };
      }
    }
    for (const c of [
      { target: t.midV - m.midV, rail: t.midV, kind: 'center' },
      { target: t.minV - m.minV, rail: t.minV, kind: 'edge' },
      { target: t.maxV - m.maxV, rail: t.maxV, kind: 'edge' },
    ]) {
      const err = Math.abs(c.target - rawY);
      if (err <= edgeTol && (!bestV || err + penalty < bestV.score)) {
        bestV = { ...c, score: err + penalty, m, t };
      }
    }
  }

  const x = bestU ? bestU.target : rawX;
  const y = bestV ? bestV.target : rawY;
  const segments = [];
  const tags = [];
  if (bestU) {
    const v0 = Math.min(bestU.m.minV + y, bestU.t.minV) - 6;
    const v1 = Math.max(bestU.m.maxV + y, bestU.t.maxV) + 6;
    segments.push({ a: [bestU.rail, v0], b: [bestU.rail, v1], kind: bestU.kind });
    tags.push(bestU.kind === 'center' ? 'Center' : 'Edge');
  }
  if (bestV) {
    const u0 = Math.min(bestV.m.minU + x, bestV.t.minU) - 6;
    const u1 = Math.max(bestV.m.maxU + x, bestV.t.maxU) + 6;
    segments.push({ a: [u0, bestV.rail], b: [u1, bestV.rail], kind: bestV.kind });
    tags.push(bestV.kind === 'center' ? 'Center' : 'Edge');
  }
  return {
    x,
    y,
    spinDeg: null,
    segments,
    rings: [],
    label: tags.length ? `Snap: ${tags.join(' + ')}` : '',
    snapKey: `${bestU ? `U:${bestU.rail.toFixed(1)}` : ''}|${bestV ? `V:${bestV.rail.toFixed(1)}` : ''}`,
  };
}
