// BamBuild — Assembly View Tools (Tiers 1-3):
//   Tier 1: 3D Pose Dock (Move X/Y/Z, Rotate RX/RY/RZ, Reset) + Assembly Part Context Menu
//   Tier 2: Face-to-Face & Point-to-Point Snap + Universal 3D Measure Tool (Assembly & Model)
//   Tier 3: BambuStudio `Metadata/assembly_step.json` Build Guide Step Player
import * as THREE from 'three';
import { escHtml as escapeHtml, safeCssColor } from './shared/utils.js';
import { apiPost } from './shared/api.js';
import {
  buildBasisFromDominantDirCad,
  computeSmartMateRotationRad,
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
    enqueueAsmEdit, onSnapChanged, isMultiSelectMode, isSubPartMode,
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

  // Tier 2A: Snap state ('face' | 'point' | null)
  let snapMode = null;
  let snapMovingIds = [];
  let snapPickA = null; // pick on moving part
  let snapPickB = null; // pick on target part
  let snapProfileA = null; // coplanar face & footprint geometry for moving part A
  let snapProfileB = null; // coplanar face & footprint geometry for target part B
  let snapFlip = false;
  let snapGapMm = 0;
  let snapSlideX = 0;
  let snapSlideY = 0;
  let snapSpinDeg = 0;
  let snapRotState = null;
  let snapHoleCycleIdx = 0;

  // Tier 2B: Universal Measure state (works in both Assembly & Print Model views)
  let measureOpen = false;
  let measureA = null;
  let measureB = null;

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
    const wantKeys = new Set();
    const out = new Set(ids || []);
    for (const sid of out) {
      const p = parts.find((x) => x.id === sid);
      if (p?.object_id != null) wantKeys.add(`${p.object_id}:${p.instance_id ?? 0}`);
    }
    for (const p of parts) {
      if (p?.object_id != null && wantKeys.has(`${p.object_id}:${p.instance_id ?? 0}`)) {
        out.add(p.id);
      }
    }
    return [...out];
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
      const { cx, cy, cz } = view.originOffset;
      return [
        +(sp.center.x + cx).toFixed(3),
        +(-sp.center.z + cy).toFixed(3),
        +(sp.center.y + cz).toFixed(3),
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
  }

  function closeAllModes({ keep = null } = {}) {
    if (keep !== 'ctx') closeContextMenu();
    if (keep !== 'pose' && poseDockOpen) closePoseDock({ revert: true });
    if (keep !== 'snap' && snapMode) closeSnapMode({ revert: true });
    if (keep !== 'measure' && measureOpen) closeMeasureMode();
    if (keep !== 'steps' && stepsOpen) closeStepsMode();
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
    const title = ids.length > 1 ? `${ids.length} parts` : (p0?.name || 'Part');
    const isProj = Boolean(st?.assembly_is_project);
    const hiddenSet = new Set(st?.hidden_parts || []);
    const allHidden = ids.every((id) => hiddenSet.has(id));
    const swHex = p0?.color_hex || '#8e9089';
    const plateBadge = p0?.plate_num != null ? `Plate ${p0.plate_num}` : 'Assembly';

    menu.innerHTML = `
      <div class="pcm-head"><strong>${escapeHtml(title)}</strong><span>${escapeHtml(plateBadge)}</span></div>
      <button class="pcm-item" data-act="color"><span>Color / Filament…</span><span class="pcm-swatch-dot" style="background:${safeCssColor(swHex)}"></span></button>
      ${isProj ? `
        <button class="pcm-item" data-act="pose"><span>Rotate / Lay Flat…</span><span class="pcm-hint">↻</span></button>
        <button class="pcm-item" data-act="snap-face"><span>Snap Face-to-Face…</span><span class="pcm-hint">◫</span></button>
        <button class="pcm-item" data-act="snap-point"><span>Snap Point-to-Point…</span><span class="pcm-hint">◎</span></button>
      ` : ''}
      ${p0?.plate_num != null ? `<button class="pcm-item sep" data-act="jump-plate"><span>Open on Plate ${p0.plate_num}</span><span class="pcm-hint">›</span></button>` : ''}
      <button class="pcm-item ${p0?.plate_num == null ? 'sep' : ''}" data-act="isolate"><span>Isolate Part</span><span class="pcm-hint">◉</span></button>
      <button class="pcm-item" data-act="hide"><span>${allHidden ? 'Show Part' : 'Hide Part'}</span><span class="pcm-hint">👁</span></button>
      ${isProj ? `<button class="pcm-item sep" data-act="reset-pose"><span>Reset Part Pose</span><span class="pcm-hint">↺</span></button>` : ''}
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
    closeAllModes({ keep: 'pose' });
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
    view.showTransformGizmo?.(expanded, { showZLift: targetWorld === 'assembly' });
    $('sel-float-chip')?.classList.add('hidden');
    onRenderPrintSelectionUI?.();
    renderPoseDock();
    onSnapChanged?.();
  }

  function closePoseDock({ revert = true } = {}) {
    const view = viewForWorld(poseWorld);
    if (revert && view) view.revertAssemblePreview();
    view?.hideTransformGizmo?.();
    poseDockOpen = false;
    poseLayFlatPick = false;
    posePartIds = [];
    poseQuat = new THREE.Quaternion();
    poseDz = 0;
    poseLastDropDz = 0;
    poseDragBaseQuat = null;
    $('asm-pose-dock')?.classList.add('hidden');
    $('z-rot-hud')?.classList.add('hidden');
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

  function handleLayFlatPick(hit) {
    if (!poseDockOpen || !poseLayFlatPick) return;
    if (!hit || !hit.normalCad) {
      poseLayFlatPick = false;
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
      renderPoseDock();
      if (poseLayFlatPick) toast('Tap a face to lay flat', 1400);
    };
    dock.querySelector('#ap-flip').onclick = () => {
      poseLayFlatPick = false;
      const qFlip = new THREE.Quaternion().setFromAxisAngle(new THREE.Vector3(1, 0, 0), Math.PI);
      poseQuat.premultiply(qFlip).normalize();
      applyLivePosePreview();
      renderPoseDock();
      onSnapChanged?.();
    };
    dock.querySelector('#ap-reset').onclick = async () => {
      poseLayFlatPick = false;
      if (hasPoseChanges()) {
        poseQuat.identity();
        poseDz = 0;
        applyLivePosePreview();
        renderPoseDock();
        onSnapChanged?.();
        toast('Reset rotation', 1100);
      } else if (poseWorld === 'assembly') {
        const tgts = buildObjectTargetsForWorld(posePartIds, 'assembly');
        closePoseDock({ revert: true });
        await commitAssembleTransforms(tgts.map((t) => ({ ...t, reset: true })), 'Reset part pose');
      }
    };
  }

  // ==================== TIER 2A: FACE-TO-FACE & POINT-TO-POINT SNAP ====================

  function openSnapMode(mode, preselectedIds = null) {
    const st = getState();
    if (!st?.assembly_is_project) {
      toast('Snap alignment is available on .3mf projects', 2200);
      return;
    }
    closeAllModes({ keep: 'snap' });
    snapMode = mode === 'point' ? 'point' : 'face';
    snapMovingIds = preselectedIds?.length ? expandAsmObjectIds(preselectedIds) : [];
    snapPickA = null;
    snapPickB = null;
    snapProfileA = null;
    snapProfileB = null;
    snapFlip = false;
    snapGapMm = 0;
    snapSlideX = 0;
    snapSlideY = 0;
    snapSpinDeg = 0;
    snapRotState = null;
    snapHoleCycleIdx = 0;
    $('sel-float-chip')?.classList.add('hidden');
    renderSnapBar();
    updateSnapRotHandle();
  }

  function closeSnapMode({ revert = true } = {}) {
    if (revert) asmView.revertAssemblePreview();
    asmView.clearToolOverlay();
    asmView.clearDragSnapGuides?.();
    snapMode = null;
    snapMovingIds = [];
    snapPickA = null;
    snapPickB = null;
    snapProfileA = null;
    snapProfileB = null;
    snapSpinDeg = 0;
    snapRotState = null;
    snapHoleCycleIdx = 0;
    $('asm-snap-bar')?.classList.add('hidden');
    $('asm-snap-rot-handle')?.classList.add('hidden');
    $('z-rot-rings')?.classList.add('hidden');
    $('z-rot-hud')?.classList.add('hidden');
    renderContextChip?.();
    onSnapChanged?.();
  }

  async function commitSnapAndClose() {
    if (!snapMode || !snapPickB) {
      closeSnapMode({ revert: true });
      return;
    }
    const isFace = snapMode === 'face';
    const tf = computeSnapTransform();
    if (!tf) {
      closeSnapMode({ revert: true });
      return;
    }
    const tgts = buildObjectTargets(snapMovingIds);
    const payload = tgts.map((t) => ({
      ...t,
      quat: tf.quatCad,
      pivot: tf.pivotCad,
      dx_mm: Number(tf.dx.toFixed(4)),
      dy_mm: Number(tf.dy.toFixed(4)),
      dz_mm: Number(tf.dz.toFixed(4)),
    }));
    asmView.commitAssemblePreview();
    closeSnapMode({ revert: false });
    await commitAssembleTransforms(payload, isFace ? 'Snapped face-to-face' : 'Snapped point-to-point');
  }

  function computeFaceTangentBasisCad(nB) {
    return buildBasisFromDominantDirCad(nB, snapProfileB?.dominantDirCad || null);
  }

  function computeFaceMateQuatCad() {
    if (!snapPickA || !snapPickB) return null;
    const nA = new THREE.Vector3(...snapPickA.normalCad).normalize();
    const nB = new THREE.Vector3(...snapPickB.normalCad).normalize();
    const targetN = snapFlip ? nB.clone() : nB.clone().negate();
    const qAlign = new THREE.Quaternion();
    const dot = nA.dot(targetN);
    if (dot < -0.9999) {
      const ortho = Math.abs(nA.x) < 0.9 ? new THREE.Vector3(1, 0, 0) : new THREE.Vector3(0, 1, 0);
      ortho.cross(nA).normalize();
      qAlign.setFromAxisAngle(ortho, Math.PI);
    } else {
      qAlign.setFromUnitVectors(nA, targetN);
    }
    const { uAxis, vAxis } = computeFaceTangentBasisCad(nB);
    const pACad = new THREE.Vector3(...snapPickA.pointCad);
    const pBCad = new THREE.Vector3(...snapPickB.pointCad);
    // Smart initial rotation: multi-pin constellation + multi-seam consensus across ALL seam angles!
    let qBase = qAlign;
    const smartRad = computeSmartMateRotationRad(snapProfileA, snapProfileB, qAlign, pACad, pBCad, uAxis, vAxis);
    if (Math.abs(smartRad) > 1e-4) {
      const qSmart = new THREE.Quaternion().setFromAxisAngle(nB, smartRad);
      qBase = qSmart.multiply(qAlign);
    }
    let q = qBase;
    if (Math.abs(snapSpinDeg) > 1e-4) {
      const qSpin = new THREE.Quaternion().setFromAxisAngle(nB, THREE.MathUtils.degToRad(snapSpinDeg));
      q = qSpin.multiply(qBase.clone());
    }
    return { q, qBase, nB, uAxis, vAxis };
  }

  function computeMatedPlaneBounds() {
    if (snapMode !== 'face' || !snapPickA || !snapPickB) return null;
    const mate = computeFaceMateQuatCad();
    if (!mate) return null;
    const { q, qBase, nB, uAxis, vAxis } = mate;
    const pACad = new THREE.Vector3(...snapPickA.pointCad);
    const pBCad = new THREE.Vector3(...snapPickB.pointCad);
    const targetFace = projectHullBoundsCad(snapProfileB?.faceHullCad, pBCad, uAxis, vAxis);
    const targetPart = projectHullBoundsCad(snapProfileB?.partHullCad, pBCad, uAxis, vAxis);
    const movingFace = projectHullBoundsCad(snapProfileA?.faceHullCad, pBCad, uAxis, vAxis, q, pACad);
    const movingPart = projectHullBoundsCad(snapProfileA?.partHullCad, pBCad, uAxis, vAxis, q, pACad);
    const targetCircles = projectCirclesCad(snapProfileB?.circlesCad, pBCad, uAxis, vAxis);
    const movingCircles = projectCirclesCad(snapProfileA?.circlesCad, pBCad, uAxis, vAxis, q, pACad);
    const movingCirclesZeroSpin = projectCirclesCad(snapProfileA?.circlesCad, pBCad, uAxis, vAxis, qBase, pACad);
    const targetSeams = projectSeamsCad(snapProfileB?.seamsCad, pBCad, uAxis, vAxis);
    const movingSeams = projectSeamsCad(snapProfileA?.seamsCad, pBCad, uAxis, vAxis, q, pACad);
    const hullSrcA = snapProfileA?.faceHullCad || snapProfileA?.partHullCad || [];
    const movingPts2DZeroSpin = [];
    const tmpV = new THREE.Vector3();
    for (let i = 0; i < hullSrcA.length; i++) {
      const p = hullSrcA[i];
      tmpV.set(p[0] - pACad.x, p[1] - pACad.y, p[2] - pACad.z).applyQuaternion(qBase);
      movingPts2DZeroSpin.push([tmpV.dot(uAxis), tmpV.dot(vAxis)]);
    }
    const ovCtx = { movingPts2D: movingPts2DZeroSpin, targetBounds: targetFace || targetPart };
    const multiHoleAlns = findHoleAlignments(
      movingCirclesZeroSpin,
      targetCircles,
      snapSpinDeg,
      snapSlideX,
      snapSlideY,
      ovCtx,
    ).filter((a) => a.count >= 2);
    return {
      targetFace,
      targetPart,
      movingFace,
      movingPart,
      targetCircles,
      movingCircles,
      movingCirclesZeroSpin,
      movingPts2DZeroSpin,
      targetSeams,
      movingSeams,
      multiHoleAlns,
      nB,
      uAxis,
      vAxis,
      pBCad,
    };
  }

  function syncSnapBarReadouts() {
    const bar = $('asm-snap-bar');
    if (!bar || bar.classList.contains('hidden')) return;
    const sx = bar.querySelector('#snap-sx');
    const sy = bar.querySelector('#snap-sy');
    const sr = bar.querySelector('#snap-spin');
    if (sx && document.activeElement !== sx) sx.value = String(Number(snapSlideX.toFixed(1)));
    if (sy && document.activeElement !== sy) sy.value = String(Number(snapSlideY.toFixed(1)));
    if (sr && document.activeElement !== sr) sr.value = String(Math.round(snapSpinDeg));
  }

  function updateSnapRotHandle() {
    const handle = $('asm-snap-rot-handle');
    if (!handle) return;
    const st = getState();
    if (snapRotState || st?.world !== 'assembly') {
      handle.classList.add('hidden');
      return;
    }
    const pinPopOpen = !$('pin-popover')?.classList.contains('hidden');
    let targetIds = null;
    if (snapMode === 'face' && snapPickB && snapMovingIds.length) {
      targetIds = snapMovingIds;
    } else if (
      st?.assembly_is_project
      && !snapMode
      && !poseDockOpen
      && !measureOpen
      && !stepsOpen
      && !pinPopOpen
      && !isMultiSelectMode?.()
      && !isSubPartMode?.()
      && asmView.selectedIds.size > 0
    ) {
      targetIds = [...asmView.selectedIds];
    }
    if (!targetIds || !targetIds.length) {
      handle.classList.add('hidden');
      return;
    }
    const anchor = asmView.getPartsScreenAnchor?.(targetIds);
    if (!anchor || !anchor.top.visible) {
      handle.classList.add('hidden');
      return;
    }
    handle.style.left = `${Math.round(anchor.top.x)}px`;
    handle.style.top = `${Math.max(66, Math.round(anchor.top.y - 26))}px`;
    handle.classList.remove('hidden');
  }

  function getActiveSnapPlane() {
    if (snapMode !== 'face' || !snapPickA || !snapPickB || !snapMovingIds.length) return null;
    const bounds = computeMatedPlaneBounds();
    if (!bounds) return null;
    const { nB, uAxis, vAxis } = bounds;
    const pBCad = new THREE.Vector3(...snapPickB.pointCad).addScaledVector(nB, snapGapMm);
    const { cx, cy, cz } = asmView.originOffset || { cx: 0, cy: 0, cz: 0 };
    const cadPtToThree = (v) => new THREE.Vector3(v.x - cx, v.z - cz, -(v.y - cy));
    const cadVecToThree = (v) => new THREE.Vector3(v.x, v.z, -v.y).normalize();
    return {
      movingIds: [...snapMovingIds],
      planePointWorld: cadPtToThree(pBCad),
      planeNormalWorld: cadVecToThree(nB),
      uAxisWorld: cadVecToThree(uAxis),
      vAxisWorld: cadVecToThree(vAxis),
      solveSnap: (rawX, rawY, curSpinDeg = snapSpinDeg) => solveMatedPlaneSnap(rawX, rawY, {
        ...bounds,
        curSpinDeg,
      }),
      getSlide: () => ({ x: snapSlideX, y: snapSlideY, spinDeg: snapSpinDeg }),
      setSlide: (x, y, optSpinDeg = null) => {
        snapSlideX = Number(x) || 0;
        snapSlideY = Number(y) || 0;
        if (optSpinDeg != null && Number.isFinite(Number(optSpinDeg))) {
          let sd = ((Number(optSpinDeg) + 180) % 360 + 360) % 360 - 180;
          snapSpinDeg = sd;
        }
        syncSnapBarReadouts();
        updateSnapPreview();
        updateSnapRotHandle();
      },
      setSpin: (deg) => {
        snapSpinDeg = ((Number(deg) || 0) + 180) % 360;
        if (snapSpinDeg < 0) snapSpinDeg += 360;
        snapSpinDeg -= 180;
        syncSnapBarReadouts();
        updateSnapPreview();
        updateSnapRotHandle();
      },
    };
  }

  function initSnapRotHandle() {
    const handle = $('asm-snap-rot-handle');
    const rings = $('z-rot-rings');
    const hud = $('z-rot-hud');
    if (!handle || handle.dataset.boundSnapRot) return;
    handle.dataset.boundSnapRot = '1';

    handle.addEventListener('pointerdown', (e) => {
      const isSnapRot = Boolean(snapMode === 'face' && snapPickB && snapMovingIds.length);
      const isQuickZ = Boolean(!isSnapRot && getState()?.world === 'assembly' && getState()?.assembly_is_project && asmView.selectedIds.size > 0 && !snapMode && !poseDockOpen);
      if (!isSnapRot && !isQuickZ) return;
      e.preventDefault();
      e.stopPropagation();
      const ids = isSnapRot ? snapMovingIds : expandAsmObjectIds([...asmView.selectedIds]);
      const anchor = asmView.getPartsScreenAnchor?.(ids);
      const cx = anchor?.center.x || (window.innerWidth * 0.5);
      const cy = anchor?.center.y || (window.innerHeight * 0.5);
      const a0 = Math.atan2(e.clientY - cy, e.clientX - cx);
      const pivotCad = isQuickZ ? computeGroupCenterCadForWorld(ids, 'assembly') : null;
      snapRotState = {
        mode: isSnapRot ? 'snap' : 'quick_z',
        ids,
        pivotCad,
        pointerId: e.pointerId,
        cx,
        cy,
        a0,
        baseDeg: isSnapRot ? snapSpinDeg : 0,
        deg: isSnapRot ? snapSpinDeg : 0,
        snap: 45,
      };
      try { handle.setPointerCapture(e.pointerId); } catch (_) {}
      handle.classList.add('hidden');
      if (rings) {
        rings.style.left = `${Math.round(cx)}px`;
        rings.style.top = `${Math.round(cy)}px`;
        delete rings.dataset.axis;
        rings.dataset.snap = '45';
        rings.classList.remove('hidden');
      }
      if (hud) {
        hud.textContent = isSnapRot ? `↻ ${Math.round(snapSpinDeg)}° · 45° snap` : 'Z: 0° · 45° snap';
        hud.classList.remove('hidden');
      }
    });

    handle.addEventListener('pointermove', (e) => {
      if (!snapRotState || snapRotState.pointerId !== e.pointerId) return;
      const dx = e.clientX - snapRotState.cx;
      const dy = e.clientY - snapRotState.cy;
      const r = Math.hypot(dx, dy);
      const snap = r < 70 ? 45 : (r < 130 ? 15 : 1);
      if (rings) rings.dataset.snap = String(snap);
      if (snapRotState.mode === 'quick_z') {
        const rawDeg = -((Math.atan2(dy, dx) - snapRotState.a0) * 180 / Math.PI);
        const snapped = Math.round(rawDeg / snap) * snap;
        const norm = ((snapped + 180) % 360 + 360) % 360 - 180;
        snapRotState.deg = norm;
        snapRotState.snap = snap;
        if (hud) hud.textContent = `Z: ${norm > 0 ? '+' : ''}${Math.round(norm)}° · ${snap}° snap`;
        asmView.previewAssembleTransform(snapRotState.ids, {
          rzDeg: norm,
          pivotCad: snapRotState.pivotCad,
        });
        return;
      }
      // Face Snap: invert direction if face normal points away from camera so handle turns visually with finger
      const plane = getActiveSnapPlane();
      let sign = 1;
      if (plane && asmView.camera) {
        const camDir = asmView.camera.position.clone().sub(plane.planePointWorld);
        if (camDir.dot(plane.planeNormalWorld) < 0) sign = -1;
      }
      const deltaDeg = -sign * ((Math.atan2(dy, dx) - snapRotState.a0) * 180 / Math.PI);
      const raw = snapRotState.baseDeg + deltaDeg;
      const snapped = Math.round(raw / snap) * snap;
      const norm = ((snapped + 180) % 360 + 360) % 360 - 180;
      snapRotState.deg = norm;
      snapRotState.snap = snap;
      snapSpinDeg = norm;
      if (hud) hud.textContent = `↻ ${norm > 0 ? '+' : ''}${Math.round(norm)}° · ${snap}° snap`;
      syncSnapBarReadouts();
      updateSnapPreview();
    });

    const endRot = async (e) => {
      if (!snapRotState || snapRotState.pointerId !== e.pointerId) return;
      try { handle.releasePointerCapture(e.pointerId); } catch (_) {}
      const stRot = snapRotState;
      snapRotState = null;
      rings?.classList.add('hidden');
      hud?.classList.add('hidden');
      if (stRot.mode === 'quick_z') {
        if (Math.abs(stRot.deg) > 0.1) {
          const tgts = buildObjectTargets(stRot.ids);
          const payload = tgts.map((t) => ({
            ...t,
            rot_z_deg: Number(stRot.deg.toFixed(3)),
            pivot: stRot.pivotCad,
          }));
          asmView.commitAssemblePreview();
          await commitAssembleTransforms(payload, `Rotated Z ${stRot.deg > 0 ? '+' : ''}${Math.round(stRot.deg)}°`);
        } else {
          asmView.revertAssemblePreview();
        }
      }
      updateSnapRotHandle();
    };
    handle.addEventListener('pointerup', endRot);
    handle.addEventListener('pointercancel', endRot);
  }
  initSnapRotHandle();

  function computeSnapTransform() {
    if (!snapPickA || !snapPickB) return null;
    const pA = new THREE.Vector3(...snapPickA.pointCad);
    const pB = new THREE.Vector3(...snapPickB.pointCad);
    if (snapMode === 'point') {
      const diff = pB.clone().sub(pA);
      let gapVec = new THREE.Vector3();
      if (Math.abs(snapGapMm) > 1e-4 && diff.lengthSq() > 1e-6) {
        gapVec = diff.clone().normalize().multiplyScalar(-snapGapMm);
      }
      const d = diff.add(gapVec);
      return {
        quatCad: null,
        pivotCad: snapPickA.pointCad,
        dx: d.x,
        dy: d.y,
        dz: d.z,
      };
    }
    // Face-to-Face: rotate nA onto -nB (or +nB when flipped), auto-square straight edges,
    // spin in-plane around nB, and place pA onto pB + gap * nB + slideX * uAxis + slideY * vAxis!
    const mate = computeFaceMateQuatCad();
    if (!mate) return null;
    const { q, nB, uAxis, vAxis } = mate;
    const d = pB.clone()
      .addScaledVector(nB, snapGapMm)
      .addScaledVector(uAxis, snapSlideX)
      .addScaledVector(vAxis, snapSlideY)
      .sub(pA);
    return {
      quatCad: [q.x, q.y, q.z, q.w],
      pivotCad: snapPickA.pointCad,
      dx: d.x,
      dy: d.y,
      dz: d.z,
    };
  }

  function updateSnapPreview() {
    if (!snapPickA) {
      asmView.clearToolOverlay();
      return;
    }
    const ovFaces = [];
    const ovPoints = [];
    if (snapMode === 'face') {
      ovFaces.push({ world: snapPickA.pointWorld, normal: snapPickA.normalWorld, color: 0x38bdf8 });
      if (snapPickB) ovFaces.push({ world: snapPickB.pointWorld, normal: snapPickB.normalWorld, color: 0xfbbf24 });
    } else {
      ovPoints.push({ world: snapPickA.pointWorld, color: 0x38bdf8 });
      if (snapPickB) ovPoints.push({ world: snapPickB.pointWorld, color: 0xfbbf24 });
    }
    const line = snapPickB ? { a: snapPickA.pointWorld, b: snapPickB.pointWorld, color: 0xfbbf24 } : null;
    asmView.setToolOverlay({ points: ovPoints, faces: ovFaces, line });

    const tf = computeSnapTransform();
    if (tf && snapMovingIds.length) {
      asmView.previewAssembleTransform(snapMovingIds, tf);
    }
  }

  function handleSnapPick(hit) {
    if (!hit || !hit.partId) {
      if (snapPickB) {
        // Auto-commit when tapping empty canvas after mating (matching direct manipulation!)
        commitSnapAndClose();
        return;
      }
      toast('Tap directly on a part surface', 1400);
      return;
    }
    if (!snapPickA) {
      snapPickA = hit;
      snapMovingIds = expandAsmObjectIds([hit.partId]);
      snapProfileA = snapMode === 'face'
        ? (asmView.analyzeSnapFace?.(snapMovingIds, hit.pointWorld, hit.normalWorld) || null)
        : null;
      snapProfileB = null;
      asmView.selectParts(snapMovingIds);
      updateSnapPreview();
      renderSnapBar();
      return;
    }
    if (snapMovingIds.includes(hit.partId)) {
      // Once Face B is already picked, tapping the mated moving part keeps the fit (use Repick to restart)
      if (snapPickB && snapMode === 'face') return;
      // Before Face B is picked, tapping moving part re-picks surface A!
      asmView.revertAssemblePreview();
      snapPickA = hit;
      snapPickB = null;
      snapProfileA = snapMode === 'face'
        ? (asmView.analyzeSnapFace?.(snapMovingIds, hit.pointWorld, hit.normalWorld) || null)
        : null;
      snapProfileB = null;
      snapSlideX = 0;
      snapSlideY = 0;
      snapSpinDeg = 0;
      updateSnapPreview();
      renderSnapBar();
      updateSnapRotHandle();
      return;
    }
    snapPickB = hit;
    const targetIds = expandAsmObjectIds([hit.partId]);
    snapProfileB = snapMode === 'face'
      ? (asmView.analyzeSnapFace?.(targetIds, hit.pointWorld, hit.normalWorld) || null)
      : null;
    snapSlideX = 0;
    snapSlideY = 0;
    snapSpinDeg = 0;
    snapHoleCycleIdx = 0;
    updateSnapPreview();
    renderSnapBar();
    updateSnapRotHandle();
    onSnapChanged?.();
  }

  function renderSnapBar() {
    const bar = $('asm-snap-bar');
    if (!bar || !snapMode) return;
    const isFace = snapMode === 'face';
    const holeAlns = (isFace && snapPickB)
      ? (() => {
        const b = computeMatedPlaneBounds();
        if (!b) return [];
        const ovCtx = { movingPts2D: b.movingPts2DZeroSpin, targetBounds: b.targetFace || b.targetPart };
        return findHoleAlignments(b.movingCirclesZeroSpin, b.targetCircles, snapSpinDeg, snapSlideX, snapSlideY, ovCtx);
      })()
      : [];
    const holeBtnLabel = holeAlns.length
      ? (holeAlns[0].count >= 2 ? `Align ${holeAlns[0].count} Holes` : 'Align Hole')
      : '';
    const stepText = !snapPickA
      ? (isFace ? '1/2 · Tap face to move' : '1/2 · Tap point to move')
      : (!snapPickB
        ? (isFace ? `2/2 · Tap target face for "${snapPickA.partName}"` : `2/2 · Tap target point for "${snapPickA.partName}"`)
        : (isFace ? 'Drag to slide · ↻ to rotate' : `${snapPickA.partName} → ${snapPickB.partName}`));

    bar.innerHTML = `
      <div class="dup-head">
        <strong>${isFace ? 'Face Snap' : 'Point Snap'}</strong>
        <span class="muted" style="font-size:11px;margin-left:auto">${escapeHtml(stepText)}</span>
        ${snapPickB
          ? '<button class="dup-cta" id="snap-done" type="button" style="padding:4px 11px;font-size:12px">Done</button>'
          : '<button class="dup-ico-btn" id="snap-close" title="Cancel (Esc)" aria-label="Close">×</button>'}
      </div>
      ${snapPickB ? `
        <div class="snap-ctrl-row">
          ${isFace && holeBtnLabel ? `<button class="dup-qchip on" id="snap-holes" type="button" title="Align matching pins/holes (${holeAlns.length} fit${holeAlns.length > 1 ? 's' : ''})">${escapeHtml(holeBtnLabel)}</button>` : ''}
          ${isFace ? `<button class="dup-qchip" id="snap-center" type="button" title="Center mated faces">Center</button>` : ''}
          ${isFace ? `<button class="dup-qchip ${snapFlip ? 'on' : ''}" id="snap-flip" type="button">Flip</button>` : ''}
          <label class="ap-field" style="margin-left:auto"><i>Gap</i><input id="snap-gap" type="number" step="0.5" value="${snapGapMm}" /><span class="muted">mm</span></label>
        </div>
      ` : `
        <div class="snap-ctrl-row">
          <span class="muted" style="font-size:11.5px">Orbit, pan &amp; zoom freely · tap 3D surface</span>
        </div>
      `}
    `;
    bar.classList.remove('hidden');

    const cls = bar.querySelector('#snap-close');
    if (cls) cls.onclick = () => closeSnapMode({ revert: true });
    const dn = bar.querySelector('#snap-done');
    if (dn) dn.onclick = () => commitSnapAndClose();

    const hlBtn = bar.querySelector('#snap-holes');
    if (hlBtn) {
      hlBtn.onclick = () => {
        const b = computeMatedPlaneBounds();
        if (!b) return;
        const ovCtx = { movingPts2D: b.movingPts2DZeroSpin, targetBounds: b.targetFace || b.targetPart };
        const alns = findHoleAlignments(b.movingCirclesZeroSpin, b.targetCircles, snapSpinDeg, snapSlideX, snapSlideY, ovCtx);
        if (!alns.length) return;
        const pick = alns[snapHoleCycleIdx % alns.length];
        snapHoleCycleIdx = (snapHoleCycleIdx + 1) % alns.length;
        snapSpinDeg = pick.spinDeg;
        snapSlideX = pick.x;
        snapSlideY = pick.y;
        updateSnapPreview();
        updateSnapRotHandle();
        const sp = getActiveSnapPlane();
        if (sp && pick.rings?.length) {
          const originW = sp.planePointWorld.clone().addScaledVector(sp.planeNormalWorld, 0.35);
          const nW = sp.planeNormalWorld;
          const guides = pick.rings.map((rg) => {
            const c = originW.clone().addScaledVector(sp.uAxisWorld, rg.u).addScaledVector(sp.vAxisWorld, rg.v);
            return { ring: { center: [c.x, c.y, c.z], normal: [nW.x, nW.y, nW.z], radius: rg.r, color: 0x34d399 } };
          });
          asmView.setDragSnapGuides?.(guides);
        }
        toast(pick.count >= 2 ? `Locked ${pick.count} matching holes` : 'Aligned concentric hole', 1400);
      };
    }
    const ctr = bar.querySelector('#snap-center');
    if (ctr) {
      ctr.onclick = () => {
        const b = computeMatedPlaneBounds();
        const mB = b?.movingFace || b?.movingPart;
        const tB = b?.targetFace || b?.targetPart;
        if (mB && tB) {
          snapSlideX = Number((tB.midU - mB.midU).toFixed(2));
          snapSlideY = Number((tB.midV - mB.midV).toFixed(2));
          updateSnapPreview();
          updateSnapRotHandle();
          toast('Centered on target face', 1200);
        }
      };
    }
    const fl = bar.querySelector('#snap-flip');
    if (fl) {
      fl.onclick = () => {
        snapFlip = !snapFlip;
        snapHoleCycleIdx = 0;
        asmView.clearDragSnapGuides?.();
        updateSnapPreview();
        renderSnapBar();
        updateSnapRotHandle();
      };
    }
    const gp = bar.querySelector('#snap-gap');
    if (gp) {
      gp.oninput = () => {
        const v = Number(gp.value);
        if (Number.isFinite(v)) {
          snapGapMm = v;
          updateSnapPreview();
        }
      };
    }
  }

  // ==================== TIER 2B: UNIVERSAL 3D MEASURE TOOL ====================

  function toggleMeasureMode() {
    if (measureOpen) {
      closeMeasureMode();
    } else {
      closeAllModes({ keep: 'measure' });
      measureOpen = true;
      measureA = null;
      measureB = null;
      syncHudToolButtons();
      renderMeasureBar();
    }
  }

  function closeMeasureMode() {
    measureOpen = false;
    measureA = null;
    measureB = null;
    asmView.clearToolOverlay();
    printView.clearToolOverlay();
    $('measure-bar')?.classList.add('hidden');
    syncHudToolButtons();
  }

  function handleMeasurePick(hit) {
    if (!hit) {
      toast('Tap on a part surface to place measurement point', 1500);
      return;
    }
    const view = activeView();
    if (!measureA || (measureA && measureB)) {
      measureA = hit;
      measureB = null;
      view.setToolOverlay({ points: [{ world: hit.pointWorld, color: 0x38bdf8 }] });
    } else {
      measureB = hit;
      view.setToolOverlay({
        points: [
          { world: measureA.pointWorld, color: 0x38bdf8 },
          { world: measureB.pointWorld, color: 0xfbbf24 },
        ],
        line: { a: measureA.pointWorld, b: measureB.pointWorld, color: 0xfbbf24 },
      });
    }
    renderMeasureBar();
  }

  function renderMeasureBar() {
    const bar = $('measure-bar');
    if (!bar || !measureOpen) return;
    let bodyHtml = '<span class="muted">Tap point A on any part surface</span>';
    if (measureA && !measureB) {
      bodyHtml = `<span class="muted">Point A set (${measureA.partName}) · Tap point B</span>`;
    } else if (measureA && measureB) {
      const dx = measureB.pointCad[0] - measureA.pointCad[0];
      const dy = measureB.pointCad[1] - measureA.pointCad[1];
      const dz = measureB.pointCad[2] - measureA.pointCad[2];
      const dist = Math.hypot(dx, dy, dz);
      const nA = new THREE.Vector3(...measureA.normalCad).normalize();
      const nB = new THREE.Vector3(...measureB.normalCad).normalize();
      const angDeg = THREE.MathUtils.radToDeg(Math.acos(Math.max(-1, Math.min(1, nA.dot(nB)))));
      bodyHtml = `
        <strong class="mono meas-dist">${dist.toFixed(2)} mm</strong>
        <span class="mono muted meas-deltas">ΔX ${Math.abs(dx).toFixed(1)} · ΔY ${Math.abs(dy).toFixed(1)} · ΔZ ${Math.abs(dz).toFixed(1)} · ∠ ${angDeg.toFixed(1)}°</span>
      `;
    }
    bar.innerHTML = `
      <div class="meas-main">
        <span class="meas-tag">Measure</span>
        <div class="meas-readout">${bodyHtml}</div>
        <div class="meas-acts">
          ${measureA ? `<button class="pbc-btn" id="meas-clear" type="button">Clear</button>` : ''}
          <button class="chip-close-btn" id="meas-close" type="button" aria-label="Close">×</button>
        </div>
      </div>
    `;
    bar.classList.remove('hidden');
    const cl = bar.querySelector('#meas-clear');
    if (cl) {
      cl.onclick = () => {
        measureA = null;
        measureB = null;
        activeView().clearToolOverlay();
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
    closeAllModes({ keep: 'steps' });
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

  function handleSurfacePick(clientX, clientY) {
    if (!isPickModeActive()) return false;
    const view = activeView();
    const hit = view.pickSurfaceAt(clientX, clientY);
    if (poseDockOpen && poseLayFlatPick) {
      handleLayFlatPick(hit);
      return true;
    }
    if (measureOpen) {
      handleMeasurePick(hit);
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
    isSnapModeOpen: () => Boolean(snapMode),
    hasActiveSnapPreview: () => Boolean(snapMode && snapPickB),
    cancelSnapPreview: () => {
      closeSnapMode({ revert: true });
      toast('Reverted snap', 1300);
    },
    commitSnapAndClose,
    getActiveSnapPlane,
    updateSnapRotHandle,
    isMeasureOpen: () => measureOpen,
    isStepsOpen: () => stepsOpen,
    openContextMenu,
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
