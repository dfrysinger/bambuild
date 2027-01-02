// Assembly Filament Studio — right panel, Live AMS swatches, My Spools, color groups,
// family-grouped part list, and universal filament picker popover.

import { escHtml, safeCssColor } from './shared/utils.js';
import { isAmsSlotLabel } from './shared/printer_ui_helpers.js';
import {
  loadFilamentProfiles,
  createAmsEditState,
  renderAmsSlotEditorHtml,
  bindAmsSlotEditorEvents,
} from './ams_editor.js';

export const FINISH_LABELS = {
  matte: 'Matte', satin: 'PLA', gloss: 'Gloss', silk: 'Silk',
  metal: 'Metal', sparkle: 'Sparkle', wood: 'Wood', translucent: 'Translucent', tpu: 'TPU',
};

export function isPartPrinted(p) {
  return p && p.printed !== false;
}

export function familyNameFor(partName) {
  // Group numbered instances ("arm knobs 1..16", "knuckle 1..4") into one clean family row
  return String(partName || '').replace(/\s+\d+$/, '').trim() || partName;
}

function hexToRgb(hx) {
  const s = String(hx || '#888888').replace('#', '');
  if (s.length < 6) return [136, 136, 136];
  return [parseInt(s.slice(0, 2), 16) || 0, parseInt(s.slice(2, 4), 16) || 0, parseInt(s.slice(4, 6), 16) || 0];
}

function amsBadgeHtml(slot) {
  return slot ? `<span class="ams-tag">${escHtml(slot)}</span>` : '';
}

