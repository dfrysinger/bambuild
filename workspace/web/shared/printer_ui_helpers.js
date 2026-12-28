// Pure, DOM-free printer UI helpers (thermal presets, multi-AMS unit grouping,
// canonical AMS slot matching, printer silhouette assets, Z-height scale guard,
// and multi-toolhead replay labels).

export const AMS_SLOT_LABEL_RE = /^(?:[A-D]\d+|R\d+|HT\d+|EXT)\b/i;

const PRINTER_MODEL_ASSETS = {
  A1_MINI: '/assets/printer-a1-mini.svg',
  A1MINI: '/assets/printer-a1-mini.svg',
  A1: '/assets/printer-a1.svg',
  A2L: '/assets/printer-a1.svg',
  P1P: '/assets/printer-p1s.svg',
  P1S: '/assets/printer-p1s.svg',
  P2S: '/assets/printer-p1s.svg',
  P3C: '/assets/printer-p3c.svg',
  X1: '/assets/printer-x1c.svg',
  X1C: '/assets/printer-x1c.svg',
  X1_CARBON: '/assets/printer-x1c.svg',
  X1CARBON: '/assets/printer-x1c.svg',
  X1E: '/assets/printer-x1c.svg',
  X2D: '/assets/printer-x1c.svg',
  H2S: '/assets/printer-h2d.svg',
  H2D: '/assets/printer-h2d.svg',
  H2D_PRO: '/assets/printer-h2d.svg',
  H2DPRO: '/assets/printer-h2d.svg',
  H2C: '/assets/printer-h2d.svg',
  H3C: '/assets/printer-h3c.svg',
};

export function printerAssetForModel(model) {
  if (!model) return '/assets/printer-p1s.svg';
  let s = String(model).trim().toUpperCase();
  s = s.replace(/^BAMBU\s+LABS?\s+/, '');
  s = s.replace(/\s+\d+(?:\.\d+)?\s*(?:MM\s+)?NOZZLE.*$/, '');
  s = s.replace(/[^A-Z0-9]+/g, '_').replace(/^_+|_+$/g, '');
  if (!s) return '/assets/printer-p1s.svg';
  return PRINTER_MODEL_ASSETS[s] || PRINTER_MODEL_ASSETS[s.replace(/_/g, '')] || '/assets/printer-p1s.svg';
}

export function checkScaleZLimit(zMm, maxZMm) {
  const z = Number(zMm);
  const maxZ = Number(maxZMm);
  const validMax = Number.isFinite(maxZ) && maxZ > 0 ? maxZ : null;
  if (!validMax || !Number.isFinite(z) || z <= 0) {
    return { exceeds: false, maxZMm: validMax, overByMm: 0, fitFactor: 1 };
  }
  const over = z - validMax;
  if (over <= 1e-6) {
    return { exceeds: false, maxZMm: validMax, overByMm: 0, fitFactor: 1 };
  }
  return {
    exceeds: true,
    maxZMm: validMax,
    overByMm: Math.round(over * 100) / 100,
    fitFactor: Math.max(0.01, validMax / z),
  };
}

export function isAmsSlotLabel(raw) {
  return AMS_SLOT_LABEL_RE.test(String(raw || '').trim());
}

export function bedPreheatPresets(maxBedTempC = 100) {
  const cap = Math.max(40, Math.round(Number(maxBedTempC) || 100));
  let base;
  if (cap <= 80) base = [60, 70, 80];
  else if (cap <= 100) base = [80, 90, 100];
  else if (cap <= 110) base = [80, 95, 105, 110];
  else base = [80, 100, 110, 120];
  const out = [...new Set(base.filter((t) => t <= cap))];
  return out.length ? out : [cap];
}

