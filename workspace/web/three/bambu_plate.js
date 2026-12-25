// Realistic procedural 3D spring-steel build plates for all 4 Bambu Lab plate families:
//   - a1_mini  (A1 mini 180×180 — dual rear tabs, front-right lip)
//   - p_series (A1 / P1S / P1P / X1C / X1E / P3C 256×256 — centered rear wiper tab + slot, front-right lip)
//   - p2s      (P2S 256×256 — centered rear wiper tab + slot, wider bordered front-right lip)
//   - h_series (H2D / H2S / H2C / H3C 350×320 / 340×320 / 330×320 — rear corner ears, twin front handle ears)
// Supports Textured PEI, Smooth PEI, Cool Plate SuperTack, Engineering Plate,
// with zero-lag underside dissolve (permanent transparent shader state -> zero WebGL recompile stutter).
import * as THREE from 'three';

const CORNER_R = 4.2;
const PLATE_TOP_Y = -0.16;      // cleanly below y=0 so first-layer beads never compete with plate depth
const PLATE_THICK = 0.55;       // authentic thin flexible spring-steel sheet

const PLATE_FAMILIES = new Set(['a1_mini', 'p_series', 'p2s', 'h_series']);

export function normalizePlateProfile(plateFamily = null, bedMm = null) {
  const raw = String(plateFamily || '').trim().toLowerCase().replace(/[\s-]+/g, '_');
  if (PLATE_FAMILIES.has(raw)) return raw;
  if (raw === 'p1_x1') return 'p_series';
  const bw = Number(bedMm?.[0]) || 0;
  if (bw > 0 && bw <= 200) return 'a1_mini';
  if (bw >= 300) return 'h_series';
  return 'p_series';
}

function getProfileMetrics(profile, bedW, bedH) {
  const hx = bedW * 0.5 + 1.0;
  const hz = bedH * 0.5 + 1.0;
  const frontLipD = profile === 'h_series' ? 12.0 : (profile === 'a1_mini' ? 8.6 : 9.5);
  const backTabD = profile === 'h_series' ? 5.6 : (profile === 'a1_mini' ? 6.4 : 8.0);
  const uvX0 = -hx - 1.5;
  const uvX1 = hx + 1.5;
  const uvZ0 = -(hz + backTabD + 1.5);
  const uvZ1 = hz + frontLipD + 1.5;
  return { bedW, bedH, halfW: bedW * 0.5, halfH: bedH * 0.5, hx, hz, frontLipD, backTabD, uvX0, uvX1, uvZ0, uvZ1 };
}

const PLATE_PRESETS = {
  'Textured PEI Plate': {
    label: 'Build Textured PEI Plate',
    refLabel: 'Bambu Textured PEI Plate',
    matsLabel: 'PLA/ABS/PETG',
    baseColor: '#b7935d',       // rich warm bronze-gold matching darker Textured PEI corners (#b9955f / #bf9a61)
    edgeTint: '#a6824d',
    rimColor: 0xa48554,
    underColor: 0x524530,
    roughness: 0.46,            // soft satin powder coat so gentle light reflection reveals the rounded grains
    metalness: 0.36,
    normalScale: 0.42,
    envMapIntensity: 0.38,
    textureKind: 'pei_pebble',
    gridColor: 'rgba(255, 250, 236, 0.032)',
    majorGridColor: 'rgba(255, 250, 236, 0.058)',
    borderColor: null,
    inkColor: 'rgba(248, 245, 236, 0.84)',
    lipBarBg: 'rgba(246, 243, 234, 0.72)',
    lipBarInk: 'rgba(136, 108, 62, 0.98)',
    noGlue: true,
    heatIcon: 'waves',
    accentBorder: null,
    ghostColor: 0xd9be82,
  },
  'High Temp Plate': {
    label: 'Build Smooth PEI Plate',
    refLabel: 'Bambu Smooth PEI Plate',
    matsLabel: 'PLA/ABS/PETG',
    baseColor: '#25282e',       // authentic matte-satin dark charcoal Smooth PEI
    edgeTint: '#1e2126',
    rimColor: 0x68707c,
    underColor: 0x1e2126,
    roughness: 0.36,
    metalness: 0.14,
    normalScale: 0.06,
    envMapIntensity: 0.28,
    textureKind: 'smooth_satin',
    gridColor: 'rgba(168, 178, 194, 0.028)',
    majorGridColor: 'rgba(168, 178, 194, 0.050)',
    borderColor: null,
    inkColor: 'rgba(76, 81, 90, 0.86)',     // subtle stealthy dark-grey tone-on-tone silkscreen
    lipBarBg: 'rgba(64, 68, 76, 0.68)',
    lipBarInk: 'rgba(26, 29, 34, 0.96)',
    noGlue: false,
    heatIcon: 'triangle',
    accentBorder: null,
    ghostColor: 0x8ea0ba,
  },
  'Supertack Plate': {
    label: 'Build Cool Plate SuperTack',
    refLabel: 'Bambu Cool Plate SuperTack',
    matsLabel: 'PLA/PETG',
    baseColor: '#2b3440',
    edgeTint: '#232b36',
    rimColor: 0x768291,
    underColor: 0x202731,
    roughness: 0.78,
    metalness: 0.08,
    normalScale: 0.14,
    envMapIntensity: 0.12,
    textureKind: 'matte_fine',
    gridColor: 'rgba(176, 214, 232, 0.045)',
    majorGridColor: 'rgba(176, 214, 232, 0.09)',
    borderColor: 'rgba(56, 188, 210, 0.86)',
    inkColor: 'rgba(218, 238, 246, 0.84)',
    lipBarBg: 'rgba(56, 188, 210, 0.32)',
    lipBarInk: 'rgba(222, 244, 250, 0.92)',
    noGlue: true,
    heatIcon: 'triangle',
    accentBorder: '#38bcd2',
    ghostColor: 0x45c0d4,
  },
  'Engineering Plate': {
    label: 'Build Engineering Plate',
    refLabel: 'Bambu Engineering Plate',
    matsLabel: 'ABS/ASA/PA/PC/PETG',
    baseColor: '#666d76',
    edgeTint: '#555c65',
    rimColor: 0x969da8,
    underColor: 0x3b4048,
    roughness: 0.38,
    metalness: 0.48,
    normalScale: 0.24,
    envMapIntensity: 0.42,
    textureKind: 'brushed_steel',
    gridColor: 'rgba(236, 240, 248, 0.045)',
    majorGridColor: 'rgba(236, 240, 248, 0.09)',
    borderColor: null,
    inkColor: 'rgba(240, 244, 250, 0.82)',
    lipBarBg: 'rgba(240, 244, 250, 0.32)',
    lipBarInk: 'rgba(64, 70, 78, 0.96)',
    noGlue: false,
    heatIcon: 'triangle',
    accentBorder: null,
    ghostColor: 0x9aa4b2,
  },
};

const _TEX_CACHE_MAX = 4;
const _texCache = new Map();       // 4-entry LRU: `${bedType}|${profile}|${bedW}x${bedH}` -> { key, map, normalMap, refs }
const _grainTileCache = new Map(); // bedType -> { grainCol, grainNorm }

