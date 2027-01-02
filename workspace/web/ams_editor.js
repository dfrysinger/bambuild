// Shared AMS Spool List & Material-Filtered Filament Profile Editor
// Reused identically by both Print Drawer (print_ui.js) and Printer Dashboard (dashboard_ui.js).
import { escHtml as esc, safeCssColor } from './shared/utils.js';
import { apiGet, apiPost } from './shared/api.js';

export const QUICK_SWATCHES = ['#1C2026', '#5A6578', '#E8EDF5', '#E86A24', '#D93838', '#F2C94C', '#38A169', '#2D7DD2'];
export const MATERIAL_FILTERS = ['ALL', 'PLA', 'PETG', 'ASA', 'ABS', 'TPU', 'PA', 'PC', 'Support'];

const _profilesByMat = new Map(); // `${modelOrId}::${material}` -> profiles[]

export function amsSpoolLabel(t, fallback = '') {
  if (!t) return fallback;
  return t.profile_name || t.display_profile || t.detected_profile || t.name || fallback;
}

export async function loadFilamentProfiles(material = 'ALL', { force = false, printerId = null, printerModel = null } = {}) {
  const matKey = String(material || 'ALL').toUpperCase();
  const scopeKey = String(printerModel || printerId || '').trim().toUpperCase();
  const cacheKey = `${scopeKey}::${matKey}`;
  if (!force && _profilesByMat.has(cacheKey)) return _profilesByMat.get(cacheKey);
  const qs = new URLSearchParams();
  qs.set('material', matKey);
  if (printerModel) qs.set('printer_model', String(printerModel));
  else if (printerId) qs.set('printer_id', String(printerId));
  const res = await apiGet(`/api/filaments/profiles?${qs.toString()}`);
  const list = res.profiles || [];
  _profilesByMat.set(cacheKey, list);
  return list;
}

export function clearFilamentProfilesCache() {
  _profilesByMat.clear();
}

export function createAmsEditState(tray, slot) {
  const tr = tray || { slot, material: 'PLA', color_hex: '#5A6578', name: slot };
  const rawMat = String(tr.material || 'ALL').toUpperCase();
  const mat = MATERIAL_FILTERS.find((m) => m.toUpperCase() === rawMat) || 'ALL';
  return {
    slot: String(slot || tr.slot || 'A1'),
    material: mat,
    profile_id: tr.profile_id || '',
    profile_name: tr.profile_name || '',
    color_hex: (tr.color_hex || '#5A6578').toUpperCase(),
    name: tr.name || slot || '',
    is_rfid: Boolean(tr.is_rfid),
    search: '',
  };
}

export function renderAmsTrayListHtml(trays, { backLabel = '‹ AMS Spools', showSync = true, readOnly = false } = {}) {
  const list = Array.isArray(trays) ? trays : [];
  return `
    <div class="pd-head">
      <button class="pd-back-title" id="ams-back" type="button">${esc(backLabel)}</button>
      ${showSync ? '<button class="pd-link" id="ams-sync" type="button">↻ Sync</button>' : '<button class="pd-x" id="ams-close" type="button">×</button>'}
    </div>
    ${readOnly ? '<div class="muted" style="font-size:11.5px;padding:0 2px 8px">AMS editing is locked while printing.</div>' : ''}
    <div class="pd-tray-list">
      ${list.map((t) => `
        <div class="pd-tray-card">
          <span class="pd-slot-tag ${t.slot === 'EXT' ? 'ext' : ''}">${esc(t.slot)}</span>
          <span class="pd-sw" style="background:${safeCssColor(t.color_hex, '#2a3140')}"></span>
          <div class="pd-tray-info">
            <div class="pd-tray-top"><span class="pd-spool-nm">${esc(amsSpoolLabel(t, t.slot))}</span>${t.is_rfid ? '<span class="pd-rfid">RFID</span>' : ''}</div>
            <div class="pd-tray-sub">${esc(t.material || 'Unset')}${t.profile_name ? ' · Custom profile' : ''}${t.remain_g != null ? ` · ~${esc(t.remain_g)}g` : ''}</div>
          </div>
          ${readOnly ? '' : `<button class="pd-edit-btn" data-edit-slot="${esc(t.slot)}" type="button">${t.slot === 'EXT' && !t.profile_name ? 'Set' : 'Edit'}</button>`}
        </div>
      `).join('')}
    </div>
  `;
}

export function bindAmsTrayListEvents(el, { trays, onBack, onClose, onSync, onEditSlot }) {
  el.querySelector('#ams-back')?.addEventListener('click', () => onBack?.());
  el.querySelector('#ams-close')?.addEventListener('click', () => (onClose || onBack)?.());
  el.querySelector('#ams-sync')?.addEventListener('click', () => onSync?.());
  el.querySelectorAll('[data-edit-slot]').forEach((b) => {
    b.onclick = () => {
      const slot = b.dataset.editSlot;
      const tr = (trays || []).find((x) => x.slot === slot) || { slot, material: 'PLA', color_hex: '#5A6578', name: slot };
      onEditSlot?.(slot, tr);
    };
  });
}

