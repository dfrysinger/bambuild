// Reusable Schema-Driven Slicer Setting Widgets (8 Generalized Primitives)
// Shared by Settings Inspector across Project, Plate, Object/Part, Filament & Printer scopes.

import { escHtml, safeCssColor } from './shared/utils.js';

export function evalDependsOn(field, getVal) {
  const deps = field?.depends_on;
  if (!deps || typeof deps !== 'object') return true;
  for (const [depKey, cond] of Object.entries(deps)) {
    const raw = getVal(depKey);
    const val = Array.isArray(raw) ? String(raw[0] ?? '') : String(raw ?? '');
    if (cond && typeof cond === 'object') {
      if ('ne' in cond && val === String(cond.ne)) return false;
      if ('eq' in cond && val !== String(cond.eq)) return false;
      if ('contains' in cond && !val.toLowerCase().includes(String(cond.contains).toLowerCase())) return false;
    } else if (val !== String(cond)) {
      return false;
    }
  }
  return true;
}

export function normalizeScalar(val) {
  if (Array.isArray(val)) return val.length ? String(val[0] ?? '') : '';
  return val == null ? '' : String(val);
}

function parseNumeric(raw, fallback = 0) {
  const s = normalizeScalar(raw).replace(/%$/, '').trim();
  const n = Number(s);
  return Number.isFinite(n) ? n : fallback;
}

function renderBoolWidget(field, val) {
  const on = normalizeScalar(val) === '1' || val === true || normalizeScalar(val).toLowerCase() === 'true';
  return (
    `<label class="ss-switch">`
    + `<input type="checkbox" class="ss-inp-bool" data-key="${escHtml(field.key)}" ${on ? 'checked' : ''} />`
    + `<span class="ss-switch-track"></span>`
    + `</label>`
  );
}

function renderEnumWidget(field, val) {
  const cur = normalizeScalar(val);
  const opts = Array.isArray(field.enum_options) ? field.enum_options : [];
  const allShort = opts.length >= 2 && opts.length <= 3 && opts.every((o) => String(o.label || '').length <= 13);
  if (allShort) {
    return (
      `<div class="ss-seg" data-key="${escHtml(field.key)}">`
      + opts.map((o) => {
        const active = String(o.value) === cur ? ' active' : '';
        return `<button type="button" class="ss-seg-btn${active}" data-key="${escHtml(field.key)}" data-val="${escHtml(o.value)}">${escHtml(o.label)}</button>`;
      }).join('')
      + `</div>`
    );
  }
  const hasCur = opts.some((o) => String(o.value) === cur);
  const allOpts = hasCur || !cur ? opts : [{ value: cur, label: cur }, ...opts];
  return (
    `<select class="ss-select" data-key="${escHtml(field.key)}">`
    + allOpts.map((o) => {
      const sel = String(o.value) === cur ? ' selected' : '';
      return `<option value="${escHtml(o.value)}"${sel}>${escHtml(o.label)}</option>`;
    }).join('')
    + `</select>`
  );
}

function renderNumberWidget(field, val) {
  const isInt = field.type === 'int';
  const step = field.step ?? (isInt ? 1 : 0.05);
  const minAttr = field.min != null ? ` min="${escHtml(field.min)}"` : '';
  const maxAttr = field.max != null ? ` max="${escHtml(field.max)}"` : '';
  const unit = field.unit ? `<span class="ss-unit">${escHtml(field.unit)}</span>` : '';
  const rawDisp = normalizeScalar(val).trim();
  const display = rawDisp.endsWith('%') ? rawDisp.slice(0, -1).trim() : rawDisp;
  return (
    `<div class="ss-num-wrap">`
    + `<button type="button" class="ss-step-btn" data-step-dir="-1" data-key="${escHtml(field.key)}" data-step="${escHtml(step)}" data-int="${isInt ? '1' : '0'}" aria-label="Decrease">−</button>`
    + `<input type="number" class="ss-inp-num mono" data-key="${escHtml(field.key)}" data-int="${isInt ? '1' : '0'}" value="${escHtml(display)}" step="${escHtml(step)}"${minAttr}${maxAttr} />`
    + `<button type="button" class="ss-step-btn" data-step-dir="1" data-key="${escHtml(field.key)}" data-step="${escHtml(step)}" data-int="${isInt ? '1' : '0'}" aria-label="Increase">+</button>`
    + unit
    + `</div>`
  );
}