function _evictPlateTexCache(keepKey = null) {
  if (_texCache.size <= _TEX_CACHE_MAX) return;
  for (const [k, entry] of _texCache) {
    if (_texCache.size <= _TEX_CACHE_MAX) break;
    if (k === keepKey) continue;
    if ((entry.refs || 0) > 0) continue;
    _texCache.delete(k);
    try { entry.map?.dispose(); } catch (_) {}
    try { entry.normalMap?.dispose(); } catch (_) {}
  }
}

function normalizeBedType(bedType) {
  const s = String(bedType || '').trim();
  if (PLATE_PRESETS[s]) return s;
  const low = s.toLowerCase();
  if (low.includes('supertack') || low.includes('cool')) return 'Supertack Plate';
  if (low.includes('eng')) return 'Engineering Plate';
  if (low.includes('smooth') || low.includes('high temp')) return 'High Temp Plate';
  return 'Textured PEI Plate';
}

function addSlantedCutoutPair(shape, x0, x1, cutY0, cutY1, mirror = false) {
  const w = x1 - x0;
  const holeA = new THREE.Path();
  const holeB = new THREE.Path();
  if (!mirror) {
    holeA.moveTo(x0, cutY0);
    holeA.lineTo(x0 + w * 0.50, cutY0);
    holeA.lineTo(x0 + w * 0.34, cutY1);
    holeA.lineTo(x0, cutY1);
    holeA.closePath();

    holeB.moveTo(x0 + w * 0.62, cutY0);
    holeB.lineTo(x1, cutY0);
    holeB.lineTo(x1, cutY1);
    holeB.lineTo(x0 + w * 0.46, cutY1);
    holeB.closePath();
  } else {
    holeA.moveTo(x0, cutY0);
    holeA.lineTo(x0 + w * 0.38, cutY0);
    holeA.lineTo(x0 + w * 0.54, cutY1);
    holeA.lineTo(x0, cutY1);
    holeA.closePath();

    holeB.moveTo(x0 + w * 0.50, cutY0);
    holeB.lineTo(x1, cutY0);
    holeB.lineTo(x1, cutY1);
    holeB.lineTo(x0 + w * 0.66, cutY1);
    holeB.closePath();
  }
  shape.holes.push(holeA, holeB);
}

// Build exact 2D silhouette of the chosen Bambu Lab plate family in (x, y)
// where shape x = Three.X and shape y = -Three.Z (after rotateX(-PI/2): y=-hz is +Z front, y=+hz is -Z back!)
function buildBambuPlateShape(profile, m) {
  const s = new THREE.Shape();
  const { hx, hz, frontLipD, backTabD } = m;
  const r = CORNER_R;
  const flY = -(hz + frontLipD);
  const btY = hz + backTabD;

  if (profile === 'h_series') {
    // H2D / H2S / H2C / H3C: twin symmetric front handle ears with wide flat center recess,
    // and twin outer rear corner shoulder ears with wide flat center recess.
    const earInnerX = hx * 0.31;
    const earSlope = 9.0;
    const rearInnerX = hx * 0.72;
    const rearSlope = 6.5;

    // Start at front-left ear bottom edge (y = flY)
    s.moveTo(-hx + r, flY);
    // Left front ear -> diagonal rise into recessed center front edge -> right front ear
    s.lineTo(-earInnerX - 2.5, flY);
    s.quadraticCurveTo(-earInnerX, flY, -earInnerX + 2.2, flY + 2.2);
    s.lineTo(-earInnerX + earSlope - 2.0, -hz - 2.0);
    s.quadraticCurveTo(-earInnerX + earSlope, -hz, -earInnerX + earSlope + 2.5, -hz);
    s.lineTo(earInnerX - earSlope - 2.5, -hz);
    s.quadraticCurveTo(earInnerX - earSlope, -hz, earInnerX - earSlope + 2.0, -hz - 2.0);
    s.lineTo(earInnerX - 2.2, flY + 2.2);
    s.quadraticCurveTo(earInnerX, flY, earInnerX + 2.5, flY);
    s.lineTo(hx - r, flY);

    // Front-right rounded corner & right edge
    s.quadraticCurveTo(hx, flY, hx, flY + r);
    s.lineTo(hx, btY - r);
    // Back-right corner shoulder ear -> diagonal drop into flat center back edge -> back-left ear
    s.quadraticCurveTo(hx, btY, hx - r, btY);
    s.lineTo(rearInnerX + rearSlope + 2.0, btY);
    s.quadraticCurveTo(rearInnerX + rearSlope, btY, rearInnerX + rearSlope - 1.8, btY - 1.8);
    s.lineTo(rearInnerX + 1.8, hz + 1.8);
    s.quadraticCurveTo(rearInnerX, hz, rearInnerX - 2.2, hz);
    s.lineTo(-rearInnerX + 2.2, hz);
    s.quadraticCurveTo(-rearInnerX, hz, -rearInnerX - 1.8, hz + 1.8);
    s.lineTo(-rearInnerX - rearSlope + 1.8, btY - 1.8);
    s.quadraticCurveTo(-rearInnerX - rearSlope, btY, -rearInnerX - rearSlope - 2.0, btY);
    s.lineTo(-hx + r, btY);

    // Back-left rounded corner & left edge -> close to front-left ear
    s.quadraticCurveTo(-hx, btY, -hx, btY - r);
    s.lineTo(-hx, flY + r);
    s.quadraticCurveTo(-hx, flY, -hx + r, flY);

    // Symmetric pairs of slanted alignment cutouts punched through both front ears!
    const cutY0 = -(hz + frontLipD - 2.0);
    const cutY1 = -(hz + 2.0);
    addSlantedCutoutPair(s, -hx + 5.5, -hx + 44.0, cutY0, cutY1, true);
    addSlantedCutoutPair(s, hx - 44.0, hx - 5.5, cutY0, cutY1, false);
    return s;
  }

  // A1 mini, A1/P1/X1 (p_series), and P2S share the front-right stepped handle lip silhouette
  const stepFrac = profile === 'p2s' ? -0.52 : (profile === 'a1_mini' ? -0.40 : -0.434);
  const stepX0 = hx * stepFrac;
  const stepX1 = stepX0 + (profile === 'a1_mini' ? 7.5 : 9.5);

  s.moveTo(-hx + r, -hz);
  s.lineTo(stepX0, -hz);
  s.quadraticCurveTo(stepX0 + 2.2, -hz, stepX0 + 4.0, -hz - 2.0);
  s.lineTo(stepX1 - 2.0, flY + 2.0);
  s.quadraticCurveTo(stepX1, flY, stepX1 + 2.6, flY);
  s.lineTo(hx - r, flY);
  s.quadraticCurveTo(hx, flY, hx, flY + r);
  s.lineTo(hx, hz - r);
  s.quadraticCurveTo(hx, hz, hx - r, hz);

  if (profile === 'a1_mini') {
    // A1 mini: TWO solid symmetric rear alignment tabs (no center wiper slot!)
    const tOut = hx * 0.62;
    const tIn = hx * 0.22;
    const bev = 4.2;
    // Right rear tab
    s.lineTo(tOut + 1.8, hz);
    s.quadraticCurveTo(tOut, hz, tOut - 1.5, hz + 1.5);
    s.lineTo(tOut - bev + 1.4, btY - 1.4);
    s.quadraticCurveTo(tOut - bev, btY, tOut - bev - 2.0, btY);
    s.lineTo(tIn + bev + 2.0, btY);
    s.quadraticCurveTo(tIn + bev, btY, tIn + bev - 1.4, btY - 1.4);
    s.lineTo(tIn + 1.5, hz + 1.5);
    s.quadraticCurveTo(tIn, hz, tIn - 1.8, hz);
    // Center flat gap -> Left rear tab
    s.lineTo(-tIn + 1.8, hz);
    s.quadraticCurveTo(-tIn, hz, -tIn - 1.5, hz + 1.5);
    s.lineTo(-tIn - bev + 1.4, btY - 1.4);
    s.quadraticCurveTo(-tIn - bev, btY, -tIn - bev - 2.0, btY);
    s.lineTo(-tOut + bev + 2.0, btY);
    s.quadraticCurveTo(-tOut + bev, btY, -tOut + bev - 1.4, btY - 1.4);
    s.lineTo(-tOut + 1.5, hz + 1.5);
    s.quadraticCurveTo(-tOut, hz, -tOut - 1.8, hz);
    s.lineTo(-hx + r, hz);
  } else {
    // P1 / X1 / A1 / P2S / P3C: single centered rear nozzle-wiper tab + horizontal pill cutout slot
    const btHalf = profile === 'p2s' ? 38.0 : 34.0;
    const btTipHalf = profile === 'p2s' ? 30.0 : 26.5;
    s.lineTo(btHalf, hz);
    s.quadraticCurveTo(btHalf - 2.0, hz, btHalf - 3.5, hz + 1.8);
    s.lineTo(btTipHalf + 1.8, btY - 1.8);
    s.quadraticCurveTo(btTipHalf, btY, btTipHalf - 2.5, btY);
    s.lineTo(-btTipHalf + 2.5, btY);
    s.quadraticCurveTo(-btTipHalf, btY, -btTipHalf - 1.8, btY - 1.8);
    s.lineTo(-btHalf + 3.5, hz + 1.8);
    s.quadraticCurveTo(-btHalf + 2.0, hz, -btHalf, hz);
    s.lineTo(-hx + r, hz);

    const slot = new THREE.Path();
    const slW = profile === 'p2s' ? 25.0 : 22.0;
    const slR = 0.9;
    const slY = hz + 1.6;
    slot.moveTo(-slW + slR, slY - slR);
    slot.lineTo(slW - slR, slY - slR);
    slot.absarc(slW - slR, slY, slR, -Math.PI / 2, Math.PI / 2, false);
    slot.lineTo(-slW + slR, slY + slR);
    slot.absarc(-slW + slR, slY, slR, Math.PI / 2, (3 * Math.PI) / 2, false);
    s.holes.push(slot);
  }

  s.quadraticCurveTo(-hx, hz, -hx, hz - r);
  s.lineTo(-hx, -hz + r);
  s.quadraticCurveTo(-hx, -hz, -hx + r, -hz);

  // Front-right pair of slanted alignment cutouts punched through the lip
  const cutY0 = -(hz + frontLipD - 1.5);
  const cutY1 = -(hz + 1.4);
  const cutW = profile === 'a1_mini' ? 20.0 : 29.0;
  const cutX1 = hx - (profile === 'a1_mini' ? 6.5 : 10.0);
  addSlantedCutoutPair(s, cutX1 - cutW, cutX1, cutY0, cutY1, false);

  return s;
}

