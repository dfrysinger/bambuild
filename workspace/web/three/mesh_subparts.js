// Universal 3D mesh sub-part / sub-region segmentation engine.
// Used for drill-in sub-part selection (double-tap a part):
//   Level 1: Exact disconnected topological shells (mouse-ear brims, sacrificial plugs, multi-body STLs)
//   Level 2: Thin protruding bed-level tabs on boolean-merged meshes (top-patch + projected slab)
//   Level 3: Sharp-crease surface patches (dihedral < 28° flood-fill — shared foundation for hiding,
//            sub-part coloring, and painting supports)

const _topoCache = new WeakMap();

/**
 * Build (and cache per BufferGeometry) topological connectivity, face normals, and connected shells.
 * Works on both non-indexed (buildCreaseGeometry output) and indexed BufferGeometries.
 */
export function getMeshTopology(geom) {
  if (!geom?.attributes?.position) return null;
  const cached = _topoCache.get(geom);
  if (cached) return cached;

  const pos = geom.attributes.position;
  const arr = pos.array;
  const nTris = Math.floor(pos.count / 3);
  if (nTris <= 0) return null;

  // Quantize vertex positions at 0.02mm to weld non-indexed split vertices across crease seams
  const vMap = new Map();
  const triV = new Uint32Array(nTris * 3);
  let uniqueVerts = 0;

  let minY = Infinity;
  let maxY = -Infinity;
  for (let i = 0; i < nTris * 3; i++) {
    const x = arr[i * 3];
    const y = arr[i * 3 + 1]; // Three.js Y == CAD Z (height off bed)
    const z = arr[i * 3 + 2];
    if (y < minY) minY = y;
    if (y > maxY) maxY = y;
    const key = `${Math.round(x * 50)},${Math.round(y * 50)},${Math.round(z * 50)}`;
    let vid = vMap.get(key);
    if (vid === undefined) {
      vid = uniqueVerts++;
      vMap.set(key, vid);
    }
    triV[i] = vid;
  }

  // Face normals (in local Three.js Y-up coords) + triangle centroids
  const fNorm = new Float32Array(nTris * 3);
  for (let t = 0; t < nTris; t++) {
    const o0 = t * 9;
    const ax = arr[o0 + 3] - arr[o0], ay = arr[o0 + 4] - arr[o0 + 1], az = arr[o0 + 5] - arr[o0 + 2];
    const bx = arr[o0 + 6] - arr[o0], by = arr[o0 + 7] - arr[o0 + 1], bz = arr[o0 + 8] - arr[o0 + 2];
    let nx = ay * bz - az * by;
    let ny = az * bx - ax * bz;
    let nz = ax * by - ay * bx;
    const len = Math.hypot(nx, ny, nz);
    if (len > 1e-10) {
      nx /= len; ny /= len; nz /= len;
    } else {
      nx = 0; ny = 1; nz = 0;
    }
    fNorm[t * 3] = nx;
    fNorm[t * 3 + 1] = ny;
    fNorm[t * 3 + 2] = nz;
  }

  // Edge -> adjacent triangles (up to 2 primary neighbors stored flat; rare non-manifold edges use overflow Map)
  const edgeFirst = new Map();
  const triAdj = new Int32Array(nTris * 3);
  triAdj.fill(-1);
  const extraAdj = new Map();

  const linkTris = (tA, eA, tB, eB) => {
    if (triAdj[tA * 3 + eA] === -1) triAdj[tA * 3 + eA] = tB;
    else {
      let ex = extraAdj.get(tA);
      if (!ex) { ex = []; extraAdj.set(tA, ex); }
      ex.push(tB);
    }
    if (triAdj[tB * 3 + eB] === -1) triAdj[tB * 3 + eB] = tA;
    else {
      let ex = extraAdj.get(tB);
      if (!ex) { ex = []; extraAdj.set(tB, ex); }
      ex.push(tA);
    }
  };

  for (let t = 0; t < nTris; t++) {
    const v0 = triV[t * 3];
    const v1 = triV[t * 3 + 1];
    const v2 = triV[t * 3 + 2];
    const es = [[v0, v1, 0], [v1, v2, 1], [v2, v0, 2]];
    for (let k = 0; k < 3; k++) {
      const a = es[k][0], b = es[k][1], slot = es[k][2];
      if (a === b) continue;
      // Numeric edge key (safe up to ~6.7e7 vertices via BigInt? Use lo * 67108864 + hi for <=67M verts, safe in float64? 2^26*2^26 = 2^52 < 2^53!)
      const lo = a < b ? a : b;
      const hi = a < b ? b : a;
      const ek = lo * 33554432 + hi; // supports up to 33.5M welded vertices cleanly inside IEEE-754 safe int!
      const prev = edgeFirst.get(ek);
      if (prev === undefined) {
        edgeFirst.set(ek, t * 3 + slot);
      } else {
        const pt = Math.floor(prev / 3);
        const ps = prev - pt * 3;
        linkTris(pt, ps, t, slot);
      }
    }
  }

  // Union-find / BFS connected topological shells (using welded vertex adjacency so touching faces join)
  const vHead = new Int32Array(uniqueVerts);
  vHead.fill(-1);
  const vNext = new Int32Array(nTris * 3);
  for (let t = 0; t < nTris; t++) {
    for (let c = 0; c < 3; c++) {
      const vi = triV[t * 3 + c];
      const idx = t * 3 + c;
      vNext[idx] = vHead[vi];
      vHead[vi] = idx;
    }
  }

  const shellId = new Int32Array(nTris);
  shellId.fill(-1);
  const shellCounts = [];
  const queue = new Int32Array(nTris);
  let nextShell = 0;

  for (let start = 0; start < nTris; start++) {
    if (shellId[start] !== -1) continue;
    const sid = nextShell++;
    shellId[start] = sid;
    let qh = 0, qt = 0;
    queue[qt++] = start;
    while (qh < qt) {
      const t = queue[qh++];
      for (let c = 0; c < 3; c++) {
        const vi = triV[t * 3 + c];
        for (let cur = vHead[vi]; cur !== -1; cur = vNext[cur]) {
          const nt = Math.floor(cur / 3);
          if (shellId[nt] === -1) {
            shellId[nt] = sid;
            queue[qt++] = nt;
          }
        }
      }
    }
    shellCounts.push(qt);
  }

  let mainShellId = 0;
  for (let s = 1; s < shellCounts.length; s++) {
    if (shellCounts[s] > shellCounts[mainShellId]) mainShellId = s;
  }

  // Precompute crisp planar face clusters (<= 3.5 deg & <= 0.15 mm coplanar) so flat CAD faces
  // stop cleanly at fillets/chamfers, and curved surfaces (fillets, bores) never bleed into flat walls!
  const triArea = new Float32Array(nTris);
  for (let t = 0; t < nTris; t++) {
    const o0 = t * 9;
    const ax = arr[o0 + 3] - arr[o0], ay = arr[o0 + 4] - arr[o0 + 1], az = arr[o0 + 5] - arr[o0 + 2];
    const bx = arr[o0 + 6] - arr[o0], by = arr[o0 + 7] - arr[o0 + 1], bz = arr[o0 + 8] - arr[o0 + 2];
    triArea[t] = 0.5 * Math.hypot(ay * bz - az * by, az * bx - ax * bz, ax * by - ay * bx);
  }
  const flatFaceId = new Int32Array(nTris);
  flatFaceId.fill(-1);
  const flatFaceArea = [];
  const flatFaceIsFlat = [];
  const cosPlanar = Math.cos((3.5 * Math.PI) / 180);
  const cosSharp = Math.cos((18 * Math.PI) / 180);
  let nextFlat = 0;
  for (let start = 0; start < nTris; start++) {
    if (flatFaceId[start] !== -1) continue;
    const fid = nextFlat++;
    const snx = fNorm[start * 3], sny = fNorm[start * 3 + 1], snz = fNorm[start * 3 + 2];
    const oS = start * 9;
    const spx = arr[oS], spy = arr[oS + 1], spz = arr[oS + 2];
    flatFaceId[start] = fid;
    let qh = 0, qt = 0;
    queue[qt++] = start;
    let areaSum = 0;
    let hasSmoothBoundary = false;
    while (qh < qt) {
      const t = queue[qh++];
      areaSum += triArea[t];
      for (let k = 0; k < 3; k++) {
        const nt = triAdj[t * 3 + k];
        if (nt === -1) continue;
        if (flatFaceId[nt] === fid) continue;
        const dot = snx * fNorm[nt * 3] + sny * fNorm[nt * 3 + 1] + snz * fNorm[nt * 3 + 2];
        if (flatFaceId[nt] === -1 && dot >= cosPlanar) {
          const on = nt * 9;
          const cx = (arr[on] + arr[on + 3] + arr[on + 6]) / 3;
          const cy = (arr[on + 1] + arr[on + 4] + arr[on + 7]) / 3;
          const cz = (arr[on + 2] + arr[on + 5] + arr[on + 8]) / 3;
          if (Math.abs((cx - spx) * snx + (cy - spy) * sny + (cz - spz) * snz) <= 0.15) {
            flatFaceId[nt] = fid;
            queue[qt++] = nt;
            continue;
          }
        }
        if (dot >= cosSharp) hasSmoothBoundary = true;
      }
      const ex = extraAdj.get(t);
      if (ex) {
        for (let i = 0; i < ex.length; i++) {
          const nt = ex[i];
          if (flatFaceId[nt] === fid) continue;
          const dot = snx * fNorm[nt * 3] + sny * fNorm[nt * 3 + 1] + snz * fNorm[nt * 3 + 2];
          if (flatFaceId[nt] === -1 && dot >= cosPlanar) {
            const on = nt * 9;
            const cx = (arr[on] + arr[on + 3] + arr[on + 6]) / 3;
            const cy = (arr[on + 1] + arr[on + 4] + arr[on + 7]) / 3;
            const cz = (arr[on + 2] + arr[on + 5] + arr[on + 8]) / 3;
            if (Math.abs((cx - spx) * snx + (cy - spy) * sny + (cz - spz) * snz) <= 0.15) {
              flatFaceId[nt] = fid;
              queue[qt++] = nt;
              continue;
            }
          }
          if (dot >= cosSharp) hasSmoothBoundary = true;
        }
      }
    }
    flatFaceArea.push(areaSum);
    flatFaceIsFlat.push(areaSum >= 2.0 || (qt >= 2 && !hasSmoothBoundary));
  }

  const topo = {
    nTris,
    uniqueVerts,
    triV,
    triArea,
    fNorm,
    triAdj,
    extraAdj,
    shellId,
    shellCounts,
    mainShellId,
    flatFaceId,
    flatFaceArea,
    flatFaceIsFlat,
    minY,
    maxY,
    height: maxY - minY,
  };
  _topoCache.set(geom, topo);
  return topo;
}