function renderPercentWidget(field, val) {
  const num = parseNumeric(val, 0);
  const min = field.min ?? 0;
  const max = field.max ?? 100;
  const step = field.step ?? 5;
  return (
    `<div class="ss-pct-wrap">`
    + `<input type="range" class="ss-range" data-key="${escHtml(field.key)}" min="${escHtml(min)}" max="${escHtml(max)}" step="${escHtml(step)}" value="${escHtml(num)}" />`
    + `<div class="ss-pct-num">`
    + `<input type="number" class="ss-inp-pct mono" data-key="${escHtml(field.key)}" min="${escHtml(min)}" max="${escHtml(max)}" step="${escHtml(step)}" value="${escHtml(num)}" />`
    + `<span class="ss-unit">%</span>`
    + `</div>`
    + `</div>`
  );
}

function renderFloatOrPercentWidget(field, val) {
  const rawDisp = normalizeScalar(val).trim();
  const display = rawDisp.endsWith('%') ? rawDisp.slice(0, -1).trim() : rawDisp;
  const unit = field.unit ? `<span class="ss-unit">${escHtml(field.unit)}/%</span>` : '';
  return (
    `<div class="ss-fop-wrap">`
    + `<input type="text" class="ss-inp-fop mono" data-key="${escHtml(field.key)}" value="${escHtml(display)}" placeholder="mm or %" />`
    + unit
    + `</div>`
  );
}

export function preserveListShape(cur, scalarVal, field) {
  const s = String(scalarVal ?? '');
  if (Array.isArray(cur)) {
    return cur.length ? cur.map(() => s) : [s];
  }
  if (field?.is_list) {
    return [s];
  }
  return s;
}

export function updateSlotArrayValue(cur, count, idx, v) {
  const n = Math.max(1, Number(count) || 1);
  const slot = Math.max(0, Number(idx) || 0);
  const valStr = String(v ?? '');
  if (Array.isArray(cur)) {
    const next = cur.map(String);
    if (next.length > n && next.length % n === 0) {
      const stride = next.length / n;
      for (let k = 0; k < stride; k += 1) {
        next[slot * stride + k] = valStr;
      }
      return next;
    }
    while (next.length < n) next.push(next[0] ?? '0');
    next[slot] = valStr;
    return next;
  }
  const next = new Array(n).fill(normalizeScalar(cur));
  next[slot] = valStr;
  return next;
}

function renderPerFilamentArrayWidget(field, val, context) {
  const fils = Array.isArray(context?.filaments) && context.filaments.length
    ? context.filaments
    : [{ index: 0, slot_num: 1, color: '#888888', type: 'PLA', name: 'Filament 1' }];
  const arr = Array.isArray(val) ? val : [normalizeScalar(val)];
  const count = Math.max(1, fils.length);
  const stride = (arr.length > count && arr.length % count === 0) ? (arr.length / count) : 1;
  const elemIsNum = field.elem_type === 'int' || field.elem_type === 'float';
  const step = field.step ?? (field.elem_type === 'int' ? 1 : 0.05);
  const unit = field.unit ? `<span class="ss-unit">${escHtml(field.unit)}</span>` : '';

  const cells = [];
  for (let i = 0; i < count; i += 1) {
    const f = fils[i] || { slot_num: i + 1, color: '#888888', type: 'PLA', name: `Slot ${i + 1}` };
    const col = safeCssColor(f.color, '#888888');
    const slotIdx = i * stride;
    const v = arr[slotIdx] != null ? String(arr[slotIdx]) : (arr[0] != null ? String(arr[0]) : '');
    cells.push(
      `<label class="ss-ext-cell" title="${escHtml(f.name || f.type)}">`
      + `<span class="ss-ext-dot" style="background:${col}"></span>`
      + `<span class="ss-ext-idx">${f.slot_num || (i + 1)}</span>`
      + `<input type="${elemIsNum ? 'number' : 'text'}" class="ss-inp-arr mono" data-key="${escHtml(field.key)}" data-idx="${i}" data-count="${count}" data-int="${field.elem_type === 'int' ? '1' : '0'}" step="${escHtml(step)}" value="${escHtml(v)}" />`
      + `</label>`
    );
  }
  return `<div class="ss-ext-row">${cells.join('')}${unit}</div>`;
}