function mulberry32(seed) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6D2B79F5) >>> 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function drawMiniLayerStackMark(ctx, x, y, w, h, fillStyle) {
  // Clean 3-layer stack mark (3 bold rounded horizontal bars) occupying the exact front-lip badge slot
  const gap = h * 0.14;
  const barH = (h - gap * 2) / 3;
  const r = barH * 0.38;

  ctx.save();
  ctx.fillStyle = fillStyle;
  // Top bar slightly inset on right (freshly extruding top layer), middle & bottom full-width
  const widths = [w * 0.78, w, w];
  for (let i = 0; i < 3; i++) {
    const by = y + i * (barH + gap);
    ctx.beginPath();
    ctx.roundRect(x, by, widths[i], barH, r);
    ctx.fill();
  }
  ctx.restore();
}

function drawGluePrepIcon(ctx, x, y, sz, boxFill, cutoutColor, noGlue) {
  // Small rounded square icon: glue stick/bottle silhouette, with diagonal slash when no glue required
  ctx.save();
  ctx.fillStyle = boxFill;
  ctx.beginPath();
  ctx.roundRect(x, y, sz, sz, sz * 0.14);
  ctx.fill();

  // Inner glue-stick silhouette (cap + cylindrical body)
  const cx = x + sz * 0.5;
  const bodyW = sz * 0.28;
  const bodyH = sz * 0.44;
  const bodyY = y + sz * 0.36;
  ctx.fillStyle = cutoutColor;
  ctx.beginPath();
  ctx.roundRect(cx - bodyW * 0.5, bodyY, bodyW, bodyH, bodyW * 0.18);
  ctx.fill();
  // Cap / tip above body
  const capW = bodyW * 0.56;
  ctx.beginPath();
  ctx.roundRect(cx - capW * 0.5, bodyY - sz * 0.16, capW, sz * 0.14, capW * 0.25);
  ctx.fill();

  if (noGlue) {
    // Crisp diagonal "no glue" slash across the square (matches Textured PEI photo)
    ctx.strokeStyle = cutoutColor;
    ctx.lineWidth = Math.max(2.0, sz * 0.11);
    ctx.lineCap = 'round';
    ctx.beginPath();
    ctx.moveTo(x + sz * 0.16, y + sz * 0.16);
    ctx.lineTo(x + sz * 0.84, y + sz * 0.84);
    ctx.stroke();
  }
  ctx.restore();
}

function drawHeatWavesIcon(ctx, cx, cy, h, strokeColor) {
  // Three vertical wavy steam lines (matches Textured PEI HOT SURFACE icon)
  const w = h * 0.82;
  const xs = [cx - w * 0.34, cx, cx + w * 0.34];
  const amp = h * 0.085;
  const y0 = cy + h * 0.38;
  const y1 = cy - h * 0.38;
  const span = y0 - y1;

  ctx.save();
  ctx.strokeStyle = strokeColor;
  ctx.lineWidth = Math.max(1.8, h * 0.08);
  ctx.lineCap = 'round';
  ctx.lineJoin = 'round';
  for (const x of xs) {
    ctx.beginPath();
    ctx.moveTo(x, y0);
    ctx.bezierCurveTo(x - amp, y0 - span * 0.28, x + amp, y0 - span * 0.52, x, cy);
    ctx.bezierCurveTo(x - amp, cy - span * 0.22, x + amp, y1 + span * 0.12, x, y1);
    ctx.stroke();
  }
  ctx.restore();
}