function getNeighbors(topo, t) {
  const out = [];
  const a0 = topo.triAdj[t * 3];
  const a1 = topo.triAdj[t * 3 + 1];
  const a2 = topo.triAdj[t * 3 + 2];
  if (a0 !== -1) out.push(a0);
  if (a1 !== -1) out.push(a1);
  if (a2 !== -1) out.push(a2);
  const ex = topo.extraAdj.get(t);
  if (ex) {
    for (let i = 0; i < ex.length; i++) out.push(ex[i]);
  }
  return out;
}

function pointInTri2D(px, pz, ax, az, bx, bz, cx, cz) {
  const v0x = cx - ax, v0z = cz - az;
  const v1x = bx - ax, v1z = bz - az;
  const v2x = px - ax, v2z = pz - az;
  const dot00 = v0x * v0x + v0z * v0z;
  const dot01 = v0x * v1x + v0z * v1z;
  const dot02 = v0x * v2x + v0z * v2z;
  const dot11 = v1x * v1x + v1z * v1z;
  const dot12 = v1x * v2x + v1z * v2z;
  const denom = dot00 * dot11 - dot01 * dot01;
  if (Math.abs(denom) < 1e-10) return false;
  const inv = 1 / denom;
  const u = (dot11 * dot02 - dot01 * dot12) * inv;
  const v = (dot00 * dot12 - dot01 * dot02) * inv;
  return u >= -0.04 && v >= -0.04 && (u + v) <= 1.04;
}

