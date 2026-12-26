// BamBuild — Assembly View Tools (Tiers 1-3):
//   Tier 1: 3D Pose Dock (Move X/Y/Z, Rotate RX/RY/RZ, Reset) + Assembly Part Context Menu
//   Tier 2: Face-to-Face & Point-to-Point Snap + Universal 3D Measure Tool (Assembly & Model)
//   Tier 3: BambuStudio `Metadata/assembly_step.json` Build Guide Step Player
import * as THREE from 'three';
import { escHtml as escapeHtml, safeCssColor } from './shared/utils.js';
import { apiPost } from './shared/api.js';
import {
  buildBasisFromDominantDirCad,
  computeAutoSquareAngleRad,
  projectHullBoundsCad,
  projectCirclesCad,
  extractAxisEdgeRailsCad,
  findHoleAlignments,
  solveMatedPlaneSnap,
} from './three/snap_geometry.js';

export function createAssemblyTools(opts) {
  const {
    $, getState, getAsmMeta, asmView, printView, toast,
    onStateUpdated, onReloadAssembly, onOpenColorPicker, onJumpToPlate,
    renderContextChip, onRenderAssemblyPanels, enqueueAsmEdit,
  } = opts;

  let poseDockOpen = false;
  let posePartIds = [];
  let poseDelta = { dx: 0, dy: 0, dz: 0, rx: 0, ry: 0, rz: 0 };
  let posePivotCad = null;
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
    return Boolean(measureOpen || snapMode);
  }

  function expandAsmObjectIds(ids) {
    const meta = getAsmMeta();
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

  function buildObjectTargets(partIds) {
    const meta = getAsmMeta();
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

  function computeGroupCenterCad(partIds) {
    const meta = getAsmMeta();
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
        <button class="pcm-item" data-act="pose"><span>Move &amp; Rotate (3D)…</span><span class="pcm-hint">✥</span></button>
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

  // ==================== TIER 1: 3D POSE DOCK (MOVE X/Y/Z + ROTATE RX/RY/RZ) ====================

  function openPoseDock(ids) {
    const st = getState();
    if (!st?.assembly_is_project) {
      toast('3D pose editing is available on .3mf projects', 2200);
      return;
    }
    const expanded = expandAsmObjectIds(ids && ids.length ? ids : [...asmView.selectedIds]);
    if (!expanded.length) return;
    closeAllModes({ keep: 'pose' });
    posePartIds = expanded;
    poseDelta = { dx: 0, dy: 0, dz: 0, rx: 0, ry: 0, rz: 0 };
    posePivotCad = computeGroupCenterCad(expanded);
    poseDockOpen = true;
    $('sel-float-chip')?.classList.add('hidden');
    renderPoseDock();
  }

  function closePoseDock({ revert = true } = {}) {
    if (revert) asmView.revertAssemblePreview();
    poseDockOpen = false;
    posePartIds = [];
    $('asm-pose-dock')?.classList.add('hidden');
    renderContextChip?.();
  }

  function applyLivePosePreview() {
    asmView.previewAssembleTransform(posePartIds, {
      dx: poseDelta.dx,
      dy: poseDelta.dy,
      dz: poseDelta.dz,
      rxDeg: poseDelta.rx,
      ryDeg: poseDelta.ry,
      rzDeg: poseDelta.rz,
      pivotCad: posePivotCad,
    });
  }

  function renderPoseDock() {
    const dock = $('asm-pose-dock');
    if (!dock || !poseDockOpen) return;
    const meta = getAsmMeta();
    const p0 = (meta?.parts || []).find((p) => p.id === posePartIds[0]);
    const targets = buildObjectTargets(posePartIds);
    const title = targets.length > 1 ? `3D Pose · ${targets.length} objects` : `3D Pose · ${p0?.name || 'Part'}`;
    const hasChanges = Object.values(poseDelta).some((v) => Math.abs(v) > 1e-4);

    dock.innerHTML = `
      <div class="dup-head">
        <span class="pl-sw" style="background:${safeCssColor(p0?.color_hex, '#3da5ff')}"></span>
        <strong>${escapeHtml(title)}</strong>
        <button class="dup-ico-btn" id="ap-close" title="Cancel (Esc)" aria-label="Close">×</button>
      </div>
      <div class="ap-grid">
        <div class="ap-row">
          <span class="ap-lbl">Move</span>
          <label class="ap-field"><i>X</i><input id="ap-dx" type="number" step="1" value="${poseDelta.dx}" /></label>
          <label class="ap-field"><i>Y</i><input id="ap-dy" type="number" step="1" value="${poseDelta.dy}" /></label>
          <label class="ap-field"><i>Z</i><input id="ap-dz" type="number" step="1" value="${poseDelta.dz}" /></label>
        </div>
        <div class="ap-z-bar">
          <span class="ap-lbl">Z Lift</span>
          <input id="ap-z-slider" type="range" min="-120" max="120" step="0.5" value="${Math.max(-120, Math.min(120, poseDelta.dz))}" />
          <span class="mono ap-z-val" id="ap-z-val">${poseDelta.dz >= 0 ? '+' : ''}${Number(poseDelta.dz).toFixed(1)}mm</span>
        </div>
        <div class="ap-row">
          <span class="ap-lbl">Rotate</span>
          <label class="ap-field"><i>RX</i><input id="ap-rx" type="number" step="15" value="${poseDelta.rx}" /></label>
          <label class="ap-field"><i>RY</i><input id="ap-ry" type="number" step="15" value="${poseDelta.ry}" /></label>
          <label class="ap-field"><i>RZ</i><input id="ap-rz" type="number" step="15" value="${poseDelta.rz}" /></label>
        </div>
        <div class="ap-qchips">
          <button class="dup-qchip" data-rot="rx" data-deg="90">X +90°</button>
          <button class="dup-qchip" data-rot="ry" data-deg="90">Y +90°</button>
          <button class="dup-qchip" data-rot="rz" data-deg="90">Z +90°</button>
          <button class="dup-qchip" data-rot="rz" data-deg="-90">Z −90°</button>
        </div>
      </div>
      <div class="dup-foot">
        <button class="viol-link" id="ap-reset" type="button">Reset Pose</button>
        <div class="ap-foot-acts">
          <button class="pbc-btn" id="ap-cancel" type="button">Cancel</button>
          <button class="dup-cta" id="ap-apply" type="button" ${hasChanges ? '' : 'disabled'}>Apply</button>
        </div>
      </div>
    `;
    dock.classList.remove('hidden');

    const updateApplyState = () => {
      const changed = Object.values(poseDelta).some((v) => Math.abs(v) > 1e-4);
      const ab = dock.querySelector('#ap-apply');
      if (ab) ab.disabled = !changed;
    };
    const bindNum = (id, key) => {
      const el = dock.querySelector(id);
      if (!el) return;
      el.oninput = () => {
        const v = Number(el.value);
        if (!Number.isFinite(v)) return;
        poseDelta[key] = v;
        if (key === 'dz') {
          const sl = dock.querySelector('#ap-z-slider');
          const vl = dock.querySelector('#ap-z-val');
          if (sl) sl.value = String(Math.max(-120, Math.min(120, v)));
          if (vl) vl.textContent = `${v >= 0 ? '+' : ''}${v.toFixed(1)}mm`;
        }
        applyLivePosePreview();
        updateApplyState();
      };
    };
    bindNum('#ap-dx', 'dx');
    bindNum('#ap-dy', 'dy');
    bindNum('#ap-dz', 'dz');
    bindNum('#ap-rx', 'rx');
    bindNum('#ap-ry', 'ry');
    bindNum('#ap-rz', 'rz');

    const zSl = dock.querySelector('#ap-z-slider');
    if (zSl) {
      zSl.oninput = () => {
        const v = Number(zSl.value) || 0;
        poseDelta.dz = v;
        const inp = dock.querySelector('#ap-dz');
        const vl = dock.querySelector('#ap-z-val');
        if (inp) inp.value = String(v);
        if (vl) vl.textContent = `${v >= 0 ? '+' : ''}${v.toFixed(1)}mm`;
        applyLivePosePreview();
        updateApplyState();
      };
    }

    dock.querySelectorAll('[data-rot]').forEach((b) => {
      b.onclick = () => {
        const axis = b.dataset.rot;
        const deg = Number(b.dataset.deg) || 0;
        poseDelta[axis] = ((poseDelta[axis] + deg + 180) % 360 + 360) % 360 - 180;
        const inp = dock.querySelector(`#ap-${axis}`);
        if (inp) inp.value = String(poseDelta[axis]);
        applyLivePosePreview();
        updateApplyState();
      };
    });

    dock.querySelector('#ap-close').onclick = () => closePoseDock({ revert: true });
    dock.querySelector('#ap-cancel').onclick = () => closePoseDock({ revert: true });
    dock.querySelector('#ap-reset').onclick = async () => {
      const tgts = buildObjectTargets(posePartIds);
      closePoseDock({ revert: true });
      await commitAssembleTransforms(tgts.map((t) => ({ ...t, reset: true })), 'Reset part pose');
    };
    dock.querySelector('#ap-apply').onclick = async () => {
      const tgts = buildObjectTargets(posePartIds);
      const payload = tgts.map((t) => ({
        ...t,
        dx_mm: Number(poseDelta.dx.toFixed(3)),
        dy_mm: Number(poseDelta.dy.toFixed(3)),
        dz_mm: Number(poseDelta.dz.toFixed(3)),
        rot_x_deg: Number(poseDelta.rx.toFixed(3)),
        rot_y_deg: Number(poseDelta.ry.toFixed(3)),
        rot_z_deg: Number(poseDelta.rz.toFixed(3)),
        pivot: posePivotCad,
      }));
      asmView.commitAssemblePreview();
      closePoseDock({ revert: false });
      await commitAssembleTransforms(payload, 'Updated 3D pose');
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
    // Rule 2: Auto-square Face A's dominant straight edge against Face B's edge axis (nearest 90°)
    let qBase = qAlign;
    const squareRad = computeAutoSquareAngleRad(snapProfileA?.dominantDirCad, qAlign, nB, uAxis);
    if (Math.abs(squareRad) > 1e-4) {
      const qSquare = new THREE.Quaternion().setFromAxisAngle(nB, squareRad);
      qBase = qSquare.multiply(qAlign);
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
    const hullSrcA = snapProfileA?.faceHullCad || snapProfileA?.partHullCad || [];
    const movingPts2DZeroSpin = [];
    const tmpV = new THREE.Vector3();
    for (let i = 0; i < hullSrcA.length; i++) {
      const p = hullSrcA[i];
      tmpV.set(p[0] - pACad.x, p[1] - pACad.y, p[2] - pACad.z).applyQuaternion(qBase);
      movingPts2DZeroSpin.push([tmpV.dot(uAxis), tmpV.dot(vAxis)]);
    }
    const { railsU: targetRailsU, railsV: targetRailsV } = extractAxisEdgeRailsCad(
      snapProfileB?.boundaryEdgesCad,
      pBCad,
      uAxis,
      vAxis,
    );
    return {
      targetFace,
      targetPart,
      movingFace,
      movingPart,
      targetCircles,
      movingCircles,
      movingCirclesZeroSpin,
      movingPts2DZeroSpin,
      targetRailsU,
      targetRailsV,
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
    if (snapMode !== 'face' || !snapPickB || !snapMovingIds.length || snapRotState || getState()?.world !== 'assembly') {
      handle.classList.add('hidden');
      return;
    }
    const anchor = asmView.getPartsScreenAnchor?.(snapMovingIds);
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
      solveSnap: (rawX, rawY) => solveMatedPlaneSnap(rawX, rawY, bounds),
      getSlide: () => ({ x: snapSlideX, y: snapSlideY, spinDeg: snapSpinDeg }),
      setSlide: (x, y) => {
        snapSlideX = Number(x) || 0;
        snapSlideY = Number(y) || 0;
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
      if (snapMode !== 'face' || !snapPickB || !snapMovingIds.length) return;
      e.preventDefault();
      e.stopPropagation();
      const anchor = asmView.getPartsScreenAnchor?.(snapMovingIds);
      const cx = anchor?.center.x || (window.innerWidth * 0.5);
      const cy = anchor?.center.y || (window.innerHeight * 0.5);
      const a0 = Math.atan2(e.clientY - cy, e.clientX - cx);
      snapRotState = { pointerId: e.pointerId, cx, cy, a0, baseDeg: snapSpinDeg, deg: snapSpinDeg, snap: 45 };
      try { handle.setPointerCapture(e.pointerId); } catch (_) {}
      handle.classList.add('hidden');
      if (rings) {
        rings.style.left = `${Math.round(cx)}px`;
        rings.style.top = `${Math.round(cy)}px`;
        rings.classList.remove('hidden');
      }
      if (hud) {
        hud.textContent = `↻ ${Math.round(snapSpinDeg)}° · 45° snap`;
        hud.classList.remove('hidden');
      }
    });

    handle.addEventListener('pointermove', (e) => {
      if (!snapRotState || snapRotState.pointerId !== e.pointerId) return;
      const dx = e.clientX - snapRotState.cx;
      const dy = e.clientY - snapRotState.cy;
      const r = Math.hypot(dx, dy);
      const snap = r < 70 ? 45 : (r < 130 ? 15 : 1);
      // Invert direction if face normal points away from camera so handle always turns visually with finger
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

    const endRot = (e) => {
      if (!snapRotState || snapRotState.pointerId !== e.pointerId) return;
      try { handle.releasePointerCapture(e.pointerId); } catch (_) {}
      snapRotState = null;
      rings?.classList.add('hidden');
      hud?.classList.add('hidden');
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
      ? (isFace ? '1/2 · Tap face on part to move' : '1/2 · Tap point on part to move')
      : (!snapPickB
        ? (isFace ? `2/2 · Tap target face to mate "${snapPickA.partName}"` : `2/2 · Tap target point for "${snapPickA.partName}"`)
        : (isFace ? 'Drag part to slide · ↻ to rotate' : `${snapPickA.partName} → ${snapPickB.partName}`));

    bar.innerHTML = `
      <div class="dup-head">
        <strong>${isFace ? 'Face Snap' : 'Point Snap'}</strong>
        <span class="muted" style="font-size:11px;margin-left:auto">${escapeHtml(stepText)}</span>
        <button class="dup-ico-btn" id="snap-close" title="Cancel (Esc)" aria-label="Close">×</button>
      </div>
      ${snapPickB ? `
        ${isFace ? `
          <div class="snap-ctrl-row">
            <label class="ap-field"><i>X</i><input id="snap-sx" type="number" step="0.5" value="${Number(snapSlideX.toFixed(1))}" /></label>
            <label class="ap-field"><i>Y</i><input id="snap-sy" type="number" step="0.5" value="${Number(snapSlideY.toFixed(1))}" /></label>
            <label class="ap-field"><i>↻</i><input id="snap-spin" type="number" step="15" value="${Math.round(snapSpinDeg)}" /><span class="muted">°</span></label>
            <button class="dup-qchip" id="snap-rot90" type="button" title="Rotate +90° on mated face">+90°</button>
          </div>
        ` : ''}
        <div class="snap-ctrl-row">
          ${isFace && holeBtnLabel ? `<button class="dup-qchip on" id="snap-holes" type="button" title="Align matching pins/holes (${holeAlns.length} fit${holeAlns.length > 1 ? 's' : ''})">${escapeHtml(holeBtnLabel)}</button>` : ''}
          ${isFace ? `<button class="dup-qchip" id="snap-center" type="button" title="Center mated faces">Center</button>` : ''}
          ${isFace ? `<button class="dup-qchip ${snapFlip ? 'on' : ''}" id="snap-flip" type="button">Flip</button>` : ''}
          ${isFace ? `<button class="dup-qchip" id="snap-zero-xy" type="button" title="Reset slide & rotation to 0">Reset</button>` : ''}
          <label class="ap-field"><i>Gap</i><input id="snap-gap" type="number" step="0.5" value="${snapGapMm}" /><span class="muted">mm</span></label>
          <button class="pbc-btn" id="snap-repick" type="button">Repick</button>
          <button class="dup-cta" id="snap-apply" type="button">Apply Snap</button>
        </div>
      ` : `
        <div class="snap-ctrl-row">
          <span class="muted" style="font-size:11.5px">Orbit, pan &amp; zoom freely · tap 3D surface</span>
          ${snapPickA ? `<button class="pbc-btn" id="snap-repick" type="button" style="margin-left:auto">Repick</button>` : ''}
        </div>
      `}
    `;
    bar.classList.remove('hidden');

    bar.querySelector('#snap-close').onclick = () => closeSnapMode({ revert: true });
    const rp = bar.querySelector('#snap-repick');
    if (rp) {
      rp.onclick = () => {
        asmView.revertAssemblePreview();
        asmView.clearDragSnapGuides?.();
        snapPickA = null;
        snapPickB = null;
        snapProfileA = null;
        snapProfileB = null;
        snapSlideX = 0;
        snapSlideY = 0;
        snapSpinDeg = 0;
        snapHoleCycleIdx = 0;
        updateSnapPreview();
        renderSnapBar();
        updateSnapRotHandle();
      };
    }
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
        syncSnapBarReadouts();
        updateSnapPreview();
        updateSnapRotHandle();
        // Highlight the locked holes right on the mated plane!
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
          syncSnapBarReadouts();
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
    const zxy = bar.querySelector('#snap-zero-xy');
    if (zxy) {
      zxy.onclick = () => {
        snapSlideX = 0;
        snapSlideY = 0;
        snapSpinDeg = 0;
        syncSnapBarReadouts();
        updateSnapPreview();
        updateSnapRotHandle();
      };
    }
    const rot90 = bar.querySelector('#snap-rot90');
    if (rot90) {
      rot90.onclick = () => {
        snapSpinDeg = ((snapSpinDeg + 90 + 180) % 360 + 360) % 360 - 180;
        syncSnapBarReadouts();
        updateSnapPreview();
        updateSnapRotHandle();
      };
    }
    const bindField = (id, setter) => {
      const num = bar.querySelector(id);
      if (!num) return;
      num.oninput = () => {
        const v = Number(num.value);
        if (!Number.isFinite(v)) return;
        setter(v);
        updateSnapPreview();
        updateSnapRotHandle();
      };
    };
    bindField('#snap-sx', (v) => { snapSlideX = v; });
    bindField('#snap-sy', (v) => { snapSlideY = v; });
    bindField('#snap-spin', (v) => { snapSpinDeg = v; });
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
    const ap = bar.querySelector('#snap-apply');
    if (ap) {
      ap.onclick = async () => {
        const tf = computeSnapTransform();
        if (!tf) return;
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
    isSnapModeOpen: () => Boolean(snapMode),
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