function drawHotTriangleIcon(ctx, cx, cy, h, strokeColor) {
  // Equilateral warning triangle with tiny wavy heat mark inside (matches Smooth PEI HOT SURFACE icon)
  const triH = h * 0.78;
  const halfW = triH * 0.58;
  const yTop = cy - triH * 0.52;
  const yBot = cy + triH * 0.48;

  ctx.save();
  ctx.strokeStyle = strokeColor;
  ctx.lineWidth = Math.max(2.0, h * 0.085);
  ctx.lineJoin = 'round';
  ctx.lineCap = 'round';
  ctx.beginPath();
  ctx.moveTo(cx, yTop);
  ctx.lineTo(cx + halfW, yBot);
  ctx.lineTo(cx - halfW, yBot);
  ctx.closePath();
  ctx.stroke();

  // Subtle vertical heat mark inside triangle
  const wy0 = yBot - triH * 0.16;
  const wy1 = yTop + triH * 0.36;
  ctx.lineWidth = Math.max(1.5, h * 0.065);
  for (const dx of [-halfW * 0.22, 0, halfW * 0.22]) {
    ctx.beginPath();
    ctx.moveTo(cx + dx, wy0);
    ctx.lineTo(cx + dx, wy1 + (dx === 0 ? 0 : triH * 0.12));
    ctx.stroke();
  }
  ctx.restore();
}

function drawUpArrowIcon(ctx, cx, cy, h, color) {
  // Crisp solid upward insertion arrow (matches front-right alignment arrows on both plates)
  const shaftW = h * 0.26;
  const headW = h * 0.62;
  const yTop = cy - h * 0.42;
  const yMid = cy - h * 0.04;
  const yBot = cy + h * 0.42;

  ctx.save();
  ctx.fillStyle = color;
  ctx.beginPath();
  ctx.moveTo(cx, yTop);
  ctx.lineTo(cx + headW * 0.5, yMid);
  ctx.lineTo(cx + shaftW * 0.5, yMid);
  ctx.lineTo(cx + shaftW * 0.5, yBot);
  ctx.lineTo(cx - shaftW * 0.5, yBot);
  ctx.lineTo(cx - shaftW * 0.5, yMid);
  ctx.lineTo(cx - headW * 0.5, yMid);
  ctx.closePath();
  ctx.fill();
  ctx.restore();
}

function drawMiniPlateOrientationIcon(ctx, cx, cy, h, color) {
  // Tiny build-plate outline icon flanked by the two upward arrows
  const w = h * 0.78;
  const bh = h * 0.78;
  const x0 = cx - w * 0.5;
  const y0 = cy - bh * 0.44;
  const lw = Math.max(1.8, h * 0.08);

  ctx.save();
  ctx.strokeStyle = color;
  ctx.fillStyle = color;
  ctx.lineWidth = lw;
  ctx.lineJoin = 'round';
  ctx.beginPath();
  ctx.roundRect(x0, y0, w, bh, lw * 0.8);
  ctx.stroke();
  // Tiny rear nozzle-wiper tab on top edge of mini plate icon
  const tabW = w * 0.36;
  ctx.fillRect(cx - tabW * 0.5, y0 - lw * 1.4, tabW, lw * 1.4);
  ctx.restore();
}

function getGrainTiles(key, preset) {
  const hit = _grainTileCache.get(key);
  if (hit) return hit;

  const tileSz = 512;
  const grainCol = document.createElement('canvas');
  grainCol.width = tileSz;
  grainCol.height = tileSz;
  const gctx = grainCol.getContext('2d');
  const grainNorm = document.createElement('canvas');
  grainNorm.width = tileSz;
  grainNorm.height = tileSz;
  const gnctx = grainNorm.getContext('2d');

  const gImg = gctx.createImageData(tileSz, tileSz);
  const nImg = gnctx.createImageData(tileSz, tileSz);
  const gd = gImg.data;
  const nd = nImg.data;
  const heightField = new Float32Array(tileSz * tileSz);
  const rand = mulberry32(key === 'Textured PEI Plate' ? 2026 : (key === 'Engineering Plate' ? 4242 : 9001));
  let slopeGain = 2.6;

  if (preset.textureKind === 'pei_pebble') {
    const gA = 160;
    const gB = 224;
    const fldA = new Float32Array(gA * gA);
    const fldB = new Float32Array(gB * gB);
    for (let i = 0; i < gA * gA; i++) fldA[i] = rand();
    for (let i = 0; i < gB * gB; i++) fldB[i] = rand();
    const sampleQuintic = (fld, g, x, y) => {
      const gx = (x * g) / tileSz;
      const gy = (y * g) / tileSz;
      const x0 = Math.floor(gx) % g;
      const y0 = Math.floor(gy) % g;
      const x1 = (x0 + 1) % g;
      const y1 = (y0 + 1) % g;
      let fx = gx - Math.floor(gx);
      let fy = gy - Math.floor(gy);
      fx = fx * fx * fx * (fx * (fx * 6 - 15) + 10);
      fy = fy * fy * fy * (fy * (fy * 6 - 15) + 10);
      const n00 = fld[y0 * g + x0], n10 = fld[y0 * g + x1];
      const n01 = fld[y1 * g + x0], n11 = fld[y1 * g + x1];
      return (n00 * (1 - fx) + n10 * fx) * (1 - fy) + (n01 * (1 - fx) + n11 * fx) * fy;
    };
    slopeGain = 1.75;
    for (let y = 0; y < tileSz; y++) {
      for (let x = 0; x < tileSz; x++) {
        const pA = sampleQuintic(fldA, gA, x, y);
        const pB = sampleQuintic(fldB, gB, x, y);
        const raw = pA * 0.78 + pB * 0.22;
        const dome = raw + 0.10 * Math.sin(raw * Math.PI);
        heightField[y * tileSz + x] = dome;
        const delta = Math.round((raw - 0.5) * 8);
        const i = (y * tileSz + x) * 4;
        gd[i]     = Math.max(0, Math.min(255, 183 + delta));
        gd[i + 1] = Math.max(0, Math.min(255, 147 + Math.round(delta * 0.85)));
        gd[i + 2] = Math.max(0, Math.min(255,  93 + Math.round(delta * 0.65)));
        gd[i + 3] = 16;
      }
    }
  } else if (preset.textureKind === 'brushed_steel') {
    const rowBias = new Float32Array(tileSz);
    for (let y = 0; y < tileSz; y++) rowBias[y] = (rand() - 0.5) * 22;
    slopeGain = 1.8;
    for (let y = 0; y < tileSz; y++) {
      let streak = rowBias[y];
      for (let x = 0; x < tileSz; x++) {
        streak = streak * 0.92 + (rand() - 0.5) * 10;
        heightField[y * tileSz + x] = 0.5 + streak * 0.025;
        const i = (y * tileSz + x) * 4;
        const v = Math.max(0, Math.min(255, Math.round(128 + streak)));
        gd[i] = gd[i + 1] = gd[i + 2] = v;
        gd[i + 3] = 30;
      }
    }
  } else {
    const amp = preset.textureKind === 'matte_fine' ? 14 : 7;
    slopeGain = preset.textureKind === 'matte_fine' ? 1.4 : 0.8;
    for (let y = 0; y < tileSz; y++) {
      for (let x = 0; x < tileSz; x++) {
        const n = (rand() - 0.5) * amp;
        heightField[y * tileSz + x] = 0.5 + n * 0.015;
        const i = (y * tileSz + x) * 4;
        const v = Math.max(0, Math.min(255, Math.round(128 + n)));
        gd[i] = gd[i + 1] = gd[i + 2] = v;
        gd[i + 3] = 18;
      }
    }
  }

  const mask = tileSz - 1;
  for (let y = 0; y < tileSz; y++) {
    const ym = ((y - 1) & mask) * tileSz;
    const y0 = y * tileSz;
    const yp = ((y + 1) & mask) * tileSz;
    for (let x = 0; x < tileSz; x++) {
      const xm = (x - 1) & mask;
      const xp = (x + 1) & mask;
      const dx = (
        (heightField[ym + xp] + 2 * heightField[y0 + xp] + heightField[yp + xp]) -
        (heightField[ym + xm] + 2 * heightField[y0 + xm] + heightField[yp + xm])
      ) * 0.25;
      const dy = (
        (heightField[yp + xm] + 2 * heightField[yp + x] + heightField[yp + xp]) -
        (heightField[ym + xm] + 2 * heightField[ym + x] + heightField[ym + xp])
      ) * 0.25;
      let nx = -dx * slopeGain;
      let ny =  dy * slopeGain;
      let nz = 1.0;
      const invLen = 1.0 / Math.hypot(nx, ny, nz);
      nx *= invLen;
      ny *= invLen;
      nz *= invLen;
      const i = (y0 + x) * 4;
      nd[i]     = Math.round((nx * 0.5 + 0.5) * 255);
      nd[i + 1] = Math.round((ny * 0.5 + 0.5) * 255);
      nd[i + 2] = Math.round((nz * 0.5 + 0.5) * 255);
      nd[i + 3] = 255;
    }
  }

  gctx.putImageData(gImg, 0, 0);
  gnctx.putImageData(nImg, 0, 0);
  const out = { grainCol, grainNorm };
  _grainTileCache.set(key, out);
  return out;
}