function renderProfileRowsHtml(list, selectedProfileId) {
  if (!list.length) {
    return '<div class="muted" style="padding:12px;text-align:center;font-size:12px">No matching profiles</div>';
  }
  return list.slice(0, 40).map((p) => `
    <button class="pd-lib-row ${p.id === selectedProfileId ? 'on' : ''}" data-prof-id="${esc(p.id)}" type="button">
      <div style="flex:1;min-width:0;text-align:left">
        <strong>${esc(p.name)}</strong>
        <small>${p.source === 'user' ? 'User' : 'System'} · ${esc(p.nozzle_temp || '—')}° / ${esc(p.bed_temp || '—')}°C</small>
      </div>
      ${p.id === selectedProfileId ? '<span style="color:var(--accent);font-weight:800">✓</span>' : ''}
    </button>
  `).join('');
}

export function renderAmsSlotEditorHtml(editState, profiles, {
  backLabel = null,
  showClose = true,
  loading = false,
  slotActions = null,
} = {}) {
  const list = Array.isArray(profiles) ? profiles : [];
  const q = (editState.search || '').trim().toLowerCase();
  const filtered = list.filter((p) => !q || p.name.toLowerCase().includes(q) || (p.vendor || '').toLowerCase().includes(q));
  const selProf = list.find((p) => p.id === editState.profile_id) || filtered[0];
  const heading = backLabel || `‹ Edit Slot ${editState.slot}`;
  const matLbl = editState.material === 'ALL' ? 'All' : editState.material;

  return `
    <div class="pd-head">
      <button class="pd-back-title" id="ed-back" type="button">${esc(heading)}</button>
      ${showClose ? '<button class="pd-x" id="ed-close" type="button">×</button>' : ''}
    </div>
    ${slotActions && (slotActions.canLoad || slotActions.canUnload) ? `
      <div class="ams-slot-act-bar">
        <span class="ams-slot-act-state">
          ${slotActions.isLoaded ? '<span class="ams-dot loaded"></span>Loaded in hotend' : '<span class="ams-dot standby"></span>Standby'}
        </span>
        <div class="ams-slot-act-btns">
          ${slotActions.canLoad ? `<button class="db-pill-btn go" id="ed-slot-load" type="button" ${slotActions.disabled ? 'disabled' : ''}>Load ${esc(editState.slot)}</button>` : ''}
          ${slotActions.canUnload ? `<button class="db-pill-btn warn" id="ed-slot-unload" type="button" ${slotActions.disabled ? 'disabled' : ''}>Unload</button>` : ''}
        </div>
      </div>
    ` : ''}
    <div class="pg-chips" id="ed-mat-chips">
      ${MATERIAL_FILTERS.map((m) => `<button class="pg-chip ${editState.material === m ? 'on' : ''}" data-mat="${m}" type="button">${m === 'ALL' ? 'All' : m}</button>`).join('')}
    </div>
    <div class="pd-prof-pick">
      <div style="display:flex;align-items:center;gap:10px;min-width:0;flex:1">
        <span class="pd-sw" id="ed-preview-sw" style="background:${safeCssColor(editState.color_hex, '#5A6578')}"></span>
        <div style="min-width:0">
          <strong>${esc(editState.profile_name || selProf?.name || 'Select Profile')}</strong>
          <span>${selProf ? `${esc(selProf.nozzle_temp || '—')}°C nozzle · ${esc(selProf.bed_temp || '—')}°C bed${selProf.max_volumetric_speed ? ` · ${esc(selProf.max_volumetric_speed)} mm³/s` : ''}` : (loading ? 'Loading filament profiles…' : 'Choose a filament profile below')}</span>
        </div>
      </div>
      ${editState.is_rfid ? '<span class="pd-rfid">RFID Override</span>' : ''}
    </div>
    ${!editState.is_rfid ? `
      <div class="pd-swatch-grid">
        ${QUICK_SWATCHES.map((hx) => `<button class="pd-sw-pick ${editState.color_hex.toUpperCase() === hx ? 'on' : ''}" data-hx="${hx}" style="background:${hx}" type="button" aria-label="Color ${hx}"></button>`).join('')}
        <input type="color" id="ed-custom-color" value="${esc(editState.color_hex)}" title="Custom color" class="pd-sw-color-input" />
      </div>
    ` : ''}
    <input type="search" id="ed-search" class="pd-search" placeholder="Search ${editState.material === 'ALL' ? 'all' : esc(editState.material)} profiles…" value="${esc(editState.search)}" />
    <div class="pd-sec-row"><span class="pd-sec-title">${esc(matLbl)} Profiles (${loading && !list.length ? '…' : filtered.length})</span></div>
    <div class="pd-prof-list">
      ${loading && !list.length
        ? '<div class="muted" style="padding:14px;text-align:center;font-size:12px">Loading profiles…</div>'
        : renderProfileRowsHtml(filtered, editState.profile_id)}
    </div>
    <div class="pd-cta-row">
      <button class="pd-btn-sec" id="ed-cancel" type="button">Cancel</button>
      <button class="pd-btn-cta" id="ed-save" type="button">Save to ${esc(editState.slot)}</button>
    </div>
  `;
}