export function dashboardTempPresets(which, capabilities = null) {
  const caps = capabilities || {};
  if (which === 'nozzle' || which === 'nozzle_right') {
    const maxNoz = Math.max(180, Math.round(Number(caps.max_nozzle_temp_c) || 300));
    let base;
    if (maxNoz >= 350) base = [0, 140, 200, 220, 250, 300, 350];
    else if (maxNoz >= 320) base = [0, 140, 200, 220, 250, 280, maxNoz];
    else base = [0, 140, 200, 220, 250, 280];
    return [...new Set(base.filter((t) => t === 0 || t <= maxNoz))];
  }
  if (which === 'bed') {
    const maxBed = Math.max(40, Math.round(Number(caps.max_bed_temp_c) || 100));
    let base;
    if (maxBed <= 80) base = [0, 50, 60, 70, 80];
    else if (maxBed <= 100) base = [0, 55, 65, 80, 100];
    else if (maxBed <= 110) base = [0, 55, 65, 80, 100, 110];
    else base = [0, 55, 65, 80, 100, 120];
    return [...new Set(base.filter((t) => t === 0 || t <= maxBed))];
  }
  if (which === 'chamber') {
    const maxChm = Math.round(Number(caps.chamber_temp_max_c || caps.max_chamber_temp_c || 0));
    if (!caps.chamber_heater || maxChm <= 0) return [0];
    const base = [0, 45, 55, 60, 65];
    if (maxChm >= 35 && !base.includes(maxChm)) base.push(maxChm);
    return [...new Set(base.filter((t) => t === 0 || t <= maxChm))].sort((a, b) => a - b);
  }
  return [0];
}

export function amsUnitForTray(tray, { hasRackSlots = false } = {}) {
  const slot = String(tray?.slot || '').trim().toUpperCase();
  const amsType = String(tray?.ams_type || '').toLowerCase();
  const uid = tray?.unit_id != null && tray.unit_id !== '' ? Number(tray.unit_id) : null;
  if (slot === 'EXT') return { key: 'EXT', label: 'External Spool', order: 90 };
  if (slot.startsWith('HT') || amsType === 'ams_ht' || (uid != null && uid >= 128)) {
    return { key: 'HT', label: 'AMS HT', order: 60 };
  }
  if (slot.startsWith('R') || amsType === 'ams_3p' || amsType === 'ams_3h' || uid === 32 || uid === 33) {
    const lbl = (amsType === 'ams_3h' || uid === 32)
      ? 'AMS 3H Rack'
      : ((amsType === 'ams_3p' || uid === 33) ? 'AMS 3P Rack' : 'AMS Rack');
    return { key: 'RACK', label: lbl, order: 50 };
  }
  const m = slot.match(/^([A-D])(\d+)$/);
  if (m) {
    const letter = m[1];
    const idx = Number(m[2]);
    if (letter === 'A' && (idx > 4 || hasRackSlots)) {
      return { key: 'RACK', label: 'AMS Rack', order: 50 };
    }
    return { key: `AMS_${letter}`, label: `AMS ${letter}`, order: letter.charCodeAt(0) - 65 };
  }
  return { key: 'AMS_OTHER', label: 'AMS', order: 70 };
}

export function groupAmsTraysByUnit(trays) {
  const list = Array.isArray(trays) ? trays : [];
  const hasRackSlots = list.some((t) => {
    const s = String(t?.slot || '').trim().toUpperCase();
    const amsType = String(t?.ams_type || '').toLowerCase();
    const uid = t?.unit_id != null ? Number(t.unit_id) : null;
    if (amsType === 'ams_3p' || amsType === 'ams_3h' || uid === 32 || uid === 33) return true;
    const m = s.match(/^A(\d+)$/);
    return Boolean(m && Number(m[1]) > 4);
  });
  const byKey = new Map();
  for (const tr of list) {
    const u = amsUnitForTray(tr, { hasRackSlots });
    if (!byKey.has(u.key)) byKey.set(u.key, { ...u, trays: [] });
    byKey.get(u.key).trays.push(tr);
  }
  return [...byKey.values()].sort((a, b) => a.order - b.order);
}

export function shouldGroupAmsTrays(trays) {
  const list = Array.isArray(trays) ? trays : [];
  if (list.length > 5) return true;
  const groups = groupAmsTraysByUnit(list);
  const nonExtUnits = groups.filter((g) => g.key !== 'EXT');
  return nonExtUnits.length > 1;
}

export function formatActiveToolheadLabel(sample, nozzleCount = null) {
  if (!sample || sample.an == null) return null;
  const an = Number(sample.an);
  if (!Number.isFinite(an) || an < 0) return null;
  const nCount = Number(nozzleCount || 0);
  if (an > 1 || nCount > 2) return `T${Math.trunc(an)}`;
  if (sample.n2 != null || nCount === 2) return an === 1 ? 'Right' : 'Left';
  return null;
}
