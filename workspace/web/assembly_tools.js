// BamBuild — Assembly View Tools (Tiers 1-3):
//   Tier 1: 3D Pose Dock (Move X/Y/Z, Rotate RX/RY/RZ, Reset) + Assembly Part Context Menu
//   Tier 2: Face-to-Face & Point-to-Point Snap + Universal 3D Measure Tool (Assembly & Model)
//   Tier 3: BambuStudio `Metadata/assembly_step.json` Build Guide Step Player
import * as THREE from 'three';
import { escHtml as escapeHtml, safeCssColor, describeAssemblySelection, expandAssemblySelectionIds } from './shared/utils.js';
import {
  worldToCad,
  radialSnapStepDeg,
  snapAngleDeg,
  TOUCH_DRAG_LIFT_PX,
  TOUCH_DRAG_LIFT_MS,
  touchDragLiftPx,
} from './shared/cad_coords.js';
import { apiPost } from './shared/api.js';
import {
  buildBasisFromDominantDirCad,
  computeSmartMateRotationRad,
  computeSlotCenterGap,
  projectHullBoundsCad,
  projectCirclesCad,
  projectSeamsCad,
  findHoleAlignments,
  solveMatedPlaneSnap,
} from './three/snap_geometry.js';

export function createAssemblyTools(opts) {
  const {
    $, getState, getAsmMeta, getPrintMeta, asmView, printView, toast,
    onStateUpdated, onReloadAssembly, onCommitPrintTransform,
    onOpenColorPicker, onJumpToPlate,
    renderContextChip, onRenderAssemblyPanels, onRenderPrintSelectionUI,
    enqueueAsmEdit, onSnapChanged, getDrilledObjKey, isMultiSelectMode, isSubPartMode,
    onCanvasModeChange, onCanvasModeExit, onHudToolStateChange,
  } = opts;

  // Universal 3-Axis Rotate / Lay Flat / Z-Lift Gizmo state (works in Assembly & Print Model views!)
  let poseDockOpen = false;
  let poseWorld = 'assembly'; // 'assembly' | 'print'
  let posePartIds = [];
  let poseQuat = new THREE.Quaternion(); // accumulated world-pinned CAD rotation
  let poseDz = 0; // accumulated CAD Z lift (Assembly View)
  let poseLastDropDz = 0; // exact bed-drop delta (Print Model View)
  let posePivotCad = null;
  let poseLayFlatPick = false;
  let poseDragBaseQuat = null;
  let poseDragBaseDz = 0;
  let ctxMenuOpen = false;

  // Tier 2A: One-job Face-to-Face & Point-to-Point Alignment state ('face' | 'point' | null)
  let snapMode = null;
  let snapMovingIds = [];
  let snapPickA = null; // pick on moving part
  let snapProfileA = null; // coplanar face & footprint geometry for moving part A
  let snapRotState = null;

  // Tier 2B: Universal Measure state (works in both Assembly & Print Model views)
  let measureOpen = false;
  let measureSnap = true;
  let measureA = null;
  let measureB = null;
  let measureDrag = null; // { slot: 'A'|'B', prevHit, lastSnapKey, lastHit, isTouch }

  // Tier 3: Assembly Steps walkthrough state
  let stepsOpen = false;
  let stepsList = [];
  let stepIdx = 0;

  function activeView() {
    const st = getState();
    return st?.world === 'assembly' ? asmView : printView;
  }

  function isPickModeActive() {
    return Boolean(measureOpen || snapMode || (poseDockOpen && poseLayFlatPick));
  }

  function metaForWorld(world) {
    return world === 'print' ? getPrintMeta?.() : getAsmMeta?.();
  }

  function viewForWorld(world) {
    return world === 'print' ? printView : asmView;
  }

  function expandObjectIdsForWorld(ids, world = 'assembly') {
    const meta = metaForWorld(world);
    const parts = meta?.parts || [];
    if (world === 'assembly') {
      const st = getState();
      const groups = st?.assembly_is_project && Array.isArray(st?.assembly_groups) ? st.assembly_groups : [];
      const drilledObjKey = getDrilledObjKey?.() || null;
      return expandAssemblySelectionIds(ids, parts, groups, { drilledObjKey });
    }
    return expandAssemblySelectionIds(ids, parts, []);
  }

  function expandAsmObjectIds(ids) {
    return expandObjectIdsForWorld(ids, 'assembly');
  }

  function buildObjectTargetsForWorld(partIds, world = 'assembly') {
    const meta = metaForWorld(world);
    const parts = meta?.parts || [];
    const seen = new Set();
    const out = [];
    for (const pid of (partIds || [])) {
      const p = parts.find((x) => x.id === pid);
      if (!p || p.object_id == null) continue;
      const iid = p.instance_id ?? 0;
      const k = `${p.object_id}:${iid}`;
      if (seen.has(k)) continue;
      seen.add(k);
      out.push({ part_id: pid, object_id: String(p.object_id), instance_id: iid });
    }
    return out;
  }

  function buildObjectTargets(partIds) {
    return buildObjectTargetsForWorld(partIds, 'assembly');
  }

  function computeGroupCenterCadForWorld(partIds, world = 'assembly') {
    const view = viewForWorld(world);
    const sp = view?._computePartsWorldSphere?.(partIds);
    if (sp?.center && view?.originOffset) {
      const c = worldToCad(sp.center.x, sp.center.y, sp.center.z, view.originOffset);
      return [
        +c.x.toFixed(3),
        +c.y.toFixed(3),
        +c.z.toFixed(3),
      ];
    }
    const meta = metaForWorld(world);
    const idSet = new Set(partIds || []);
    let minX = Infinity, minY = Infinity, minZ = Infinity;
    let maxX = -Infinity, maxY = -Infinity, maxZ = -Infinity;
    for (const p of (meta?.parts || [])) {
      if (!idSet.has(p.id) || !Array.isArray(p.bbox) || p.bbox.length < 6) continue;
      minX = Math.min(minX, p.bbox[0]); minY = Math.min(minY, p.bbox[1]); minZ = Math.min(minZ, p.bbox[2]);
      maxX = Math.max(maxX, p.bbox[3]); maxY = Math.max(maxY, p.bbox[4]); maxZ = Math.max(maxZ, p.bbox[5]);
    }
    if (!Number.isFinite(minX)) return [0, 0, 0];
    return [(minX + maxX) * 0.5, (minY + maxY) * 0.5, (minZ + maxZ) * 0.5];
  }

  function syncHudToolButtons() {
    const st = getState();
    const inAsm = Boolean(st?.world === 'assembly' && st?.has_assembly_world);
    const inPrintModel = Boolean(st?.world === 'print' && st?.has_print_world && st?.plate_view === '3d_model');
    const mBtn = $('btn-hud-measure');
    if (mBtn) {
      mBtn.classList.toggle('hidden', !(inAsm || inPrintModel));
      mBtn.classList.toggle('active', measureOpen);
    }
    const sBtn = $('btn-hud-steps');
    if (sBtn) {
      const nParts = getAsmMeta()?.parts?.length || 0;
      sBtn.classList.toggle('hidden', !(inAsm && nParts > 1));
      sBtn.classList.toggle('active', stepsOpen);
    }
    onHudToolStateChange?.();
  }

  function closeAllModes({ keep = null } = {}) {
    if (keep !== 'ctx') closeContextMenu();
    if (keep !== 'pose' && poseDockOpen) closePoseDock({ revert: true });
    if (keep !== 'snap' && snapMode) closeSnapMode({ revert: true });
    if (keep !== 'measure' && measureOpen) closeMeasureMode();
    if (keep !== 'steps' && stepsOpen) closeStepsMode();
    if (keep === null) {
      if (snapRotState) {
        snapRotState = null;
        asmView.revertAssemblePreview?.();
      }
      $('asm-snap-rot-handle')?.classList.add('hidden');
      $('z-rot-rings')?.classList.add('hidden');
      $('z-rot-hud')?.classList.add('hidden');
      hideHingeHandles();
    }
  }

  // ==================== TIER 1: ASSEMBLY PART CONTEXT MENU ====================

  function closeContextMenu() {
    const menu = $('asm-ctx-menu');
    if (menu) menu.classList.add('hidden');
    ctxMenuOpen = false;
  }

  function openContextMenu(partId) {
    const st = getState();
    if (st?.world !== 'assembly') return;
    const menu = $('asm-ctx-menu');
    if (!menu) return;
    const ids = asmView.selectedIds.size > 0 && (!partId || asmView.selectedIds.has(partId))
      ? [...asmView.selectedIds]
      : (partId ? [partId] : []);
    if (!ids.length) return;
    const meta = getAsmMeta();
    const p0 = (meta?.parts || []).find((p) => p.id === ids[0]);
    const isProj = Boolean(st?.assembly_is_project);
    const groups = Array.isArray(st?.assembly_groups) ? st.assembly_groups : [];
    const selDesc = describeAssemblySelection(ids, meta?.parts || [], groups);
    const activeGroup = selDesc.activeGroup;
    const title = activeGroup
      ? activeGroup.name
      : (selDesc.objKeys.length > 1 ? `${selDesc.objKeys.length} parts` : (p0?.name || 'Part'));
    const hiddenSet = new Set(st?.hidden_parts || []);
    const allHidden = ids.every((id) => hiddenSet.has(id));
    const swHex = p0?.color_hex || '#8e9089';
    const plateBadge = activeGroup
      ? `Group · ${activeGroup.members.length} parts`
      : (p0?.plate_num != null ? `Plate ${p0.plate_num}` : 'Assembly');

    menu.innerHTML = `
      <div class="pcm-head"><strong>${escapeHtml(title)}</strong><span>${escapeHtml(plateBadge)}</span></div>
      <button class="pcm-item" data-act="color"><span>Color / Filament…</span><span class="pcm-swatch-dot" style="background:${safeCssColor(swHex)}"></span></button>
      ${isProj ? `
        <button class="pcm-item" data-act="pose"><span>Rotate / Lay Flat…</span><span class="pcm-hint">↻</span></button>
        <button class="pcm-item" data-act="snap-face"><span>Align Face-to-Face…</span><span class="pcm-hint">◫</span></button>
        <button class="pcm-item" data-act="snap-point"><span>Align Point-to-Point…</span><span class="pcm-hint">◎</span></button>
      ` : ''}
      ${isProj && selDesc.canGroup ? `<button class="pcm-item sep" data-act="group-create"><span>Group ${selDesc.objKeys.length} Parts</span><span class="pcm-hint">⊞</span></button>` : ''}
      ${isProj && activeGroup ? `
        <button class="pcm-item sep" data-act="group-rename"><span>Rename Group…</span><span class="pcm-hint">✎</span></button>
        <button class="pcm-item" data-act="group-ungroup"><span>Ungroup</span><span class="pcm-hint">⊟</span></button>
      ` : ''}
      ${p0?.plate_num != null ? `<button class="pcm-item sep" data-act="jump-plate"><span>Open on Plate ${p0.plate_num}</span><span class="pcm-hint">›</span></button>` : ''}
      <button class="pcm-item ${p0?.plate_num == null ? 'sep' : ''}" data-act="isolate"><span>Isolate</span><span class="pcm-hint">◉</span></button>
      <button class="pcm-item" data-act="hide"><span>${allHidden ? 'Show' : 'Hide'}</span><span class="pcm-hint">👁</span></button>
      ${isProj ? `<button class="pcm-item sep" data-act="reset-pose"><span>Reset Pose</span><span class="pcm-hint">↺</span></button>` : ''}
    `;
    menu.classList.remove('hidden');
    ctxMenuOpen = true;

    menu.querySelectorAll('.pcm-item').forEach((btn) => {
      btn.onclick = async (e) => {
        e.stopPropagation();
        const act = btn.dataset.act;
        closeContextMenu();
        if (act === 'color') {
          onOpenColorPicker?.(ids, $('btn-chip-swatch') || menu);
        } else if (act === 'pose') {
          openPoseDock(ids);
        } else if (act === 'snap-face') {
          openSnapMode('face', ids);
        } else if (act === 'snap-point') {
          openSnapMode('point', ids);
        } else if (act === 'group-create') {
          await groupSelectedParts(ids);
        } else if (act === 'group-rename' && activeGroup) {
          await renameAssemblyGroup(activeGroup.id);
        } else if (act === 'group-ungroup' && activeGroup) {
          await ungroupAssemblyGroup(activeGroup.id);
        } else if (act === 'jump-plate' && p0?.plate_num != null) {
          onJumpToPlate?.(p0.plate_num, p0.object_id);
        } else if (act === 'isolate') {
          const allIds = (getAsmMeta()?.parts || []).map((x) => x.id);
          const keep = new Set(ids);
          const others = allIds.filter((id) => !keep.has(id));
          const alreadyIso = others.length > 0 && others.every((id) => hiddenSet.has(id));
          const nextHid = alreadyIso ? [] : others;
          st.hidden_parts = nextHid;
          asmView.setHiddenParts(nextHid);
          onRenderAssemblyPanels?.();
          renderContextChip?.();
        } else if (act === 'hide') {
          const nextHid = new Set(st.hidden_parts || []);
          if (allHidden) { for (const id of ids) nextHid.delete(id); }
          else { for (const id of ids) nextHid.add(id); }
          st.hidden_parts = [...nextHid];
          asmView.setHiddenParts(st.hidden_parts);
          onRenderAssemblyPanels?.();
          renderContextChip?.();
        } else if (act === 'reset-pose') {
          await commitAssembleTransforms(
            buildObjectTargets(expandAsmObjectIds(ids)).map((t) => ({ ...t, reset: true })),
            'Reset part pose',
          );
        }
      };
    });
  }

  function openSubPartContextMenu(subSel, {
    onAlignFace = null,
    onLayFlat = null,
    onHide = null,
    onRestore = null,
    onColor = null,
    onSelectPart = null,
  } = {}) {
    if (!subSel?.partId) return;
    const menu = $('asm-ctx-menu');
    if (!menu) return;
    const st = getState();
    const isProj = Boolean(st?.assembly_is_project);
    const inAsm = subSel.world !== 'print';
    const meta = metaForWorld(inAsm ? 'assembly' : 'print');
    const p0 = (meta?.parts || []).find((p) => p.id === subSel.partId);
    const swHex = p0?.color_hex || '#8e9089';
    const hidTris = inAsm ? (asmView.getPartHiddenTriCount?.(subSel.partId) || 0) : 0;

    menu.innerHTML = `
      <div class="pcm-head"><strong>${escapeHtml(subSel.partName || 'Part')}</strong><span>${escapeHtml(subSel.label || 'Sub-part')}</span></div>
      ${inAsm && isProj && onAlignFace ? `<button class="pcm-item" data-act="align-face"><span>Align Face-to-Face…</span><span class="pcm-hint">◫</span></button>` : ''}
      ${onLayFlat && (inAsm ? isProj : true) ? `<button class="pcm-item" data-act="lay-flat"><span>Lay Face Flat</span><span class="pcm-hint">⤓</span></button>` : ''}
      ${inAsm && subSel.canHide && onHide ? `<button class="pcm-item" data-act="hide-sub"><span>Hide ${escapeHtml(subSel.label || 'Sub-part')}</span><span class="pcm-hint">👁</span></button>` : ''}
      ${inAsm && hidTris > 0 && onRestore ? `<button class="pcm-item" data-act="restore-sub"><span>Restore Hidden Sub-Parts</span><span class="pcm-hint">↺</span></button>` : ''}
      ${onColor ? `<button class="pcm-item sep" data-act="color-part"><span>Color / Filament…</span><span class="pcm-swatch-dot" style="background:${safeCssColor(swHex)}"></span></button>` : ''}
      ${onSelectPart ? `<button class="pcm-item" data-act="whole-part"><span>Select Whole Part</span><span class="pcm-hint">⬚</span></button>` : ''}
    `;
    menu.classList.remove('hidden');
    ctxMenuOpen = true;

    menu.querySelectorAll('.pcm-item').forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        const act = btn.dataset.act;
        closeContextMenu();
        if (act === 'align-face') onAlignFace?.();
        else if (act === 'lay-flat') onLayFlat?.();
        else if (act === 'hide-sub') onHide?.();
        else if (act === 'restore-sub') onRestore?.();
        else if (act === 'color-part') onColor?.();
        else if (act === 'whole-part') onSelectPart?.();
      };
    });
  }

  async function layFaceFlatOneShot(partIds, normalCad, world = null) {
    if (!Array.isArray(normalCad) || normalCad.length < 3) return;
    const st = getState();
    const targetWorld = world || (st?.world === 'print' ? 'print' : 'assembly');
    if (targetWorld === 'assembly' && !st?.assembly_is_project) {
      toast('Lay Flat is available on .3mf projects', 2200);
      return;
    }
    const expanded = expandObjectIdsForWorld(partIds, targetWorld);
    if (!expanded.length) return;
    const nCur = new THREE.Vector3(...normalCad).normalize();
    const down = new THREE.Vector3(0, 0, -1);
    const qFlat = new THREE.Quaternion();
    const dot = nCur.dot(down);
    if (dot < -0.9999) {
      qFlat.setFromAxisAngle(new THREE.Vector3(1, 0, 0), Math.PI);
    } else if (dot < 0.9999) {
      qFlat.setFromUnitVectors(nCur, down);
    }
    const pivot = computeGroupCenterCadForWorld(expanded, targetWorld);
    const view = viewForWorld(targetWorld);
    const res = view.previewAssembleTransform(expanded, {
      quatCad: [qFlat.x, qFlat.y, qFlat.z, qFlat.w],
      pivotCad: pivot,
      dropToBed: targetWorld === 'print',
    });
    const dz = targetWorld === 'print' ? (Number(res?.dzDropMm) || 0) : 0;
    const tgts = buildObjectTargetsForWorld(expanded, targetWorld);
    const payload = tgts.map((t) => ({
      ...t,
      quat: [
        Number(qFlat.x.toFixed(6)),
        Number(qFlat.y.toFixed(6)),
        Number(qFlat.z.toFixed(6)),
        Number(qFlat.w.toFixed(6)),
      ],
      pivot,
      dz_mm: Number(dz.toFixed(4)),
    }));
    view.commitAssemblePreview();
    if (targetWorld === 'print') {
      await onCommitPrintTransform?.(payload);
      toast('Laid face flat on plate', 1500);
    } else {
      await commitAssembleTransforms(payload, 'Laid face flat');
    }
  }

  async function persistAssemblyGroups(nextGroups, successMsg = null) {
    const st = getState();
    if (!st?.assembly_is_project) return null;
    const run = async () => {
      try {
        const res = await apiPost('/api/assembly/groups', {
          plate_id: st.active_plate_id || null,
          groups: nextGroups,
        });
        if (res.state) {
          onStateUpdated?.(res.state);
        }
        renderContextChip?.();
        if (successMsg) toast(successMsg, 1600);
        return res;
      } catch (err) {
        toast(`Group update failed: ${err.message}`, 2600);
        return null;
      }
    };
    return typeof enqueueAsmEdit === 'function' ? enqueueAsmEdit(run) : run();
  }

  async function groupSelectedParts(partIds = null) {
    const st = getState();
    const meta = getAsmMeta();
    const ids = partIds?.length ? partIds : [...asmView.selectedIds];
    const curGroups = Array.isArray(st?.assembly_groups) ? st.assembly_groups : [];
    const desc = describeAssemblySelection(ids, meta?.parts || [], curGroups);
    if (desc.members.length < 2) {
      toast('Select 2 or more parts to group', 1800);
      return;
    }
    const newMemberKeys = new Set(desc.objKeys);
    // Remove these members from any prior group (disbanding groups that drop below 2 members)
    const kept = [];
    for (const g of curGroups) {
      const rem = (g.members || []).filter((m) => !newMemberKeys.has(`${m.oid}:${Number(m.iid ?? 0)}`));
      if (rem.length >= 2) kept.push({ ...g, members: rem });
    }
    const gid = `grp_${Date.now().toString(36)}`;
    const gName = `Group ${kept.length + 1}`;
    kept.push({
      id: gid,
      name: gName,
      members: desc.members.map((m) => ({ oid: m.oid, iid: m.iid })),
    });
    await persistAssemblyGroups(kept, `Grouped ${desc.members.length} parts as "${gName}"`);
  }

  async function ungroupAssemblyGroup(groupId) {
    const st = getState();
    const curGroups = Array.isArray(st?.assembly_groups) ? st.assembly_groups : [];
    const target = curGroups.find((g) => g.id === groupId);
    if (!target) return;
    const next = curGroups.filter((g) => g.id !== groupId);
    await persistAssemblyGroups(next, `Ungrouped "${target.name}"`);
  }

  async function renameAssemblyGroup(groupId) {
    const st = getState();
    const curGroups = Array.isArray(st?.assembly_groups) ? st.assembly_groups : [];
    const target = curGroups.find((g) => g.id === groupId);
    if (!target) return;
    const nextName = window.prompt('Rename assembly group:', target.name || 'Group');
    if (!nextName || !nextName.trim() || nextName.trim() === target.name) return;
    const next = curGroups.map((g) => (g.id === groupId ? { ...g, name: nextName.trim().slice(0, 64) } : g));
    await persistAssemblyGroups(next, `Renamed group to "${nextName.trim()}"`);
  }

  document.addEventListener('pointerdown', (e) => {
    if (!ctxMenuOpen) return;
    const menu = $('asm-ctx-menu');
    if (menu && !menu.contains(e.target)) closeContextMenu();
  }, true);

  async function commitAssembleTransforms(transforms, successMsg = null, { resetAll = false } = {}) {
    const st = getState();
    if (!st?.assembly_is_project) return null;
    const run = async () => {
      try {
        const res = await apiPost('/api/assembly/transform', {
          plate_id: st.active_plate_id || null,
          transforms,
          reset_all: resetAll,
        });
        if (res.state) {
          await onReloadAssembly?.(res.state, res.assembly_meta || null);
        }
        if (successMsg) toast(successMsg, 1800);
        return res;
      } catch (err) {
        toast(`Assembly update failed: ${err.message}`, 2800);
        return null;
      }
    };
    return typeof enqueueAsmEdit === 'function' ? enqueueAsmEdit(run) : run();
  }

  // ==================== TIER 1: UNIVERSAL DIRECT-MANIPULATION 3-RING ROTATE & LAY FLAT ====================

  function hasPoseChanges() {
    if (!poseDockOpen) return false;
    const identityDot = Math.abs(poseQuat.w);
    return (1 - identityDot) > 1e-5 || Math.abs(poseDz) > 1e-3;
  }

  function syncPoseGizmoVisibility() {
    const view = viewForWorld(poseWorld);
    if (!view) return;
    if (!poseDockOpen || poseLayFlatPick || !posePartIds.length) {
      view.hideTransformGizmo?.();
    } else {
      view.showTransformGizmo?.(posePartIds, { showZLift: poseWorld === 'assembly' });
    }
  }

  function openPoseDock(ids, world = null) {
    const st = getState();
    const targetWorld = world || (st?.world === 'print' ? 'print' : 'assembly');
    if (targetWorld === 'assembly' && !st?.assembly_is_project) {
      toast('3D rotation is available on .3mf projects', 2200);
      return;
    }
    const view = viewForWorld(targetWorld);
    const expanded = expandObjectIdsForWorld(ids && ids.length ? ids : [...view.selectedIds], targetWorld);
    if (!expanded.length) return;
    if (poseDockOpen) closePoseDock({ revert: true });
    closeContextMenu();
    if (onCanvasModeChange) onCanvasModeChange('pose');
    else closeAllModes({ keep: 'pose' });
    poseWorld = targetWorld;
    posePartIds = expanded;
    poseQuat = new THREE.Quaternion();
    poseDz = 0;
    poseLastDropDz = 0;
    poseLayFlatPick = false;
    poseDragBaseQuat = null;
    poseDragBaseDz = 0;
    posePivotCad = computeGroupCenterCadForWorld(expanded, targetWorld);
    poseDockOpen = true;
    view.selectParts(expanded);
    syncPoseGizmoVisibility();
    $('sel-float-chip')?.classList.add('hidden');
    onRenderPrintSelectionUI?.();
    renderPoseDock();
    onSnapChanged?.();
  }

  function closePoseDock({ revert = true } = {}) {
    if (!poseDockOpen) return;
    poseDockOpen = false;
    const view = viewForWorld(poseWorld);
    if (revert && view) view.revertAssemblePreview();
    view?.hideTransformGizmo?.();
    poseLayFlatPick = false;
    posePartIds = [];
    poseQuat = new THREE.Quaternion();
    poseDz = 0;
    poseLastDropDz = 0;
    poseDragBaseQuat = null;
    $('asm-pose-dock')?.classList.add('hidden');
    $('z-rot-hud')?.classList.add('hidden');
    onCanvasModeExit?.('pose');
    renderContextChip?.();
    onRenderPrintSelectionUI?.();
    onSnapChanged?.();
  }

  function applyLivePosePreview() {
    if (!poseDockOpen || !posePartIds.length) return;
    const view = viewForWorld(poseWorld);
    const res = view.previewAssembleTransform(posePartIds, {
      quatCad: [poseQuat.x, poseQuat.y, poseQuat.z, poseQuat.w],
      pivotCad: posePivotCad,
      dz: poseWorld === 'assembly' ? poseDz : 0,
      dropToBed: poseWorld === 'print',
    });
    poseLastDropDz = Number(res?.dzDropMm) || 0;
    view.updateTransformGizmoAnchor?.(posePartIds);
  }

  async function commitPoseAndClose() {
    if (!poseDockOpen) return;
    const changed = hasPoseChanges();
    const world = poseWorld;
    const ids = [...posePartIds];
    const q = poseQuat.clone();
    const dz = world === 'print' ? poseLastDropDz : poseDz;
    const pivot = posePivotCad;
    const view = viewForWorld(world);
    if (!changed) {
      closePoseDock({ revert: true });
      return;
    }
    const tgts = buildObjectTargetsForWorld(ids, world);
    const payload = tgts.map((t) => ({
      ...t,
      quat: [
        Number(q.x.toFixed(6)),
        Number(q.y.toFixed(6)),
        Number(q.z.toFixed(6)),
        Number(q.w.toFixed(6)),
      ],
      pivot,
      dz_mm: Number(dz.toFixed(4)),
    }));
    view.commitAssemblePreview();
    closePoseDock({ revert: false });
    if (world === 'print') {
      await onCommitPrintTransform?.(payload);
    } else {
      await commitAssembleTransforms(payload, 'Rotated part');
    }
  }

  function handleGizmoDragStart() {
    if (!poseDockOpen) return;
    poseDragBaseQuat = poseQuat.clone();
    poseDragBaseDz = poseDz;
  }

  function handleGizmoRotate(axisKey, deg) {
    if (!poseDockOpen || !poseDragBaseQuat) return;
    const ax = axisKey === 'x'
      ? new THREE.Vector3(1, 0, 0)
      : (axisKey === 'y' ? new THREE.Vector3(0, 1, 0) : new THREE.Vector3(0, 0, 1));
    const qStep = new THREE.Quaternion().setFromAxisAngle(ax, THREE.MathUtils.degToRad(deg));
    // World/plate-pinned extrinsic rotation: pre-multiply qStep onto base quaternion!
    poseQuat.copy(qStep).multiply(poseDragBaseQuat).normalize();
    applyLivePosePreview();
  }

  function handleGizmoZLift(dz) {
    if (!poseDockOpen || poseWorld !== 'assembly') return;
    poseDz = poseDragBaseDz + (Number(dz) || 0);
    applyLivePosePreview();
  }

  function handleGizmoDragEnd() {
    poseDragBaseQuat = null;
    onSnapChanged?.();
  }

  function handleGizmoDragCancel() {
    if (poseDockOpen && poseDragBaseQuat) {
      poseQuat.copy(poseDragBaseQuat);
      poseDz = poseDragBaseDz;
      applyLivePosePreview();
    }
    poseDragBaseQuat = null;
    poseDragBaseDz = 0;
    onSnapChanged?.();
  }

  function handleLayFlatPick(hit) {
    if (!poseDockOpen || !poseLayFlatPick) return;
    if (!hit || !hit.normalCad) {
      poseLayFlatPick = false;
      syncPoseGizmoVisibility();
      renderPoseDock();
      return;
    }
    const nCur = new THREE.Vector3(...hit.normalCad).normalize();
    const down = new THREE.Vector3(0, 0, -1); // CAD Z-down (flat on build plate / horizon)
    const qFlat = new THREE.Quaternion();
    const dot = nCur.dot(down);
    if (dot < -0.9999) {
      qFlat.setFromAxisAngle(new THREE.Vector3(1, 0, 0), Math.PI);
    } else if (dot < 0.9999) {
      qFlat.setFromUnitVectors(nCur, down);
    }
    poseQuat.premultiply(qFlat).normalize();
    poseLayFlatPick = false;
    applyLivePosePreview();
    syncPoseGizmoVisibility();
    renderPoseDock();
    onSnapChanged?.();
    toast('Laid face flat', 1200);
  }

  function renderPoseDock() {
    const dock = $('asm-pose-dock');
    if (!dock || !poseDockOpen) return;
    const hint = poseLayFlatPick
      ? 'Tap any face to lay flat'
      : (poseWorld === 'assembly' ? 'Drag X · Y · Z rings · ↑ Z lift' : 'Drag X · Y · Z rings');

    dock.innerHTML = `
      <div class="dup-head">
        <strong>Rotate</strong>
        <span class="muted" style="font-size:11px;margin-left:auto">${escapeHtml(hint)}</span>
        <button class="dup-cta" id="ap-done" type="button" style="padding:4px 11px;font-size:12px">Done</button>
      </div>
      <div class="snap-ctrl-row">
        <button class="dup-qchip ${poseLayFlatPick ? 'on' : ''}" id="ap-lay-flat" type="button" title="Tap any face on the part to drop it flat on the bed">Lay Flat</button>
        <button class="dup-qchip" id="ap-flip" type="button" title="Flip upside down (180°)">Flip 180°</button>
        <button class="dup-qchip" id="ap-reset" type="button" title="Reset orientation">Reset</button>
      </div>
    `;
    dock.classList.remove('hidden');

    dock.querySelector('#ap-done').onclick = () => commitPoseAndClose();
    dock.querySelector('#ap-lay-flat').onclick = () => {
      poseLayFlatPick = !poseLayFlatPick;
      syncPoseGizmoVisibility();
      renderPoseDock();
      if (poseLayFlatPick) toast('Tap a face to lay flat', 1400);
    };
    dock.querySelector('#ap-flip').onclick = () => {
      poseLayFlatPick = false;
      const qFlip = new THREE.Quaternion().setFromAxisAngle(new THREE.Vector3(1, 0, 0), Math.PI);
      poseQuat.premultiply(qFlip).normalize();
      applyLivePosePreview();
      syncPoseGizmoVisibility();
      renderPoseDock();
      onSnapChanged?.();
    };
    dock.querySelector('#ap-reset').onclick = async () => {
      poseLayFlatPick = false;
      if (hasPoseChanges()) {
        poseQuat.identity();
        poseDz = 0;
        applyLivePosePreview();
        syncPoseGizmoVisibility();
        renderPoseDock();
        onSnapChanged?.();
        toast('Reset rotation', 1100);
      } else if (poseWorld === 'assembly') {
        const tgts = buildObjectTargetsForWorld(posePartIds, 'assembly');
        closePoseDock({ revert: true });
        await commitAssembleTransforms(tgts.map((t) => ({ ...t, reset: true })), 'Reset part pose');
      } else {
        syncPoseGizmoVisibility();
        renderPoseDock();
      }
    };
  }

  // ==================== TIER 2A: ONE-JOB FACE-TO-FACE & POINT-TO-POINT ALIGN ====================
  // Face/Point Snap ONLY mates two tapped surfaces (or points) and immediately commits + exits
  // into normal Assembly View so all dragging & magnetic snapping use ONE universal drag engine!

  function openSnapMode(mode, preselectedIds = null, prePickA = null) {
    const st = getState();
    if (!st?.assembly_is_project) {
      toast('Snap alignment is available on .3mf projects', 2200);
      return;
    }
    const nextSnap = mode === 'point' ? 'point' : 'face';
    const nextCanvasMode = nextSnap === 'point' ? 'snap_point' : 'snap_face';
    if (snapMode) closeSnapMode();
    closeContextMenu();
    if (onCanvasModeChange) onCanvasModeChange(nextCanvasMode);
    else closeAllModes({ keep: 'snap' });
    snapMode = nextSnap;
    snapMovingIds = preselectedIds?.length ? expandAsmObjectIds(preselectedIds) : [];
    snapPickA = null;
    snapProfileA = null;
    if (prePickA?.partId && prePickA.pointWorld && prePickA.normalWorld) {
      snapPickA = prePickA;
      snapMovingIds = expandAsmObjectIds([prePickA.partId]);
      snapProfileA = snapMode === 'face'
        ? (asmView.analyzeSnapFace?.(snapMovingIds, prePickA.pointWorld, prePickA.normalWorld) || null)
        : null;
      asmView.selectParts(snapMovingIds);
      asmView.setToolOverlay(snapMode === 'face'
        ? { faces: [{ world: prePickA.pointWorld, normal: prePickA.normalWorld, color: 0x38bdf8 }] }
        : { points: [{ world: prePickA.pointWorld, color: 0x38bdf8 }] });
    }
    $('sel-float-chip')?.classList.add('hidden');
    renderSnapBar();
    updateSnapRotHandle();
  }

  function closeSnapMode() {
    if (!snapMode) return;
    const prevMode = snapMode === 'point' ? 'snap_point' : 'snap_face';
    snapMode = null;
    asmView.clearToolOverlay();
    asmView.clearDragSnapGuides?.();
    snapMovingIds = [];
    snapPickA = null;
    snapProfileA = null;
    $('asm-snap-bar')?.classList.add('hidden');
    onCanvasModeExit?.(prevMode);
    renderContextChip?.();
    updateSnapRotHandle();
    onSnapChanged?.();
  }

  function hideHingeHandles() {
    const box = $('asm-hinge-handles');
    if (box) {
      box.innerHTML = '';
      box.classList.add('hidden');
    }
  }

  function updateSnapRotHandle() {
    const handle = $('asm-snap-rot-handle');
    const hingeBox = $('asm-hinge-handles');
    if (!handle) return;
    const st = getState();
    if (snapRotState || st?.world !== 'assembly') {
      handle.classList.add('hidden');
      hideHingeHandles();
      return;
    }
    const pinPopOpen = !$('pin-popover')?.classList.contains('hidden');
    const showQuickRot = Boolean(
      st?.assembly_is_project
      && !snapMode
      && !poseDockOpen
      && !measureOpen
      && !stepsOpen
      && !pinPopOpen
      && !isMultiSelectMode?.()
      && !isSubPartMode?.()
      && asmView.partMeshes.size > 0
      && asmView.selectedIds.size > 0
    );
    if (!showQuickRot) {
      handle.classList.add('hidden');
      hideHingeHandles();
      return;
    }
    const targetIds = [...asmView.selectedIds];
    const anchor = asmView.getPartsScreenAnchor?.(targetIds);
    let mainX = -9999;
    let mainY = -9999;
    if (!anchor || !anchor.top.visible) {
      handle.classList.add('hidden');
    } else {
      mainX = Math.round(anchor.top.x);
      mainY = Math.max(66, Math.round(anchor.top.y - 26));
      handle.style.left = `${mainX}px`;
      handle.style.top = `${mainY}px`;
      handle.classList.remove('hidden');
    }

    // Dedicated emerald hinge handles positioned directly ON each aligned 1-DOF shared bolt hole/pin!
    if (hingeBox) {
      const hinges = asmView.getHingePivots?.(targetIds) || [];
      const visHinges = hinges.filter((h) => h.screen?.visible);
      if (!visHinges.length) {
        hideHingeHandles();
      } else {
        hingeBox.classList.remove('hidden');
        while (hingeBox.children.length > visHinges.length) {
          hingeBox.lastElementChild.remove();
        }
        while (hingeBox.children.length < visHinges.length) {
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.className = 'z-rot-handle hinge-rot-handle';
          btn.textContent = '↻';
          btn.title = 'Drag to hinge around aligned hole (drag outward: 45° → 15° → 1°)';
          btn.setAttribute('aria-label', 'Hinge around aligned hole');
          btn.addEventListener('pointerdown', (e) => {
            const idx = Number(btn.dataset.hingeIdx);
            const curIds = expandAsmObjectIds([...asmView.selectedIds]);
            const curHinges = (asmView.getHingePivots?.(curIds) || []).filter((h) => h.screen?.visible);
            const picked = curHinges[idx];
            if (picked) beginRotHandleDrag(e, btn, curIds, picked);
          });
          hingeBox.appendChild(btn);
        }
        visHinges.forEach((h, i) => {
          const btn = hingeBox.children[i];
          btn.dataset.hingeIdx = String(i);
          let hx = Math.round(h.screen.x);
          let hy = Math.round(h.screen.y);
          // Avoid overlapping the main blue ↻ handle if camera aligns them on screen
          if (Math.hypot(hx - mainX, hy - mainY) < 34) hy += 36;
          btn.style.left = `${hx}px`;
          btn.style.top = `${Math.max(66, hy)}px`;
        });
      }
    }
  }

  function beginRotHandleDrag(e, handleEl, ids, hinge = null) {
    const rings = $('z-rot-rings');
    const hud = $('z-rot-hud');
    const canQuickRot = Boolean(
      getState()?.world === 'assembly'
      && getState()?.assembly_is_project
      && ids.length > 0
      && !snapMode
      && !poseDockOpen
    );
    if (!canQuickRot) return;
    e.preventDefault();
    e.stopPropagation();

    const anchor = asmView.getPartsScreenAnchor?.(ids);
    const isHinge = Boolean(hinge);
    const contact = !isHinge ? (asmView.findContactPlaneContext?.(ids) || null) : null;
    const cx = (isHinge && hinge.screen?.visible ? hinge.screen.x : null) || anchor?.center.x || (window.innerWidth * 0.5);
    const cy = (isHinge && hinge.screen?.visible ? hinge.screen.y : null) || anchor?.center.y || (window.innerHeight * 0.5);
    const a0 = Math.atan2(e.clientY - cy, e.clientX - cx);
    const pivotCad = isHinge ? hinge.pivotCad : computeGroupCenterCadForWorld(ids, 'assembly');
    const axisCad = isHinge
      ? hinge.axisCad.clone().normalize()
      : (contact ? contact.ctx.nBCad.clone().normalize() : new THREE.Vector3(0, 0, 1));
    const isFlatZ = !isHinge && Math.abs(axisCad.z) > 0.999;
    let camSign = 1;
    if (isHinge && asmView.camera) {
      const camDir = asmView.camera.position.clone().sub(hinge.pivotWorld);
      if (camDir.dot(hinge.axisWorld) < 0) camSign = -1;
      const pW = hinge.pivotWorld;
      const axW = hinge.axisWorld;
      const pinA = pW.clone().addScaledVector(axW, -6);
      const pinB = pW.clone().addScaledVector(axW, 6);
      asmView.setDragSnapGuides?.([
        { ring: { center: [pW.x, pW.y, pW.z], normal: [axW.x, axW.y, axW.z], radius: Math.max(1.6, hinge.radius || 2.2), color: 0x34d399 } },
        { a: [pinA.x, pinA.y, pinA.z], b: [pinB.x, pinB.y, pinB.z], color: 0x34d399 },
      ]);
    } else if (contact && asmView.camera) {
      const camDir = asmView.camera.position.clone().sub(contact.ctx.planePointWorld);
      if (camDir.dot(contact.ctx.planeNormalWorld) < 0) camSign = -1;
    }

    snapRotState = {
      ids,
      handleEl,
      pivotCad,
      axisCad,
      isFlatZ,
      isHinge,
      camSign,
      pointerId: e.pointerId,
      cx,
      cy,
      a0,
      deg: 0,
      snap: 45,
    };
    try { handleEl.setPointerCapture(e.pointerId); } catch (_) {}
    $('asm-snap-rot-handle')?.classList.add('hidden');
    hideHingeHandles();
    if (rings) {
      rings.style.left = `${Math.round(cx)}px`;
      rings.style.top = `${Math.round(cy)}px`;
      if (isHinge) rings.dataset.axis = 'y';
      else delete rings.dataset.axis;
      rings.dataset.snap = '45';
      rings.classList.remove('hidden');
    }
    if (hud) {
      hud.textContent = isHinge ? 'Hinge: 0° · 45° snap' : (isFlatZ ? 'Z: 0° · 45° snap' : '↻ 0° · 45° snap');
      hud.classList.remove('hidden');
    }
  }

  function initSnapRotHandle() {
    const handle = $('asm-snap-rot-handle');
    const rings = $('z-rot-rings');
    const hud = $('z-rot-hud');
    if (!handle || handle.dataset.boundSnapRot) return;
    handle.dataset.boundSnapRot = '1';

    handle.addEventListener('pointerdown', (e) => {
      const ids = expandAsmObjectIds([...asmView.selectedIds]);
      // Main blue ↻ handle ALWAYS does regular rotation around selection center (never hijacked by hinge!)
      beginRotHandleDrag(e, handle, ids, null);
    });

    const onMove = (e) => {
      if (!snapRotState || snapRotState.pointerId !== e.pointerId) return;
      const dx = e.clientX - snapRotState.cx;
      const dy = e.clientY - snapRotState.cy;
      const r = Math.hypot(dx, dy);
      const snap = radialSnapStepDeg(r);
      if (rings) rings.dataset.snap = String(snap);
      const rawDeg = -snapRotState.camSign * ((Math.atan2(dy, dx) - snapRotState.a0) * 180 / Math.PI);
      const norm = snapAngleDeg(rawDeg, snap, { normalize: true });
      snapRotState.deg = norm;
      snapRotState.snap = snap;
      if (hud) {
        hud.textContent = snapRotState.isHinge
          ? `Hinge: ${norm > 0 ? '+' : ''}${Math.round(norm)}° · ${snap}° snap`
          : (snapRotState.isFlatZ
            ? `Z: ${norm > 0 ? '+' : ''}${Math.round(norm)}° · ${snap}° snap`
            : `↻ ${norm > 0 ? '+' : ''}${Math.round(norm)}° · ${snap}° snap`);
      }
      if (snapRotState.isFlatZ) {
        asmView.previewAssembleTransform(snapRotState.ids, {
          rzDeg: norm,
          pivotCad: snapRotState.pivotCad,
        });
      } else {
        const q = new THREE.Quaternion().setFromAxisAngle(snapRotState.axisCad, THREE.MathUtils.degToRad(norm));
        asmView.previewAssembleTransform(snapRotState.ids, {
          quatCad: [q.x, q.y, q.z, q.w],
          pivotCad: snapRotState.pivotCad,
        });
      }
    };

    const endRot = async (e) => {
      if (!snapRotState || snapRotState.pointerId !== e.pointerId) return;
      try { snapRotState.handleEl?.releasePointerCapture?.(e.pointerId); } catch (_) {}
      const stRot = snapRotState;
      snapRotState = null;
      rings?.classList.add('hidden');
      if (rings) delete rings.dataset.axis;
      hud?.classList.add('hidden');
      asmView.clearDragSnapGuides?.();
      if (Math.abs(stRot.deg) > 0.1) {
        const tgts = buildObjectTargets(stRot.ids);
        let payload;
        if (stRot.isFlatZ) {
          payload = tgts.map((t) => ({
            ...t,
            rot_z_deg: Number(stRot.deg.toFixed(3)),
            pivot: stRot.pivotCad,
          }));
        } else {
          const q = new THREE.Quaternion().setFromAxisAngle(stRot.axisCad, THREE.MathUtils.degToRad(stRot.deg));
          payload = tgts.map((t) => ({
            ...t,
            quat: [
              Number(q.x.toFixed(6)),
              Number(q.y.toFixed(6)),
              Number(q.z.toFixed(6)),
              Number(q.w.toFixed(6)),
            ],
            pivot: stRot.pivotCad,
          }));
        }
        asmView.commitAssemblePreview();
        asmView.invalidateHingeCache?.();
        await commitAssembleTransforms(
          payload,
          stRot.isHinge
            ? `Hinged ${stRot.deg > 0 ? '+' : ''}${Math.round(stRot.deg)}°`
            : (stRot.isFlatZ
              ? `Rotated Z ${stRot.deg > 0 ? '+' : ''}${Math.round(stRot.deg)}°`
              : `Rotated ${stRot.deg > 0 ? '+' : ''}${Math.round(stRot.deg)}° in plane`),
        );
      } else {
        asmView.revertAssemblePreview();
      }
      updateSnapRotHandle();
    };
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', endRot);
    window.addEventListener('pointercancel', endRot);
  }
  initSnapRotHandle();

  function computeOneShotMateTransform(pickA, pickB, profA, profB, mode, movingIds = [], targetIds = []) {
    const pA = new THREE.Vector3(...pickA.pointCad);
    const pB = new THREE.Vector3(...pickB.pointCad);
    if (mode === 'point') {
      const d = pB.clone().sub(pA);
      return {
        quatCad: null,
        pivotCad: pickA.pointCad,
        dx: d.x,
        dy: d.y,
        dz: d.z,
        lockedHoles: 0,
      };
    }
    const nA = new THREE.Vector3(...pickA.normalCad).normalize();
    const nB = new THREE.Vector3(...pickB.normalCad).normalize();
    const targetN = nB.clone().negate();
    const qAlign = new THREE.Quaternion();
    const dot = nA.dot(targetN);
    if (dot < -0.9999) {
      const ortho = Math.abs(nA.x) < 0.9 ? new THREE.Vector3(1, 0, 0) : new THREE.Vector3(0, 1, 0);
      ortho.cross(nA).normalize();
      qAlign.setFromAxisAngle(ortho, Math.PI);
    } else {
      qAlign.setFromUnitVectors(nA, targetN);
    }
    const { uAxis, vAxis } = buildBasisFromDominantDirCad(nB, profB?.dominantDirCad || null);
    let qBase = qAlign;
    const smartRad = computeSmartMateRotationRad(profA, profB, qAlign, pA, pB, uAxis, vAxis);
    if (Math.abs(smartRad) > 1e-4) {
      qBase = new THREE.Quaternion().setFromAxisAngle(nB, smartRad).multiply(qAlign);
    }

    // If the mated faces share a crisp 2+ pin/hole constellation, seat straight into those pins!
    let slideU = 0;
    let slideV = 0;
    let lockedHoles = 0;
    let qFinal = qBase;
    if (profA?.circlesCad?.length >= 2 && profB?.circlesCad?.length >= 2) {
      const cA = projectCirclesCad(profA.circlesCad, pB, uAxis, vAxis, qBase, pA);
      const cB = projectCirclesCad(profB.circlesCad, pB, uAxis, vAxis);
      const targetBounds = projectHullBoundsCad(profB.faceHullCad || profB.partHullCad, pB, uAxis, vAxis);
      const hullA = profA.faceHullCad || profA.partHullCad || [];
      const tv = new THREE.Vector3();
      const movingPts2D = hullA.map((p) => {
        tv.set(p[0] - pA.x, p[1] - pA.y, p[2] - pA.z).applyQuaternion(qBase);
        return [tv.dot(uAxis), tv.dot(vAxis)];
      });
      const alns = findHoleAlignments(cA, cB, 0, 0, 0, { movingPts2D, targetBounds });
      if (alns.length && alns[0].count >= 2 && alns[0].err <= 0.15 && (alns[0].overlap ?? 0) >= 0.45) {
        if (Math.abs(alns[0].spinDeg) > 1e-4) {
          qFinal = new THREE.Quaternion()
            .setFromAxisAngle(nB, THREE.MathUtils.degToRad(alns[0].spinDeg))
            .multiply(qBase.clone());
        }
        slideU = alns[0].x;
        slideV = alns[0].y;
        lockedHoles = alns[0].count;
      }
    } else if (profA?.circlesCad?.length === 1 && profB?.circlesCad?.length === 1) {
      const cA = projectCirclesCad(profA.circlesCad, pB, uAxis, vAxis, qBase, pA);
      const cB = projectCirclesCad(profB.circlesCad, pB, uAxis, vAxis);
      if (cA.length === 1 && cB.length === 1 && Math.abs(cA[0].r - cB[0].r) <= 0.35) {
        slideU = cB[0].u - cA[0].u;
        slideV = cB[0].v - cA[0].v;
        lockedHoles = 1;
      }
    }
    if (!lockedHoles) {
      // Priority 3: Match faces by shape/centroid & seam alignment instead of literal tap pixel!
      const movingFace = projectHullBoundsCad(profA?.faceHullCad || profA?.partHullCad, pB, uAxis, vAxis, qBase, pA);
      const targetFace = projectHullBoundsCad(profB?.faceHullCad || profB?.partHullCad, pB, uAxis, vAxis);
      const movingPart = projectHullBoundsCad(profA?.partHullCad, pB, uAxis, vAxis, qBase, pA);
      const targetPart = projectHullBoundsCad(profB?.partHullCad, pB, uAxis, vAxis);
      const movingSeams = projectSeamsCad(profA?.seamsCad, pB, uAxis, vAxis, qBase, pA);
      const targetSeams = projectSeamsCad(profB?.seamsCad, pB, uAxis, vAxis);
      if (movingFace && targetFace) {
        const mW = Math.max(0.5, movingFace.maxU - movingFace.minU);
        const mD = Math.max(0.5, movingFace.maxV - movingFace.minV);
        const tW = Math.max(0.5, targetFace.maxU - targetFace.minU);
        const tD = Math.max(0.5, targetFace.maxV - targetFace.minV);
        const hugeTarget = (tW > mW * 2.5) && (tD > mD * 2.5);
        let seedU;
        let seedV;
        if (!hugeTarget) {
          seedU = targetFace.midU - movingFace.midU;
          seedV = targetFace.midV - movingFace.midV;
        } else {
          const minSu = targetFace.minU - movingFace.minU;
          const maxSu = targetFace.maxU - movingFace.maxU;
          const minSv = targetFace.minV - movingFace.minV;
          const maxSv = targetFace.maxV - movingFace.maxV;
          seedU = minSu <= maxSu ? Math.max(minSu, Math.min(maxSu, 0)) : (targetFace.midU - movingFace.midU);
          seedV = minSv <= maxSv ? Math.max(minSv, Math.min(maxSv, 0)) : (targetFace.midV - movingFace.midV);
        }
        const solved = solveMatedPlaneSnap(seedU, seedV, {
          movingFace,
          movingPart,
          targetFace,
          targetPart,
          movingSeams,
          targetSeams,
          movingCircles: projectCirclesCad(profA?.circlesCad, pB, uAxis, vAxis, qBase, pA),
          targetCircles: projectCirclesCad(profB?.circlesCad, pB, uAxis, vAxis),
          curSpinDeg: 0,
        });
        slideU = solved.x;
        slideV = solved.y;
      }
    }

    // Automatic Width-Mate / Tongue-in-Cheek centering: if mating a fork/slot onto a tongue,
    // split the clearance evenly on BOTH sides instead of slamming one cheek to 0.0mm!
    const meshesA = (movingIds || []).map((id) => asmView.partMeshes.get(id)?.mesh).filter((m) => m && m.visible);
    const meshesB = (targetIds || []).map((id) => asmView.partMeshes.get(id)?.mesh).filter((m) => m && m.visible);
    const slotGap = (meshesA.length && meshesB.length && pickA.pointWorld && pickA.normalWorld && pickB.pointWorld && pickB.normalWorld)
      ? computeSlotCenterGap(meshesA, pickA.pointWorld, pickA.normalWorld, meshesB, pickB.pointWorld, pickB.normalWorld)
      : 0;

    const d = pB.clone()
      .addScaledVector(nB, slotGap)
      .addScaledVector(uAxis, slideU)
      .addScaledVector(vAxis, slideV)
      .sub(pA);
    return {
      quatCad: [qFinal.x, qFinal.y, qFinal.z, qFinal.w],
      pivotCad: pickA.pointCad,
      dx: d.x,
      dy: d.y,
      dz: d.z,
      lockedHoles,
      centeredSlot: slotGap > 0.01,
    };
  }

  async function handleSnapPick(hit) {
    if (!hit || !hit.partId) {
      toast('Tap directly on a part surface', 1400);
      return;
    }
    if (!snapPickA) {
      snapPickA = hit;
      snapMovingIds = expandAsmObjectIds([hit.partId]);
      snapProfileA = snapMode === 'face'
        ? (asmView.analyzeSnapFace?.(snapMovingIds, hit.pointWorld, hit.normalWorld) || null)
        : null;
      asmView.selectParts(snapMovingIds);
      asmView.setToolOverlay(snapMode === 'face'
        ? { faces: [{ world: hit.pointWorld, normal: hit.normalWorld, color: 0x38bdf8 }] }
        : { points: [{ world: hit.pointWorld, color: 0x38bdf8 }] });
      renderSnapBar();
      return;
    }
    if (snapMovingIds.includes(hit.partId)) {
      // Tapping moving part again simply re-picks face/point A
      snapPickA = hit;
      snapProfileA = snapMode === 'face'
        ? (asmView.analyzeSnapFace?.(snapMovingIds, hit.pointWorld, hit.normalWorld) || null)
        : null;
      asmView.setToolOverlay(snapMode === 'face'
        ? { faces: [{ world: hit.pointWorld, normal: hit.normalWorld, color: 0x38bdf8 }] }
        : { points: [{ world: hit.pointWorld, color: 0x38bdf8 }] });
      renderSnapBar();
      return;
    }
    // Step 2/2 picked: immediately mate, commit as one Undoable step, and exit into universal Assembly drag!
    const mode = snapMode;
    const movingIds = [...snapMovingIds];
    const pickA = snapPickA;
    const profA = snapProfileA;
    const targetIds = expandAsmObjectIds([hit.partId]);
    const profB = mode === 'face'
      ? (asmView.analyzeSnapFace?.(targetIds, hit.pointWorld, hit.normalWorld) || null)
      : null;
    const tf = computeOneShotMateTransform(pickA, hit, profA, profB, mode, movingIds, targetIds);
    const tgts = buildObjectTargets(movingIds);
    const payload = tgts.map((t) => ({
      ...t,
      ...(tf.quatCad ? { quat: tf.quatCad.map((v) => Number(v.toFixed(6))), pivot: tf.pivotCad } : {}),
      dx_mm: Number(tf.dx.toFixed(4)),
      dy_mm: Number(tf.dy.toFixed(4)),
      dz_mm: Number(tf.dz.toFixed(4)),
    }));
    asmView.previewAssembleTransform(movingIds, tf);
    asmView.commitAssemblePreview();
    closeSnapMode();
    asmView.selectParts(movingIds);
    const msg = mode === 'point'
      ? 'Snapped point-to-point'
      : (tf.lockedHoles >= 2
        ? `Mated faces · locked ${tf.lockedHoles} holes`
        : (tf.lockedHoles === 1
          ? (tf.centeredSlot ? 'Centered in slot · aligned hole' : 'Mated faces · aligned hole')
          : (tf.centeredSlot ? 'Centered in slot' : 'Mated faces — drag to position')));
    await commitAssembleTransforms(payload, msg);
  }

  function renderSnapBar() {
    const bar = $('asm-snap-bar');
    if (!bar || !snapMode) return;
    const isFace = snapMode === 'face';
    const stepText = !snapPickA
      ? (isFace ? 'Tap face to move' : 'Tap point to move')
      : (isFace ? `Tap target face for "${snapPickA.partName}"` : `Tap target point for "${snapPickA.partName}"`);

    bar.innerHTML = `
      <div class="dup-head">
        <strong>${isFace ? 'Align Faces' : 'Align Points'}</strong>
        <span class="muted" style="font-size:11px;margin-left:auto">${escapeHtml(stepText)}</span>
        <button class="dup-ico-btn" id="snap-close" title="Cancel (Esc)" aria-label="Close">×</button>
      </div>
      <div class="snap-ctrl-row">
        <span class="muted" style="font-size:11.5px">Orbit, pan &amp; zoom freely · tap 3D surface</span>
      </div>
    `;
    bar.classList.remove('hidden');

    const cls = bar.querySelector('#snap-close');
    if (cls) cls.onclick = () => closeSnapMode();
  }

  // ==================== TIER 2B: UNIVERSAL 3D MEASURE TOOL ====================

  function hideMeasureDragPill() {
    $('measure-drag-pill')?.classList.add('hidden');
  }

  function updateMeasureDragPill(slot, hit, clientX, pickY) {
    const pill = $('measure-drag-pill');
    const badge = $('measure-drag-badge');
    const txt = $('measure-drag-text');
    if (!pill || !badge || !txt) return;
    badge.textContent = slot;
    pill.classList.toggle('probe-b', slot === 'B');
    const onModel = Boolean(hit && hit.overModel !== false);
    const snapped = Boolean(onModel && hit.snapKind && hit.snapKind !== 'surface');
    pill.classList.toggle('snapped', snapped);

    let label = onModel ? (hit.snapLabel || 'Surface') : 'Aim on model';
    const other = slot === 'A' ? measureB : measureA;
    if (onModel && other?.pointCad && hit.pointCad) {
      const dist = Math.hypot(
        hit.pointCad[0] - other.pointCad[0],
        hit.pointCad[1] - other.pointCad[1],
        hit.pointCad[2] - other.pointCad[2]
      );
      label = `${label} · ${dist.toFixed(2)} mm`;
    }
    txt.textContent = label;
    const anchorX = Math.max(60, Math.min(window.innerWidth - 60, hit?.headScreenX ?? clientX));
    const anchorY = Math.max(46, Math.min(pickY - 46, (hit?.headScreenY ?? pickY) - 14));
    pill.style.transform = `translate3d(${anchorX}px, ${anchorY}px, 0) translate(-50%, -100%)`;
    pill.classList.remove('hidden');
  }

  function syncMeasureViewProbes(draggingSlot = null) {
    const view = activeView();
    view.setMeasureProbes(measureA, measureB, { draggingSlot });
  }

  function toggleMeasureMode() {
    if (measureOpen) {
      closeMeasureMode();
    } else {
      closeContextMenu();
      if (onCanvasModeChange) onCanvasModeChange('measure');
      else closeAllModes({ keep: 'measure' });
      measureOpen = true;
      measureA = null;
      measureB = null;
      measureDrag = null;
      asmView.clearMeasureProbes?.();
      printView.clearMeasureProbes?.();
      onHudToolStateChange?.({ collapseTray: true });
      syncHudToolButtons();
      renderMeasureBar();
    }
  }

  function closeMeasureMode() {
    if (!measureOpen) return;
    measureOpen = false;
    measureA = null;
    measureB = null;
    measureDrag = null;
    hideMeasureDragPill();
    asmView.clearMeasureProbes?.();
    printView.clearMeasureProbes?.();
    asmView.clearToolOverlay();
    printView.clearToolOverlay();
    $('measure-bar')?.classList.add('hidden');
    onCanvasModeExit?.('measure');
    syncHudToolButtons();
  }

  function handleMeasureDragStart(slot, clientX, pickY, isTouch = false) {
    if (!measureOpen || (slot !== 'A' && slot !== 'B')) return;
    const prevHit = slot === 'A' ? measureA : measureB;
    measureDrag = { slot, prevHit, lastSnapKey: '', lastHit: null, isTouch };
    handleMeasureDragMove(slot, clientX, pickY, isTouch);
  }

  function handleMeasureDragMove(slot, clientX, pickY, isTouch = false) {
    if (!measureOpen || !measureDrag || measureDrag.slot !== slot) return;
    const view = activeView();
    const hit = view.previewMeasureProbeAtClient(slot, clientX, pickY, { snap: measureSnap, isTouch });
    measureDrag.lastHit = hit;
    if (hit && hit.overModel !== false) {
      if (slot === 'A') measureA = hit;
      else measureB = hit;
      const snapKey = hit.snapKind !== 'surface'
        ? `${hit.snapKind}:${(hit.alignedAxes || []).join('')}:${hit.pointCad?.[0]}:${hit.pointCad?.[1]}:${hit.pointCad?.[2]}`
        : '';
      if (snapKey && snapKey !== measureDrag.lastSnapKey) {
        if (isTouch && navigator.vibrate) navigator.vibrate(8);
      }
      measureDrag.lastSnapKey = snapKey;
    }
    updateMeasureDragPill(slot, hit, clientX, pickY);
    renderMeasureBar({ dragging: true });
  }

  function handleMeasureDragEnd(slot, clientX, pickY, isTouch = false, cancelled = false) {
    if (!measureDrag || measureDrag.slot !== slot) {
      hideMeasureDragPill();
      return;
    }
    const { prevHit, lastHit } = measureDrag;
    measureDrag = null;
    hideMeasureDragPill();
    const view = activeView();
    view.setMeasureSnapGuide?.(null);

    if (cancelled) {
      if (slot === 'A') measureA = prevHit;
      else measureB = prevHit;
    } else {
      const otherHit = slot === 'A' ? measureB : measureA;
      const finalHit = (lastHit && lastHit.overModel !== false)
        ? lastHit
        : view.pickMeasurePointAt(clientX, pickY, { snap: measureSnap, isTouch, otherHit });
      if (finalHit && finalHit.overModel !== false) {
        if (slot === 'A') measureA = finalHit;
        else measureB = finalHit;
      } else {
        if (slot === 'A') measureA = prevHit;
        else measureB = prevHit;
      }
    }
    syncMeasureViewProbes(null);
    renderMeasureBar();
  }

  function handleMeasurePick(clientX, clientY, isTouch = false) {
    const view = activeView();
    const otherHit = (!measureA && measureB) ? measureB : (measureA && !measureB ? measureA : null);
    const hit = view.pickMeasurePointAt(clientX, clientY, { snap: measureSnap, isTouch, otherHit });
    if (!hit) {
      toast('Tap on a part or drag probe A / B onto the model', 1600);
      return;
    }
    if (!measureA) {
      measureA = hit;
      syncMeasureViewProbes(null);
      if (isTouch && navigator.vibrate) navigator.vibrate(10);
      renderMeasureBar();
    } else if (!measureB) {
      measureB = hit;
      syncMeasureViewProbes(null);
      if (isTouch && navigator.vibrate) navigator.vibrate(10);
      renderMeasureBar();
    } else {
      toast('Drag probe A or B to adjust, or tap Clear', 1500);
    }
  }

  function bindMeasureChipDrag(el, slot) {
    if (!el) return;
    let chipDrag = null;
    let chipLiftRaf = 0;
    const cancelChipLift = () => {
      if (chipLiftRaf) { cancelAnimationFrame(chipLiftRaf); chipLiftRaf = 0; }
    };
    const currentChipLift = (d) => {
      if (!d?.isTouch) return 0;
      const elapsed = d.liftStartMs != null ? (performance.now() - d.liftStartMs) : 0;
      return touchDragLiftPx(elapsed, d.targetOffsetY, TOUCH_DRAG_LIFT_MS);
    };
    const pumpChipLift = () => {
      chipLiftRaf = 0;
      if (!chipDrag || !chipDrag.active || !chipDrag.isTouch) return;
      const pickY = Math.max(56, chipDrag.clientY - currentChipLift(chipDrag));
      handleMeasureDragMove(slot, chipDrag.clientX, pickY, true);
      if (performance.now() - chipDrag.liftStartMs < TOUCH_DRAG_LIFT_MS) {
        chipLiftRaf = requestAnimationFrame(pumpChipLift);
      }
    };
    el.addEventListener('pointerdown', (e) => {
      if (e.button !== 0 || !measureOpen) return;
      e.preventDefault();
      e.stopPropagation();
      const isTouch = e.pointerType === 'touch';
      chipDrag = {
        x0: e.clientX, y0: e.clientY,
        clientX: e.clientX, clientY: e.clientY,
        isTouch,
        targetOffsetY: isTouch ? TOUCH_DRAG_LIFT_PX : 0,
        liftStartMs: null,
        active: false,
      };
      try { el.setPointerCapture(e.pointerId); } catch (_) {}
    });
    el.addEventListener('pointermove', (e) => {
      if (!chipDrag) return;
      chipDrag.clientX = e.clientX;
      chipDrag.clientY = e.clientY;
      if (!chipDrag.active) {
        if (Math.hypot(e.clientX - chipDrag.x0, e.clientY - chipDrag.y0) < 4) return;
        chipDrag.active = true;
        chipDrag.liftStartMs = performance.now();
        el.classList.add('dragging');
        if (chipDrag.isTouch && navigator.vibrate) navigator.vibrate(12);
        const startPickY = Math.max(56, e.clientY);
        handleMeasureDragStart(slot, e.clientX, startPickY, chipDrag.isTouch);
        if (chipDrag.isTouch && !chipLiftRaf) {
          chipLiftRaf = requestAnimationFrame(pumpChipLift);
        }
        return;
      }
      const pickY = Math.max(56, e.clientY - currentChipLift(chipDrag));
      handleMeasureDragMove(slot, e.clientX, pickY, chipDrag.isTouch);
    });
    const finish = (e, cancelled) => {
      if (!chipDrag) return;
      const d = chipDrag;
      const liftY = currentChipLift(d);
      chipDrag = null;
      cancelChipLift();
      el.classList.remove('dragging');
      try { el.releasePointerCapture(e.pointerId); } catch (_) {}
      if (!d.active) {
        toast(`Drag ${slot} onto any edge, corner, or hole`, 1600);
        return;
      }
      const pickY = Math.max(56, e.clientY - liftY);
      handleMeasureDragEnd(slot, e.clientX, pickY, d.isTouch, cancelled);
    };
    el.addEventListener('pointerup', (e) => finish(e, false));
    el.addEventListener('pointercancel', (e) => finish(e, true));
  }

  function renderMeasureBar({ dragging = false } = {}) {
    const bar = $('measure-bar');
    if (!bar || !measureOpen) return;
    let bodyHtml = '<span class="muted">Tap model or drag A / B probes</span>';
    if (measureA && !measureB) {
      const sA = measureA.snapLabel || 'Surface';
      bodyHtml = `<span class="muted">A on ${escapeHtml(sA)} · Tap or drag B</span>`;
    } else if (!measureA && measureB) {
      const sB = measureB.snapLabel || 'Surface';
      bodyHtml = `<span class="muted">B on ${escapeHtml(sB)} · Tap or drag A</span>`;
    } else if (measureA && measureB && measureA.pointCad && measureB.pointCad) {
      const dx = measureB.pointCad[0] - measureA.pointCad[0];
      const dy = measureB.pointCad[1] - measureA.pointCad[1];
      const dz = measureB.pointCad[2] - measureA.pointCad[2];
      const dist = Math.hypot(dx, dy, dz);
      const nA = new THREE.Vector3(...(measureA.normalCad || [0, 0, 1])).normalize();
      const nB = new THREE.Vector3(...(measureB.normalCad || [0, 0, 1])).normalize();
      const angDeg = THREE.MathUtils.radToDeg(Math.acos(Math.max(-1, Math.min(1, nA.dot(nB)))));
      const sA = measureA.snapLabel || 'Surface';
      const sB = measureB.snapLabel || 'Surface';
      bodyHtml = `
        <strong class="mono meas-dist">${dist.toFixed(2)} mm</strong>
        <span class="mono muted meas-deltas">ΔX ${Math.abs(dx).toFixed(1)} · ΔY ${Math.abs(dy).toFixed(1)} · ΔZ ${Math.abs(dz).toFixed(1)} · ∠ ${angDeg.toFixed(1)}°</span>
        <span class="meas-snap-kinds">${escapeHtml(sA)} → ${escapeHtml(sB)}</span>
      `;
    }

    // While actively dragging a probe chip from the bar, update only the readout text so pointer capture isn't broken!
    if (dragging) {
      const ro = bar.querySelector('.meas-readout');
      if (ro) {
        ro.innerHTML = bodyHtml;
        return;
      }
    }

    bar.innerHTML = `
      <div class="meas-main">
        <div class="meas-probes">
          <button type="button" class="meas-probe-chip probe-a ${measureA ? 'placed' : ''}" id="meas-chip-a" title="Drag probe A onto an edge, corner, or hole"><i class="mp-ring"></i>A</button>
          <button type="button" class="meas-probe-chip probe-b ${measureB ? 'placed' : ''}" id="meas-chip-b" title="Drag probe B onto an edge, corner, or hole"><i class="mp-ring"></i>B</button>
        </div>
        <div class="meas-readout">${bodyHtml}</div>
        <div class="meas-acts">
          <button class="meas-snap-btn ${measureSnap ? 'active' : ''}" id="meas-snap" type="button" title="Snap to corners, edges, midpoints & hole centers">Snap</button>
          ${(measureA || measureB) ? `<button class="pbc-btn" id="meas-clear" type="button">Clear</button>` : ''}
          <button class="chip-close-btn" id="meas-close" type="button" aria-label="Close">×</button>
        </div>
      </div>
    `;
    bar.classList.remove('hidden');
    bindMeasureChipDrag(bar.querySelector('#meas-chip-a'), 'A');
    bindMeasureChipDrag(bar.querySelector('#meas-chip-b'), 'B');
    const snBtn = bar.querySelector('#meas-snap');
    if (snBtn) {
      snBtn.onclick = () => {
        measureSnap = !measureSnap;
        renderMeasureBar();
        toast(measureSnap ? 'Edge & corner snap: On' : 'Edge & corner snap: Off', 1200);
      };
    }
    const cl = bar.querySelector('#meas-clear');
    if (cl) {
      cl.onclick = () => {
        measureA = null;
        measureB = null;
        activeView().clearMeasureProbes?.();
        renderMeasureBar();
      };
    }
    bar.querySelector('#meas-close').onclick = () => closeMeasureMode();
  }

  // ==================== TIER 3: ASSEMBLY STEPS BUILD GUIDE ====================

  function buildStepsList() {
    const meta = getAsmMeta();
    const parts = meta?.parts || [];
    if (!parts.length) return [];
    if (Array.isArray(meta?.assembly_steps) && meta.assembly_steps.length > 0) {
      return meta.assembly_steps;
    }
    // Synthesize a clean bottom-to-top / plate-grouped build guide when .3mf has no assembly_step.json yet
    const byObj = new Map();
    for (const p of parts) {
      const key = p.object_id != null ? `${p.object_id}:${p.instance_id ?? 0}` : p.id;
      if (!byObj.has(key)) {
        byObj.set(key, {
          id: `auto_${key}`,
          label: p.name || `Part ${byObj.size + 1}`,
          part_ids: [],
          minZ: Array.isArray(p.bbox) ? Number(p.bbox[2] || 0) : 0,
          plate_num: p.plate_num ?? 999,
          source: 'auto',
        });
      }
      const g = byObj.get(key);
      g.part_ids.push(p.id);
      if (Array.isArray(p.bbox)) g.minZ = Math.min(g.minZ, Number(p.bbox[2] || 0));
    }
    return [...byObj.values()].sort((a, b) => (a.minZ - b.minZ) || (a.plate_num - b.plate_num));
  }

  function applyCurrentStep() {
    if (!stepsOpen || !stepsList.length) return;
    const visIds = [];
    for (let i = 0; i <= stepIdx; i += 1) {
      for (const pid of (stepsList[i].part_ids || [])) visIds.push(pid);
    }
    const curIds = stepsList[stepIdx].part_ids || [];
    asmView.setStepVisibility(visIds, curIds);
    renderStepsBar();
  }

  function toggleStepsMode() {
    if (stepsOpen) {
      closeStepsMode();
      return;
    }
    const st = getState();
    if (st?.world !== 'assembly') return;
    const list = buildStepsList();
    if (!list.length) {
      toast('No parts available for Assembly Steps', 1800);
      return;
    }
    closeContextMenu();
    if (onCanvasModeChange) onCanvasModeChange('steps');
    else closeAllModes({ keep: 'steps' });
    stepsList = list;
    stepIdx = 0;
    stepsOpen = true;
    $('sel-float-chip')?.classList.add('hidden');
    syncHudToolButtons();
    applyCurrentStep();
  }

  function closeStepsMode() {
    if (!stepsOpen) return;
    stepsOpen = false;
    asmView.clearStepVisibility(getState()?.hidden_parts || []);
    $('asm-steps-bar')?.classList.add('hidden');
    onCanvasModeExit?.('steps');
    syncHudToolButtons();
    renderContextChip?.();
  }

  function renderStepsBar() {
    const bar = $('asm-steps-bar');
    if (!bar || !stepsOpen || !stepsList.length) return;
    const cur = stepsList[stepIdx];
    const srcTag = cur.source === 'bambu' ? 'Guide' : 'Auto Guide';
    bar.innerHTML = `
      <div class="steps-main">
        <button class="pbc-btn" id="step-prev" type="button" ${stepIdx <= 0 ? 'disabled' : ''}>‹</button>
        <div class="steps-copy">
          <strong>Step ${stepIdx + 1} / ${stepsList.length} · ${escapeHtml(cur.label)}</strong>
          <span class="muted">${srcTag} · ${cur.part_ids.length} part${cur.part_ids.length === 1 ? '' : 's'} added</span>
        </div>
        <button class="pbc-btn" id="step-next" type="button" ${stepIdx >= stepsList.length - 1 ? 'disabled' : ''}>›</button>
        <button class="chip-close-btn" id="step-close" type="button" aria-label="Exit steps">×</button>
      </div>
    `;
    bar.classList.remove('hidden');
    bar.querySelector('#step-prev').onclick = () => {
      if (stepIdx > 0) { stepIdx -= 1; applyCurrentStep(); }
    };
    bar.querySelector('#step-next').onclick = () => {
      if (stepIdx < stepsList.length - 1) { stepIdx += 1; applyCurrentStep(); }
    };
    bar.querySelector('#step-close').onclick = () => closeStepsMode();
  }

  // ==================== SHARED SURFACE PICK DISPATCH ====================

  function handleSurfacePick(clientX, clientY, isTouch = false) {
    if (!isPickModeActive()) return false;
    const view = activeView();
    if (measureOpen) {
      handleMeasurePick(clientX, clientY, isTouch);
      return true;
    }
    const hit = view.pickSurfaceAt(clientX, clientY);
    if (poseDockOpen && poseLayFlatPick) {
      handleLayFlatPick(hit);
      return true;
    }
    if (snapMode && getState()?.world === 'assembly') {
      handleSnapPick(hit);
      return true;
    }
    return false;
  }

  function bindEvents() {
    $('btn-hud-measure')?.addEventListener('click', (e) => {
      e.stopPropagation();
      toggleMeasureMode();
    });
    $('btn-hud-steps')?.addEventListener('click', (e) => {
      e.stopPropagation();
      onHudToolStateChange?.({ collapseTray: true });
      toggleStepsMode();
    });
  }

  return {
    bindEvents,
    syncHudToolButtons,
    isPickModeActive,
    isPoseDockOpen: () => poseDockOpen,
    hasActivePosePreview: () => Boolean(poseDockOpen && hasPoseChanges()),
    cancelPosePreview: () => {
      closePoseDock({ revert: true });
      toast('Reverted rotation', 1300);
    },
    commitPoseAndClose,
    handleGizmoDragStart,
    handleGizmoRotate,
    handleGizmoZLift,
    handleGizmoDragEnd,
    handleGizmoDragCancel,
    isSnapModeOpen: () => Boolean(snapMode),
    updateSnapRotHandle,
    isMeasureOpen: () => measureOpen,
    handleMeasureDragStart,
    handleMeasureDragMove,
    handleMeasureDragEnd,
    isStepsOpen: () => stepsOpen,
    openContextMenu,
    openSubPartContextMenu,
    layFaceFlatOneShot,
    groupSelectedParts,
    ungroupAssemblyGroup,
    renameAssemblyGroup,
    closeContextMenu,
    openPoseDock,
    closePoseDock,
    openSnapMode,
    closeSnapMode,
    toggleMeasureMode,
    closeMeasureMode,
    toggleStepsMode,
    closeStepsMode,
    closeAllModes,
    handleSurfacePick,
  };
}