export function bindAmsSlotEditorEvents(el, {
  printerId,
  printerModel = null,
  editState,
  profiles,
  onMaterialChange,
  onProfilesLoaded,
  onRender,
  onBack,
  onClose,
  onSaved,
  onLoadSlot,
  onUnloadSlot,
  toast,
}) {
  const list = Array.isArray(profiles) ? profiles : [];
  el.querySelector('#ed-slot-load')?.addEventListener('click', () => onLoadSlot?.(editState.slot));
  el.querySelector('#ed-slot-unload')?.addEventListener('click', () => onUnloadSlot?.(editState.slot));
  const bindProfileRowClicks = (container) => {
    container.querySelectorAll('[data-prof-id]').forEach((b) => {
      b.onclick = () => {
        const p = list.find((x) => x.id === b.dataset.profId);
        if (p) {
          editState.profile_id = p.id;
          editState.profile_name = p.name;
          if (!editState.is_rfid) editState.name = p.name;
          onRender?.();
        }
      };
    });
  };

  el.querySelector('#ed-back')?.addEventListener('click', () => onBack?.());
  el.querySelector('#ed-cancel')?.addEventListener('click', () => onBack?.());
  el.querySelector('#ed-close')?.addEventListener('click', () => (onClose || onBack)?.());

  el.querySelectorAll('#ed-mat-chips [data-mat]').forEach((b) => {
    b.onclick = async () => {
      const reqMat = b.dataset.mat;
      editState.material = reqMat;
      if (typeof onMaterialChange === 'function') {
        onMaterialChange(reqMat);
        return;
      }
      onRender?.();
      try {
        const nextProfiles = await loadFilamentProfiles(reqMat, { printerId, printerModel });
        if (editState.material !== reqMat) return;
        onProfilesLoaded?.(nextProfiles, reqMat);
        onRender?.();
      } catch (err) {
        toast?.(`Failed loading profiles: ${err.message}`, 2800);
      }
    };
  });

  el.querySelectorAll('[data-hx]').forEach((b) => {
    b.onclick = () => {
      editState.color_hex = b.dataset.hx.toUpperCase();
      onRender?.();
    };
  });

  el.querySelector('#ed-custom-color')?.addEventListener('input', (e) => {
    editState.color_hex = e.target.value.toUpperCase();
    const sw = el.querySelector('#ed-preview-sw');
    if (sw) sw.style.background = editState.color_hex;
    el.querySelectorAll('[data-hx]').forEach((b) => {
      b.classList.toggle('on', b.dataset.hx.toUpperCase() === editState.color_hex);
    });
  });

  const searchEl = el.querySelector('#ed-search');
  if (searchEl) {
    searchEl.oninput = (e) => {
      editState.search = e.target.value;
      const qNow = (editState.search || '').trim().toLowerCase();
      const flt = list.filter((p) => !qNow || p.name.toLowerCase().includes(qNow) || (p.vendor || '').toLowerCase().includes(qNow));
      const cntEl = el.querySelector('.pd-sec-title');
      if (cntEl) cntEl.textContent = `${editState.material === 'ALL' ? 'All' : editState.material} Profiles (${flt.length})`;
      const listEl = el.querySelector('.pd-prof-list');
      if (listEl) {
        listEl.innerHTML = renderProfileRowsHtml(flt, editState.profile_id);
        bindProfileRowClicks(listEl);
      }
    };
  }

  bindProfileRowClicks(el);

  el.querySelector('#ed-save')?.addEventListener('click', async () => {
    const q = (editState.search || '').trim().toLowerCase();
    const filtered = list.filter((p) => !q || p.name.toLowerCase().includes(q) || (p.vendor || '').toLowerCase().includes(q));
    const selProf = list.find((p) => p.id === editState.profile_id) || filtered[0];
    const saveBtn = el.querySelector('#ed-save');
    if (saveBtn) saveBtn.disabled = true;
    try {
      await apiPost(`/api/printers/${encodeURIComponent(printerId)}/ams/override`, {
        slot: editState.slot,
        profile_id: editState.profile_id || selProf?.id || '',
        profile_name: editState.profile_name || selProf?.name || '',
        material: editState.material === 'ALL' ? (selProf?.material || 'PLA') : editState.material,
        color_hex: editState.color_hex,
        name: editState.name || editState.profile_name || selProf?.name || editState.slot,
        is_rfid: editState.is_rfid,
        sync_printer: !editState.is_rfid,
      });
      toast?.(`Saved profile to ${editState.slot}`, 1800);
      await onSaved?.(editState);
    } catch (e) {
      if (saveBtn) saveBtn.disabled = false;
      toast?.(e.message, 2800);
    }
  });
}