export function createFilamentStudio(ctx) {
  const {
    $, toast, asmView, printView,
    getState, getAsmMeta, getPrintMeta, isMobileViewport, setMobDrawer,
    pushState, pushUndoSnapshot, renderContextChip, onAssemblyThumbUpdated,
    onApplyProjectColor, onPrintSelectionChanged, onAmsUpdated,
  } = ctx;

  let filData = { ams: [], my_spools: [], catalog: { records: [], brands: [], materials: [], finish_presets: {} } };
  let activePop = null; // { anchorKey, targetIds, title, excludeKey, world }
  const expandedFamilies = new Set();
  let amsEditState = null;
  let amsEditProfiles = [];
  let amsEditLoading = false;
  let filReqSeq = 0;
  let lastFilPrinterId = null;

  function currentWorld() {
    return getState()?.world === 'print' ? 'print' : 'assembly';
  }

  function currentView() {
    return currentWorld() === 'print' ? printView : asmView;
  }

  function currentMeta() {
    return currentWorld() === 'print' ? getPrintMeta?.() : getAsmMeta();
  }

  function cleanProfileLabel(s) {
    return String(s || '').replace(/\([^)]*\.3mf\)\s*$/i, '').trim();
  }

  function partsInActiveCategory(world = 'assembly') {
    if (world === 'print') {
      return getPrintMeta?.()?.parts || [];
    }
    return getAsmMeta()?.parts || [];
  }

  // Match a hex color against My Spools and Filament Catalog to get a real human color name
  function resolveColorName(hx, finish = '', material = '') {
    const up = String(hx || '#888888').toUpperCase();
    const myExact = (filData.my_spools || []).find((s) => s.color_hex.toUpperCase() === up && (!finish || s.finish === finish))
      || (filData.my_spools || []).find((s) => s.color_hex.toUpperCase() === up);
    if (myExact) return { color: myExact.color, brand: myExact.brand, filament: myExact.filament };

    const [r0, g0, b0] = hexToRgb(up);
    let best = null, bestScore = 30;
    for (const rec of (filData.catalog.records || [])) {
      const [r1, g1, b1] = hexToRgb(rec.color_hex);
      const d = Math.hypot(r1 - r0, g1 - g0, b1 - b0);
      let bonus = 0;
      if (rec.brand === 'Bambu Lab') bonus -= 4;
      if (finish && rec.finish === finish) bonus -= 3;
      if (material && rec.material.toUpperCase() === material.toUpperCase()) bonus -= 2;
      if (d + bonus < bestScore) { bestScore = d + bonus; best = rec; }
    }
    if (best) return { color: best.color, brand: best.brand, filament: best.filament };
    return { color: up, brand: '', filament: material || (FINISH_LABELS[finish] || 'PLA') };
  }

  function enrichAmsSpool(s) {
    const m = resolveColorName(s.color_hex, s.finish, s.material);
    const typeLabel = s.filament && s.filament !== s.material ? s.filament : (s.material || m.filament || 'PLA');
    return { ...s, colorName: m.color, typeLabel };
  }

  // Unified filament display model for any part: Color name first, Filament type second, optional AMS badge
  function describePartFilament(pid, world = 'assembly') {
    const state = getState();
    const meta = world === 'print' ? getPrintMeta?.() : getAsmMeta();
    const usePal = !(world === 'print' || state?.assembly_is_project);
    const pal = usePal ? (state?.palette?.[pid] || {}) : {};
    const part = (meta?.parts || []).find((p) => p.id === pid);
    const hx = (pal.hex || part?.color_hex || '#888888').toUpperCase();
    const fin = pal.finish || part?.finish || 'satin';
    const finLabel = FINISH_LABELS[fin] || fin;

    let colorName = (pal.color_name || '').trim();
    let typeLabel = (pal.type_label || '').trim();
    let amsSlot = pal.ams_slot || null;

    if (!amsSlot) {
      const amsHit = (filData.ams || []).find((s) => s.color_hex.toUpperCase() === hx);
      if (amsHit) amsSlot = amsHit.ams_slot;
    }

    if (!colorName) {
      const raw = cleanProfileLabel(pal.filament || part?.filament || '');
      const isGeneric = !raw || isAmsSlotLabel(raw) || /^PLA(\s+Basic|\s+Matte|\s+Silk|\s+Metal)?$/i.test(raw)
        || /^Generic\s+/i.test(raw) || /^PETG(\s+HF)?$/i.test(raw) || /^TPU/i.test(raw) || raw.includes('@BBL') || raw === 'Custom';
      if (!isGeneric && raw.includes('—')) {
        const [left, right] = raw.split('—').map((x) => x.trim());
        colorName = right || left;
        typeLabel = typeLabel || left;
      } else {
        const m = resolveColorName(hx, fin, part?.material || '');
        colorName = m.color;
        if (!typeLabel) {
          typeLabel = (raw && !raw.includes('@BBL') && !isAmsSlotLabel(raw) && raw !== 'Custom')
            ? raw : (m.filament || part?.material || finLabel);
        }
      }
    }
    if (!typeLabel) typeLabel = part?.material || finLabel;

    const label = `${colorName} (${typeLabel})`;
    return { hex: hx, finish: fin, finishLabel: finLabel, colorName, typeLabel, ams_slot: amsSlot, label, key: `${hx}|${fin}` };
  }

  function activeFilamentGroups(world = 'assembly') {
    const parts = partsInActiveCategory(world);
    const map = new Map();
    for (const p of parts) {
      const info = describePartFilament(p.id, world);
      if (!map.has(info.key)) map.set(info.key, { ...info, ids: [] });
      map.get(info.key).ids.push(p.id);
    }
    return [...map.values()].sort((a, b) => b.ids.length - a.ids.length);
  }

  function applyFilamentToIds(ids, spec, { world = null } = {}) {
    const state = getState();
    if (!ids || !ids.length || !state) return;
    const targetWorld = world || state.world || 'assembly';
    const hx = (spec.color_hex || spec.hex || '#888888').toUpperCase();
    const fin = spec.finish || 'satin';
    const matGuess = spec.material || (fin === 'tpu' ? 'TPU' : (fin === 'gloss' ? 'PETG' : 'PLA'));
    const colorName = (spec.colorName || spec.color || resolveColorName(hx, fin, matGuess).color).trim();
    const typeParts = [];
    if (spec.typeLabel) typeParts.push(spec.typeLabel);
    else if (spec.filament) typeParts.push(spec.filament);
    else if (spec.material) typeParts.push(spec.material);
    else typeParts.push(FINISH_LABELS[fin] || fin);
    if (spec.brand && !/^AMS\s/i.test(spec.brand) && spec.brand !== 'Custom') typeParts.push(spec.brand);
    const typeLabel = typeParts.join(' · ');
    const filName = `${typeLabel} — ${colorName}`;

    // Project .3mf (Print Model OR Project Assembly): optimistic 0ms GPU update across BOTH views
    // + non-destructive working .3mf XML persistence with full Undo/Redo!
    if ((targetWorld === 'print' || state.assembly_is_project) && typeof onApplyProjectColor === 'function') {
      const srcMeta = targetWorld === 'print' ? getPrintMeta?.() : getAsmMeta();
      const idSet = new Set(ids);
      const touchedPairs = new Set();
      const touchedOids = new Set();
      const targets = [];
      for (const p of (srcMeta?.parts || [])) {
        if (!idSet.has(p.id)) continue;
        const oid = p.object_id != null ? String(p.object_id) : '';
        const spid = p.part_id != null ? String(p.part_id) : '';
        if (oid) {
          touchedOids.add(oid);
          touchedPairs.add(`${oid}|${spid}`);
          targets.push({ part_id: p.id, object_id: oid, sub_part_id: spid || undefined });
        }
      }
      const patchView = (view, meta) => {
        if (!view || !meta?.parts) return;
        const palPatch = {};
        for (const p of meta.parts) {
          const oid = p.object_id != null ? String(p.object_id) : '';
          const spid = p.part_id != null ? String(p.part_id) : '';
          const hit = (meta === srcMeta && idSet.has(p.id))
            || (oid && (touchedPairs.has(`${oid}|${spid}`) || touchedPairs.has(`${oid}|`)))
            || (targetWorld === 'print' && oid && touchedOids.has(oid));
          if (!hit) continue;
          p.color_hex = hx;
          p.finish = fin;
          p.material = matGuess;
          p.filament = spec.filament || typeLabel || matGuess;
          p.has_vertex_colors = false;
          delete p.paint_colors;
          palPatch[p.id] = { hex: hx, finish: fin };
        }
        if (Object.keys(palPatch).length) {
          view.applyPalette(palPatch);
        }
      };
      patchView(asmView, getAsmMeta());
      patchView(printView, getPrintMeta?.());
      if (state.world === 'assembly') {
        renderColorGroups();
        renderPartList();
        renderSelectedPartControls();
        const thumb = asmView.captureThumbDataUrl(true);
        if (thumb) onAssemblyThumbUpdated?.(thumb);
      } else {
        renderColorGroups();
        renderSelectedPartControls();
        renderContextChip?.();
      }
      onApplyProjectColor({
        ids,
        targets: targets.length ? targets : ids,
        world: targetWorld,
        hex: hx,
        finish: fin,
        material: matGuess,
        filament: spec.filament || typeLabel || matGuess,
        colorName,
      });
      return;
    }

    pushUndoSnapshot();
    const patch = {};
    for (const pid of ids) {
      const cur = (state.palette && state.palette[pid]) || {};
      patch[pid] = {
        ...cur,
        hex: hx,
        finish: fin,
        color_name: colorName,
        type_label: typeLabel,
        filament: filName,
        ams_slot: spec.ams_slot || null,
      };
    }
    state.palette = { ...(state.palette || {}), ...patch };
    asmView.applyPalette(patch);
    renderColorGroups();
    renderPartList();
    renderSelectedPartControls();
    const thumb = asmView.captureThumbDataUrl(true);
    if (thumb) onAssemblyThumbUpdated?.(thumb);
    pushState({ palette: patch });
  }

  function closePopover() {
    activePop = null;
    $('fil-popover').classList.add('hidden');
  }

  function openPopover(anchorOrRect, opts) {
    if (activePop && opts.anchorKey && activePop.anchorKey === opts.anchorKey) {
      closePopover();
      return;
    }
    activePop = opts;
    const rect = anchorOrRect.getBoundingClientRect ? anchorOrRect.getBoundingClientRect() : anchorOrRect;
    const pop = $('fil-popover');
    $('pop-title').textContent = opts.title || 'Choose Filament';
    $('pop-search-input').value = '';
    $('pop-brand').value = '';
    $('pop-mat').value = '';
    pop.classList.remove('hidden');

    const popW = Math.min(320, window.innerWidth - 24);
    const mobPadB = isMobileViewport() ? 104 : 16;
    const popH = Math.min(480, window.innerHeight - 64 - mobPadB);
    pop.style.width = `${Math.round(popW)}px`;
    pop.style.maxHeight = `${Math.max(220, Math.round(popH))}px`;
    const left = window.innerWidth <= 520
      ? Math.round((window.innerWidth - popW) * 0.5)
      : Math.max(12, Math.min(window.innerWidth - popW - 12, rect.left));
    let top = rect.bottom + 8;
    if (top + popH > window.innerHeight - mobPadB) {
      top = Math.max(54, Math.min(window.innerHeight - popH - mobPadB, rect.top - popH - 8));
    }
    pop.style.left = `${Math.round(left)}px`;
    pop.style.top = `${Math.round(top)}px`;

    renderPopoverBody();
    if (!isMobileViewport()) {
      setTimeout(() => $('pop-search-input').focus(), 20);
    }
  }

  function renderPopoverBody() {
    if (!activePop) return;
    const body = $('pop-body');
    body.innerHTML = '';
    const q = ($('pop-search-input').value || '').trim().toLowerCase();
    const brand = $('pop-brand').value;
    const mat = $('pop-mat').value;
    const mineIds = new Set((filData.my_spools || []).map((s) => s.id));

    const addSec = (text) => {
      const h = document.createElement('div');
      h.className = 'pop-sec-label';
      h.textContent = text;
      body.appendChild(h);
    };

    const popWorld = activePop.world || getState()?.world || 'assembly';
    const pick = (spec) => {
      applyFilamentToIds(activePop.targetIds, spec, { world: popWorld });
      closePopover();
    };

    const addRow = ({ hex, title, sub, badge, amsSlot, starRec, onClick }) => {
      const row = document.createElement('div');
      row.className = 'pop-item';
      row.innerHTML = `
        <span class="swatch-chip" style="background:${safeCssColor(hex)}"></span>
        <div class="cat-info">
          <div class="fil-name-row">
            <span class="cat-title fil-name-text">${escHtml(title)}</span>
            ${amsBadgeHtml(amsSlot)}
          </div>
          ${sub ? `<div class="cat-sub">${escHtml(sub)}</div>` : ''}
        </div>
        ${badge ? `<span class="badge">${escHtml(badge)}</span>` : ''}
        ${starRec ? `<button class="star-btn ${mineIds.has(starRec.id) ? 'starred' : ''}" title="Toggle in My Spools">${mineIds.has(starRec.id) ? '★' : '☆'}</button>` : ''}
      `;
      row.onclick = (e) => {
        if (e.target.closest('.star-btn')) return;
        onClick();
      };
      if (starRec) {
        row.querySelector('.star-btn').onclick = async () => {
          await toggleMySpool(starRec);
          renderPopoverBody();
        };
      }
      body.appendChild(row);
    };

    if (!brand && !mat) {
      const others = activeFilamentGroups(popWorld).filter((g) => {
        if (activePop.excludeKey && g.key === activePop.excludeKey) return false;
        if (q && !`${g.label} ${g.typeLabel} ${g.ams_slot || ''} ${g.hex}`.toLowerCase().includes(q)) return false;
        return true;
      });
      if (others.length) {
        addSec(popWorld === 'print' ? 'On This Plate (merge / match)' : 'In This Assembly (merge / match)');
        for (const g of others) {
          addRow({
            hex: g.hex,
            title: g.colorName,
            amsSlot: g.ams_slot,
            sub: `${g.typeLabel} · ${g.ids.length} part${g.ids.length === 1 ? '' : 's'}`,
            badge: `${g.ids.length}`,
            onClick: () => pick({ hex: g.hex, finish: g.finish, colorName: g.colorName, typeLabel: g.typeLabel, ams_slot: g.ams_slot }),
          });
        }
      }
    }

    if (!brand && !mat) {
      const ams = (filData.ams || []).map(enrichAmsSpool).filter((s) =>
        !q || `${s.ams_slot} ${s.colorName} ${s.typeLabel} ${s.material} ${s.color_hex}`.toLowerCase().includes(q)
      );
      if (ams.length) {
        addSec('Live AMS Spools');
        for (const s of ams) {
          addRow({
            hex: s.color_hex,
            title: s.colorName,
            amsSlot: s.ams_slot,
            sub: `${s.typeLabel}${s.remain_pct != null ? ` · ${s.remain_pct}% left` : ''}`,
            onClick: () => pick({ hex: s.color_hex, finish: s.finish, colorName: s.colorName, typeLabel: s.typeLabel, ams_slot: s.ams_slot }),
          });
        }
      }
    }

    const mySpools = (filData.my_spools || []).filter((s) => {
      if (brand && s.brand !== brand) return false;
      if (mat && s.material !== mat) return false;
      if (q && !`${s.brand} ${s.material} ${s.filament} ${s.color} ${s.color_hex}`.toLowerCase().includes(q)) return false;
      return true;
    });
    if (mySpools.length) {
      addSec('My Spools');
      for (const s of mySpools) {
        const amsHit = (filData.ams || []).find((a) => a.color_hex.toUpperCase() === s.color_hex.toUpperCase());
        addRow({
          hex: s.color_hex,
          title: `${s.color}`,
          amsSlot: amsHit?.ams_slot || null,
          sub: `${s.filament} · ${s.brand}`,
          starRec: s,
          onClick: () => pick(s),
        });
      }
    }

    const catRecs = (filData.catalog.records || []).filter((r) => {
      if (brand && r.brand !== brand) return false;
      if (mat && r.material !== mat) return false;
      if (q && !`${r.brand} ${r.material} ${r.filament} ${r.color} ${r.color_hex}`.toLowerCase().includes(q)) return false;
      return true;
    });
    addSec(`Filament Library (${catRecs.length})`);
    const limit = 80;
    for (const r of catRecs.slice(0, limit)) {
      addRow({
        hex: r.color_hex,
        title: r.color,
        sub: `${r.filament} · ${r.brand}`,
        starRec: r,
        onClick: () => pick(r),
      });
    }
    if (catRecs.length > limit) {
      const more = document.createElement('div');
      more.className = 'muted';
      more.style.padding = '5px 6px';
      more.textContent = `Showing ${limit} of ${catRecs.length} — type in search to narrow`;
      body.appendChild(more);
    }
  }

  function populatePopoverFilters() {
    $('pop-brand').innerHTML = '<option value="">All Brands</option>' +
      (filData.catalog.brands || []).map((b) => `<option value="${escHtml(b)}">${escHtml(b)}</option>`).join('');
    $('pop-mat').innerHTML = '<option value="">All Materials</option>' +
      (filData.catalog.materials || []).map((m) => `<option value="${escHtml(m)}">${escHtml(m)}</option>`).join('');
  }

  function closeAmsEditor() {
    amsEditState = null;
    amsEditProfiles = [];
    amsEditLoading = false;
    $('ams-editor-host')?.classList.add('hidden');
    $('ams-swatches')?.classList.remove('hidden');
  }

  async function openAmsSlotEditor(spool) {
    const slot = spool?.ams_slot || spool?.slot;
    if (!slot) return;
    const st = getState();
    const printerId = st?.selected_printer_id || null;
    const printerModel = st?.selected_printer_model || null;
    amsEditState = createAmsEditState(spool, slot);
    amsEditProfiles = [];
    amsEditLoading = true;
    renderAmsEditor();
    try {
      const list = await loadFilamentProfiles(amsEditState.material, { printerId, printerModel });
      if (amsEditState && amsEditState.slot === slot && (getState()?.selected_printer_id || null) === printerId) {
        amsEditProfiles = list;
        amsEditLoading = false;
        renderAmsEditor();
      }
    } catch (_) {
      if (amsEditState && amsEditState.slot === slot) {
        amsEditLoading = false;
        renderAmsEditor();
      }
    }
  }

  function renderAmsEditor() {
    const host = $('ams-editor-host');
    const swBox = $('ams-swatches');
    if (!host) return;
    if (!amsEditState) {
      host.classList.add('hidden');
      host.innerHTML = '';
      swBox?.classList.remove('hidden');
      return;
    }
    swBox?.classList.add('hidden');
    host.classList.remove('hidden');
    host.innerHTML = renderAmsSlotEditorHtml(amsEditState, amsEditProfiles, {
      backLabel: `‹ Edit ${amsEditState.slot}`,
      showClose: false,
      loading: amsEditLoading,
    });
    const st = getState();
    const printerId = st?.selected_printer_id || null;
    const printerModel = st?.selected_printer_model || null;
    bindAmsSlotEditorEvents(host, {
      printerId,
      printerModel,
      editState: amsEditState,
      profiles: amsEditProfiles,
      onProfilesLoaded: (list) => { amsEditProfiles = list; amsEditLoading = false; },
      onRender: renderAmsEditor,
      onBack: closeAmsEditor,
      onClose: closeAmsEditor,
      onSaved: async () => {
        closeAmsEditor();
        const latestSelectedPid = ctx.getSelectedPrinterId?.() || getState()?.selected_printer_id || '';
        if (!printerId || !latestSelectedPid || printerId === latestSelectedPid) {
          await loadFilaments(printerId);
        }
        onAmsUpdated?.(printerId);
      },
      toast,
    });
  }

  function renderAmsSwatches() {
    const box = $('ams-swatches');
    const badge = $('ams-printer-badge');
    if (!box) return;
    const st = getState();
    if (badge) {
      const pName = st?.selected_printer_name || '';
      badge.textContent = pName;
      badge.classList.toggle('hidden', !pName);
    }
    const ams = (filData.ams || []).map(enrichAmsSpool);
    if (!ams.length) {
      box.innerHTML = '<span class="muted">Printer offline (no live AMS data)</span>';
      return;
    }
    box.innerHTML = '';
    for (const s of ams) {
      const row = document.createElement('div');
      row.className = 'ams-row';
      const applyBtn = document.createElement('button');
      applyBtn.type = 'button';
      applyBtn.className = 'swatch-pill ams-apply-btn';
      applyBtn.title = `Apply ${s.colorName} (${s.typeLabel}) [${s.ams_slot}] to selected part(s)`;
      applyBtn.innerHTML = `<span class="swatch-chip" style="background:${safeCssColor(s.color_hex)}"></span><span class="fil-name-text">${escHtml(s.colorName)}</span><span class="muted">${escHtml(s.typeLabel)}</span>${amsBadgeHtml(s.ams_slot)}`;
      applyBtn.onclick = () => {
        const w = currentWorld();
        const ids = [...currentView().selectedIds];
        if (!ids.length) { toast('Select a part or click a filament swatch above first'); return; }
        applyFilamentToIds(ids, {
          hex: s.color_hex, finish: s.finish, colorName: s.colorName,
          typeLabel: s.typeLabel, material: s.material, filament: s.filament, ams_slot: s.ams_slot,
        }, { world: w });
      };
      const editBtn = document.createElement('button');
      editBtn.type = 'button';
      editBtn.className = 'ams-edit-btn';
      editBtn.title = `Edit AMS slot ${s.ams_slot}`;
      editBtn.setAttribute('aria-label', `Edit AMS slot ${s.ams_slot}`);
      editBtn.textContent = 'Edit';
      editBtn.onclick = (e) => {
        e.stopPropagation();
        openAmsSlotEditor(s);
      };
      row.appendChild(applyBtn);
      row.appendChild(editBtn);
      box.appendChild(row);
    }
  }

  function renderMySpools() {
    const box = $('myspools-swatches');
    const list = filData.my_spools || [];
    $('myspools-badge').textContent = String(list.length);
    if (!list.length) {
      box.innerHTML = '<span class="muted" style="padding:4px">Click any swatch and star (☆) filaments you own, or click "+ Add Filament"</span>';
      return;
    }
    box.innerHTML = '';
    for (const s of list) {
      const amsHit = (filData.ams || []).find((a) => a.color_hex.toUpperCase() === s.color_hex.toUpperCase());
      const row = document.createElement('div');
      row.className = 'cat-item';
      row.innerHTML = `
        <span class="swatch-chip" style="background:${safeCssColor(s.color_hex)}"></span>
        <div class="cat-info">
          <div class="fil-name-row">
            <span class="cat-title fil-name-text">${escHtml(s.color)}</span>
            ${amsBadgeHtml(amsHit?.ams_slot)}
          </div>
          <div class="cat-sub">${escHtml(s.filament)} · ${escHtml(s.brand)}</div>
        </div>
        <button class="star-btn starred" title="Remove from My Spools">★</button>
      `;
      row.onclick = (e) => {
        if (e.target.closest('.star-btn')) return;
        const w = currentWorld();
        const ids = [...currentView().selectedIds];
        if (!ids.length) { toast('Select a part or click a filament swatch above first'); return; }
        applyFilamentToIds(ids, s, { world: w });
      };
      row.querySelector('.star-btn').onclick = () => toggleMySpool(s);
      box.appendChild(row);
    }
  }

  async function toggleMySpool(rec) {
    const r = await fetch('/api/filaments/spools', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: 'toggle', spool: rec }),
    });
    if (r.ok) {
      const d = await r.json();
      filData.my_spools = d.my_spools || [];
      renderMySpools();
    }
  }

  function renderColorGroups() {
    const box = $('color-groups');
    if (!box) return;
    const w = currentWorld();
    const view = currentView();
    const groups = activeFilamentGroups(w);
    const titleEl = $('groups-title');
    if (titleEl) titleEl.textContent = w === 'print' ? 'Plate Filaments' : 'Filaments';
    box.innerHTML = '';
    if (!groups.length) {
      box.innerHTML = '<span class="muted">No parts loaded</span>';
      return;
    }
    for (const g of groups) {
      const row = document.createElement('div');
      row.className = 'fil-group-row';
      const allSel = g.ids.length > 0 && g.ids.every((id) => view.selectedIds.has(id)) && view.selectedIds.size === g.ids.length;
      if (allSel) row.classList.add('active-group');

      row.innerHTML = `
        <button class="fil-group-swatch" title="Click to change or merge all ${g.ids.length} parts">
          <span class="swatch-chip" style="background:${safeCssColor(g.hex)}"></span>
          <span class="caret">▾</span>
        </button>
        <div class="fil-group-info">
          <div class="fil-name-row">
            <span class="fil-group-name fil-name-text">${escHtml(g.colorName)}</span>
            ${amsBadgeHtml(g.ams_slot)}
          </div>
          <div class="fil-group-sub">${escHtml(g.typeLabel)} · ${g.ids.length} part${g.ids.length === 1 ? '' : 's'}</div>
        </div>
        <span class="badge">${g.ids.length}</span>
      `;
      row.querySelector('.fil-group-swatch').onclick = (e) => {
        e.stopPropagation();
        const aKey = `group:${w}:${g.key}`;
        if (activePop && activePop.anchorKey === aKey) { closePopover(); return; }
        const anchorRect = e.currentTarget.getBoundingClientRect();
        view.selectParts(g.ids);
        renderColorGroups();
        if (w === 'assembly') renderPartList();
        else onPrintSelectionChanged?.();
        renderSelectedPartControls();
        openPopover(anchorRect, {
          world: w,
          anchorKey: aKey,
          targetIds: g.ids,
          title: `Replace ${g.colorName} (${g.ids.length} part${g.ids.length === 1 ? '' : 's'})`,
          excludeKey: g.key,
        });
      };
      row.onclick = () => {
        view.selectParts(g.ids);
        renderColorGroups();
        if (w === 'assembly') {
          renderPartList();
          pushState({ selection: { part_id: g.ids[0] || null } });
        } else {
          onPrintSelectionChanged?.();
        }
        renderSelectedPartControls();
      };
      box.appendChild(row);
    }
  }

  function renderPartList() {
    const state = getState();
    const asmMeta = getAsmMeta();
    const list = $('part-list');
    const parts = asmMeta?.parts || [];
    const cntEl = $('printed-count');
    if (cntEl) cntEl.textContent = String(parts.length);
    const hidden = new Set(state?.hidden_parts || []);

    const allHidden = parts.length > 0 && parts.every((p) => hidden.has(p.id));
    const visBtn = $('btn-vis-printed');
    if (visBtn) {
      visBtn.textContent = allHidden ? '○' : '●';
      visBtn.classList.toggle('is-hidden', allHidden);
      visBtn.title = allHidden ? 'Show all parts' : 'Hide all parts';
    }

    list.innerHTML = '';
    if (!parts.length) {
      list.innerHTML = '<div class="muted" style="padding:6px">None in this model</div>';
      return;
    }

    const toggleOrSoloIds = (ids, solo) => {
      const tabIds = parts.map((x) => x.id);
      if (solo) {
        const keep = new Set(ids);
        const others = tabIds.filter((id) => !keep.has(id));
        const alreadySolo = others.length > 0 && others.every((id) => hidden.has(id)) && ids.every((id) => !hidden.has(id));
        if (alreadySolo) {
          for (const id of tabIds) hidden.delete(id);
        } else {
          for (const id of tabIds) { if (keep.has(id)) hidden.delete(id); else hidden.add(id); }
        }
      } else {
        const allHid = ids.every((id) => hidden.has(id));
        for (const id of ids) { if (allHid) hidden.delete(id); else hidden.add(id); }
      }
      state.hidden_parts = [...hidden];
      asmView.setHiddenParts(state.hidden_parts);
      renderPartList();
      pushState({ hidden_parts: state.hidden_parts });
    };

    const families = [];
    const famMap = new Map();
    for (const p of parts) {
      const fn = familyNameFor(p.name);
      if (!famMap.has(fn)) {
        const f = { name: fn, parts: [] };
        famMap.set(fn, f);
        families.push(f);
      }
      famMap.get(fn).parts.push(p);
    }

    const renderSinglePartRow = (p, isSub) => {
      const info = describePartFilament(p.id);
      const isSel = asmView.selectedIds.has(p.id);
      const row = document.createElement('div');
      row.className = isSub ? 'part-row sub-part' : 'part-row';
      if (isSel) row.classList.add('selected');
      if (hidden.has(p.id)) row.classList.add('hidden-part');
      const pTag = p.plate_num != null ? `<span class="part-plate-tag" title="Printed on Plate ${p.plate_num}">P${p.plate_num}</span>` : '';
      row.innerHTML = `
        ${isSub ? '' : '<span class="part-exp"></span>'}
        <button class="part-swatch-btn" style="background:${safeCssColor(info.hex)}" title="Change filament (${escHtml(info.label)})"></button>
        <span class="part-name" title="${escHtml(p.name)} — ${escHtml(info.label)} (Cmd-click to multi-select, double-click to frame)">${escHtml(p.name)}</span>
        ${pTag}
        <button class="part-eye" title="Click: hide/show · Option-click: solo">${hidden.has(p.id) ? '○' : '●'}</button>
      `;
      const toggleId = (id) => {
        const next = new Set(asmView.selectedIds);
        if (next.has(id)) next.delete(id); else next.add(id);
        asmView.selectParts([...next]);
        renderColorGroups();
        renderPartList();
        renderSelectedPartControls();
        pushState({ selection: { part_id: asmView.selectedPartId } });
      };
      row.querySelector('.part-swatch-btn').onclick = (e) => {
        e.stopPropagation();
        const aKey = `part:${p.id}`;
        if (activePop && activePop.anchorKey === aKey) { closePopover(); return; }
        const anchorRect = e.currentTarget.getBoundingClientRect();
        const targets = (asmView.selectedIds.has(p.id) && asmView.selectedIds.size > 1)
          ? [...asmView.selectedIds] : [p.id];
        if (!asmView.selectedIds.has(p.id)) {
          asmView.selectParts([p.id]);
          renderColorGroups();
          renderPartList();
          renderSelectedPartControls();
        }
        openPopover(anchorRect, {
          anchorKey: aKey,
          targetIds: targets,
          title: targets.length > 1 ? `Filament for ${targets.length} selected parts` : `Filament for ${p.name}`,
        });
      };
      row.onclick = (e) => {
        if (e.target.closest('.part-eye') || e.target.closest('.part-swatch-btn')) return;
        if (e.metaKey || e.ctrlKey || e.shiftKey) { toggleId(p.id); return; }
        asmView.selectParts([p.id]);
        renderColorGroups();
        renderPartList();
        renderSelectedPartControls();
        pushState({ selection: { part_id: asmView.selectedPartId } });
        if (isMobileViewport()) {
          setMobDrawer(null);
          asmView.frameSelection(true);
        }
      };
      row.ondblclick = (e) => {
        if (e.target.closest('.part-eye') || e.target.closest('.part-swatch-btn')) return;
        asmView.selectParts([p.id]);
        renderColorGroups();
        renderPartList();
        renderSelectedPartControls();
        asmView.frameSelection(true);
      };
      row.querySelector('.part-eye').onclick = (e) => {
        e.stopPropagation();
        toggleOrSoloIds([p.id], e.altKey);
      };
      list.appendChild(row);
    };

    for (const fam of families) {
      if (fam.parts.length === 1) {
        renderSinglePartRow(fam.parts[0], false);
        continue;
      }
      const ids = fam.parts.map((p) => p.id);
      const infos = ids.map((id) => describePartFilament(id));
      const allSame = infos.every((inf) => inf.key === infos[0].key);
      const selCount = ids.filter((id) => asmView.selectedIds.has(id)).length;
      const allSel = selCount === ids.length;
      const allHid = ids.every((id) => hidden.has(id));
      const isExp = expandedFamilies.has(fam.name);

      const row = document.createElement('div');
      row.className = 'part-row';
      if (selCount > 0) row.classList.add('selected');
      if (allHid) row.classList.add('hidden-part');
      const bg = allSame ? infos[0].hex : 'linear-gradient(135deg,#888,#3da5ff)';
      row.innerHTML = `
        <button class="part-exp" title="Expand individual parts">${isExp ? '▾' : '▸'}</button>
        <button class="part-swatch-btn" style="background:${safeCssColor(bg)}" title="Change filament for all ${ids.length} ${escHtml(fam.name)}"></button>
        <span class="part-name" title="${escHtml(fam.name)} (${ids.length} parts) — click to select all, Cmd-click to add">${escHtml(fam.name)}</span>
        <span class="badge">${ids.length}</span>
        <button class="part-eye" title="Click: hide/show group · Option-click: solo">${allHid ? '○' : '●'}</button>
      `;

      row.querySelector('.part-exp').onclick = (e) => {
        e.stopPropagation();
        if (isExp) expandedFamilies.delete(fam.name); else expandedFamilies.add(fam.name);
        renderPartList();
      };
      row.querySelector('.part-swatch-btn').onclick = (e) => {
        e.stopPropagation();
        const aKey = `fam:${fam.name}`;
        if (activePop && activePop.anchorKey === aKey) { closePopover(); return; }
        const anchorRect = e.currentTarget.getBoundingClientRect();
        asmView.selectParts(ids);
        renderColorGroups();
        renderPartList();
        renderSelectedPartControls();
        openPopover(anchorRect, {
          anchorKey: aKey,
          targetIds: ids,
          title: `Filament for all ${ids.length} ${fam.name}`,
          excludeKey: allSame ? infos[0].key : null,
        });
      };
      row.onclick = (e) => {
        if (e.target.closest('.part-eye') || e.target.closest('.part-swatch-btn') || e.target.closest('.part-exp')) return;
        if (e.metaKey || e.ctrlKey || e.shiftKey) {
          const next = new Set(asmView.selectedIds);
          for (const id of ids) { if (allSel) next.delete(id); else next.add(id); }
          asmView.selectParts([...next]);
        } else {
          asmView.selectParts(ids);
          if (isMobileViewport()) {
            setMobDrawer(null);
            asmView.frameSelection(true);
          }
        }
        renderColorGroups();
        renderPartList();
        renderSelectedPartControls();
        pushState({ selection: { part_id: asmView.selectedPartId } });
      };
      row.ondblclick = (e) => {
        if (e.target.closest('.part-eye') || e.target.closest('.part-swatch-btn') || e.target.closest('.part-exp')) return;
        asmView.selectParts(ids);
        renderColorGroups();
        renderPartList();
        renderSelectedPartControls();
        asmView.frameSelection(true);
      };
      row.querySelector('.part-eye').onclick = (e) => {
        e.stopPropagation();
        toggleOrSoloIds(ids, e.altKey);
      };
      list.appendChild(row);
      if (isExp) {
        for (const p of fam.parts) renderSinglePartRow(p, true);
      }
    }
  }

  function renderSelectedPartControls() {
    const st = getState();
    const w = currentWorld();
    const view = currentView();
    const meta = currentMeta();
    const expSec = document.querySelector('#right-panel .export-section');
    if (expSec) expSec.classList.toggle('hidden', w === 'print' || Boolean(st?.assembly_is_project));
    const ids = [...view.selectedIds];
    const infoEl = $('sel-part-info');
    const btn = $('btn-sel-filament');
    if (!ids.length) {
      infoEl.textContent = 'Click any part in 3D or check parts in the list';
      btn.classList.add('hidden');
      renderContextChip();
      return;
    }
    const first = describePartFilament(ids[0], w);
    const allSame = ids.every((id) => describePartFilament(id, w).key === first.key);
    const part0 = (meta?.parts || []).find((p) => p.id === ids[0]);
    const titleText = ids.length === 1 ? (part0?.name || ids[0]) : `${ids.length} parts selected`;
    const swatchBg = allSame ? first.hex : 'linear-gradient(135deg,#888,#3da5ff)';
    infoEl.textContent = titleText;
    btn.classList.remove('hidden');
    btn.innerHTML = `
      <span class="swatch-chip" style="background:${safeCssColor(swatchBg)}"></span>
      <span class="fil-name-row" style="flex:1">
        <span class="fil-name-text">${allSame ? escHtml(first.colorName) : 'Mixed filaments — pick one'}</span>
        ${allSame ? `<span class="muted">${escHtml(first.typeLabel)}</span>${amsBadgeHtml(first.ams_slot)}` : ''}
      </span>
      <span class="caret">▾</span>
    `;
    const openSelPop = (anchor) => openPopover(anchor, {
      world: w,
      anchorKey: `selection:${w}`,
      targetIds: ids,
      title: ids.length > 1 ? `Filament for ${ids.length} selected parts` : `Filament for ${part0?.name || ids[0]}`,
      excludeKey: allSame ? first.key : null,
    });
    btn.onclick = () => openSelPop(btn);
    renderContextChip();
  }

  function toggleAllVisibility() {
    const state = getState();
    const asmMeta = getAsmMeta();
    if (!state || !asmMeta?.parts) return;
    const ids = asmMeta.parts.map((p) => p.id);
    if (!ids.length) return;
    const hidden = new Set(state.hidden_parts || []);
    const allHidden = ids.every((id) => hidden.has(id));
    for (const id of ids) { if (allHidden) hidden.delete(id); else hidden.add(id); }
    state.hidden_parts = [...hidden];
    asmView.setHiddenParts(state.hidden_parts);
    renderPartList();
    pushState({ hidden_parts: state.hidden_parts });
  }

  async function loadFilaments(printerId = null) {
    const curPid = ctx.getSelectedPrinterId?.() || getState()?.selected_printer_id || '';
    const targetPid = printerId || curPid;
    if (lastFilPrinterId !== null && targetPid !== lastFilPrinterId) {
      closeAmsEditor();
    }
    lastFilPrinterId = targetPid;
    const mySeq = ++filReqSeq;
    const qs = targetPid ? `?printer_id=${encodeURIComponent(targetPid)}` : '';
    const r = await fetch(`/api/filaments${qs}`);
    if (!r.ok || mySeq !== filReqSeq) return;
    const nextData = await r.json();
    const latestSelectedPid = ctx.getSelectedPrinterId?.() || getState()?.selected_printer_id || '';
    if (mySeq !== filReqSeq) return;
    if (targetPid && latestSelectedPid && targetPid !== latestSelectedPid) return;
    filData = nextData;
    if (filData.catalog?.finish_presets) {
      asmView.finishPresets = filData.catalog.finish_presets;
      printView.finishPresets = filData.catalog.finish_presets;
    }
    populatePopoverFilters();
    renderAmsSwatches();
    renderMySpools();
    if (currentMeta()) {
      renderColorGroups();
      if (currentWorld() === 'assembly') renderPartList();
      renderSelectedPartControls();
    }
  }

  function bindEvents() {
    const visBtn = $('btn-vis-printed');
    if (visBtn) visBtn.onclick = (e) => { e.stopPropagation(); toggleAllVisibility(); };

    // Popover bindings
    $('pop-close').onclick = closePopover;
    $('pop-search-input').oninput = renderPopoverBody;
    $('pop-brand').onchange = renderPopoverBody;
    $('pop-mat').onchange = renderPopoverBody;
    $('pop-add-custom').onclick = () => {
      const pendingTargets = activePop?.targetIds ? [...activePop.targetIds] : null;
      const pendingWorld = activePop?.world || getState()?.world || 'assembly';
      closePopover();
      if (isMobileViewport() && (getState()?.world === 'assembly' || getState()?.plate_view !== '3d_sliced')) {
        setMobDrawer?.('right');
      }
      $('add-fil-form').classList.remove('hidden');
      $('add-fil-form').dataset.applyTargets = pendingTargets ? JSON.stringify(pendingTargets) : '';
      $('add-fil-form').dataset.applyWorld = pendingWorld;
      $('new-fil-name').focus();
    };

    // Add Custom Filament form inside My Spools
    $('btn-add-filament').onclick = () => {
      $('add-fil-form').dataset.applyTargets = '';
      $('add-fil-form').classList.toggle('hidden');
    };
    $('btn-cancel-new-fil').onclick = () => $('add-fil-form').classList.add('hidden');
    $('new-fil-hex').oninput = () => { $('new-fil-hex-text').value = $('new-fil-hex').value.toUpperCase(); };
    $('new-fil-hex-text').onchange = () => {
      let hx = $('new-fil-hex-text').value.trim();
      if (!hx.startsWith('#')) hx = '#' + hx;
      if (/^#[0-9A-Fa-f]{6}$/.test(hx)) $('new-fil-hex').value = hx;
    };
    $('btn-save-new-fil').onclick = async () => {
      const hx = $('new-fil-hex').value.toUpperCase();
      const fin = $('new-fil-finish').value;
      const brand = ($('new-fil-brand').value || 'Custom').trim();
      const color = ($('new-fil-name').value || `Custom ${hx}`).trim();
      const rec = {
        id: `custom-${brand.toLowerCase().replace(/[^a-z0-9]+/g, '-')}-${color.toLowerCase().replace(/[^a-z0-9]+/g, '-')}-${hx.slice(1).toLowerCase()}`,
        brand, material: fin === 'tpu' ? 'TPU' : (fin === 'gloss' ? 'PETG' : 'PLA'),
        filament: FINISH_LABELS[fin] || fin, color, color_hex: hx, finish: fin,
      };
      await fetch('/api/filaments/spools', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'add', spool: rec }),
      }).then(async (r) => {
        if (r.ok) {
          const d = await r.json();
          filData.my_spools = d.my_spools || [];
          renderMySpools();
        }
      });
      const rawTargets = $('add-fil-form').dataset.applyTargets;
      const rawWorld = $('add-fil-form').dataset.applyWorld || getState()?.world || 'assembly';
      if (rawTargets) {
        try { applyFilamentToIds(JSON.parse(rawTargets), rec, { world: rawWorld }); } catch (_) {}
      }
      $('add-fil-form').classList.add('hidden');
      $('new-fil-name').value = '';
      toast(`Saved "${brand} ${color}" to My Spools`);
    };

    $('btn-export-json').onclick = () => {
      const state = getState();
      if (!state) return;
      const blob = new Blob([JSON.stringify({ file: state.file, palette: state.palette }, null, 2)], { type: 'application/json' });
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = 'palette.json';
      a.click();
    };

    $('btn-export-3mf').onclick = async () => {
      const state = getState();
      if (!state?.file || !state.file.toLowerCase().endsWith('.3mf')) {
        toast('Recolored .3mf export requires a .3mf source file');
        return;
      }
      const defOut = state.file.replace(/\.3mf$/i, '.recolored.3mf');
      const outPath = window.prompt('Save recolored .3mf to path:', defOut);
      if (!outPath) return;
      const r = await fetch('/api/export/palette', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ out_3mf: outPath }),
      });
      const d = await r.json();
      toast(r.ok ? `Saved recolored 3MF (${d.export_3mf.filament_colours.length} colors)` : `Export error: ${d.error}`, 3500);
    };
  }

  return {
    getFilData: () => filData,
    isPopoverOpen: () => Boolean(activePop),
    partsInActiveCategory,
    describePartFilament,
    activeFilamentGroups,
    applyFilamentToIds,
    openPopover,
    closePopover,
    closeAmsEditor,
    renderColorGroups,
    renderPartList,
    renderSelectedPartControls,
    renderAll: () => {
      renderColorGroups();
      renderPartList();
      renderSelectedPartControls();
    },
    toggleAllVisibility,
    loadFilaments,
    bindEvents,
  };
}
