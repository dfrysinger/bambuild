// Sub-Part Drill-In Controller — manages universal double-tap sub-region & rigid-group drill-in,
// hidden sub-region persistence/undo/restore, and sub-part lay-flat / face-align / context menu actions.

import { apiPost } from './shared/api.js';
import {
  assemblyObjKey,
  describeAssemblySelection,
  expandAssemblySelectionIds,
  showToast as toast,
} from './shared/utils.js';

const HIDDEN_SUBREGIONS_KEY = 'bam_hidden_subregions_v1';

export function createSubpartDrillController({
  getState,
  setState,
  getAsmMeta,
  getPrintMeta,
  asmView,
  printView,
  getFilamentStudio,
  getPlatesUI,
  getAsmTools,
  setCanvasMode,
  exitCanvasMode,
  enqueueAsmEdit,
  advanceContiguousStateRev,
  renderContextChip,
  renderPlateList,
  renderSaveStatusBar,
  updateUndoRedoBtns,
}) {
  let subPartSel = null; // { partId, partName, kind, label, tris, canHide, seedTri } | null
  let subPartDrillActive = false;
  let asmGroupDrillKey = null; // "oid:iid" when double-tapped into a single member of a Rigid Group
  let subPartUndoStack = []; // [{ partId, seedTri, tris, label }]

  function subRegionStorageKey() {
    // Stable fallback key for standalone non-project STLs (filename only — never volatile temp path/mtime!)
    const f = getState()?.assembly_file || '';
    const base = f.split('/').pop() || '';
    return base ? `file:${base}` : '';
  }

  function getSavedSubRegionItems() {
    const state = getState();
    if (state?.assembly_is_project) {
      return Array.isArray(state?.hidden_subregions) ? state.hidden_subregions.slice() : [];
    }
    const key = subRegionStorageKey();
    if (!key) return [];
    try {
      const all = JSON.parse(localStorage.getItem(HIDDEN_SUBREGIONS_KEY) || '{}');
      return Array.isArray(all[key]) ? all[key] : [];
    } catch (_) {
      return [];
    }
  }

  async function persistHiddenSubRegionItems(items) {
    const clean = Array.isArray(items) ? items : [];
    const state = getState();
    if (state?.assembly_is_project) {
      const origPlateId = state?.active_plate_id || null;
      const origFile = state?.file || null;
      state.hidden_subregions = clean;
      await enqueueAsmEdit(async () => {
        try {
          const d = await apiPost('/api/assembly/hidden-subregions', {
            plate_id: origPlateId,
            items: clean,
          });
          const curState = getState();
          if (d.state && curState?.file === origFile) {
            setState({ ...(curState || {}), ...d.state });
            advanceContiguousStateRev(d.state);
            renderSaveStatusBar();
            updateUndoRedoBtns();
          }
        } catch (_) {}
      });
      return;
    }
    const key = subRegionStorageKey();
    if (!key) return;
    try {
      const all = JSON.parse(localStorage.getItem(HIDDEN_SUBREGIONS_KEY) || '{}');
      if (clean.length) all[key] = clean;
      else delete all[key];
      const keys = Object.keys(all);
      while (keys.length > 25) delete all[keys.shift()];
      localStorage.setItem(HIDDEN_SUBREGIONS_KEY, JSON.stringify(all));
    } catch (_) {}
  }

  function resolvePartIdForSubRegion(item) {
    const parts = getAsmMeta()?.parts || [];
    if (item?.oid) {
      const iid = Number(item.iid || 0);
      const byObj = parts.find((p) => String(p.object_id ?? '') === String(item.oid) && Number(p.instance_id ?? 0) === iid);
      if (byObj) return byObj.id;
    }
    if (item?.part_id && asmView.partMeshes.has(item.part_id)) return item.part_id;
    if (item?.partId && asmView.partMeshes.has(item.partId)) return item.partId;
    return null;
  }

  function applySavedHiddenSubRegions({ resetUndo = true } = {}) {
    if (resetUndo) {
      subPartSel = null;
      subPartDrillActive = false;
      exitCanvasMode('subpart');
      subPartUndoStack = [];
      asmView.setSubRegionHighlight?.(null);
    }
    asmView.restoreAllHiddenSubRegions?.();
    const saved = getSavedSubRegionItems();
    for (const item of saved) {
      const pid = resolvePartIdForSubRegion(item);
      const seedTri = item?.seed_tri ?? item?.seedTri;
      const nTris = Number(item?.n_tris ?? item?.nTris ?? 0);
      if (!pid || seedTri == null) continue;
      if (nTris && asmView.getPartTriCount?.(pid) !== nTris) continue;
      const reg = asmView.pickSubRegionBySeed?.(pid, seedTri);
      if (reg?.tris?.length && reg.canHide) {
        asmView.hideSubRegionTriangles?.(pid, reg.tris);
      }
    }
  }

  function exitSubPartDrill() {
    if (!subPartDrillActive && !subPartSel) return;
    subPartDrillActive = false;
    subPartSel = null;
    exitCanvasMode('subpart');
    asmView.setSubRegionHighlight?.(null);
    printView.setSubRegionHighlight?.(null);
    renderContextChip();
    getPlatesUI()?.renderSelectionUI?.();
  }

  function enterSubPartAt(cx, cy, world = null) {
    const state = getState();
    const w = world || (state?.world === 'print' ? 'print' : 'assembly');
    if (w === 'print' && state?.plate_view !== '3d_model') return false;
    const view = w === 'print' ? printView : asmView;
    const reg = view.pickSubRegionAtClient?.(cx, cy);
    if (!reg) return false;
    getFilamentStudio()?.closePopover?.();
    // Stage 1 double-tap drill-in: if a Rigid Group is currently selected in Assembly View,
    // double-tapping a member first drills into that individual member part (double-tap again for faces)!
    const asmMeta = getAsmMeta();
    if (w === 'assembly' && state?.assembly_is_project && asmMeta?.parts) {
      const groups = Array.isArray(state?.assembly_groups) ? state.assembly_groups : [];
      const selDesc = describeAssemblySelection([...asmView.selectedIds], asmMeta.parts, groups);
      const hitPart = asmMeta.parts.find((p) => p.id === reg.partId);
      const hitKey = assemblyObjKey(hitPart);
      if (selDesc.activeGroup && hitKey && asmGroupDrillKey !== hitKey) {
        asmGroupDrillKey = hitKey;
        const memberIds = expandAssemblySelectionIds([reg.partId], asmMeta.parts, groups, { drilledObjKey: hitKey });
        asmView.selectParts(memberIds);
        if (navigator.vibrate) navigator.vibrate(10);
        getFilamentStudio()?.renderAll?.();
        renderPlateList();
        renderContextChip();
        toast(`Drilled into ${reg.partName} · double-tap again for faces`, 1600);
        return true;
      }
    }
    setCanvasMode('subpart');
    subPartDrillActive = true;
    subPartSel = { ...reg, world: w };
    view.selectParts([reg.partId]);
    view.setSubRegionHighlight?.(reg.partId, reg.tris);
    if (navigator.vibrate) navigator.vibrate(12);
    renderContextChip();
    getPlatesUI()?.renderSelectionUI?.();
    updateUndoRedoBtns();
    return true;
  }

  function handleSubPartTap(cx, cy, world = null) {
    if (!subPartDrillActive) return;
    const state = getState();
    const w = world || subPartSel?.world || (state?.world === 'print' ? 'print' : 'assembly');
    const view = w === 'print' ? printView : asmView;
    const reg = view.pickSubRegionAtClient?.(cx, cy);
    if (!reg) {
      exitSubPartDrill();
      return;
    }
    // Scoped strictly to one part at a time: tapping a different part exits sub-selection and selects that part!
    if (subPartSel?.partId && reg.partId !== subPartSel.partId) {
      exitSubPartDrill();
      view.cb?.onSelectPart?.(reg.partId, false);
      return;
    }
    subPartSel = { ...reg, world: w };
    view.selectParts([reg.partId]);
    view.setSubRegionHighlight?.(reg.partId, reg.tris);
    renderContextChip();
  }

  function startAlignFromSubPart() {
    if (!subPartSel?.partId || !subPartSel.pointWorld || !subPartSel.normalWorld) return;
    const pickA = {
      partId: subPartSel.partId,
      objectId: subPartSel.objectId ?? null,
      instanceId: subPartSel.instanceId ?? 0,
      partName: subPartSel.partName || 'Part',
      pointWorld: subPartSel.pointWorld,
      normalWorld: subPartSel.normalWorld,
      pointCad: subPartSel.pointCad,
      normalCad: subPartSel.normalCad,
    };
    exitSubPartDrill();
    getAsmTools()?.openSnapMode?.('face', [pickA.partId], pickA);
  }

  async function layFlatFromSubPart() {
    if (!subPartSel?.partId || !subPartSel.normalCad) return;
    const { partId, normalCad, world } = subPartSel;
    exitSubPartDrill();
    await getAsmTools()?.layFaceFlatOneShot?.([partId], normalCad, world);
  }

  function hideSelectedSubRegion() {
    if (!subPartSel?.partId || !subPartSel.tris?.length || !subPartSel.canHide) return;
    const state = getState();
    const { partId, tris, label, seedTri } = subPartSel;
    const nTris = asmView.getPartTriCount?.(partId) || 0;
    const metaP = (getAsmMeta()?.parts || []).find((p) => p.id === partId);
    const oid = metaP?.object_id != null ? String(metaP.object_id) : partId;
    const iid = Number(metaP?.instance_id ?? 0);
    if (asmView.hideSubRegionTriangles?.(partId, tris)) {
      if (!state?.assembly_is_project) {
        subPartUndoStack.push({ partId, oid, iid, seedTri, tris, label, nTris });
      }
      const saved = getSavedSubRegionItems();
      saved.push({ oid, iid, seed_tri: seedTri, n_tris: nTris, part_id: partId });
      persistHiddenSubRegionItems(saved);
      subPartDrillActive = false;
      subPartSel = null;
      exitCanvasMode('subpart');
      asmView.setSubRegionHighlight?.(null);
      toast(`Hid ${label.toLowerCase()} (Assembly View only)`, 1500);
      renderContextChip();
      updateUndoRedoBtns();
    }
  }

  function undoHiddenSubRegion() {
    const last = subPartUndoStack.pop();
    if (!last) return false;
    asmView.unhideSubRegionTriangles?.(last.partId, last.tris);
    const saved = getSavedSubRegionItems();
    const idx = saved.findLastIndex((s) => (
      String(s.oid || s.part_id || s.partId || '') === String(last.oid || last.partId)
      && Number(s.seed_tri ?? s.seedTri) === Number(last.seedTri)
    ));
    if (idx >= 0) {
      saved.splice(idx, 1);
      persistHiddenSubRegionItems(saved);
    }
    toast(`Restored ${last.label?.toLowerCase() || 'sub-part'}`, 1400);
    renderContextChip();
    updateUndoRedoBtns();
    return true;
  }

  function restorePartSubRegions(partId) {
    if (!partId) return;
    const metaP = (getAsmMeta()?.parts || []).find((p) => p.id === partId);
    const oid = metaP?.object_id != null ? String(metaP.object_id) : partId;
    const iid = Number(metaP?.instance_id ?? 0);
    asmView.restoreAllHiddenSubRegions?.(partId);
    subPartUndoStack = subPartUndoStack.filter((x) => x.partId !== partId);
    const saved = getSavedSubRegionItems().filter((s) => !(
      (s.oid && String(s.oid) === oid && Number(s.iid ?? 0) === iid)
      || s.part_id === partId
      || s.partId === partId
    ));
    persistHiddenSubRegionItems(saved);
    toast('Restored hidden sub-parts', 1400);
    renderContextChip();
    updateUndoRedoBtns();
  }

  function getChipConfig(world, swBtn) {
    if (!subPartDrillActive || !subPartSel) return null;
    const state = getState();
    const filamentStudio = getFilamentStudio();
    const asmTools = getAsmTools();
    const pid = subPartSel.partId;
    if (world === 'assembly') {
      const pName = subPartSel.partName || (getAsmMeta()?.parts || []).find((p) => p.id === pid)?.name || 'Part';
      const isProj = Boolean(state?.assembly_is_project);
      const isRemovableTab = subPartSel.kind === 'shell' || subPartSel.kind === 'tab';
      let primaryAct = null;
      if (isRemovableTab && subPartSel.canHide) {
        primaryAct = {
          label: 'Hide',
          title: 'Hide this shell/tab in Assembly View only (Print View untouched)',
          onClick: () => hideSelectedSubRegion(),
        };
      } else if (isProj && subPartSel.pointWorld && subPartSel.normalWorld) {
        primaryAct = {
          label: 'Align Face',
          title: 'Use this face as Face A and tap a target face to mate',
          onClick: () => startAlignFromSubPart(),
        };
      } else if (subPartSel.canHide) {
        primaryAct = {
          label: 'Hide',
          title: 'Hide this region in Assembly View only',
          onClick: () => hideSelectedSubRegion(),
        };
      }
      return {
        dotBg: '#38bdf8',
        label: `${pName} · ${subPartSel.label}`,
        act: primaryAct,
        onMore: () => asmTools?.openSubPartContextMenu?.(subPartSel, {
          onAlignFace: isProj ? () => startAlignFromSubPart() : null,
          onLayFlat: isProj ? () => layFlatFromSubPart() : null,
          onHide: subPartSel.canHide ? () => hideSelectedSubRegion() : null,
          onRestore: () => { exitSubPartDrill(); restorePartSubRegions(pid); },
          onColor: () => {
            exitSubPartDrill();
            const first = filamentStudio.describePartFilament(pid);
            filamentStudio.openPopover(swBtn, {
              anchorKey: 'selection',
              targetIds: [pid],
              title: `Filament for ${pName}`,
              excludeKey: first.key,
            });
          },
          onSelectPart: () => exitSubPartDrill(),
        }),
        onClear: () => exitSubPartDrill(),
      };
    }
    if (world === 'print') {
      const platesUI = getPlatesUI();
      const pName = subPartSel.partName || (getPrintMeta()?.parts || []).find((p) => p.id === pid)?.name || 'Part';
      const objIds = platesUI?.expandObjectIds ? platesUI.expandObjectIds(pid) : [pid];
      return {
        dotBg: '#38bdf8',
        label: `${pName} · ${subPartSel.label}`,
        act: subPartSel.normalCad ? {
          label: 'Lay Flat',
          title: 'Rotate part so this face sits flat on the build plate',
          onClick: () => layFlatFromSubPart(),
        } : null,
        onMore: () => asmTools?.openSubPartContextMenu?.(subPartSel, {
          onLayFlat: subPartSel.normalCad ? () => layFlatFromSubPart() : null,
          onColor: () => {
            exitSubPartDrill();
            const first = filamentStudio.describePartFilament(objIds[0], 'print');
            filamentStudio.openPopover(swBtn, {
              world: 'print',
              anchorKey: 'print-selection',
              targetIds: objIds,
              title: `Filament for ${pName}`,
              excludeKey: first.key,
            });
          },
          onSelectPart: () => exitSubPartDrill(),
        }),
        onClear: () => exitSubPartDrill(),
      };
    }
    return null;
  }

  return {
    isActive: () => subPartDrillActive,
    getSelection: () => subPartSel,
    getGroupDrillKey: () => asmGroupDrillKey,
    clearGroupDrillKey: () => { asmGroupDrillKey = null; },
    hasUndo: () => subPartUndoStack.length > 0,
    persistHiddenSubRegionItems,
    applySavedHiddenSubRegions,
    exitSubPartDrill,
    enterSubPartAt,
    handleSubPartTap,
    startAlignFromSubPart,
    layFlatFromSubPart,
    hideSelectedSubRegion,
    undoHiddenSubRegion,
    restorePartSubRegions,
    getChipConfig,
  };
}