function getPlateTextures(bedType, profile, m) {
  const key = normalizeBedType(bedType);
  const cacheKey = `${key}|${profile}|${Math.round(m.bedW)}x${Math.round(m.bedH)}`;
  const cached = _texCache.get(cacheKey);
  if (cached) {
    // Re-insert at tail to preserve LRU order
    _texCache.delete(cacheKey);
    _texCache.set(cacheKey, cached);
    return cached;
  }

  const preset = PLATE_PRESETS[key];
  const size = 2048;
  const colCanvas = document.createElement('canvas');
  colCanvas.width = size;
  colCanvas.height = size;
  const ctx = colCanvas.getContext('2d');

  const normCanvas = document.createElement('canvas');
  normCanvas.width = size;
  normCanvas.height = size;
  const nctx = normCanvas.getContext('2d');

  const worldToPxX = (wx) => ((wx - m.uvX0) / (m.uvX1 - m.uvX0)) * size;
  const worldToPxY = (wz) => ((wz - m.uvZ0) / (m.uvZ1 - m.uvZ0)) * size;
  const pxPerMmX = size / (m.uvX1 - m.uvX0);
  const pxPerMmY = size / (m.uvZ1 - m.uvZ0);
  const pxPerMm = Math.min(pxPerMmX, pxPerMmY);

  // 1. Base coat with gentle studio gradient
  const grad = ctx.createRadialGradient(
    size * 0.46, size * 0.42, size * 0.05,
    size * 0.50, size * 0.50, size * 0.76
  );
  grad.addColorStop(0, preset.baseColor);
  grad.addColorStop(1, preset.edgeTint);
  ctx.fillStyle = grad;
  ctx.fillRect(0, 0, size, size);

  nctx.fillStyle = 'rgb(128, 128, 255)';
  nctx.fillRect(0, 0, size, size);

  // 2. High-frequency physical micro-texture (cached 512x512 seamless tile repeated onto 2048x2048)
  const { grainCol, grainNorm } = getGrainTiles(key, preset);
  const colPat = ctx.createPattern(grainCol, 'repeat');
  if (colPat) {
    ctx.fillStyle = colPat;
    ctx.fillRect(0, 0, size, size);
  }
  const normPat = nctx.createPattern(grainNorm, 'repeat');
  if (normPat) {
    nctx.fillStyle = normPat;
    nctx.fillRect(0, 0, size, size);
  }

  // 3. Ultra-subtle coordinate grid & optional accent perimeter (clean surface, no center logo)
  const px0 = worldToPxX(-m.halfW);
  const px1 = worldToPxX(m.halfW);
  const pz0 = worldToPxY(-m.halfH);
  const pz1 = worldToPxY(m.halfH);
  const pW = px1 - px0;
  const pH = pz1 - pz0;
  const gridDivsX = Math.max(8, Math.round(m.bedW / 16));
  const gridDivsY = Math.max(8, Math.round(m.bedH / 16));

  ctx.save();
  for (let i = 1; i < gridDivsX; i++) {
    const isMajor = (i % 4 === 0);
    const gx = px0 + (pW * i) / gridDivsX;
    ctx.strokeStyle = isMajor ? preset.majorGridColor : preset.gridColor;
    ctx.lineWidth = isMajor ? 1.8 : 1.1;
    ctx.beginPath();
    ctx.moveTo(gx, pz0); ctx.lineTo(gx, pz1);
    ctx.stroke();
  }
  for (let i = 1; i < gridDivsY; i++) {
    const isMajor = (i % 4 === 0);
    const gz = pz0 + (pH * i) / gridDivsY;
    ctx.strokeStyle = isMajor ? preset.majorGridColor : preset.gridColor;
    ctx.lineWidth = isMajor ? 1.8 : 1.1;
    ctx.beginPath();
    ctx.moveTo(px0, gz); ctx.lineTo(px1, gz);
    ctx.stroke();
  }

  if (preset.borderColor) {
    ctx.strokeStyle = preset.borderColor;
    ctx.lineWidth = preset.accentBorder ? 6.0 : 2.6;
    ctx.beginPath();
    ctx.roundRect(px0, pz0, pW, pH, 16);
    ctx.stroke();
  }

  // 4. Left-edge vertical silkscreen title calibrated to the physical plate lettering span
  const titleScale = profile === 'a1_mini' ? 0.78 : (profile === 'h_series' ? 1.12 : 1.0);
  const titleYStart = profile === 'h_series' ? -m.halfH * 0.42 : (-m.halfH + 14.0 * titleScale);
  ctx.save();
  ctx.translate(worldToPxX(-m.halfW + 7.2 * titleScale), worldToPxY(titleYStart));
  ctx.rotate(Math.PI / 2);
  ctx.fillStyle = preset.inkColor;
  ctx.font = `700 ${Math.round(5.4 * titleScale * pxPerMm)}px "Eurostile", "Microgramma", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif`;
  const curTextW = Math.max(1, ctx.measureText(preset.label).width);
  const refTextW = preset.refLabel ? ctx.measureText(preset.refLabel).width : curTextW;
  const spanRatio = Math.max(0.95, Math.min(1.16, refTextW / curTextW));
  ctx.scale(1.10 * spanRatio, 0.90);
  ctx.textBaseline = 'middle';
  ctx.textAlign = 'left';
  ctx.fillText(preset.label, 0, 0);
  ctx.restore();

  // 5. Front lip silkscreen strip (tailored to each plate silhouette!)
  const lipY0 = worldToPxY(m.hz + 1.8);
  const lipY1 = worldToPxY(m.hz + m.frontLipD - 1.8);
  const lipH = Math.max(20, lipY1 - lipY0);
  const lipMidY = (lipY0 + lipY1) * 0.5;

  if (profile === 'h_series') {
    // H2D / H2S / H2C / H3C (matched to hi-res H2D reference):
    // Left front ear: [cutout pair] [bar: 3-layer mark + PLA/ABS/PETG] [glue icon]
    // Right front ear: [bar: ↑ □ ↑ + waves/triangle + HOT SURFACE] [cutout pair]
    const lBarX0 = worldToPxX(-m.hx + 46.5);
    const lBarX1 = worldToPxX(-m.hx * 0.31 - 15.5);
    if (lBarX1 > lBarX0 + 40) {
      ctx.fillStyle = preset.lipBarBg;
      ctx.beginPath();
      ctx.roundRect(lBarX0, lipY0, lBarX1 - lBarX0, lipH, 5);
      ctx.fill();
      drawMiniLayerStackMark(ctx, lBarX0 + 2.4 * pxPerMm, lipY0 + lipH * 0.14, 4.6 * pxPerMm, lipH * 0.72, preset.lipBarInk);
      ctx.save();
      ctx.translate(lBarX0 + 8.6 * pxPerMm, lipMidY + 0.5);
      ctx.scale(1.06, 0.92);
      ctx.fillStyle = preset.lipBarInk;
      ctx.font = `700 ${Math.round(3.8 * pxPerMm)}px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif`;
      ctx.textBaseline = 'middle';
      ctx.textAlign = 'left';
      ctx.fillText(preset.matsLabel, 0, 0);
      ctx.restore();
    }
    const glueSz = lipH * 0.94;
    drawGluePrepIcon(ctx, worldToPxX(-m.hx * 0.31 - 12.5), lipMidY - glueSz * 0.5, glueSz, preset.inkColor, preset.lipBarInk, preset.noGlue);

    // Right front ear: unified chamfered info bar containing [↑ □ ↑] + [heat icon + HOT SURFACE]
    const rBarX0 = worldToPxX(m.hx * 0.31 + 8.5);
    const rBarX1 = worldToPxX(m.hx - 46.5);
    if (rBarX1 > rBarX0 + 40) {
      ctx.fillStyle = preset.lipBarBg;
      ctx.beginPath();
      ctx.roundRect(rBarX0, lipY0, rBarX1 - rBarX0, lipH, 5);
      ctx.fill();

      const alignH = lipH * 0.72;
      const a0 = rBarX0 + 5.0 * pxPerMm;
      drawUpArrowIcon(ctx, a0, lipMidY, alignH, preset.lipBarInk);
      drawMiniPlateOrientationIcon(ctx, a0 + 6.2 * pxPerMm, lipMidY, alignH, preset.lipBarInk);
      drawUpArrowIcon(ctx, a0 + 12.4 * pxPerMm, lipMidY, alignH, preset.lipBarInk);

      const hotTextX = rBarX1 - 24.0 * pxPerMm;
      const heatIconCx = hotTextX - 5.2 * pxPerMm;
      if (preset.heatIcon === 'waves') {
        drawHeatWavesIcon(ctx, heatIconCx, lipMidY, lipH * 0.74, preset.lipBarInk);
      } else {
        drawHotTriangleIcon(ctx, heatIconCx, lipMidY, lipH * 0.74, preset.lipBarInk);
      }
      ctx.save();
      ctx.fillStyle = preset.lipBarInk;
      const hotFontPx = Math.round(2.55 * pxPerMm);
      ctx.font = `700 ${hotFontPx}px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif`;
      ctx.textBaseline = 'middle';
      ctx.textAlign = 'left';
      ctx.fillText('HOT', hotTextX, lipMidY - lipH * 0.19);
      ctx.fillText('SURFACE', hotTextX, lipMidY + lipH * 0.21);
      ctx.restore();
    }
  } else {
    // A1 mini, P1/X1/A1 (p_series), and P2S: single front-right stepped handle lip
    const s = m.bedW / 256.0;
    const stepFrac = profile === 'p2s' ? -0.52 : (profile === 'a1_mini' ? -0.40 : -0.434);
    const lipStartX = m.hx * stepFrac + (profile === 'a1_mini' ? 9.5 : 12.0);
    const cutW = profile === 'a1_mini' ? 20.0 : 29.0;
    const cutX0 = m.hx - (profile === 'a1_mini' ? 6.5 : 10.0) - cutW;

    const markX = worldToPxX(lipStartX);
    drawMiniLayerStackMark(ctx, markX, lipY0 + lipH * 0.06, 5.2 * s * pxPerMm, lipH * 0.88, preset.inkColor);

    const glueX = worldToPxX(lipStartX + 7.4 * s);
    const glueSz = lipH * 0.94;
    drawGluePrepIcon(ctx, glueX, lipMidY - glueSz * 0.5, glueSz, preset.inkColor, preset.lipBarInk, preset.noGlue);

    const alignStartMm = cutX0 - 17.0 * s;
    const barX0 = worldToPxX(lipStartX + 16.0 * s);
    const barX1 = worldToPxX(alignStartMm - 4.5 * s);
    const barW = Math.max(30, barX1 - barX0);

    if (profile === 'p2s') {
      // P2S crisp silkscreen perimeter accent around the front lip strip
      ctx.strokeStyle = preset.inkColor;
      ctx.lineWidth = 2.2;
      ctx.beginPath();
      ctx.roundRect(barX0 - 4, lipY0 - 2, (worldToPxX(cutX0 - 1.5) - barX0) + 6, lipH + 4, 7);
      ctx.stroke();
    }

    ctx.fillStyle = preset.lipBarBg;
    ctx.beginPath();
    ctx.roundRect(barX0, lipY0, barW, lipH, 6);
    ctx.fill();

    ctx.save();
    ctx.translate(barX0 + 3.0 * s * pxPerMm, lipMidY + 0.5);
    ctx.scale(1.06, 0.92);
    ctx.fillStyle = preset.lipBarInk;
    ctx.font = `700 ${Math.round(3.5 * s * pxPerMm)}px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif`;
    ctx.textBaseline = 'middle';
    ctx.textAlign = 'left';
    ctx.fillText(preset.matsLabel, 0, 0);
    ctx.restore();

    if (profile !== 'a1_mini') {
      const hotTextX = barX1 - 21.5 * s * pxPerMm;
      const heatIconCx = hotTextX - 4.2 * s * pxPerMm;
      if (preset.heatIcon === 'waves') {
        drawHeatWavesIcon(ctx, heatIconCx, lipMidY, lipH * 0.78, preset.lipBarInk);
      } else {
        drawHotTriangleIcon(ctx, heatIconCx, lipMidY, lipH * 0.78, preset.lipBarInk);
      }
      ctx.save();
      ctx.fillStyle = preset.lipBarInk;
      const hotFontPx = Math.round(2.35 * s * pxPerMm);
      ctx.font = `700 ${hotFontPx}px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif`;
      ctx.textBaseline = 'middle';
      ctx.textAlign = 'left';
      ctx.fillText('HOT', hotTextX, lipMidY - lipH * 0.19);
      ctx.fillText('SURFACE', hotTextX, lipMidY + lipH * 0.21);
      ctx.restore();
    }

    const alignH = lipH * 0.86;
    drawUpArrowIcon(ctx, worldToPxX(alignStartMm + 1.5 * s), lipMidY, alignH, preset.inkColor);
    drawMiniPlateOrientationIcon(ctx, worldToPxX(alignStartMm + 7.2 * s), lipMidY, alignH, preset.inkColor);
    drawUpArrowIcon(ctx, worldToPxX(alignStartMm + 12.8 * s), lipMidY, alignH, preset.inkColor);
  }

  ctx.restore();

  const map = new THREE.CanvasTexture(colCanvas);
  map.colorSpace = THREE.SRGBColorSpace;
  map.anisotropy = 8;
  map.wrapS = THREE.ClampToEdgeWrapping;
  map.wrapT = THREE.ClampToEdgeWrapping;
  map.needsUpdate = true;

  const normalMap = new THREE.CanvasTexture(normCanvas);
  normalMap.colorSpace = THREE.NoColorSpace;
  normalMap.anisotropy = 8;
  normalMap.wrapS = THREE.ClampToEdgeWrapping;
  normalMap.wrapT = THREE.ClampToEdgeWrapping;
  normalMap.needsUpdate = true;

  const entry = { key: cacheKey, map, normalMap, refs: 0 };
  _texCache.set(cacheKey, entry);
  _evictPlateTexCache(cacheKey);
  return entry;
}