/**
 * Attempt Level 2 extraction: thin protruding bed-level tab (e.g. boolean-merged mouse-ear brim)
 * directly around the tapped triangle. Only fires when the part itself is >= 3mm tall and the tapped
 * spot lies on a thin <= 0.65mm bed-level slab whose top face terminates cleanly at the body wall.
 */
export function tryExtractThinBedTab(geom, topo, seedTri, hiddenMask) {
  if (topo.height < 3.0) return null;
  const arr = geom.attributes.position.array;
  const yBase = topo.minY;
  const MAX_TAB_H = 0.65;

  const triMaxY = (t) => {
    const o = t * 9;
    return Math.max(arr[o + 1], arr[o + 4], arr[o + 7]) - yBase;
  };
  const triMinY = (t) => {
    const o = t * 9;
    return Math.min(arr[o + 1], arr[o + 4], arr[o + 7]) - yBase;
  };
  if (triMaxY(seedTri) > MAX_TAB_H + 0.05) return null;

  // Locate a top-face seed triangle (ny > 0.85, height in [0.06, MAX_TAB_H]) at or near seedTri
  const oS = seedTri * 9;
  const scx = (arr[oS] + arr[oS + 3] + arr[oS + 6]) / 3;
  const scz = (arr[oS + 2] + arr[oS + 5] + arr[oS + 8]) / 3;

  let topSeed = -1;
  if (topo.fNorm[seedTri * 3 + 1] > 0.85 && triMinY(seedTri) >= 0.05 && triMaxY(seedTri) <= MAX_TAB_H) {
    topSeed = seedTri;
  } else {
    // User tapped the side rim or underside of the thin tab -> find matching top-face triangle above (scx, scz)
    let bestD2 = 4.0; // within 2mm horizontally
    for (let t = 0; t < topo.nTris; t++) {
      if (hiddenMask && hiddenMask[t]) continue;
      if (topo.fNorm[t * 3 + 1] <= 0.85) continue;
      const my = triMaxY(t);
      if (my < 0.06 || my > MAX_TAB_H || triMinY(t) < 0.05) continue;
      const o = t * 9;
      if (pointInTri2D(scx, scz, arr[o], arr[o + 2], arr[o + 3], arr[o + 5], arr[o + 6], arr[o + 8])) {
        topSeed = t;
        break;
      }
      const cx = (arr[o] + arr[o + 3] + arr[o + 6]) / 3;
      const cz = (arr[o + 2] + arr[o + 5] + arr[o + 8]) / 3;
      const d2 = (cx - scx) * (cx - scx) + (cz - scz) * (cz - scz);
      if (d2 < bestD2) {
        bestD2 = d2;
        topSeed = t;
      }
    }
  }
  if (topSeed === -1) return null;

  const targetH = triMaxY(topSeed);
  // 1. Flood-fill the coplanar top face of the thin tab (stops cleanly at the vertical wall of the main body!)
  const topVisited = new Uint8Array(topo.nTris);
  const topTris = [];
  const stack = [topSeed];
  topVisited[topSeed] = 1;
  let minX = Infinity, maxX = -Infinity, minZ = Infinity, maxZ = -Infinity;

  while (stack.length) {
    const t = stack.pop();
    topTris.push(t);
    const o = t * 9;
    for (let c = 0; c < 3; c++) {
      const x = arr[o + c * 3], z = arr[o + c * 3 + 2];
      if (x < minX) minX = x;
      if (x > maxX) maxX = x;
      if (z < minZ) minZ = z;
      if (z > maxZ) maxZ = z;
    }
    const nbrs = getNeighbors(topo, t);
    for (let i = 0; i < nbrs.length; i++) {
      const nt = nbrs[i];
      if (topVisited[nt] || (hiddenMask && hiddenMask[nt])) continue;
      if (topo.fNorm[nt * 3 + 1] <= 0.85) continue;
      if (Math.abs(triMaxY(nt) - targetH) > 0.12 || Math.abs(triMinY(nt) - targetH) > 0.12) continue;
      topVisited[nt] = 1;
      stack.push(nt);
    }
  }

  if (topTris.length < 2) return null;
  const pad = 0.35;
  const bMinX = minX - pad, bMaxX = maxX + pad;
  const bMinZ = minZ - pad, bMaxZ = maxZ + pad;

  // 2. Collect top face + outer rim walls + bottom triangles directly underneath the top-face footprint
  const selSet = new Uint8Array(topo.nTris);
  for (let i = 0; i < topTris.length; i++) selSet[topTris[i]] = 1;

  for (let t = 0; t < topo.nTris; t++) {
    if (selSet[t] || (hiddenMask && hiddenMask[t])) continue;
    if (triMaxY(t) > targetH + 0.12) continue;
    const o = t * 9;
    const cx = (arr[o] + arr[o + 3] + arr[o + 6]) / 3;
    const cz = (arr[o + 2] + arr[o + 5] + arr[o + 8]) / 3;
    if (cx < bMinX || cx > bMaxX || cz < bMinZ || cz > bMaxZ) continue;
    // Verify centroid (or midpoint of side wall) falls inside or right on the edge of the top-face patch
    let inside = false;
    for (let j = 0; j < topTris.length; j++) {
      const ot = topTris[j] * 9;
      if (pointInTri2D(cx, cz, arr[ot], arr[ot + 2], arr[ot + 3], arr[ot + 5], arr[ot + 6], arr[ot + 8])) {
        inside = true;
        break;
      }
    }
    if (!inside) {
      // Side walls on the outer perimeter share an edge directly with a top-face triangle!
      const nbrs = getNeighbors(topo, t);
      for (let i = 0; i < nbrs.length; i++) {
        if (topVisited[nbrs[i]]) {
          inside = true;
          break;
        }
      }
    }
    if (inside) selSet[t] = 1;
  }

  const tris = [];
  for (let t = 0; t < topo.nTris; t++) {
    if (selSet[t]) tris.push(t);
  }
  // Safety: never let a thin-tab extraction consume > 45% of the entire part
  if (tris.length < 3 || tris.length > topo.nTris * 0.45) return null;
  return { kind: 'tab', label: 'Tab', tris };
}