function renderPerExtruderArrayWidget(field, val, context) {
  const count = Math.max(1, Number(context?.nozzleCount) || 1);
  const arr = Array.isArray(val) ? val : [normalizeScalar(val)];
  const stride = (arr.length > count && arr.length % count === 0) ? (arr.length / count) : 1;
  const elemIsNum = field.elem_type === 'int' || field.elem_type === 'float';
  const step = field.step ?? (field.elem_type === 'int' ? 1 : 0.05);
  const unit = field.unit ? `<span class="ss-unit">${escHtml(field.unit)}</span>` : '';

  const cells = [];
  for (let i = 0; i < count; i += 1) {
    const slotIdx = i * stride;
    const v = arr[slotIdx] != null ? String(arr[slotIdx]) : (arr[0] != null ? String(arr[0]) : '');
    const lbl = count > 1 ? `E${i + 1}` : 'Nozzle';
    cells.push(
      `<label class="ss-ext-cell" title="Extruder ${i + 1}">`
      + `<span class="ss-ext-idx">${lbl}</span>`
      + `<input type="${elemIsNum ? 'number' : 'text'}" class="ss-inp-arr mono" data-key="${escHtml(field.key)}" data-idx="${i}" data-count="${count}" data-int="${field.elem_type === 'int' ? '1' : '0'}" step="${escHtml(step)}" value="${escHtml(v)}" />`
      + `</label>`
    );
  }
  return `<div class="ss-ext-row">${cells.join('')}${unit}</div>`;
}

function renderMatrixWidget(field, val, context) {
  const fils = Array.isArray(context?.filaments) && context.filaments.length
    ? context.filaments
    : [{ index: 0, slot_num: 1, color: '#888888', type: 'PLA' }];
  const n = fils.length;
  if (n < 2) {
    return `<span class="muted ss-matrix-empty">Multi-filament matrix activates with 2+ filaments</span>`;
  }
  const rawArr = Array.isArray(val) ? val.map((x) => parseNumeric(x, 0)) : [];
  const total = n * n;
  const vals = new Array(total).fill(0).map((_, idx) => (idx < rawArr.length ? rawArr[idx] : (Math.floor(idx / n) === (idx % n) ? 0 : 280)));

  let head = '<th>From \\ To</th>';
  for (let c = 0; c < n; c += 1) {
    const fc = safeCssColor(fils[c].color, '#888888');
    head += `<th title="${escHtml(fils[c].name || fils[c].type)}"><span class="ss-ext-dot" style="background:${fc}"></span>${c + 1}</th>`;
  }
  let rows = '';
  for (let r = 0; r < n; r += 1) {
    const fr = safeCssColor(fils[r].color, '#888888');
    let tds = `<th title="${escHtml(fils[r].name || fils[r].type)}"><span class="ss-ext-dot" style="background:${fr}"></span>${r + 1}</th>`;
    for (let c = 0; c < n; c += 1) {
      const idx = r * n + c;
      if (r === c) {
        tds += `<td class="ss-mat-diag">—</td>`;
      } else {
        tds += `<td><input type="number" class="ss-inp-mat mono" data-key="${escHtml(field.key)}" data-idx="${idx}" data-total="${total}" min="0" max="900" step="10" value="${escHtml(Math.round(vals[idx]))}" /></td>`;
      }
    }
    rows += `<tr>${tds}</tr>`;
  }
  return (
    `<div class="ss-mat-wrap">`
    + `<div class="ss-mat-tools">`
    + `<button type="button" class="mini ss-mat-scale" data-key="${escHtml(field.key)}" data-factor="0.7" title="Reduce all purge volumes by 30%">×0.7</button>`
    + `<button type="button" class="mini ss-mat-scale" data-key="${escHtml(field.key)}" data-factor="1.3" title="Increase all purge volumes by 30%">×1.3</button>`
    + `</div>`
    + `<table class="ss-mat-tbl"><thead><tr>${head}</tr></thead><tbody>${rows}</tbody></table>`
    + `</div>`
  );
}