function buildPlateGeometries(profile, m) {
  const shape = buildBambuPlateShape(profile, m);

  const topGeo = new THREE.ShapeGeometry(shape, 14);
  topGeo.rotateX(-Math.PI / 2);
  const posAttr = topGeo.attributes.position;
  const uvs = new Float32Array(posAttr.count * 2);
  for (let i = 0; i < posAttr.count; i++) {
    const wx = posAttr.getX(i);
    const wz = posAttr.getZ(i);
    uvs[i * 2] = (wx - m.uvX0) / (m.uvX1 - m.uvX0);
    uvs[i * 2 + 1] = 1.0 - (wz - m.uvZ0) / (m.uvZ1 - m.uvZ0);
  }
  topGeo.setAttribute('uv', new THREE.BufferAttribute(uvs, 2));

  const bodyGeo = new THREE.ExtrudeGeometry(shape, {
    depth: PLATE_THICK,
    bevelEnabled: true,
    bevelThickness: 0.08,
    bevelSize: 0.08,
    bevelSegments: 2,
    curveSegments: 14,
  });
  bodyGeo.rotateX(-Math.PI / 2);
  bodyGeo.translate(0, -PLATE_THICK, 0);

  const pts2d = shape.getSpacedPoints(160);
  const ghostVerts = new Float32Array((pts2d.length + 1) * 3);
  for (let i = 0; i <= pts2d.length; i++) {
    const pt = pts2d[i % pts2d.length];
    ghostVerts[i * 3] = pt.x;
    ghostVerts[i * 3 + 1] = PLATE_TOP_Y;
    ghostVerts[i * 3 + 2] = -pt.y;
  }
  const ghostGeo = new THREE.BufferGeometry();
  ghostGeo.setAttribute('position', new THREE.BufferAttribute(ghostVerts, 3));

  const hw = m.halfW;
  const hh = m.halfH;
  const innerVerts = new Float32Array([
    -hw, PLATE_TOP_Y, -hh,  hw, PLATE_TOP_Y, -hh,
     hw, PLATE_TOP_Y, -hh,  hw, PLATE_TOP_Y,  hh,
     hw, PLATE_TOP_Y,  hh, -hw, PLATE_TOP_Y,  hh,
    -hw, PLATE_TOP_Y,  hh, -hw, PLATE_TOP_Y, -hh,
  ]);
  const innerGeo = new THREE.BufferGeometry();
  innerGeo.setAttribute('position', new THREE.BufferAttribute(innerVerts, 3));

  return { topGeo, bodyGeo, ghostGeo, innerGeo };
}