/**
 * Universal 3-level sub-region picker at a tapped triangle index.
 * Returns { kind: 'shell' | 'tab' | 'region', label: string, tris: number[], canHide: boolean }
 */
export function pickSubRegionAtTri(geom, seedTri, hiddenMask = null, creaseDeg = 28) {
  const topo = getMeshTopology(geom);
  if (!topo || seedTri == null || seedTri < 0 || seedTri >= topo.nTris) return null;

  // Level 1: Secondary disconnected topological shell (exact manifold component!)
  const sid = topo.shellId[seedTri];
  if (topo.shellCounts.length > 1 && sid !== topo.mainShellId) {
    const tris = [];
    for (let t = 0; t < topo.nTris; t++) {
      if (topo.shellId[t] === sid && !(hiddenMask && hiddenMask[t])) tris.push(t);
    }
    if (tris.length > 0) {
      return { kind: 'shell', label: 'Shell', tris, canHide: true, seedTri };
    }
  }

  // Level 2: Thin protruding bed-level tab on a taller main shell (e.g. boolean-merged mouse-ear)
  const tab = tryExtractThinBedTab(geom, topo, seedTri, hiddenMask);
  if (tab) {
    return { ...tab, canHide: true, seedTri };
  }

  // Level 3A: Crisp planar CAD face (stops cleanly at fillets, chamfers, and creases!)
  const fid = topo.flatFaceId[seedTri];
  if (fid >= 0 && topo.flatFaceIsFlat[fid]) {
    const tris = [];
    for (let t = 0; t < topo.nTris; t++) {
      if (topo.flatFaceId[t] === fid && !(hiddenMask && hiddenMask[t])) tris.push(t);
    }
    if (tris.length > 0) {
      return {
        kind: 'face',
        label: 'Face',
        tris,
        canHide: tris.length < topo.nTris * 0.92,
        seedTri,
      };
    }
  }

  // Level 3B: Curved / smooth surface patch (fillets, cylindrical bores, organic meshes)
  // Bounded by sharp creases AND never bleeds across tangents into adjacent large flat faces!
  const cosLim = Math.cos((Math.min(creaseDeg, 24) * Math.PI) / 180);
  const visited = new Uint8Array(topo.nTris);
  const tris = [];
  const stack = [seedTri];
  visited[seedTri] = 1;

  while (stack.length) {
    const t = stack.pop();
    tris.push(t);
    const nx = topo.fNorm[t * 3];
    const ny = topo.fNorm[t * 3 + 1];
    const nz = topo.fNorm[t * 3 + 2];
    const nbrs = getNeighbors(topo, t);
    for (let i = 0; i < nbrs.length; i++) {
      const nt = nbrs[i];
      if (visited[nt] || (hiddenMask && hiddenMask[nt])) continue;
      const nfid = topo.flatFaceId[nt];
      if (nfid >= 0 && topo.flatFaceIsFlat[nfid]) continue;
      const dot = nx * topo.fNorm[nt * 3] + ny * topo.fNorm[nt * 3 + 1] + nz * topo.fNorm[nt * 3 + 2];
      if (dot >= cosLim) {
        visited[nt] = 1;
        stack.push(nt);
      }
    }
  }

  return {
    kind: 'region',
    label: 'Surface',
    tris,
    canHide: tris.length > 0 && tris.length < topo.nTris * 0.92,
    seedTri,
  };
}

const _wireEdgeCache = new WeakMap();
const _healthCache = new WeakMap();

export const MESH_HEALTH_CLASS = {
  CLEAN: 0,
  MICRO_FACET: 1,
  SLIVER: 2,
};

/**
 * Build deduplicated triangle-edge line-segment positions (`Float32Array`, 6 floats per unique edge)
 * using welded vertex topology from `getMeshTopology(geom)`.
 */