function renderCodeWidget(field, val) {
  const s = normalizeScalar(val);
  const lines = s ? s.split('\n').length : 0;
  return (
    `<div class="ss-code-row">`
    + `<span class="muted mono ss-code-meta">${lines} line${lines === 1 ? '' : 's'}</span>`
    + `<button type="button" class="mini ss-code-edit" data-key="${escHtml(field.key)}">Edit G-code…</button>`
    + `</div>`
  );
}

function renderStringWidget(field, val) {
  return `<input type="text" class="ss-inp-str" data-key="${escHtml(field.key)}" value="${escHtml(normalizeScalar(val))}" />`;
}

export function renderFieldControlHtml(field, value, context = {}) {
  switch (field.type) {
    case 'bool': return renderBoolWidget(field, value);
    case 'enum': return renderEnumWidget(field, value);
    case 'int':
    case 'float': return renderNumberWidget(field, value);
    case 'percent': return renderPercentWidget(field, value);
    case 'float_or_percent': return renderFloatOrPercentWidget(field, value);
    case 'per_filament_array': return renderPerFilamentArrayWidget(field, value, context);
    case 'per_extruder_array': return renderPerExtruderArrayWidget(field, value, context);
    case 'matrix': return renderMatrixWidget(field, value, context);
    case 'code': return renderCodeWidget(field, value);
    default: return renderStringWidget(field, value);
  }
}

export function isFullWidthWidget(field) {
  return field.type === 'per_extruder_array'
    || field.type === 'per_filament_array'
    || field.type === 'matrix'
    || field.type === 'percent';
}