export function createBambuBuildPlate(initialBedType = 'Textured PEI Plate', initialBedMm = [256, 256], initialPlateFamily = 'p_series') {
  const group = new THREE.Group();
  group.name = 'BambuBuildPlate';

  let currentBedType = normalizeBedType(initialBedType);
  let currentBedMm = [Math.max(60, Number(initialBedMm?.[0]) || 256), Math.max(60, Number(initialBedMm?.[1]) || 256)];
  let currentProfile = normalizePlateProfile(initialPlateFamily, currentBedMm);
  let currentMetrics = getProfileMetrics(currentProfile, currentBedMm[0], currentBedMm[1]);
  let geos = buildPlateGeometries(currentProfile, currentMetrics);

  const topMat = new THREE.MeshStandardMaterial({
    color: 0xffffff,
    roughness: 0.34,
    metalness: 0.42,
    normalScale: new THREE.Vector2(0.52, 0.52),
    envMapIntensity: 0.55,
    side: THREE.FrontSide,
    transparent: true,
    opacity: 1.0,
    depthWrite: true,
    polygonOffset: true,
    polygonOffsetFactor: 1,
    polygonOffsetUnits: 1,
  });
  const topMesh = new THREE.Mesh(geos.topGeo, topMat);
  topMesh.position.y = PLATE_TOP_Y;
  topMesh.receiveShadow = true;
  topMesh.castShadow = false;
  topMesh.renderOrder = -1;

  const underMat = new THREE.MeshStandardMaterial({
    color: 0x5c523e,
    roughness: 0.62,
    metalness: 0.48,
    side: THREE.FrontSide,
    transparent: true,
    opacity: 1.0,
    depthWrite: true,
    polygonOffset: true,
    polygonOffsetFactor: 3,
    polygonOffsetUnits: 3,
  });
  const rimMat = new THREE.MeshStandardMaterial({
    color: 0xb6a174,
    roughness: 0.32,
    metalness: 0.76,
    side: THREE.FrontSide,
    transparent: true,
    opacity: 1.0,
    depthWrite: true,
    polygonOffset: true,
    polygonOffsetFactor: 3,
    polygonOffsetUnits: 3,
  });
  const bodyMesh = new THREE.Mesh(geos.bodyGeo, [underMat, rimMat]);
  bodyMesh.position.y = PLATE_TOP_Y - 0.18;
  bodyMesh.receiveShadow = false;
  bodyMesh.castShadow = false;
  bodyMesh.renderOrder = -2;

  const ghostMat = new THREE.LineBasicMaterial({
    color: 0xd9be82,
    transparent: true,
    opacity: 0.0,
    depthWrite: false,
  });
  const ghostOutline = new THREE.Line(geos.ghostGeo, ghostMat);
  ghostOutline.visible = false;
  ghostOutline.renderOrder = 5;

  const innerMat = new THREE.LineBasicMaterial({
    color: 0x8ea0ba,
    transparent: true,
    opacity: 0.0,
    depthWrite: false,
  });
  const innerOutline = new THREE.LineSegments(geos.innerGeo, innerMat);
  innerOutline.visible = false;
  innerOutline.renderOrder = 5;

  group.add(bodyMesh, topMesh, ghostOutline, innerOutline);

  let appliedKey = '';
  let boundTexEntry = null;
  let lastSolidOp = 1.0;

  function applyMaterialForCurrent() {
    const key = currentBedType;
    const preset = PLATE_PRESETS[key];
    const tex = getPlateTextures(key, currentProfile, currentMetrics);
    if (tex !== boundTexEntry) {
      tex.refs = (tex.refs || 0) + 1;
      const prevTex = boundTexEntry;
      boundTexEntry = tex;
      topMat.map = tex.map;
      topMat.normalMap = tex.normalMap;
      if (prevTex) {
        prevTex.refs = Math.max(0, (prevTex.refs || 1) - 1);
        if (prevTex.refs === 0 && !_texCache.has(prevTex.key)) {
          try { prevTex.map?.dispose(); } catch (_) {}
          try { prevTex.normalMap?.dispose(); } catch (_) {}
        } else {
          _evictPlateTexCache(tex.key);
        }
      }
    } else {
      topMat.map = tex.map;
      topMat.normalMap = tex.normalMap;
    }
    topMat.normalScale.set(preset.normalScale ?? 0.35, preset.normalScale ?? 0.35);
    topMat.roughness = preset.roughness;
    topMat.metalness = preset.metalness;
    topMat.envMapIntensity = preset.envMapIntensity ?? 0.35;
    topMat.needsUpdate = true;
    rimMat.color.setHex(preset.rimColor);
    underMat.color.setHex(preset.underColor);
    ghostMat.color.setHex(preset.ghostColor);
    appliedKey = `${key}|${currentProfile}|${Math.round(currentBedMm[0])}x${Math.round(currentBedMm[1])}`;
  }

  function setBedSize(bedMm, plateFamily = null) {
    const bw = Math.max(60, Number(bedMm?.[0]) || currentBedMm[0] || 256.0);
    const bh = Math.max(60, Number(bedMm?.[1]) || currentBedMm[1] || 256.0);
    const nextProfile = normalizePlateProfile(plateFamily, [bw, bh]);
    const sizeChanged = Math.abs(bw - currentBedMm[0]) > 0.01 || Math.abs(bh - currentBedMm[1]) > 0.01;
    const profChanged = nextProfile !== currentProfile;
    if (!sizeChanged && !profChanged) {
      return { bedW: bw, bedH: bh, profile: currentProfile };
    }
    currentBedMm = [bw, bh];
    currentProfile = nextProfile;
    currentMetrics = getProfileMetrics(currentProfile, bw, bh);
    const nextGeos = buildPlateGeometries(currentProfile, currentMetrics);
    topMesh.geometry = nextGeos.topGeo;
    bodyMesh.geometry = nextGeos.bodyGeo;
    ghostOutline.geometry = nextGeos.ghostGeo;
    innerOutline.geometry = nextGeos.innerGeo;
    geos.topGeo.dispose();
    geos.bodyGeo.dispose();
    geos.ghostGeo.dispose();
    geos.innerGeo.dispose();
    geos = nextGeos;
    applyMaterialForCurrent();
    return { bedW: bw, bedH: bh, profile: currentProfile };
  }

  function setBedType(bedType) {
    const key = normalizeBedType(bedType);
    const fullKey = `${key}|${currentProfile}|${Math.round(currentBedMm[0])}x${Math.round(currentBedMm[1])}`;
    if (key === currentBedType && appliedKey === fullKey) return;
    currentBedType = key;
    applyMaterialForCurrent();
  }

  function updateForCamera(camY, backdropName = 'studio') {
    // Pure opacity + depthWrite update (zero `needsUpdate` -> zero shader recompile lag!)
    const belowT = THREE.MathUtils.smoothstep(-camY, -3, 12);
    const solidOp = 1.0 - belowT;
    const isSolid = solidOp > 0.995;
    const isHidden = solidOp < 0.01;

    topMesh.visible = !isHidden;
    bodyMesh.visible = !isHidden;

    if (!isHidden) {
      topMat.depthWrite = isSolid;
      rimMat.depthWrite = isSolid;
      underMat.depthWrite = isSolid;
      topMat.opacity = solidOp;
      rimMat.opacity = solidOp;
      underMat.opacity = solidOp;
    }

    const ghostOp = belowT * (backdropName === 'light' ? 0.42 : 0.34);
    ghostOutline.visible = ghostOp > 0.01;
    innerOutline.visible = ghostOp > 0.01;
    ghostMat.opacity = ghostOp;
    innerMat.opacity = ghostOp * 0.55;
    innerMat.color.setHex(backdropName === 'light' ? 0x4a5568 : 0x8ea0ba);

    lastSolidOp = solidOp;
    return { belowT, solidOp };
  }

  function setEnvMap(envMap) {
    topMat.envMap = envMap || null;
    rimMat.envMap = envMap || null;
    topMat.needsUpdate = true;
    rimMat.needsUpdate = true;
  }

  function setBackdrop(backdropName) {
    innerMat.color.setHex(backdropName === 'light' ? 0x4a5568 : 0x8ea0ba);
  }

  function dispose() {
    if (boundTexEntry) {
      boundTexEntry.refs = Math.max(0, (boundTexEntry.refs || 1) - 1);
      const prevTex = boundTexEntry;
      boundTexEntry = null;
      topMat.map = null;
      topMat.normalMap = null;
      if (prevTex.refs === 0 && !_texCache.has(prevTex.key)) {
        try { prevTex.map?.dispose(); } catch (_) {}
        try { prevTex.normalMap?.dispose(); } catch (_) {}
      } else {
        _evictPlateTexCache();
      }
    }
    geos.topGeo.dispose();
    geos.bodyGeo.dispose();
    geos.ghostGeo.dispose();
    geos.innerGeo.dispose();
    topMat.dispose();
    underMat.dispose();
    rimMat.dispose();
    ghostMat.dispose();
    innerMat.dispose();
  }

  applyMaterialForCurrent();

  return {
    group,
    topMesh,
    setBedType,
    setBedSize,
    getBedSize: () => [...currentBedMm],
    getProfile: () => currentProfile,
    getBedType: () => currentBedType,
    getSolidOpacity: () => lastSolidOp,
    updateForCamera,
    setEnvMap,
    setBackdrop,
    dispose,
  };
}