export function buildUniqueWireEdges(geom) {
  if (!geom?.attributes?.position) return new Float32Array(0);
  const cached = _wireEdgeCache.get(geom);
  if (cached) return cached;
  const topo = getMeshTopology(geom);
  if (!topo) return new Float32Array(0);

  const arr = geom.attributes.position.array;
  const { nTris, triV } = topo;
  const seen = new Set();
  const out = [];
  for (let t = 0; t < nTris; t++) {
    const o = t * 9;
    const v0 = triV[t * 3];
    const v1 = triV[t * 3 + 1];
    const v2 = triV[t * 3 + 2];
    const edges = [
      [v0, v1, o, o + 3],
      [v1, v2, o + 3, o + 6],
      [v2, v0, o + 6, o],
    ];
    for (let k = 0; k < 3; k++) {
      const a = edges[k][0], b = edges[k][1];
      if (a === b) continue;
      const lo = a < b ? a : b;
      const hi = a < b ? b : a;
      const ek = lo * 33554432 + hi;
      if (seen.has(ek)) continue;
      seen.add(ek);
      const pA = edges[k][2], pB = edges[k][3];
      out.push(arr[pA], arr[pA + 1], arr[pA + 2], arr[pB], arr[pB + 1], arr[pB + 2]);
    }
  }
  const result = new Float32Array(out);
  _wireEdgeCache.set(geom, result);
  return result;
}

/**
 * Analyze mesh geometry for unnecessary slicing / tessellation complications:
 *  - Micro-facets: over-dense tiny triangles (< microAreaMm2, default 0.15 mm^2)
 *  - Slivers: extreme aspect-ratio needle triangles (longestEdge / altitude > sliverRatio) or degenerate area
 *  - Micro-creases: subtle 0.5°..8° ripples between adjacent faces that fracture flat walls & sub-part picks
 *  - Open / non-manifold edges: boundary holes or edges shared by 3+ triangles
 */
export function analyzeMeshHealth(geom, {
  microAreaMm2 = 0.15,
  sliverRatio = 12.0,
  minCreaseDeg = 0.5,
  maxCreaseDeg = 8.0,
} = {}) {
  if (!geom?.attributes?.position) {
    return {
      nTris: 0,
      triClass: new Uint8Array(0),
      microCreasePositions: new Float32Array(0),
      defectEdgePositions: new Float32Array(0),
      stats: {
        nTris: 0,
        microFacetCount: 0,
        microFacetPct: 0,
        sliverCount: 0,
        microCreaseEdges: 0,
        openEdges: 0,
        nonManifoldEdges: 0,
      },
    };
  }
  const isDefault = microAreaMm2 === 0.15 && sliverRatio === 12.0 && minCreaseDeg === 0.5 && maxCreaseDeg === 8.0;
  if (isDefault) {
    const cached = _healthCache.get(geom);
    if (cached) return cached;
  }

  const topo = getMeshTopology(geom);
  if (!topo) {
    return analyzeMeshHealth(null);
  }
  const arr = geom.attributes.position.array;
  const { nTris, triV, triArea, fNorm } = topo;
  const triClass = new Uint8Array(nTris);
  let microFacetCount = 0;
  let sliverCount = 0;

  for (let t = 0; t < nTris; t++) {
    const area = triArea[t];
    const o = t * 9;
    const e0 = Math.hypot(arr[o + 3] - arr[o], arr[o + 4] - arr[o + 1], arr[o + 5] - arr[o + 2]);
    const e1 = Math.hypot(arr[o + 6] - arr[o + 3], arr[o + 7] - arr[o + 4], arr[o + 8] - arr[o + 5]);
    const e2 = Math.hypot(arr[o] - arr[o + 6], arr[o + 1] - arr[o + 7], arr[o + 2] - arr[o + 8]);
    const longest = Math.max(e0, e1, e2);
    const altitude = longest > 1e-9 ? (2.0 * area) / longest : 0.0;
    const aspect = altitude > 1e-9 ? longest / altitude : Infinity;

    if (area < 1e-4 || aspect > sliverRatio) {
      triClass[t] = MESH_HEALTH_CLASS.SLIVER;
      sliverCount += 1;
    } else if (area < microAreaMm2) {
      triClass[t] = MESH_HEALTH_CLASS.MICRO_FACET;
      microFacetCount += 1;
    }
  }

  // Classify welded edges for micro-creases (0.5°..8°), open boundaries, and non-manifold seams
  const cosMaxDot = Math.cos((minCreaseDeg * Math.PI) / 180);
  const cosMinDot = Math.cos((maxCreaseDeg * Math.PI) / 180);
  const edgeMap = new Map();
  for (let t = 0; t < nTris; t++) {
    const o = t * 9;
    const v0 = triV[t * 3];
    const v1 = triV[t * 3 + 1];
    const v2 = triV[t * 3 + 2];
    const es = [
      [v0, v1, o, o + 3],
      [v1, v2, o + 3, o + 6],
      [v2, v0, o + 6, o],
    ];
    for (let k = 0; k < 3; k++) {
      const a = es[k][0], b = es[k][1];
      if (a === b) continue;
      const lo = a < b ? a : b;
      const hi = a < b ? b : a;
      const ek = lo * 33554432 + hi;
      let rec = edgeMap.get(ek);
      if (!rec) {
        edgeMap.set(ek, { t0: t, t1: -1, count: 1, pA: es[k][2], pB: es[k][3] });
      } else {
        if (rec.count === 1) rec.t1 = t;
        rec.count += 1;
      }
    }
  }

  const microCreaseOut = [];
  const defectEdgeOut = [];
  let microCreaseEdges = 0;
  let openEdges = 0;
  let nonManifoldEdges = 0;

  for (const rec of edgeMap.values()) {
    const { pA, pB, count, t0, t1 } = rec;
    if (count === 1) {
      openEdges += 1;
      defectEdgeOut.push(arr[pA], arr[pA + 1], arr[pA + 2], arr[pB], arr[pB + 1], arr[pB + 2]);
    } else if (count > 2) {
      nonManifoldEdges += 1;
      defectEdgeOut.push(arr[pA], arr[pA + 1], arr[pA + 2], arr[pB], arr[pB + 1], arr[pB + 2]);
    } else if (t1 >= 0) {
      const dot = fNorm[t0 * 3] * fNorm[t1 * 3] + fNorm[t0 * 3 + 1] * fNorm[t1 * 3 + 1] + fNorm[t0 * 3 + 2] * fNorm[t1 * 3 + 2];
      if (dot < cosMaxDot && dot >= cosMinDot) {
        microCreaseEdges += 1;
        microCreaseOut.push(arr[pA], arr[pA + 1], arr[pA + 2], arr[pB], arr[pB + 1], arr[pB + 2]);
      }
    }
  }

  const result = {
    nTris,
    triClass,
    microCreasePositions: new Float32Array(microCreaseOut),
    defectEdgePositions: new Float32Array(defectEdgeOut),
    stats: {
      nTris,
      microFacetCount,
      microFacetPct: nTris > 0 ? Math.round((microFacetCount / nTris) * 100) : 0,
      sliverCount,
      microCreaseEdges,
      openEdges,
      nonManifoldEdges,
    },
  };
  if (isDefault) _healthCache.set(geom, result);
  return result;
}

