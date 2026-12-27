// Schema-Driven Slicer Settings Inspector Controller
// Renders Project / Plate / Object-Part 4-tier cascade, search, preset switcher,
// progressive disclosure (Essentials / Categories / Advanced / Modified), and G-code modal.

import { escHtml } from './shared/utils.js';
import {
  bindFieldControlEvents,
  evalDependsOn,
  isFullWidthWidget,
  renderFieldControlHtml,
} from './settings_widgets.js';

export function createSettingsUI({
  $,
  getState,
  getSelectedPartInfo,
  apiGet,
  apiPost,
  toast,
  onStartSlice,
  onStateUpdated,
  onFocusObject,
}) {
  let schema = null;
  let schemaKey = '';
  let slicerState = null;
  let scope = 'project'; // 'project' | 'plate' | 'object'
  let activeTab = 'essentials';
  let searchQuery = '';
  let showAdvanced = false;
  let modifiedOnly = false;
  let visible = false;
  let loading = false;
  let codeModalField = null;

  const fieldByKey = new Map();

  function activePlateId() {
    return getState()?.active_plate_id || null;
  }

  function activePrinterId() {
    return getState()?.selected_printer_id || null;
  }

  function selectedObj() {
    return getSelectedPartInfo?.() || null;
  }

  function getValueForScope(key, targetScope = scope) {
    const ss = slicerState;
    if (!ss) return '';
    if (targetScope === 'object') {
      if (ss.object && key in ss.object) return ss.object[key];
      if (ss.plate && key in ss.plate) return ss.plate[key];
      if (ss.project && key in ss.project) return ss.project[key];
      return ss.preset_defaults?.[key] ?? '';
    }
    if (targetScope === 'plate') {
      if (ss.plate && key in ss.plate) return ss.plate[key];
      if (ss.project && key in ss.project) return ss.project[key];
      return ss.preset_defaults?.[key] ?? '';
    }
    if (ss.project && key in ss.project) return ss.project[key];
    return ss.preset_defaults?.[key] ?? '';
  }

  function isModifiedAtScope(key, targetScope = scope) {
    const ss = slicerState;
    if (!ss) return false;
    if (targetScope === 'object') return Boolean(ss.object && key in ss.object);
    if (targetScope === 'plate') return Boolean(ss.plate && key in ss.plate);
    return Array.isArray(ss.project_modified) && ss.project_modified.includes(key);
  }

  function inheritedSourceLabel(key, targetScope = scope) {
    const ss = slicerState;
    if (!ss || isModifiedAtScope(key, targetScope)) return '';
    if (targetScope === 'object') {
      if (ss.plate && key in ss.plate) return 'from Plate';
      if (Array.isArray(ss.project_modified) && ss.project_modified.includes(key)) return 'from Project';
      return 'Preset';
    }
    if (targetScope === 'plate') {
      if (Array.isArray(ss.project_modified) && ss.project_modified.includes(key)) return 'from Project';
      return 'Preset';
    }
    return '';
  }

  function scopeFields(targetScope = scope) {
    if (!schema?.fields) return [];
    const want = targetScope === 'object' ? 'object' : targetScope;
    return schema.fields.filter((f) => Array.isArray(f.scopes) && f.scopes.includes(want));
  }

  function countModifiedForScope(targetScope = scope) {
    const sFields = scopeFields(targetScope);
    let n = 0;
    for (const f of sFields) {
      if (isModifiedAtScope(f.key, targetScope)) n += 1;
    }
    return n;
  }

  function matchesSearch(f, q) {
    if (!q) return true;
    const hay = [
      f.label || '',
      f.key || '',
      f.group || '',
      f.tab || '',
      ...(Array.isArray(f.aliases) ? f.aliases : []),
    ].join(' ').toLowerCase();
    return q.split(/\s+/).every((tok) => hay.includes(tok));
  }

  async function refresh({ forceSchema = false } = {}) {
    if (!visible) return;
    const plId = activePlateId();
    const prId = activePrinterId();
    const sel = selectedObj();
    if (!plId) {
      slicerState = null;
      render();
      return;
    }

    const nextKey = `${prId || ''}|${plId}`;
    loading = true;
    renderHeaderOnly();
    try {
      const promises = [];
      if (forceSchema || !schema || schemaKey !== nextKey) {
        const qs = new URLSearchParams();
        if (plId) qs.set('plate_id', plId);
        if (prId) qs.set('printer_id', prId);
        promises.push(apiGet(`/api/slicer/schema?${qs.toString()}`).then((d) => {
          if (d?.ok) {
            schema = d;
            schemaKey = nextKey;
            fieldByKey.clear();
            for (const f of d.fields || []) fieldByKey.set(f.key, f);
          }
        }));
      }
      const stQs = new URLSearchParams();
      if (plId) stQs.set('plate_id', plId);
      if (sel?.object_id != null) stQs.set('object_id', String(sel.object_id));
      promises.push(apiGet(`/api/slicer/state?${stQs.toString()}`).then((d) => {
        if (d?.ok) slicerState = d;
      }));
      await Promise.all(promises);
    } catch (err) {
      toast(`Failed to load slicer settings: ${err.message}`, 2400);
    } finally {
      loading = false;
      render();
    }
  }

  async function commitPatch(patchObj, successToast = null) {
    const plId = activePlateId();
    if (!plId) return;
    const sel = selectedObj();
    if (scope === 'object' && sel?.object_id == null) {
      toast('Select a part first to edit Part overrides', 1800);
      return;
    }
    try {
      const body = {
        plate_id: plId,
        scope,
        settings: patchObj,
      };
      if (scope === 'object') body.object_id = String(sel.object_id);
      const res = await apiPost('/api/plates/settings', body);
      if (res?.state) onStateUpdated?.(res.state);
      await refresh();
      if (successToast) toast(successToast, 1400);
    } catch (err) {
      toast(`Setting update failed: ${err.message}`, 2400);
      await refresh();
    }
  }

  async function applyPreset(presetId, keepOverrides = true) {
    const plId = activePlateId();
    if (!plId || !presetId) return;
    try {
      const res = await apiPost('/api/slicer/preset', {
        plate_id: plId,
        preset_id: presetId,
        keep_overrides: keepOverrides,
      });
      if (res?.state) onStateUpdated?.(res.state);
      await refresh({ forceSchema: true });
      toast(`Switched preset`, 1500);
    } catch (err) {
      toast(`Preset switch failed: ${err.message}`, 2400);
    }
  }

  async function resetCurrentScope() {
    const sFields = scopeFields(scope);
    const patch = {};
    for (const f of sFields) {
      if (isModifiedAtScope(f.key, scope)) patch[f.key] = null;
    }
    if (!Object.keys(patch).length) return;
    await commitPatch(patch, `Reset ${Object.keys(patch).length} setting(s)`);
  }

  function openCodeModal(field, currentVal) {
    codeModalField = field;
    const modal = $('slicer-code-modal');
    if (!modal) return;
    $('slicer-code-title').textContent = field.label || field.key;
    $('slicer-code-key').textContent = field.key;
    $('slicer-code-text').value = currentVal || '';
    modal.classList.remove('hidden');
    $('slicer-code-text').focus();
  }

  function closeCodeModal() {
    codeModalField = null;
    $('slicer-code-modal')?.classList.add('hidden');
  }

  function renderHeaderOnly() {
    const badge = $('ss-studio-ver');
    if (badge && schema?.studio_version) {
      badge.textContent = `BS ${schema.studio_version}`;
      badge.classList.remove('hidden');
    }
  }

  function render() {
    const host = $('settings-panel-host');
    if (!host) return;
    const st = getState();
    const sel = selectedObj();

    if (!st?.active_plate_id) {
      host.innerHTML = `<div class="ss-empty muted">Open a .3mf project to view and edit slicer settings.</div>`;
      return;
    }
    if (!schema || !slicerState) {
      host.innerHTML = `<div class="ss-empty muted">${loading ? 'Loading slicer settings…' : 'Settings unavailable for this file.'}</div>`;
      return;
    }

    // If user deselected a part while in Part scope, gracefully drop back to Project
    if (scope === 'object' && sel?.object_id == null) {
      scope = 'project';
    }

    const projModCount = countModifiedForScope('project');
    const plateModCount = countModifiedForScope('plate');
    const objModCount = sel?.object_id != null ? countModifiedForScope('object') : 0;
    const curModCount = scope === 'object' ? objModCount : (scope === 'plate' ? plateModCount : projModCount);

    const allScopeFields = scopeFields(scope);
    const q = searchQuery.trim().toLowerCase();

    // Determine available tabs for this scope
    const availTabs = [];
    if (scope !== 'plate') {
      const hasEss = allScopeFields.some((f) => f.tier === 'essential');
      if (hasEss) availTabs.push({ id: 'essentials', label: 'Essentials' });
      for (const t of (schema.tabs || [])) {
        if (t.id === 'essentials') continue;
        if (allScopeFields.some((f) => f.tab === t.id)) {
          availTabs.push(t);
        }
      }
      if (!availTabs.some((t) => t.id === activeTab)) {
        activeTab = availTabs[0]?.id || 'essentials';
      }
    }

    // Filter fields for display
    const getEffective = (k) => getValueForScope(k, scope);
    const visibleFields = allScopeFields.filter((f) => {
      if (q) {
        if (!matchesSearch(f, q)) return false;
      } else if (scope !== 'plate') {
        if (activeTab === 'essentials') {
          if (f.tier !== 'essential') return false;
        } else if (f.tab !== activeTab) {
          return false;
        }
        if (!showAdvanced && activeTab !== 'essentials' && f.tier === 'advanced') {
          if (!isModifiedAtScope(f.key, scope)) return false;
        }
      }
      if (modifiedOnly && !isModifiedAtScope(f.key, scope)) return false;
      if (!q && !evalDependsOn(f, getEffective)) return false;
      return true;
    });

    // Group visible fields preserving schema order
    const groups = [];
    const groupMap = new Map();
    for (const f of visibleFields) {
      const gname = f.group || 'General';
      let arr = groupMap.get(gname);
      if (!arr) {
        arr = [];
        groupMap.set(gname, arr);
        groups.push([gname, arr]);
      }
      arr.push(f);
    }

    // Build preset picker HTML (Project scope)
    let presetHtml = '';
    if (scope === 'project' && Array.isArray(schema.presets) && schema.presets.length) {
      const curPreset = slicerState.preset_id || '';
      const hasCur = schema.presets.some((p) => p.id === curPreset);
      const opts = hasCur || !curPreset
        ? schema.presets
        : [{ id: curPreset, label: curPreset.replace(/\s*@BBL.*$/, '') }, ...schema.presets];
      presetHtml = (
        `<div class="ss-preset-row">`
        + `<label class="ss-preset-lbl" for="ss-preset-sel">Preset</label>`
        + `<select id="ss-preset-sel" class="ss-select ss-preset-sel">`
        + opts.map((p) => `<option value="${escHtml(p.id)}"${p.id === curPreset ? ' selected' : ''}>${escHtml(p.label)}</option>`).join('')
        + `</select>`
        + `</div>`
      );
    }

    const partLbl = sel?.name ? (sel.name.length > 14 ? `${sel.name.slice(0, 13)}…` : sel.name) : 'Part';
    const partDis = sel?.object_id == null ? ' disabled title="Select a part on the plate to edit Part overrides"' : '';

    // Build category tabs HTML
    let tabsHtml = '';
    if (!q && scope !== 'plate' && availTabs.length > 1) {
      tabsHtml = (
        `<div class="ss-cat-tabs">`
        + availTabs.map((t) => `<button type="button" class="ss-cat-tab${t.id === activeTab ? ' active' : ''}" data-tab="${escHtml(t.id)}">${escHtml(t.label)}</button>`).join('')
        + `</div>`
      );
    }

    // Build grouped rows HTML
    const widgetCtx = { filaments: slicerState.filaments || [] };
    let bodyHtml = '';
    if (!groups.length) {
      bodyHtml = `<div class="ss-empty muted">${q ? `No settings match "${escHtml(searchQuery)}".` : (modifiedOnly ? 'No modified settings at this scope.' : 'No settings in this section.')}</div>`;
    } else {
      bodyHtml = groups.map(([gname, fields]) => {
        const rows = fields.map((f) => {
          const val = getValueForScope(f.key, scope);
          const mod = isModifiedAtScope(f.key, scope);
          const inh = inheritedSourceLabel(f.key, scope);
          const fullW = isFullWidthWidget(f);
          const childList = (scope !== 'object' && slicerState.child_overrides?.[f.key])
            ? slicerState.child_overrides[f.key].filter((c) => (scope === 'project' ? true : c.scope !== 'plate'))
            : [];
          const childBadge = childList.length
            ? `<button type="button" class="ss-child-pill" data-child-oid="${escHtml(childList[0].object_id || '')}" title="${escHtml(childList.map((c) => `${c.name}: ${c.value}`).join(', '))}">${childList.length} ${childList.length === 1 ? 'override' : 'overrides'}</button>`
            : '';
          const resetBtn = mod
            ? `<button type="button" class="ss-reset-btn" data-reset-key="${escHtml(f.key)}" title="Reset to inherited default">↺</button>`
            : '';
          const tip = f.tooltip ? ` title="${escHtml(f.tooltip)}"` : '';
          return (
            `<div class="ss-row${mod ? ' modified' : ''}${fullW ? ' full-width' : ''}">`
            + `<div class="ss-row-head"${tip}>`
            + `<span class="ss-lbl">${mod ? '<i class="ss-mod-dot"></i>' : ''}${escHtml(f.label)}</span>`
            + (inh ? `<span class="ss-inh-tag">${escHtml(inh)}</span>` : '')
            + childBadge
            + resetBtn
            + `</div>`
            + `<div class="ss-row-ctrl">${renderFieldControlHtml(f, val, widgetCtx)}</div>`
            + `</div>`
          );
        }).join('');
        return `<div class="ss-group"><div class="ss-group-title">${escHtml(gname)}</div>${rows}</div>`;
      }).join('');
    }

    const stale = slicerState.sliced === false;
    const verBadge = schema.studio_version ? `<span id="ss-studio-ver" class="badge ss-ver-badge" title="Reconciled against installed Bambu Studio ${escHtml(schema.studio_version)} · ${escHtml(schema.printer_model)}">BS ${escHtml(schema.studio_version)}</span>` : '';

    host.innerHTML = (
      `<div class="ss-sticky-top">`
      + `<div class="ss-scope-row">`
      + `<div class="ss-scope-seg" role="tablist" aria-label="Settings scope">`
      + `<button type="button" class="ss-scope-btn${scope === 'project' ? ' active' : ''}" data-scope="project">Project${projModCount ? ` <em>${projModCount}</em>` : ''}</button>`
      + `<button type="button" class="ss-scope-btn${scope === 'plate' ? ' active' : ''}" data-scope="plate">Plate${plateModCount ? ` <em>${plateModCount}</em>` : ''}</button>`
      + `<button type="button" class="ss-scope-btn${scope === 'object' ? ' active' : ''}" data-scope="object"${partDis}>${escHtml(partLbl)}${objModCount ? ` <em>${objModCount}</em>` : ''}</button>`
      + `</div>`
      + verBadge
      + `</div>`
      + `<div class="ss-search-row">`
      + `<input id="ss-search-inp" type="search" class="ss-search-inp" placeholder="Search ${schema.field_count || 500}+ settings…" value="${escHtml(searchQuery)}" />`
      + `<button type="button" id="ss-btn-mod" class="ss-chip${modifiedOnly ? ' active' : ''}" title="Show only modified settings">Mod (${curModCount})</button>`
      + (scope !== 'plate' ? `<button type="button" id="ss-btn-adv" class="ss-chip${showAdvanced ? ' active' : ''}" title="Show advanced settings">Adv</button>` : '')
      + `</div>`
      + presetHtml
      + tabsHtml
      + `</div>`
      + `<div id="ss-scroll-body" class="ss-scroll-body">${bodyHtml}</div>`
      + `<div class="ss-footer">`
      + `<button type="button" id="ss-btn-reset-all" class="mini"${curModCount ? '' : ' disabled'}>Reset (${curModCount})</button>`
      + `<button type="button" id="ss-btn-reslice" class="mini ss-reslice-btn${stale ? ' stale' : ''}">${stale ? 'Re-slice Plate' : 'Sliced ✓'}</button>`
      + `</div>`
    );

    bindInnerEvents(host);
  }

  function bindInnerEvents(host) {
    host.querySelectorAll('.ss-scope-btn').forEach((btn) => {
      btn.onclick = () => {
        if (btn.disabled) return;
        scope = btn.dataset.scope || 'project';
        render();
      };
    });

    const sInp = host.querySelector('#ss-search-inp');
    if (sInp) {
      sInp.addEventListener('input', () => {
        const pos = sInp.selectionStart;
        searchQuery = sInp.value;
        render();
        const nextInp = $('settings-panel-host')?.querySelector('#ss-search-inp');
        if (nextInp) {
          nextInp.focus();
          if (pos != null) nextInp.setSelectionRange(pos, pos);
        }
      });
    }

    const modBtn = host.querySelector('#ss-btn-mod');
    if (modBtn) modBtn.onclick = () => { modifiedOnly = !modifiedOnly; render(); };

    const advBtn = host.querySelector('#ss-btn-adv');
    if (advBtn) advBtn.onclick = () => { showAdvanced = !showAdvanced; render(); };

    const pSel = host.querySelector('#ss-preset-sel');
    if (pSel) pSel.onchange = () => applyPreset(pSel.value, true);

    host.querySelectorAll('.ss-cat-tab').forEach((btn) => {
      btn.onclick = () => { activeTab = btn.dataset.tab || 'essentials'; render(); };
    });

    const resetAllBtn = host.querySelector('#ss-btn-reset-all');
    if (resetAllBtn) resetAllBtn.onclick = () => resetCurrentScope();

    const resliceBtn = host.querySelector('#ss-btn-reslice');
    if (resliceBtn) resliceBtn.onclick = () => onStartSlice?.(activePlateId());

    const body = host.querySelector('#ss-scroll-body');
    if (body) {
      body.addEventListener('click', (e) => {
        const rbtn = e.target.closest('.ss-reset-btn');
        if (rbtn?.dataset.resetKey) {
          commitPatch({ [rbtn.dataset.resetKey]: null }, 'Reset to default');
          return;
        }
        const cbtn = e.target.closest('.ss-child-pill');
        if (cbtn?.dataset.childOid) {
          onFocusObject?.(cbtn.dataset.childOid);
          scope = 'object';
          refresh();
        }
      });

      bindFieldControlEvents(body, {
        getField: (k) => fieldByKey.get(k),
        getValue: (k) => getValueForScope(k, scope),
        onCommit: (k, v) => commitPatch({ [k]: v }),
        onOpenCodeEditor: (f, v) => openCodeModal(f, v),
      });
    }
  }

  function bindEvents() {
    $('slicer-code-close')?.addEventListener('click', closeCodeModal);
    $('slicer-code-cancel')?.addEventListener('click', closeCodeModal);
    $('slicer-code-save')?.addEventListener('click', async () => {
      if (!codeModalField) return;
      const key = codeModalField.key;
      const val = $('slicer-code-text')?.value ?? '';
      closeCodeModal();
      await commitPatch({ [key]: val }, `Saved ${key}`);
    });
  }

  function setVisible(on) {
    visible = Boolean(on);
    if (visible) refresh();
  }

  function onSelectionChanged() {
    if (!visible) return;
    const sel = selectedObj();
    if (scope === 'object' && sel?.object_id == null) scope = 'project';
    refresh();
  }

  function onWorkspaceStateChanged(forceSchema = false) {
    if (!visible) return;
    refresh({ forceSchema });
  }

  return {
    bindEvents,
    setVisible,
    refresh,
    onSelectionChanged,
    onWorkspaceStateChanged,
    isCodeModalOpen: () => Boolean($('slicer-code-modal') && !$('slicer-code-modal').classList.contains('hidden')),
    closeCodeModal,
  };
}