export function bindFieldControlEvents(container, { getField, getValue, onCommit, onOpenCodeEditor }) {
  if (!container) return;

  const commitScalar = (key, rawScalar, field, el) => {
    const cur = getValue(key, el);
    onCommit(key, preserveListShape(cur, rawScalar, field), el);
  };

  const commitNum = (key, rawVal, isInt, field, el) => {
    let n = Number(rawVal);
    if (!Number.isFinite(n)) return;
    if (field?.min != null) n = Math.max(Number(field.min), n);
    if (field?.max != null) n = Math.min(Number(field.max), n);
    const out = isInt ? String(Math.round(n)) : String(Number(n.toFixed(4)));
    commitScalar(key, out, field, el);
  };

  container.addEventListener('change', (e) => {
    const el = e.target;
    if (!(el instanceof HTMLElement)) return;
    const key = el.dataset.key;
    if (!key) return;
    const field = getField(key);

    if (el.classList.contains('ss-inp-bool')) {
      commitScalar(key, el.checked ? '1' : '0', field, el);
    } else if (el.classList.contains('ss-select')) {
      commitScalar(key, el.value, field, el);
    } else if (el.classList.contains('ss-inp-num')) {
      commitNum(key, el.value, el.dataset.int === '1', field, el);
    } else if (el.classList.contains('ss-inp-pct') || el.classList.contains('ss-range')) {
      const n = Math.max(field?.min ?? 0, Math.min(field?.max ?? 100, Number(el.value) || 0));
      const row = el.closest('.ss-pct-wrap');
      if (row) {
        const rng = row.querySelector('.ss-range');
        const num = row.querySelector('.ss-inp-pct');
        if (rng && rng !== el) rng.value = String(n);
        if (num && num !== el) num.value = String(n);
      }
      commitScalar(key, `${Number(n.toFixed(2))}%`, field, el);
    } else if (el.classList.contains('ss-inp-fop') || el.classList.contains('ss-inp-str')) {
      commitScalar(key, el.value.trim(), field, el);
    } else if (el.classList.contains('ss-inp-arr')) {
      const count = Math.max(1, Number(el.dataset.count) || 1);
      const cur = getValue(key, el);
      const idx = Number(el.dataset.idx) || 0;
      let v = el.value.trim();
      if (field?.elem_type === 'int' || field?.elem_type === 'float') {
        let n = Number(v);
        if (Number.isFinite(n)) {
          if (field.min != null) n = Math.max(Number(field.min), n);
          if (field.max != null) n = Math.min(Number(field.max), n);
          v = field.elem_type === 'int' ? String(Math.round(n)) : String(Number(n.toFixed(4)));
        }
      }
      onCommit(key, updateSlotArrayValue(cur, count, idx, v), el);
    } else if (el.classList.contains('ss-inp-mat')) {
      const total = Number(el.dataset.total) || 1;
      const cur = getValue(key, el);
      const next = Array.isArray(cur) ? cur.map(String) : new Array(total).fill('0');
      while (next.length < total) next.push('0');
      const idx = Number(el.dataset.idx) || 0;
      const n = Math.max(0, Math.min(900, Math.round(Number(el.value) || 0)));
      next[idx] = String(n);
      onCommit(key, next, el);
    }
  });

  // Live range feedback while sliding
  container.addEventListener('input', (e) => {
    const el = e.target;
    if (!(el instanceof HTMLElement) || !el.classList.contains('ss-range')) return;
    const num = el.closest('.ss-pct-wrap')?.querySelector('.ss-inp-pct');
    if (num) num.value = el.value;
  });

  container.addEventListener('click', (e) => {
    const btn = e.target.closest('button');
    if (!btn || !container.contains(btn)) return;
    const key = btn.dataset.key;
    if (!key) return;
    const field = getField(key);

    if (btn.classList.contains('ss-seg-btn')) {
      commitScalar(key, btn.dataset.val ?? '', field, btn);
      return;
    }
    if (btn.classList.contains('ss-step-btn')) {
      const dir = Number(btn.dataset.stepDir) || 0;
      const step = Number(btn.dataset.step) || 1;
      const isInt = btn.dataset.int === '1';
      const inp = btn.closest('.ss-num-wrap')?.querySelector('.ss-inp-num');
      const cur = Number(inp?.value ?? normalizeScalar(getValue(key, btn)));
      const base = Number.isFinite(cur) ? cur : 0;
      const next = Number((base + dir * step).toFixed(4));
      if (inp) inp.value = String(isInt ? Math.round(next) : next);
      commitNum(key, next, isInt, field, btn);
      return;
    }
    if (btn.classList.contains('ss-mat-scale')) {
      const factor = Number(btn.dataset.factor) || 1;
      const cur = getValue(key, btn);
      if (!Array.isArray(cur) || !cur.length) return;
      const next = cur.map((x) => {
        const n = Number(x);
        if (!Number.isFinite(n) || n <= 0) return '0';
        return String(Math.max(0, Math.min(900, Math.round(n * factor))));
      });
      onCommit(key, next, btn);
      return;
    }
    if (btn.classList.contains('ss-code-edit')) {
      onOpenCodeEditor?.(field, normalizeScalar(getValue(key, btn)), btn);
    }
  });
}