const _snapFeatCache = new WeakMap();

function _fitCoplanarCircle(pts, vPos) {
  const n = pts.length;
  if (n < 6) return null;
  // Compute centroid
  let mx = 0, my = 0, mz = 0;
  for (let i = 0; i < n; i++) {
    const o = pts[i] * 3;
    mx += vPos[o]; my += vPos[o + 1]; mz += vPos[o + 2];
  }
  mx /= n; my /= n; mz /= n;

  // Newell plane normal from loop / arc around centroid
  let nx = 0, ny = 0, nz = 0;
  for (let i = 0; i < n; i++) {
    const a = pts[i] * 3;
    const b = pts[(i + 1) % n] * 3;
    const ax = vPos[a] - mx, ay = vPos[a + 1] - my, az = vPos[a + 2] - mz;
    const bx = vPos[b] - mx, by = vPos[b + 1] - my, bz = vPos[b + 2] - mz;
    nx += ay * bz - az * by;
    ny += az * bx - ax * bz;
    nz += ax * by - ay * bx;
  }
  const nLen = Math.hypot(nx, ny, nz);
  if (nLen < 1e-6) return null;
  nx /= nLen; ny /= nLen; nz /= nLen;

  // Orthonormal 2D basis (u, v) on the plane
  let ux, uy, uz;
  if (Math.abs(ny) < 0.9) {
    ux = nz; uy = 0; uz = -nx;
  } else {
    ux = 1; uy = 0; uz = 0;
    const d = ux * nx + uy * ny + uz * nz;
    ux -= d * nx; uy -= d * ny; uz -= d * nz;
  }
  const uLen = Math.hypot(ux, uy, uz);
  if (uLen < 1e-8) return null;
  ux /= uLen; uy /= uLen; uz /= uLen;
  const vx = ny * uz - nz * uy;
  const vy = nz * ux - nx * uz;
  const vz = nx * uy - ny * ux;

  // Project onto 2D plane and check planarity
  const px = new Float64Array(n);
  const py = new Float64Array(n);
  let maxPlaneDev = 0;
  for (let i = 0; i < n; i++) {
    const o = pts[i] * 3;
    const dx = vPos[o] - mx, dy = vPos[o + 1] - my, dz = vPos[o + 2] - mz;
    const pDev = Math.abs(dx * nx + dy * ny + dz * nz);
    if (pDev > maxPlaneDev) maxPlaneDev = pDev;
    px[i] = dx * ux + dy * uy + dz * uz;
    py[i] = dx * vx + dy * vy + dz * vz;
  }
  if (maxPlaneDev > 0.16) return null;

  // Kasa algebraic 2D circle fit around shifted mean (already near 0)
  let suu = 0, suv = 0, svv = 0, suuu = 0, svvv = 0, suvv = 0, svuu = 0;
  for (let i = 0; i < n; i++) {
    const x = px[i], y = py[i];
    const x2 = x * x, y2 = y * y;
    suu += x2; suv += x * y; svv += y2;
    suuu += x2 * x; svvv += y2 * y;
    suvv += x * y2; svuu += y * x2;
  }
  const det = suu * svv - suv * suv;
  if (Math.abs(det) < 1e-8) return null;
  const b1 = 0.5 * (suuu + suvv);
  const b2 = 0.5 * (svvv + svuu);
  const uc = (b1 * svv - b2 * suv) / det;
  const vc = (suu * b2 - suv * b1) / det;

  let rSum = 0;
  const radii = new Float64Array(n);
  for (let i = 0; i < n; i++) {
    const r = Math.hypot(px[i] - uc, py[i] - vc);
    radii[i] = r;
    rSum += r;
  }
  const radius = rSum / n;
  if (!Number.isFinite(radius) || radius < 0.4 || radius > 250) return null;

  let sqErr = 0;
  for (let i = 0; i < n; i++) {
    const dr = radii[i] - radius;
    sqErr += dr * dr;
  }
  const rms = Math.sqrt(sqErr / n);
  if (rms > Math.max(0.12, radius * 0.035)) return null;

  // Verify angular coverage >= 120 deg (so straight-ish arcs aren't mistaken for circles)
  let totalSweep = 0;
  for (let i = 0; i < n - 1; i++) {
    const a0 = Math.atan2(py[i] - vc, px[i] - uc);
    const a1 = Math.atan2(py[i + 1] - vc, px[i + 1] - uc);
    let da = a1 - a0;
    while (da > Math.PI) da -= Math.PI * 2;
    while (da < -Math.PI) da += Math.PI * 2;
    totalSweep += da;
  }
  if (Math.abs(totalSweep) < (115 * Math.PI) / 180) return null;

  const cx = mx + uc * ux + vc * vx;
  const cy = my + uc * uy + vc * vy;
  const cz = mz + uc * uz + vc * vz;
  const rimPts = new Float32Array((n + 1) * 3);
  for (let i = 0; i < n; i++) {
    const o = pts[i] * 3;
    rimPts[i * 3] = vPos[o];
    rimPts[i * 3 + 1] = vPos[o + 1];
    rimPts[i * 3 + 2] = vPos[o + 2];
  }
  const o0 = pts[0] * 3;
  rimPts[n * 3] = vPos[o0];
  rimPts[n * 3 + 1] = vPos[o0 + 1];
  rimPts[n * 3 + 2] = vPos[o0 + 2];

  return {
    center: [cx, cy, cz],
    radius,
    diameter: radius * 2,
    normal: [nx, ny, nz],
    rimPts,
  };
}

/**
 * Extract CAD-meaningful snap features (merged straight edges, true corners, edge midpoints,
 * and circular hole/arc centers) from a BufferGeometry. Cached via WeakMap on default options.
 */
export function getMeshSnapFeatures(geom, opts = {}) {
  const creaseDeg = opts.creaseDeg ?? 22;
  const collinearDeg = opts.collinearDeg ?? 3.5;
  const cornerTurnDeg = opts.cornerTurnDeg ?? 24;
  const isDefault = creaseDeg === 22 && collinearDeg === 3.5 && cornerTurnDeg === 24;
  if (isDefault && geom && _snapFeatCache.has(geom)) return _snapFeatCache.get(geom);

  if (!geom?.attributes?.position) {
    return { edges: [], corners: [], circles: [] };
  }
  const topo = getMeshTopology(geom);
  if (!topo) return { edges: [], corners: [], circles: [] };

  const arr = geom.attributes.position.array;
  const { nTris, triV, fNorm, uniqueVerts } = topo;

  // Welded vertex average positions
  const vPos = new Float32Array(uniqueVerts * 3);
  const vCnt = new Uint32Array(uniqueVerts);
  for (let i = 0; i < nTris * 3; i++) {
    const vi = triV[i];
    vPos[vi * 3] += arr[i * 3];
    vPos[vi * 3 + 1] += arr[i * 3 + 1];
    vPos[vi * 3 + 2] += arr[i * 3 + 2];
    vCnt[vi] += 1;
  }
  for (let v = 0; v < uniqueVerts; v++) {
    const c = vCnt[v] || 1;
    vPos[v * 3] /= c;
    vPos[v * 3 + 1] /= c;
    vPos[v * 3 + 2] /= c;
  }

  // Gather unique welded edges and retain sharp crease + boundary edges
  const cosCrease = Math.cos((creaseDeg * Math.PI) / 180);
  const edgeMap = new Map();
  for (let t = 0; t < nTris; t++) {
    const v0 = triV[t * 3];
    const v1 = triV[t * 3 + 1];
    const v2 = triV[t * 3 + 2];
    const pairs = [[v0, v1], [v1, v2], [v2, v0]];
    for (let k = 0; k < 3; k++) {
      const a = pairs[k][0], b = pairs[k][1];
      if (a === b) continue;
      const lo = a < b ? a : b;
      const hi = a < b ? b : a;
      const ek = lo * 33554432 + hi;
      let rec = edgeMap.get(ek);
      if (!rec) {
        edgeMap.set(ek, { a: lo, b: hi, t0: t, t1: -1, count: 1 });
      } else {
        if (rec.count === 1) rec.t1 = t;
        rec.count += 1;
      }
    }
  }

  const rawEdges = [];
  const fAdj = new Map(); // vid -> array of rawEdge indices
  const addAdj = (v, ei) => {
    let list = fAdj.get(v);
    if (!list) { list = []; fAdj.set(v, list); }
    list.push(ei);
  };

  for (const rec of edgeMap.values()) {
    let isFeature = rec.count !== 2;
    let nx = fNorm[rec.t0 * 3], ny = fNorm[rec.t0 * 3 + 1], nz = fNorm[rec.t0 * 3 + 2];
    if (!isFeature && rec.t1 >= 0) {
      const n1x = fNorm[rec.t1 * 3], n1y = fNorm[rec.t1 * 3 + 1], n1z = fNorm[rec.t1 * 3 + 2];
      const dot = nx * n1x + ny * n1y + nz * n1z;
      if (dot < cosCrease) {
        isFeature = true;
        nx += n1x; ny += n1y; nz += n1z;
        const nl = Math.hypot(nx, ny, nz);
        if (nl > 1e-6) { nx /= nl; ny /= nl; nz /= nl; }
      }
    }
    if (!isFeature) continue;
    const dx = vPos[rec.b * 3] - vPos[rec.a * 3];
    const dy = vPos[rec.b * 3 + 1] - vPos[rec.a * 3 + 1];
    const dz = vPos[rec.b * 3 + 2] - vPos[rec.a * 3 + 2];
    const len = Math.hypot(dx, dy, dz);
    if (len < 1e-4) continue;
    const ei = rawEdges.length;
    rawEdges.push({
      a: rec.a, b: rec.b,
      dx: dx / len, dy: dy / len, dz: dz / len, len,
      nx, ny, nz,
    });
    addAdj(rec.a, ei);
    addAdj(rec.b, ei);
  }

  // Classify each feature vertex: collinear pass-through, curved pass-through, or true corner
  const cosCollinear = Math.cos((collinearDeg * Math.PI) / 180);
  const cosCornerTurn = Math.cos((cornerTurnDeg * Math.PI) / 180);
  const vertKind = new Map(); // vid -> 0 (collinear) | 1 (smooth curve) | 2 (corner)

  const dirOutFrom = (ei, v) => {
    const e = rawEdges[ei];
    const s = e.a === v ? 1 : -1;
    return [e.dx * s, e.dy * s, e.dz * s];
  };

  for (const [v, list] of fAdj.entries()) {
    if (list.length !== 2) {
      vertKind.set(v, 2);
      continue;
    }
    const u0 = dirOutFrom(list[0], v);
    const u1 = dirOutFrom(list[1], v);
    // Straight continuation means u0 and u1 point in opposite directions (dot ≈ -1)
    const straightDot = -(u0[0] * u1[0] + u0[1] * u1[1] + u0[2] * u1[2]);
    if (straightDot >= cosCollinear) vertKind.set(v, 0);
    else if (straightDot >= cosCornerTurn) vertKind.set(v, 1);
    else vertKind.set(v, 2);
  }

  // 1. Merge collinear feature-edge chains into logical straight CAD edges
  const visitedCollinear = new Uint8Array(rawEdges.length);
  const edges = [];

  for (let ei = 0; ei < rawEdges.length; ei++) {
    if (visitedCollinear[ei]) continue;
    visitedCollinear[ei] = 1;
    const e0 = rawEdges[ei];

    // Extend backwards from e0.a and forwards from e0.b across collinear (kind === 0) vertices
    const extend = (startV, startEdge) => {
      let curV = startV;
      let curE = startEdge;
      let nxSum = rawEdges[curE].nx, nySum = rawEdges[curE].ny, nzSum = rawEdges[curE].nz;
      let nCount = 1;
      while (vertKind.get(curV) === 0) {
        const inc = fAdj.get(curV);
        const nextE = inc[0] === curE ? inc[1] : inc[0];
        if (visitedCollinear[nextE]) break;
        visitedCollinear[nextE] = 1;
        nxSum += rawEdges[nextE].nx;
        nySum += rawEdges[nextE].ny;
        nzSum += rawEdges[nextE].nz;
        nCount += 1;
        curV = rawEdges[nextE].a === curV ? rawEdges[nextE].b : rawEdges[nextE].a;
        curE = nextE;
      }
      return { endV: curV, nxSum, nySum, nzSum, nCount };
    };

    const back = extend(e0.a, ei);
    const fwd = extend(e0.b, ei);
    const va = back.endV;
    const vb = fwd.endV;
    if (va === vb) continue;
    const ax = vPos[va * 3], ay = vPos[va * 3 + 1], az = vPos[va * 3 + 2];
    const bx = vPos[vb * 3], by = vPos[vb * 3 + 1], bz = vPos[vb * 3 + 2];
    const len = Math.hypot(bx - ax, by - ay, bz - az);
    if (len < 0.05) continue;
    let nx = back.nxSum + fwd.nxSum - e0.nx;
    let ny = back.nySum + fwd.nySum - e0.ny;
    let nz = back.nzSum + fwd.nzSum - e0.nz;
    const nl = Math.hypot(nx, ny, nz);
    if (nl > 1e-6) { nx /= nl; ny /= nl; nz /= nl; }
    else { nx = 0; ny = 1; nz = 0; }
    edges.push({
      a: [ax, ay, az],
      b: [bx, by, bz],
      mid: [(ax + bx) * 0.5, (ay + by) * 0.5, (az + bz) * 0.5],
      len,
      normal: [nx, ny, nz],
    });
  }

  // 2. Collect true corners (kind === 2)
  const corners = [];
  for (const [v, kind] of vertKind.entries()) {
    if (kind !== 2) continue;
    const inc = fAdj.get(v) || [];
    let nx = 0, ny = 0, nz = 0;
    for (let i = 0; i < inc.length; i++) {
      const e = rawEdges[inc[i]];
      nx += e.nx; ny += e.ny; nz += e.nz;
    }
    const nl = Math.hypot(nx, ny, nz);
    if (nl > 1e-6) { nx /= nl; ny /= nl; nz /= nl; }
    else { nx = 0; ny = 1; nz = 0; }
    corners.push({
      p: [vPos[v * 3], vPos[v * 3 + 1], vPos[v * 3 + 2]],
      normal: [nx, ny, nz],
    });
  }

  // 3. Detect circular holes / arcs from smooth curved chains (kind === 1)
  const visitedCurve = new Uint8Array(rawEdges.length);
  const circles = [];
  for (let ei = 0; ei < rawEdges.length; ei++) {
    if (visitedCurve[ei]) continue;
    const e0 = rawEdges[ei];
    const ka = vertKind.get(e0.a);
    const kb = vertKind.get(e0.b);
    if (ka !== 1 && kb !== 1) continue;

    // Walk smooth-curve chain in both directions
    visitedCurve[ei] = 1;
    const walkSmooth = (startV, startE) => {
      const seq = [];
      let curV = startV;
      let curE = startE;
      while (vertKind.get(curV) === 1 && seq.length < 256) {
        const inc = fAdj.get(curV);
        const nextE = inc[0] === curE ? inc[1] : inc[0];
        if (visitedCurve[nextE]) break;
        visitedCurve[nextE] = 1;
        const nextV = rawEdges[nextE].a === curV ? rawEdges[nextE].b : rawEdges[nextE].a;
        seq.push(nextV);
        curV = nextV;
        curE = nextE;
      }
      return seq;
    };
    const leftSeq = walkSmooth(e0.a, ei).reverse();
    const rightSeq = walkSmooth(e0.b, ei);
    const chain = [...leftSeq, e0.a, e0.b, ...rightSeq];
    // Deduplicate closing vertex if closed loop
    if (chain.length > 2 && chain[0] === chain[chain.length - 1]) chain.pop();
    if (chain.length >= 6 && chain.length <= 256) {
      const circ = _fitCoplanarCircle(chain, vPos);
      if (circ) circles.push(circ);
    }
  }

  const out = { edges, corners, circles };
  if (isDefault) _snapFeatCache.set(geom, out);
  return out;
}
