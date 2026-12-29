// 3D Viewport Pointer/Touch Input Controller — orbit, pan, zoom-to-cursor, pinch,
// long-press, double-tap, part-drag, pin-drag, and slice bead picking.
// Bound onto an AssemblyView instance via bindViewportInput.call(this), preserving
// this._onWindowBlur cleanup in AssemblyView.dispose().

import * as THREE from 'three';
import {
  cadToWorld,
  cadQuatToThree,
  radialSnapStepDeg,
  snapAngleDeg,
  TOUCH_DRAG_LIFT_PX,
  TOUCH_DRAG_LIFT_MS,
  touchDragLiftPx,
} from '../shared/cad_coords.js';

export function bindViewportInput() {
  const dom = this.renderer.domElement;
  dom.style.touchAction = 'none';
  // Suppress iOS Safari magnifying loupe, callout menu, and pinch-page zoom on tap+tap-hold+drag
  dom.addEventListener('touchstart', (e) => e.preventDefault(), { passive: false });
  dom.addEventListener('gesturestart', (e) => e.preventDefault(), { passive: false });

  // Raycast Zoom-to-Cursor (blended with selection: closest point on selection, or assembly if none)
  dom.addEventListener('wheel', (e) => {
    e.preventDefault();
    this._anim = null;
    const pt = this._smartPivotPoint(e);
    const delta = Math.max(-160, Math.min(160, e.deltaY));
    this._zoomAboutPoint(pt, Math.pow(1.0018, delta));
    this._showPivotDot(pt, 450);
    this.cb.onCameraChange(this.getCameraState());
  }, { passive: false });

  dom.addEventListener('contextmenu', (e) => e.preventDefault());

  const clearLongPress = () => {
    if (this._longPressTimer) {
      clearTimeout(this._longPressTimer);
      this._longPressTimer = null;
    }
  };
  const clearSingleTap = () => {
    if (this._singleTapTimer) {
      clearTimeout(this._singleTapTimer);
      this._singleTapTimer = null;
    }
  };
  const setGestureBadge = (label) => {
    if (this.cb.onGestureMode) this.cb.onGestureMode(label || '');
  };
  const pickAssemblyPartAt = (clientX, clientY) => {
    if (!this.modelRoot.visible) return null;
    this._raycaster.setFromCamera(this._ndcFromClient(clientX, clientY), this.camera);
    const hits = this._raycastPartsFast();
    if (!hits.length) return null;
    const d0 = hits[0].distance;
    const near = [];
    const seenPids = new Set();
    for (const h of hits) {
      if (h.distance - d0 > 0.25) break;
      const id = h.object.userData.partId;
      if (!seenPids.has(id)) {
        seenPids.add(id);
        const sz = h.object.geometry?.boundingBox?.getSize(new THREE.Vector3());
        const vol = sz ? (sz.x * sz.y * sz.z) : 1e9;
        near.push({ hit: h, pid: id, vol });
      }
    }
    near.sort((a, b) => a.vol - b.vol);
    let chosen = near[0];
    if (near.length > 1 && this.selectedIds.size === 1 && this.selectedIds.has(chosen.pid)) {
      chosen = near[1];
    }
    return chosen.pid;
  };
  const pickAssemblyPartForgiving = (clientX, clientY, radiusPx = 14) => {
    const exact = pickAssemblyPartAt(clientX, clientY);
    if (exact) return exact;
    const dirs = [
      [1, 0], [-1, 0], [0, 1], [0, -1],
      [0.707, 0.707], [-0.707, 0.707], [0.707, -0.707], [-0.707, -0.707],
    ];
    for (const r of [radiusPx * 0.55, radiusPx]) {
      for (const [dx, dy] of dirs) {
        const hit = pickAssemblyPartAt(clientX + dx * r, clientY + dy * r);
        if (hit) return hit;
      }
    }
    return null;
  };

  const rollbackActiveDrag = (nav) => {
    if (!nav) return false;
    this.clearDragSnapGuides?.();
    if (nav.mode === 'gizmo_drag') {
      this.transformGizmo?.setActiveAxis(null);
      document.getElementById('z-rot-hud')?.classList.add('hidden');
      const rings = document.getElementById('z-rot-rings');
      if (rings) { rings.classList.add('hidden'); delete rings.dataset.axis; }
      if (typeof this.cb.onGizmoDragCancel === 'function') {
        this.cb.onGizmoDragCancel(nav.axis);
      } else {
        this.cb.onGizmoDragEnd?.(nav.axis);
      }
      this.markDirty(2);
      return true;
    }
    if (nav.mode === 'part_drag') {
      if (nav.moved) {
        if (nav.contactDrag) {
          this.revertAssemblePreview?.();
        } else if (nav.startPositions) {
          for (const [sid, p0] of nav.startPositions) {
            const rec = this.partMeshes.get(sid);
            if (rec) rec.mesh.position.copy(p0);
          }
          this._refreshSelectionBoxes();
          this.markDirty(2);
        }
        if (nav.startPins?.length) {
          for (const sp of nav.startPins) sp.mesh.position.copy(sp.pos);
          this._updatePinScales();
        }
      }
      return true;
    }
    return false;
  };

  let _touchLiftRaf = 0;
  const cancelTouchLiftAnim = () => {
    if (_touchLiftRaf) {
      cancelAnimationFrame(_touchLiftRaf);
      _touchLiftRaf = 0;
    }
  };
  const currentNavLiftY = (nav) => {
    if (!nav?.isTouch || !nav.targetOffsetY) return 0;
    const elapsed = nav.liftStartMs != null ? (performance.now() - nav.liftStartMs) : TOUCH_DRAG_LIFT_MS;
    return touchDragLiftPx(elapsed, nav.targetOffsetY, TOUCH_DRAG_LIFT_MS);
  };
  const startTouchLiftAnim = (nav, onTick) => {
    cancelTouchLiftAnim();
    if (!nav?.isTouch || !nav.targetOffsetY) return;
    const step = () => {
      _touchLiftRaf = 0;
      if (this._nav !== nav) return;
      nav.offsetY = currentNavLiftY(nav);
      nav.pickY = Math.max(56, nav.y - nav.offsetY);
      onTick(nav);
      if (performance.now() - nav.liftStartMs < TOUCH_DRAG_LIFT_MS) {
        _touchLiftRaf = requestAnimationFrame(step);
      }
    };
    _touchLiftRaf = requestAnimationFrame(step);
  };

  const resetNav = () => {
    clearLongPress();
    clearSingleTap();
    cancelTouchLiftAnim();
    if (this._nav?.mode === 'pin_drag' || this._movingPinId) {
      this.clearMovingPin();
      this.clearPinPreview();
    }
    if (this._nav?.mode === 'measure_drag') {
      this.cb.onMeasureDragEnd?.(this._nav.slot, this._nav.x, this._nav.pickY ?? this._nav.y, this._nav.isTouch, true);
    }
    rollbackActiveDrag(this._nav);
    this.clearDragSnapGuides?.();
    this._touches.clear();
    this._nav = null;
    this._longPressFired = false;
    this._holdMultiSelected = false;
    this._holdWasSelected = false;
    this._holdPartId = null;
    this._holdPointerId = null;
    this._hidePivotDot();
    setGestureBadge('');
  };

  const startPinDrag = (pinHit, pointerId, isTouch, sx, sy) => {
    if (!pinHit?.mesh || !pinHit?.pin) return;
    if (isTouch && navigator.vibrate) navigator.vibrate(15);
    // Set _movingPinId BEFORE onStartMovePin so even if closing the popover calls setPins(),
    // the original pin stays hidden throughout the entire drag!
    this._movingPinId = pinHit.pin.id || null;
    pinHit.mesh.visible = false;
    if (this.cb.onStartMovePin) this.cb.onStartMovePin(pinHit.pin);
    this._updatePinScales();
    this._hidePivotDot();
    // On touch, smoothly ramp the target crosshair + pin 40px upward from its original surface
    // position over 160ms so it glides out from under the user's fingertip without jumping!
    const targetOffsetY = isTouch ? TOUCH_DRAG_LIFT_PX : 0;
    const pickY = Math.max(56, sy);
    const nav = {
      mode: 'pin_drag',
      pointerId,
      isTouch,
      offsetY: 0,
      targetOffsetY,
      liftStartMs: isTouch ? performance.now() : null,
      pin: pinHit.pin,
      pinMesh: pinHit.mesh,
      x0: sx, y0: sy,
      x: sx, y: sy,
      pickY,
      lastInfo: null,
      moved: true,
    };
    this._nav = nav;
    const info = this.previewPinAtClient(sx, pickY, true);
    nav.lastInfo = info;
    setGestureBadge('Move Pin — drag & release');
    if (isTouch) {
      startTouchLiftAnim(nav, (cur) => {
        cur.lastInfo = this.previewPinAtClient(cur.x, cur.pickY, true);
      });
    }
  };

  const startMeasureDrag = (slot, pointerId, isTouch, sx, sy) => {
    if (!slot) return;
    clearLongPress();
    clearSingleTap();
    if (isTouch && navigator.vibrate) navigator.vibrate(12);
    this._hidePivotDot();
    const targetOffsetY = isTouch ? TOUCH_DRAG_LIFT_PX : 0;
    const pickY = Math.max(56, sy);
    const nav = {
      mode: 'measure_drag',
      pointerId,
      isTouch,
      slot,
      offsetY: 0,
      targetOffsetY,
      liftStartMs: isTouch ? performance.now() : null,
      x0: sx, y0: sy,
      x: sx, y: sy,
      pickY,
      moved: true,
    };
    this._nav = nav;
    this.cb.onMeasureDragStart?.(slot, sx, pickY, isTouch);
    if (isTouch) {
      startTouchLiftAnim(nav, (cur) => {
        this.cb.onMeasureDragMove?.(cur.slot, cur.x, cur.pickY, cur.isTouch);
      });
    }
  };

  const collectRigidDragIds = (selSet) => {
    const out = new Set(selSet || []);
    const keys = new Set();
    for (const sid of out) {
      const m = this.partMeshes.get(sid)?.meta;
      if (m?.object_id != null) keys.add(`${m.object_id}:${m.instance_id ?? 0}`);
    }
    if (keys.size) {
      for (const [pid, rec] of this.partMeshes) {
        const m = rec?.meta;
        if (m?.object_id != null && keys.has(`${m.object_id}:${m.instance_id ?? 0}`)) {
          out.add(pid);
        }
      }
    }
    return out;
  };

  const prepareDragSnapContext = (dragIds) => {
    const dragBox = new THREE.Box3();
    for (const sid of dragIds) {
      const rec = this.partMeshes.get(sid);
      if (rec?.mesh && rec.mesh.visible) {
        rec.mesh.updateWorldMatrix(true, false);
        dragBox.expandByObject(rec.mesh);
      }
    }
    if (dragBox.isEmpty()) return null;

    // Group non-dragged visible meshes into rigid neighbor obstacles (by object_id + instance_id)
    const obMap = new Map();
    for (const [pid, rec] of this.partMeshes) {
      if (dragIds.has(pid) || !rec?.mesh || !rec.mesh.visible) continue;
      const m = rec.meta;
      const key = m?.object_id != null ? `${m.object_id}:${m.instance_id ?? 0}` : pid;
      let b = obMap.get(key);
      if (!b) {
        b = new THREE.Box3();
        obMap.set(key, b);
      }
      rec.mesh.updateWorldMatrix(true, false);
      b.expandByObject(rec.mesh);
    }
    const dMinX = dragBox.min.x, dMaxX = dragBox.max.x, dMidX = (dMinX + dMaxX) * 0.5;
    const dMinY = dragBox.min.y, dMaxY = dragBox.max.y;
    const dMinZ = dragBox.min.z, dMaxZ = dragBox.max.z, dMidZ = (dMinZ + dMaxZ) * 0.5;
    const clearance = this.buildPlateMode ? 0.5 : 0.0;
    const otherBoxes = [];
    for (const b of obMap.values()) {
      if (b.isEmpty()) continue;
      // Only collide/snap with neighbors overlapping vertically in Y (CAD Z height)
      if (b.max.y <= dMinY + 0.15 || b.min.y >= dMaxY - 0.15) continue;
      const initOvX = Math.min(dMaxX, b.max.x + clearance) - Math.max(dMinX, b.min.x - clearance);
      const initOvZ = Math.min(dMaxZ, b.max.z + clearance) - Math.max(dMinZ, b.min.z - clearance);
      otherBoxes.push({
        minX: b.min.x, maxX: b.max.x, midX: (b.min.x + b.max.x) * 0.5,
        minY: b.min.y, maxY: b.max.y,
        minZ: b.min.z, maxZ: b.max.z, midZ: (b.min.z + b.max.z) * 0.5,
        initialOverlap: initOvX > 0.2 && initOvZ > 0.2,
      });
    }
    return {
      dMinX, dMaxX, dMidX, dMinY, dMaxY, dMinZ, dMaxZ, dMidZ,
      dW: dMaxX - dMinX, dD: dMaxZ - dMinZ,
      clearance,
      otherBoxes,
    };
  };

  const solveDragSnapAndCollision = (ctx, rawDx, rawDz) => {
    if (!ctx || !ctx.otherBoxes.length) {
      return { dx: rawDx, dz: rawDz, guides: [], label: '', snapKey: '' };
    }
    const { dMinX, dMaxX, dMidX, dMinY, dMinZ, dMaxZ, dMidZ, dW, dD, clearance, otherBoxes } = ctx;
    let dx = rawDx;
    let dz = rawDz;
    const SNAP_FACE = 3.0;
    const SNAP_ALIGN = 2.2;
    const guideY = Math.max(0.25, dMinY + 0.25);

    const enforceCollision = Boolean(this.buildPlateMode);
    const wouldCollide = (tx, tz) => {
      if (!enforceCollision) return false;
      const cMinX = dMinX + tx, cMaxX = dMaxX + tx;
      const cMinZ = dMinZ + tz, cMaxZ = dMaxZ + tz;
      for (const ob of otherBoxes) {
        if (ob.initialOverlap) continue;
        const ovX = Math.min(cMaxX, ob.maxX + clearance) - Math.max(cMinX, ob.minX - clearance);
        const ovZ = Math.min(cMaxZ, ob.maxZ + clearance) - Math.max(cMinZ, ob.minZ - clearance);
        if (ovX > 0.05 && ovZ > 0.05) return true;
      }
      return false;
    };

    // Pass 1: AABB collision avoidance — ONLY on Print Build Plate (never block interlocking parts in Assembly View!)
    let contactGuideX = null;
    let contactGuideZ = null;
    if (enforceCollision) {
      for (let iter = 0; iter < 2; iter += 1) {
        let pushed = false;
        for (const ob of otherBoxes) {
          if (ob.initialOverlap) continue;
          const cMinX = dMinX + dx, cMaxX = dMaxX + dx, cMidX = dMidX + dx;
          const cMinZ = dMinZ + dz, cMaxZ = dMaxZ + dz, cMidZ = dMidZ + dz;
          const ovX = Math.min(cMaxX, ob.maxX + clearance) - Math.max(cMinX, ob.minX - clearance);
          const ovZ = Math.min(cMaxZ, ob.maxZ + clearance) - Math.max(cMinZ, ob.minZ - clearance);
          if (ovX > 0.02 && ovZ > 0.02) {
            pushed = true;
            if (ovX <= ovZ) {
              if (cMidX < ob.midX) {
                dx = (ob.minX - clearance) - dMaxX;
                contactGuideX = { x: ob.minX - clearance * 0.5, z0: Math.min(cMinZ, ob.minZ) - 4, z1: Math.max(cMaxZ, ob.maxZ) + 4, kind: 'flush' };
              } else {
                dx = (ob.maxX + clearance) - dMinX;
                contactGuideX = { x: ob.maxX + clearance * 0.5, z0: Math.min(cMinZ, ob.minZ) - 4, z1: Math.max(cMaxZ, ob.maxZ) + 4, kind: 'flush' };
              }
            } else {
              if (cMidZ < ob.midZ) {
                dz = (ob.minZ - clearance) - dMaxZ;
                contactGuideZ = { z: ob.minZ - clearance * 0.5, x0: Math.min(cMinX, ob.minX) - 4, x1: Math.max(cMaxX, ob.maxX) + 4, kind: 'flush' };
              } else {
                dz = (ob.maxZ + clearance) - dMinZ;
                contactGuideZ = { z: ob.maxZ + clearance * 0.5, x0: Math.min(cMinX, ob.minX) - 4, x1: Math.max(cMaxX, ob.maxX) + 4, kind: 'flush' };
              }
            }
          }
        }
        if (!pushed) break;
      }
    }

    // Pass 2: Magnetic Face-to-Face & Edge/Centerline Auto-Snap on X and Z independently
    let bestX = null;
    const cMinZ0 = dMinZ + dz, cMaxZ0 = dMaxZ + dz;
    for (const ob of otherBoxes) {
      // In Assembly View, skip outer-AABB snapping against obstacles that already overlap the part
      // (e.g. a lid nested inside a housing pocket) so we never yank nested parts to unrelated outer walls!
      if (!this.buildPlateMode && ob.initialOverlap) continue;
      const zGap = Math.max(0, Math.max(cMinZ0 - ob.maxZ, ob.minZ - cMaxZ0));
      const xCands = [];
      if (zGap <= 18) {
        xCands.push({ tx: (ob.minX - clearance) - dMaxX, gx: ob.minX - clearance * 0.5, kind: 'flush', lim: SNAP_FACE });
        xCands.push({ tx: (ob.maxX + clearance) - dMinX, gx: ob.maxX + clearance * 0.5, kind: 'flush', lim: SNAP_FACE });
      }
      if (zGap <= 90) {
        xCands.push({ tx: ob.minX - dMinX, gx: ob.minX, kind: 'edge', lim: SNAP_ALIGN });
        xCands.push({ tx: ob.maxX - dMaxX, gx: ob.maxX, kind: 'edge', lim: SNAP_ALIGN });
        xCands.push({ tx: ob.midX - dMidX, gx: ob.midX, kind: 'center', lim: SNAP_ALIGN });
      }
      for (const c of xCands) {
        const err = Math.abs(c.tx - dx);
        if (err <= c.lim && (!bestX || err < bestX.err)) {
          if (!wouldCollide(c.tx, dz)) {
            bestX = { ...c, err, ob };
          }
        }
      }
    }
    if (bestX) {
      dx = bestX.tx;
      contactGuideX = {
        x: bestX.gx,
        z0: Math.min(dMinZ + dz, bestX.ob.minZ) - 5,
        z1: Math.max(dMaxZ + dz, bestX.ob.maxZ) + 5,
        kind: bestX.kind,
      };
    }

    let bestZ = null;
    const cMinX1 = dMinX + dx, cMaxX1 = dMaxX + dx;
    for (const ob of otherBoxes) {
      if (!this.buildPlateMode && ob.initialOverlap) continue;
      const xGap = Math.max(0, Math.max(cMinX1 - ob.maxX, ob.minX - cMaxX1));
      const zCands = [];
      if (xGap <= 18) {
        zCands.push({ tz: (ob.minZ - clearance) - dMaxZ, gz: ob.minZ - clearance * 0.5, kind: 'flush', lim: SNAP_FACE });
        zCands.push({ tz: (ob.maxZ + clearance) - dMinZ, gz: ob.maxZ + clearance * 0.5, kind: 'flush', lim: SNAP_FACE });
      }
      if (xGap <= 90) {
        zCands.push({ tz: ob.minZ - dMinZ, gz: ob.minZ, kind: 'edge', lim: SNAP_ALIGN });
        zCands.push({ tz: ob.maxZ - dMaxZ, gz: ob.maxZ, kind: 'edge', lim: SNAP_ALIGN });
        zCands.push({ tz: ob.midZ - dMidZ, gz: ob.midZ, kind: 'center', lim: SNAP_ALIGN });
      }
      for (const c of zCands) {
        const err = Math.abs(c.tz - dz);
        if (err <= c.lim && (!bestZ || err < bestZ.err)) {
          if (!wouldCollide(dx, c.tz)) {
            bestZ = { ...c, err, ob };
          }
        }
      }
    }
    if (bestZ) {
      dz = bestZ.tz;
      contactGuideZ = {
        z: bestZ.gz,
        x0: Math.min(dMinX + dx, bestZ.ob.minX) - 5,
        x1: Math.max(dMaxX + dx, bestZ.ob.maxX) + 5,
        kind: bestZ.kind,
      };
    }

    const guides = [];
    const tags = [];
    if (contactGuideX) {
      guides.push({
        a: [contactGuideX.x, guideY, contactGuideX.z0],
        b: [contactGuideX.x, guideY, contactGuideX.z1],
        color: contactGuideX.kind === 'flush' ? 0xfbbf24 : 0x38bdf8,
      });
      tags.push(contactGuideX.kind === 'flush' ? 'Flush' : (contactGuideX.kind === 'center' ? 'Center' : 'Edge'));
    }
    if (contactGuideZ) {
      guides.push({
        a: [contactGuideZ.x0, guideY, contactGuideZ.z],
        b: [contactGuideZ.x1, guideY, contactGuideZ.z],
        color: contactGuideZ.kind === 'flush' ? 0xfbbf24 : 0x38bdf8,
      });
      const t = contactGuideZ.kind === 'flush' ? 'Flush' : (contactGuideZ.kind === 'center' ? 'Center' : 'Edge');
      if (!tags.includes(t)) tags.push(t);
    }
    const snapKey = `${contactGuideX ? `${contactGuideX.kind}:${contactGuideX.x.toFixed(1)}` : ''}|${contactGuideZ ? `${contactGuideZ.kind}:${contactGuideZ.z.toFixed(1)}` : ''}`;
    return {
      dx,
      dz,
      guides,
      label: tags.length ? `Snap: ${tags.join(' + ')}` : '',
      snapKey: tags.length ? snapKey : '',
    };
  };

  const raycastWorldPlane = (clientX, clientY, plane) => {
    if (!plane) return null;
    this._raycaster.setFromCamera(this._ndcFromClient(clientX, clientY), this.camera);
    const hit = new THREE.Vector3();
    return this._raycaster.ray.intersectPlane(plane, hit) ? hit : null;
  };

  const startPartDrag = (pointerId, isTouch, clientX, clientY) => {
    const startBedPt = this._raycastBedPlane(clientX, clientY);
    const dragIds = collectRigidDragIds(this.selectedIds);
    const startPositions = new Map();
    const startQuats = new Map();
    for (const sid of dragIds) {
      const rec = this.partMeshes.get(sid);
      if (rec) {
        startPositions.set(sid, rec.mesh.position.clone());
        startQuats.set(sid, rec.mesh.quaternion.clone());
      }
    }
    const startPins = this._attachedPinsForPartIds(dragIds);
    const snapCtx = prepareDragSnapContext(dragIds);
    this._nav = {
      mode: 'part_drag',
      pointerId,
      isTouch,
      button: 0,
      x0: clientX, y0: clientY,
      x: clientX, y: clientY,
      dragIds: [...dragIds],
      contactInitDone: false,
      contactDrag: null,
      startPlanePt: null,
      lastContactTf: null,
      startBedPt,
      startPositions,
      startQuats,
      startPins,
      snapCtx,
      lastSnapKey: '',
      moved: false,
    };
  };

  const startGizmoDrag = (hit, pointerId, isTouch, clientX, clientY) => {
    if (!hit || !this.transformGizmo) return false;
    clearLongPress();
    this._longPressFired = false;
    this._holdPartId = null;
    this._holdPointerId = null;
    this._holdWasSelected = false;
    this._holdMultiSelected = false;
    this.transformGizmo.setActiveAxis(hit.axis);
    this.cb.onGizmoDragStart?.(hit.axis);

    const hud = document.getElementById('z-rot-hud');
    if (hit.axis === 'z_lift') {
      const camDir = this.camera.position.clone().sub(this.transformGizmo.centerWorld);
      camDir.y = 0;
      if (camDir.lengthSq() < 1e-4) camDir.set(0, 0, 1);
      camDir.normalize();
      const liftPlane = new THREE.Plane().setFromNormalAndCoplanarPoint(camDir, this.transformGizmo.centerWorld);
      const startPt = raycastWorldPlane(clientX, clientY, liftPlane);
      if (!startPt) {
        this.transformGizmo.setActiveAxis(null);
        return false;
      }
      if (hud) {
        hud.textContent = 'Z: +0.0 mm';
        hud.classList.remove('hidden');
      }
      this._nav = {
        mode: 'gizmo_drag',
        axis: 'z_lift',
        pointerId,
        isTouch,
        x0: clientX, y0: clientY,
        liftPlane,
        startPt,
        moved: true,
      };
      this.markDirty(2);
      return true;
    }

    const rDef = hit.ringDef;
    const cx = hit.centerScreen.x;
    const cy = hit.centerScreen.y;
    const prevAng = Math.atan2(clientY - cy, clientX - cx);
    const camDir = this.camera.position.clone().sub(this.transformGizmo.centerWorld);
    const camSign = camDir.dot(rDef.normalW) >= 0 ? 1 : -1;
    const rings = document.getElementById('z-rot-rings');
    if (rings) {
      rings.style.left = `${Math.round(cx)}px`;
      rings.style.top = `${Math.round(cy)}px`;
      rings.dataset.axis = hit.axis;
      rings.dataset.snap = '45';
      rings.classList.remove('hidden');
    }
    if (hud) {
      hud.textContent = `${rDef.label}: 0° · 45° snap`;
      hud.classList.remove('hidden');
    }
    this._nav = {
      mode: 'gizmo_drag',
      axis: hit.axis,
      ringDef: rDef,
      startAngleInRing: hit.startAngleInRing,
      ringRpx: hit.ringRpx,
      cx,
      cy,
      prevAng,
      accumRad: 0,
      camSign,
      lastDeg: 0,
      pointerId,
      isTouch,
      x0: clientX, y0: clientY,
      moved: true,
    };
    this.markDirty(2);
    return true;
  };

  const handleTapOrClick = (cx, cy, isTouch, multiSelect) => {
    if (this.cb.isPickModeActive?.() && this.cb.onSurfacePick) {
      if (isTouch) {
        // Defer surface pick by 260ms and record _lastTap so 1-Hand Pan / Zoom (Tap + Tap-Hold-Drag)
        // and double-tap zoom work seamlessly in Snap & Measure modes without accidental picks!
        this._lastTap = { t: performance.now(), x: cx, y: cy };
        clearSingleTap();
        this._singleTapTimer = setTimeout(() => {
          this._singleTapTimer = null;
          this.cb.onSurfacePick(cx, cy, true);
        }, 260);
        return;
      }
      if (this.cb.onSurfacePick(cx, cy, false)) return;
    } else if (this.cb.onSurfacePick && this.cb.onSurfacePick(cx, cy, isTouch)) {
      return;
    }

    // Sub-part drill-in mode: single tap jumps between sub-regions or exits on empty canvas,
    // while keeping 1-Hand Pan / Zoom (Tap + Tap-Hold-Drag) working cleanly on touch!
    if (this.view3dMode === 'model' && this.cb.isSubPartMode?.() && this.cb.onSubPartTap) {
      if (isTouch) {
        this._lastTap = { t: performance.now(), x: cx, y: cy };
        clearSingleTap();
        this._singleTapTimer = setTimeout(() => {
          this._singleTapTimer = null;
          this.cb.onSubPartTap(cx, cy);
        }, 260);
        return;
      }
      this.cb.onSubPartTap(cx, cy);
      return;
    }

    // One-handed Apple Multi-Select Mode: every tap on a part immediately toggles it (zero 270ms wait!),
    // while tapping empty canvas records _lastTap (for 1-Hand Pan/Zoom) and NEVER clears selection or hides HUD!
    if (this.view3dMode === 'model' && this.cb.isMultiSelectMode?.()) {
      clearSingleTap();
      const pid = isTouch ? pickAssemblyPartForgiving(cx, cy, 14) : pickAssemblyPartAt(cx, cy);
      if (pid) {
        if (isTouch && navigator.vibrate) navigator.vibrate(10);
        this.cb.onSelectPart(pid, true);
      } else if (isTouch) {
        this._lastTap = { t: performance.now(), x: cx, y: cy };
      }
      return;
    }

    const pinHit = this._hitPinAtClient(cx, cy, isTouch ? 28 : 22);
    if (pinHit && this.cb.onSelectPin) {
      if (isTouch) {
        this._lastTap = { t: performance.now(), x: cx, y: cy };
        clearSingleTap();
        this._singleTapTimer = setTimeout(() => {
          this._singleTapTimer = null;
          this.cb.onSelectPin(pinHit.pin, pinHit.screenX, pinHit.screenY);
        }, 260);
      } else {
        this.cb.onSelectPin(pinHit.pin, pinHit.screenX, pinHit.screenY);
      }
      return;
    }

    if (isTouch) {
      this._lastTap = { t: performance.now(), x: cx, y: cy };
      clearSingleTap();
      this._singleTapTimer = setTimeout(() => {
        this._singleTapTimer = null;
        if ((this.view3dMode === 'sliced' || this.view3dMode === 'overlay') && this.slice3d) {
          if (this.cb.canTouchJumpSlice && this.cb.canTouchJumpSlice() && this.cb.onPickSliceMove) {
            const mv = this.pickSliceMoveAtClient(cx, cy, { currentLayerOnly: true });
            if (mv) {
              this.cb.onPickSliceMove(mv);
              return;
            }
          }
          if (this.cb.onToggleHud) this.cb.onToggleHud();
          return;
        }
        const pid = pickAssemblyPartAt(cx, cy);
        if (this.transformGizmo?.visible) {
          if (!pid) this.cb.onGizmoEmptyTap?.();
          return;
        }
        if (pid) this.cb.onSelectPart(pid, false);
        else if (this.selectedIds.size > 0) this.cb.onSelectPart(null, false);
        else if (this.cb.onToggleHud) this.cb.onToggleHud();
      }, 270);
      return;
    }

    if ((this.view3dMode === 'sliced' || this.view3dMode === 'overlay') && this.slice3d && this.cb.onPickSliceMove) {
      const curSrc = this._layerSource(this.slice3d.layerIdx);
      const partial = curSrc && (this.slice3d.segInLayer ?? curSrc.count) < curSrc.count;
      const mv = this.pickSliceMoveAtClient(cx, cy, { currentLayerOnly: partial });
      if (mv) {
        this.cb.onPickSliceMove(mv);
        return;
      }
    }
    const pid = pickAssemblyPartAt(cx, cy);
    if (this.transformGizmo?.visible) {
      if (!pid) this.cb.onGizmoEmptyTap?.();
      return;
    }
    if (pid) this.cb.onSelectPart(pid, multiSelect);
    else this.cb.onSelectPart(null, false);
  };

  dom.addEventListener('pointerdown', (e) => {
    this._anim = null;

    if (e.pointerType === 'touch') {
      this._setDragQuality(true);
      const now = performance.now();
      for (const [tid, t] of this._touches) {
        if (tid !== this._holdPointerId && now - t.ts > 2500) this._touches.delete(tid);
      }
      if (this._touches.size === 0 && this._nav?.mode === 'pinch') {
        this._nav = null;
        this._hidePivotDot();
      }
      // Primary touch down when not pinching wipes any orphaned ghost touch from iOS UI crossings
      if (e.isPrimary && this._nav?.mode !== 'pinch' && this._nav?.mode !== 'pending_pinch' && this._touches.size > 0) {
        this._touches.clear();
        this._nav = null;
        this._longPressFired = false;
        this._holdMultiSelected = false;
        this._holdWasSelected = false;
        this._holdPartId = null;
        this._holdPointerId = null;
        setGestureBadge('');
      }
      this._touches.set(e.pointerId, { x: e.clientX, y: e.clientY, ts: now });
      try { dom.setPointerCapture(e.pointerId); } catch (_) {}

      // 2-finger Apple Keynote/Freeform hold+tap multi-select (forgiving on miss-taps!)
      // OR normal 2-finger pinch-zoom/pan. Works identically in Print Model & Assembly views!
      if (this._touches.size === 2) {
        const pickModeNow = Boolean(this.cb.isPickModeActive?.());
        const canHoldMulti = Boolean(
          !pickModeNow
          && this.view3dMode === 'model'
          && this._holdPartId
          && this._holdPointerId != null
          && this._touches.has(this._holdPointerId)
          && this.cb.onHoldTapMultiSelect
          && (!this._nav || ((this._nav.mode === 'part_drag' || this._nav.mode === 'orbit') && !this._nav.moved))
        );
        if (canHoldMulti) {
          const held = this._touches.get(this._holdPointerId);
          if (held) held.ts = now;
          const tapPid = pickAssemblyPartForgiving(e.clientX, e.clientY, 14);
          const holdMeta = this.partMeshes.get(this._holdPartId)?.meta;
          const tapMeta = tapPid ? this.partMeshes.get(tapPid)?.meta : null;
          const sameHeldObj = Boolean(
            tapPid && (
              tapPid === this._holdPartId
              || (
                holdMeta?.object_id != null && tapMeta?.object_id != null
                && String(holdMeta.object_id) === String(tapMeta.object_id)
                && (holdMeta.instance_id ?? 0) === (tapMeta.instance_id ?? 0)
              )
            )
          );
          if (tapPid && !sameHeldObj) {
            clearLongPress();
            clearSingleTap();
            this._holdMultiSelected = true;
            this._nav = null;
            this._hidePivotDot();
            if (navigator.vibrate) navigator.vibrate(10);
            setGestureBadge('Multi-select');
            if (!this._holdWasSelected && !this.selectedIds.has(this._holdPartId)) {
              this.cb.onSelectPart(this._holdPartId, false);
            }
            this._holdWasSelected = true;
            this.cb.onHoldTapMultiSelect(tapPid, e.clientX, e.clientY);
            return;
          }
          // Already locked in hold-multi-select: ignore miss-taps cleanly without aborting Finger 1's hold!
          if (this._holdMultiSelected) {
            return;
          }
          // Miss-tap before multi-select has locked: wait in `pending_pinch`!
          // If Finger 2 lifts without moving (<12px), Finger 1 stays anchored so you can tap again.
          // If fingers move/spread (>=12px), smoothly promote to 2-finger pinch-zoom/pan!
          clearLongPress();
          clearSingleTap();
          const [p1, p2] = [...this._touches.values()];
          const mx = (p1.x + p2.x) * 0.5;
          const my = (p1.y + p2.y) * 0.5;
          const dist = Math.max(10, Math.hypot(p2.x - p1.x, p2.y - p1.y));
          const pivot = this._smartPivotPoint({ clientX: mx, clientY: my });
          this._nav = {
            mode: 'pending_pinch',
            prevNav: this._nav,
            finger2Id: e.pointerId,
            f2x0: e.clientX, f2y0: e.clientY,
            mx0: mx, my0: my, dist0: dist,
            mx, my, dist,
            pivot,
            moved: false,
          };
          return;
        }
        clearLongPress();
        clearSingleTap();
        this._holdPartId = null;
        this._holdPointerId = null;
        this._holdMultiSelected = false;
        this._holdWasSelected = false;
        setGestureBadge('');
        const [p1, p2] = [...this._touches.values()];
        const mx = (p1.x + p2.x) * 0.5;
        const my = (p1.y + p2.y) * 0.5;
        const dist = Math.max(10, Math.hypot(p2.x - p1.x, p2.y - p1.y));
        const pivot = this._smartPivotPoint({ clientX: mx, clientY: my });
        this._nav = { mode: 'pinch', mx, my, dist, pivot, moved: true };
        this._showPivotDot(pivot, 0);
        return;
      }
      if (this._touches.size > 2) return;

      // 1-handed Tap + Tap-Hold-Drag (check BEFORE pin/part hold so double-tap on a pin or part still works cleanly)
      const isSecondTap = (now - this._lastTap.t) < 320
        && Math.hypot(e.clientX - this._lastTap.x, e.clientY - this._lastTap.y) < 44;
      if (isSecondTap) {
        clearSingleTap();
        clearLongPress();
        this._lastTap = { t: 0, x: 0, y: 0 };
        const pivot = this._smartPivotPoint(e);
        this._nav = {
          mode: 'taphold',
          pointerId: e.pointerId,
          x0: e.clientX, y0: e.clientY,
          x: e.clientX, y: e.clientY,
          lock: null,
          pivot,
          moved: false,
        };
        return;
      }

      // Measure mode: touching an existing 3D caliper probe A or B grabs it immediately with +78px finger offset!
      if (this.cb.isMeasureActive?.() && this.hitMeasureProbeAtClient) {
        const mSlot = this.hitMeasureProbeAtClient(e.clientX, e.clientY, 36);
        if (mSlot) {
          startMeasureDrag(mSlot, e.pointerId, true, e.clientX, e.clientY);
          return;
        }
      }

      // Tap-and-hold an existing 3D pin to pick it up and reposition it
      const touchPinHit = this.cb.onMovePin ? this._hitPinAtClient(e.clientX, e.clientY, 28) : null;
      if (touchPinHit) {
        this._longPressFired = false;
        this._holdPartId = null;
        this._holdPointerId = null;
        const sx = e.clientX, sy = e.clientY;
        const pivot = this._smartPivotPoint(e);
        this._nav = {
          mode: 'orbit',
          pointerId: e.pointerId,
          isTouch: true,
          button: 0,
          x0: sx, y0: sy,
          x: sx, y: sy,
          pivot,
          moved: false,
        };
        clearLongPress();
        this._longPressTimer = setTimeout(() => {
          this._longPressTimer = null;
          if (this._touches.size === 1 && this._nav?.mode === 'orbit' && !this._nav.moved) {
            startPinDrag(touchPinHit, e.pointerId, true, sx, sy);
          }
        }, 350);
        return;
      }

      // 3-Axis World-Pinned Rotate / Z-Lift Gizmo drag (takes priority over part_drag and orbit)
      if (this.view3dMode === 'model' && this.transformGizmo?.visible && !this.cb.isPickModeActive?.()) {
        const gHit = this.transformGizmo.hitTest(e.clientX, e.clientY, this.camera, dom, true);
        if (gHit && startGizmoDrag(gHit, e.pointerId, true, e.clientX, e.clientY)) return;
      }

      // Universal direct drag OR hold-anchor for 2-finger multi-select on any part (selected OR unselected!)
      // In one-handed Multi-Select Mode or Sub-Part Drill-In, skip part_drag so 1-finger drag always orbits freely!
      const pickActive = Boolean(this.cb.isPickModeActive?.());
      const multiMode = Boolean(this.cb.isMultiSelectMode?.());
      const subPartMode = Boolean(this.cb.isSubPartMode?.());
      const gizmoOpen = Boolean(this.transformGizmo?.visible);
      const hitTouchPart = (!pickActive && !subPartMode && !gizmoOpen && this.view3dMode === 'model')
        ? pickAssemblyPartAt(e.clientX, e.clientY)
        : null;
      if (!multiMode && hitTouchPart && this.selectedIds.has(hitTouchPart)) {
        clearLongPress();
        this._longPressFired = false;
        this._holdMultiSelected = false;
        this._holdWasSelected = true;
        this._holdPartId = hitTouchPart;
        this._holdPointerId = e.pointerId;
        startPartDrag(e.pointerId, true, e.clientX, e.clientY);
        return;
      }
      // Record unselected part as an Apple Keynote/Freeform hold-anchor too (unless already in one-handed multi-select mode)
      if (!multiMode && hitTouchPart) {
        this._holdPartId = hitTouchPart;
        this._holdPointerId = e.pointerId;
        this._holdWasSelected = false;
        this._holdMultiSelected = false;
      } else {
        this._holdPartId = null;
        this._holdPointerId = null;
        this._holdWasSelected = false;
        this._holdMultiSelected = false;
      }

      // 1-finger touch orbit (no canvas long-press pin/menu actions — use HUD pin drag & selection actions)
      clearLongPress();
      this._longPressFired = false;
      const sx = e.clientX, sy = e.clientY;
      const pivot = this._smartPivotPoint(e);
      this._nav = {
        mode: 'orbit',
        pointerId: e.pointerId,
        isTouch: true,
        button: 0,
        x0: sx, y0: sy,
        x: sx, y: sy,
        pivot,
        moved: false,
      };
      return;
    }

    // Desktop mouse: grabbing an existing 3D caliper probe A or B repositions it immediately
    if (e.button === 0 && !e.shiftKey && this.cb.isMeasureActive?.() && this.hitMeasureProbeAtClient) {
      const mSlot = this.hitMeasureProbeAtClient(e.clientX, e.clientY, 24);
      if (mSlot) {
        startMeasureDrag(mSlot, e.pointerId, false, e.clientX, e.clientY);
        try { dom.setPointerCapture(e.pointerId); } catch (_) {}
        return;
      }
    }

    // Desktop mouse: Press-and-hold an existing 3D pin to reposition it
    if (e.button === 0 && !e.shiftKey && this.cb.onMovePin) {
      const mousePinHit = this._hitPinAtClient(e.clientX, e.clientY, 22);
      if (mousePinHit) {
        const sx = e.clientX, sy = e.clientY;
        const pivot = this._smartPivotPoint(e);
        this._nav = {
          mode: 'orbit',
          pointerId: e.pointerId,
          isTouch: false,
          button: 0,
          x0: sx, y0: sy,
          x: sx, y: sy,
          pivot,
          moved: false,
        };
        try { dom.setPointerCapture(e.pointerId); } catch (_) {}
        clearLongPress();
        this._longPressTimer = setTimeout(() => {
          this._longPressTimer = null;
          if (this._nav?.mode === 'orbit' && !this._nav.moved && this._nav.pointerId === e.pointerId) {
            startPinDrag(mousePinHit, e.pointerId, false, sx, sy);
          }
        }, 320);
        return;
      }
    }

    // Desktop mouse: 3-Axis World-Pinned Rotate / Z-Lift Gizmo drag
    if (e.button === 0 && !e.shiftKey && this.view3dMode === 'model' && this.transformGizmo?.visible && !this.cb.isPickModeActive?.()) {
      const gHit = this.transformGizmo.hitTest(e.clientX, e.clientY, this.camera, dom, false);
      if (gHit && startGizmoDrag(gHit, e.pointerId, false, e.clientX, e.clientY)) {
        try { dom.setPointerCapture(e.pointerId); } catch (_) {}
        return;
      }
    }

    // Desktop mouse: Universal direct drag on already-selected part in Print Model or Project Assembly view
    const pickActiveMouse = Boolean(this.cb.isPickModeActive?.()) || Boolean(this.cb.isSubPartMode?.()) || Boolean(this.transformGizmo?.visible);
    if (!pickActiveMouse && e.button === 0 && !e.shiftKey && (this.buildPlateMode || this.cb.onPartTransformCommit) && this.view3dMode === 'model' && this.selectedIds.size > 0) {
      const hitSel = pickAssemblyPartAt(e.clientX, e.clientY);
      if (hitSel && this.selectedIds.has(hitSel)) {
        startPartDrag(e.pointerId, false, e.clientX, e.clientY);
        try { dom.setPointerCapture(e.pointerId); } catch (_) {}
        return;
      }
    }

    // Desktop mouse: Right/Middle drag or Shift+Left drag pans; plain Left drag orbits (short Right click drops pin)
    if (e.button !== 0 && e.button !== 1 && e.button !== 2) return;
    const wantPan = e.button === 1 || e.button === 2 || e.shiftKey;
    const pivot = wantPan ? null : this._smartPivotPoint(e);
    this._nav = {
      mode: wantPan ? 'pan' : 'orbit',
      pointerId: e.pointerId,
      isTouch: false,
      button: e.button,
      x0: e.clientX, y0: e.clientY,
      x: e.clientX, y: e.clientY,
      pivot,
      moved: false,
    };
    try { dom.setPointerCapture(e.pointerId); } catch (_) {}
  });

  dom.addEventListener('pointermove', (e) => {
    if (e.pointerType === 'touch' && this._touches.has(e.pointerId)) {
      this._touches.set(e.pointerId, { x: e.clientX, y: e.clientY, ts: performance.now() });
    }

    const nav = this._nav;
    if (!nav) {
      if (e.pointerType !== 'touch') {
        const hit = this._hitPinAtClient(e.clientX, e.clientY);
        const hid = hit ? hit.pin.id : null;
        if (hid !== this._hoverPinId) {
          this._hoverPinId = hid;
          dom.style.cursor = hid ? 'pointer' : '';
        }
      }
      return;
    }

    if (nav.mode === 'pending_pinch') {
      if (this._touches.size < 2) return;
      const [p1, p2] = [...this._touches.values()];
      const mx = (p1.x + p2.x) * 0.5;
      const my = (p1.y + p2.y) * 0.5;
      const dist = Math.max(10, Math.hypot(p2.x - p1.x, p2.y - p1.y));
      const f2 = this._touches.get(nav.finger2Id);
      const f2Move = f2 ? Math.hypot(f2.x - nav.f2x0, f2.y - nav.f2y0) : 0;
      const pinchDelta = Math.abs(dist - nav.dist0);
      const midMove = Math.hypot(mx - nav.mx0, my - nav.my0);
      if (f2Move < 12 && pinchDelta < 12 && midMove < 12) return;
      // Genuine 2-finger pinch/pan gesture -> promote smoothly to pinch!
      this._holdPartId = null;
      this._holdPointerId = null;
      this._holdWasSelected = false;
      this._holdMultiSelected = false;
      setGestureBadge('');
      this._nav = { mode: 'pinch', mx, my, dist, pivot: nav.pivot, moved: true };
      this._showPivotDot(nav.pivot, 0);
      return;
    }

    if (nav.mode === 'pinch') {
      if (this._touches.size < 2) return;
      const [p1, p2] = [...this._touches.values()];
      const mx = (p1.x + p2.x) * 0.5;
      const my = (p1.y + p2.y) * 0.5;
      const dist = Math.max(10, Math.hypot(p2.x - p1.x, p2.y - p1.y));
      const dx = mx - nav.mx;
      const dy = my - nav.my;
      nav.mx = mx;
      nav.my = my;
      const ratio = nav.dist / dist;
      nav.dist = dist;
      if (Math.hypot(dx, dy) > 160) return;
      if (Math.abs(dx) > 0.2 || Math.abs(dy) > 0.2) this._panScreen(dx, dy);
      if (Math.abs(ratio - 1) > 0.002) this._zoomAboutPoint(nav.pivot, ratio);
      this._showPivotDot(nav.pivot, 0);
      return;
    }

    if (nav.pointerId !== e.pointerId) return;

    if (nav.mode === 'measure_drag') {
      nav.x = e.clientX;
      nav.y = e.clientY;
      nav.offsetY = currentNavLiftY(nav);
      nav.pickY = Math.max(56, e.clientY - nav.offsetY);
      this.cb.onMeasureDragMove?.(nav.slot, nav.x, nav.pickY, nav.isTouch);
      return;
    }

    if (nav.mode === 'pin_drag') {
      nav.x = e.clientX;
      nav.y = e.clientY;
      nav.offsetY = currentNavLiftY(nav);
      nav.pickY = Math.max(56, e.clientY - nav.offsetY);
      const info = this.previewPinAtClient(nav.x, nav.pickY, true);
      nav.lastInfo = info;
      setGestureBadge(info?.overModel ? (info.title || 'Move Pin') : 'Drop pin on model');
      return;
    }

    if (nav.mode === 'gizmo_drag') {
      const hud = document.getElementById('z-rot-hud');
      if (nav.axis === 'z_lift') {
        const curPt = raycastWorldPlane(e.clientX, e.clientY, nav.liftPlane);
        if (curPt && nav.startPt) {
          let dz = curPt.y - nav.startPt.y;
          const fine = Boolean(!nav.isTouch && e.altKey);
          dz = fine ? Math.round(dz * 10) / 10 : Math.round(dz * 2) / 2;
          if (!fine && Math.abs(dz) <= 1.2) dz = 0;
          this.cb.onGizmoZLift?.(dz);
          if (hud) {
            hud.textContent = `Z: ${dz >= 0 ? '+' : ''}${dz.toFixed(1)} mm`;
            hud.classList.remove('hidden');
          }
        }
        return;
      }
      const dx = e.clientX - nav.cx;
      const dy = e.clientY - nav.cy;
      const curAng = Math.atan2(dy, dx);
      let dA = curAng - nav.prevAng;
      if (dA > Math.PI) dA -= Math.PI * 2;
      if (dA < -Math.PI) dA += Math.PI * 2;
      nav.prevAng = curAng;
      nav.accumRad += -nav.camSign * dA;

      const distPx = Math.hypot(dx, dy);
      // Match the exact pixel radii of #z-rot-rings (.r45 = 140px/2, .r15 = 260px/2, .r1 = outer)
      const snap = radialSnapStepDeg(distPx);
      const rawDeg = (nav.accumRad * 180) / Math.PI;
      const snappedDeg = snapAngleDeg(rawDeg, snap);
      if (snappedDeg !== nav.lastDeg) {
        if (nav.isTouch && snap >= 15 && navigator.vibrate) navigator.vibrate(7);
        nav.lastDeg = snappedDeg;
      }
      const rings = document.getElementById('z-rot-rings');
      if (rings) rings.dataset.snap = String(snap);
      this.transformGizmo?.updateWedge(nav.axis, nav.startAngleInRing, THREE.MathUtils.degToRad(snappedDeg));
      this.cb.onGizmoRotate?.(nav.axis, snappedDeg);
      if (hud) {
        hud.textContent = `${nav.ringDef.label}: ${snappedDeg > 0 ? '+' : ''}${snappedDeg}° · ${snap}° snap`;
        hud.classList.remove('hidden');
      }
      return;
    }

    if (nav.mode === 'part_drag') {
      const thresh = nav.isTouch ? 10 : 4;
      if (!nav.moved && Math.hypot(e.clientX - nav.x0, e.clientY - nav.y0) < thresh) return;
      clearLongPress();
      this._holdPartId = null;
      this._holdPointerId = null;
      this._holdWasSelected = false;
      nav.moved = true;
      nav.x = e.clientX;
      nav.y = e.clientY;

      // Lazy-detect a contacting neighbor face ONCE on drag start in Assembly View (zero cost on taps!)
      if (!nav.contactInitDone) {
        nav.contactInitDone = true;
        if (!this.buildPlateMode && this.findContactPlaneContext) {
          const cd = this.findContactPlaneContext(nav.dragIds);
          if (cd) {
            const camDir = new THREE.Vector3();
            this.camera.getWorldDirection(camDir);
            const edgeOn = Math.abs(camDir.dot(cd.ctx.planeNormalWorld)) < 0.25;
            if (edgeOn && nav.startBedPt) {
              // Viewing a vertical contacting wall edge-on (e.g. TOP view over a clevis/hinge tongue):
              // raycast onto the horizontal bed plane so movement never blows up, while STILL snapping
              // along the contacting wall's bolt holes & seams!
              nav.contactDrag = cd;
              nav.contactUseBedRay = true;
              nav.startPlanePt = nav.startBedPt;
            } else if (!edgeOn) {
              const p0 = raycastWorldPlane(nav.x0, nav.y0, cd.plane);
              if (p0) {
                nav.contactDrag = cd;
                nav.contactUseBedRay = false;
                nav.startPlanePt = p0;
              }
            }
          }
        }
      }

      const bypassSnap = Boolean(!nav.isTouch && e.altKey);
      if (nav.contactDrag && nav.startPlanePt) {
        const curPt = nav.contactUseBedRay
          ? this._raycastBedPlane(e.clientX, e.clientY)
          : raycastWorldPlane(e.clientX, e.clientY, nav.contactDrag.plane);
        if (curPt && curPt.distanceTo(nav.startPlanePt) < 1500) {
          const ctx = nav.contactDrag.ctx;
          const deltaW = curPt.clone().sub(nav.startPlanePt);
          const rawU = ctx.initU + deltaW.dot(ctx.uAxisWorld);
          const rawV = ctx.initV + deltaW.dot(ctx.vAxisWorld);
          const rawN = nav.contactUseBedRay ? deltaW.dot(ctx.planeNormalWorld) : 0;
          const pulledOffWall = nav.contactUseBedRay && Math.abs(rawN) > 2.5;
          const solved = (!bypassSnap && !pulledOffWall)
            ? ctx.solveSnap(rawU, rawV, 0)
            : { x: rawU, y: rawV, spinDeg: null, segments: [], rings: [], label: '', snapKey: '' };
          const qTotal = (solved.spinDeg != null && Math.abs(solved.spinDeg) > 1e-4)
            ? new THREE.Quaternion().setFromAxisAngle(ctx.nBCad, THREE.MathUtils.degToRad(solved.spinDeg)).multiply(ctx.qBase.clone())
            : ctx.qBase.clone();
          const hasRot = (1 - Math.abs(qTotal.w)) > 1e-7;
          const du = solved.x - ctx.initU;
          const dv = solved.y - ctx.initV;
          const targetGap = Number(ctx.centerGap) || 0;
          const dn = pulledOffWall
            ? rawN
            : ((solved.snapKey || solved.spinDeg != null)
              ? (targetGap - ctx.initGap)
              : (nav.contactUseBedRay ? 0 : 0));
          const dCad = ctx.uAxis.clone().multiplyScalar(du)
            .addScaledVector(ctx.vAxis, dv)
            .addScaledVector(ctx.nBCad, dn);
          const pivotCad = [ctx.pACad.x, ctx.pACad.y, ctx.pACad.z];
          const quatCad = hasRot ? [qTotal.x, qTotal.y, qTotal.z, qTotal.w] : null;
          this.previewAssembleTransform(nav.dragIds, {
            quatCad,
            pivotCad,
            dx: dCad.x,
            dy: dCad.y,
            dz: dCad.z,
          });
          nav.lastContactTf = { dx: dCad.x, dy: dCad.y, dz: dCad.z, quatCad, pivotCad };
          if (nav.startPins?.length) {
            const pw = cadToWorld(pivotCad[0], pivotCad[1], pivotCad[2], this.originOffset);
            const pivotW = new THREE.Vector3(pw.x, pw.y, pw.z);
            const qt = hasRot ? cadQuatToThree(qTotal.x, qTotal.y, qTotal.z, qTotal.w) : null;
            const qThree = qt ? new THREE.Quaternion(qt.x, qt.y, qt.z, qt.w) : new THREE.Quaternion();
            const dw = cadToWorld(dCad.x, dCad.y, dCad.z);
            const dW = new THREE.Vector3(dw.x, dw.y, dw.z);
            for (const sp of nav.startPins) {
              const off = sp.pos.clone().sub(pivotW).applyQuaternion(qThree);
              sp.mesh.position.copy(pivotW).add(off).add(dW);
            }
            this._updatePinScales();
          }
          const guides = [];
          const originW = ctx.planePointWorld.clone().addScaledVector(ctx.planeNormalWorld, 0.35);
          if (solved.rings?.length) {
            const nW = ctx.planeNormalWorld;
            for (const rg of solved.rings) {
              const c = originW.clone().addScaledVector(ctx.uAxisWorld, rg.u).addScaledVector(ctx.vAxisWorld, rg.v);
              guides.push({ ring: { center: [c.x, c.y, c.z], normal: [nW.x, nW.y, nW.z], radius: rg.r, color: 0x34d399 } });
            }
          }
          if (solved.segments?.length) {
            for (const seg of solved.segments) {
              const a = originW.clone().addScaledVector(ctx.uAxisWorld, seg.a[0]).addScaledVector(ctx.vAxisWorld, seg.a[1]);
              const b = originW.clone().addScaledVector(ctx.uAxisWorld, seg.b[0]).addScaledVector(ctx.vAxisWorld, seg.b[1]);
              guides.push({ a: [a.x, a.y, a.z], b: [b.x, b.y, b.z], color: seg.kind === 'center' ? 0x38bdf8 : 0xfbbf24 });
            }
          }
          this.setDragSnapGuides?.(guides);
          const snapKey = solved.snapKey || '';
          if (snapKey !== nav.lastSnapKey) {
            if (nav.isTouch && snapKey && navigator.vibrate) navigator.vibrate(8);
            nav.lastSnapKey = snapKey;
          }
          if (solved.label) {
            setGestureBadge(solved.label);
          } else {
            const xStr = `${du >= 0 ? '+' : ''}${du.toFixed(1)}`;
            const yStr = `${dv >= 0 ? '+' : ''}${dv.toFixed(1)}`;
            setGestureBadge(`Slide ${xStr} · ${yStr} mm`);
          }
          if (this.cb.onPartDragLive) this.cb.onPartDragLive(dCad.x, dCad.y);
        }
        return;
      }

      const curBedPt = this._raycastBedPlane(e.clientX, e.clientY);
      if (curBedPt && nav.startBedPt) {
        const rawDx = curBedPt.x - nav.startBedPt.x;
        const rawDz = curBedPt.z - nav.startBedPt.z;
        const solved = (!bypassSnap && nav.snapCtx)
          ? solveDragSnapAndCollision(nav.snapCtx, rawDx, rawDz)
          : { dx: rawDx, dz: rawDz, guides: [], label: '', snapKey: '' };
        const dx = solved.dx;
        const dz = solved.dz;
        for (const [sid, p0] of nav.startPositions) {
          const rec = this.partMeshes.get(sid);
          if (rec) {
            rec.mesh.position.x = p0.x + dx;
            rec.mesh.position.z = p0.z + dz;
          }
        }
        if (nav.startPins?.length) {
          for (const sp of nav.startPins) {
            sp.mesh.position.x = sp.pos.x + dx;
            sp.mesh.position.z = sp.pos.z + dz;
          }
          this._updatePinScales();
        }
        this.setDragSnapGuides?.(solved.guides);
        if (solved.snapKey !== nav.lastSnapKey) {
          if (nav.isTouch && solved.snapKey && navigator.vibrate) navigator.vibrate(8);
          nav.lastSnapKey = solved.snapKey;
        }
        setGestureBadge(solved.label);
        this._refreshSelectionBoxes();
        if (this.renderer?.shadowMap?.enabled) this.renderer.shadowMap.needsUpdate = true;
        this.markDirty(2);
        if (this.cb.onPartDragLive) this.cb.onPartDragLive(dx, -dz);
      }
      return;
    }

    if (nav.mode === 'taphold') {
      const dx = e.clientX - nav.x;
      const dy = e.clientY - nav.y;
      if (!nav.lock) {
        const tdx = e.clientX - nav.x0;
        const tdy = e.clientY - nav.y0;
        if (Math.hypot(tdx, tdy) < 12) return;
        nav.moved = true;
        // Only lock to 1-Hand Zoom inside a tight ±24° vertical cone (tan 24° ≈ 0.445);
        // all diagonals and horizontal angles (~73% of the 360° arc) lock to 1-Hand Pan!
        nav.lock = Math.abs(tdx) <= Math.abs(tdy) * 0.445 ? 'zoom' : 'pan';
        setGestureBadge(nav.lock === 'pan' ? '1-Hand Pan' : '1-Hand Zoom');
      }
      nav.x = e.clientX;
      nav.y = e.clientY;
      if (Math.hypot(dx, dy) > 160) return;
      if (nav.lock === 'pan') {
        this._panScreen(dx, dy);
      } else {
        // Inverted 1-hand zoom: drag UP (dy < 0) zooms IN, drag DOWN (dy > 0) zooms OUT
        this._zoomAboutPoint(nav.pivot, Math.pow(1.0085, dy));
        this._showPivotDot(nav.pivot, 0);
      }
      return;
    }

    // Orbit or Pan drag
    const dx = e.clientX - nav.x;
    const dy = e.clientY - nav.y;
    const thresh = nav.isTouch ? 8 : 3;
    if (!nav.moved && Math.hypot(e.clientX - nav.x0, e.clientY - nav.y0) < thresh) return;
    clearLongPress();
    this._holdPartId = null;
    this._holdPointerId = null;
    this._holdWasSelected = false;
    nav.moved = true;
    nav.x = e.clientX;
    nav.y = e.clientY;
    if (Math.hypot(dx, dy) > 160) return;
    if (nav.mode === 'pan') this._panScreen(dx, dy);
    else this._orbitAround(nav.pivot, dx, dy);
  });

  const endPointer = (e, cancelled = false) => {
    clearLongPress();
    if (e.pointerType === 'touch') {
      this._touches.delete(e.pointerId);
    }
    try { dom.releasePointerCapture(e.pointerId); } catch (_) {}

    const nav = this._nav;
    if (e.pointerType === 'touch' && this._holdMultiSelected) {
      if (this._holdPointerId != null && e.pointerId !== this._holdPointerId && this._touches.has(this._holdPointerId)) {
        // Finger 2 lifted while finger 1 stays held on the selected anchor part — keep multi-select active!
        return;
      }
      this._holdMultiSelected = false;
      this._holdPointerId = null;
      this._holdPartId = null;
      setGestureBadge('');
      if (!nav || nav.mode !== 'pin_drag') {
        this._nav = null;
        return;
      }
    }
    if (!nav) return;

    if (nav.mode === 'pending_pinch') {
      if (e.pointerId === nav.finger2Id && this._holdPointerId != null && this._touches.has(this._holdPointerId)) {
        // Stationary miss-tap lifted: restore Finger 1's hold anchor so user can immediately tap another part!
        this._nav = nav.prevNav || null;
        return;
      }
      // Finger 1 lifted during pending_pinch: clean exit
      this._nav = null;
      this._holdPartId = null;
      this._holdPointerId = null;
      this._holdWasSelected = false;
      this._holdMultiSelected = false;
      this._hidePivotDot();
      setGestureBadge('');
      return;
    }

    if (nav.mode === 'pinch') {
      if (this._touches.size < 2) {
        this._nav = null;
        this._hidePivotDot();
        this.cb.onCameraChange(this.getCameraState());
      }
      return;
    }

    if (nav.pointerId !== e.pointerId) return;
    cancelTouchLiftAnim();
    this._nav = null;
    this._hidePivotDot();
    setGestureBadge('');

    if (nav.mode === 'measure_drag') {
      this.cb.onMeasureDragEnd?.(nav.slot, nav.x, nav.pickY ?? nav.y, nav.isTouch, cancelled);
      return;
    }

    if (nav.mode === 'pin_drag') {
      const restoreOrigPin = () => {
        this.clearMovingPin();
        this.clearPinPreview();
      };
      if (cancelled) {
        restoreOrigPin();
        if (this.cb.onCancelMovePin) this.cb.onCancelMovePin(nav.pin);
        return;
      }
      const dropInfo = this.pickPinAtClient(nav.x, nav.pickY ?? nav.y, { animateDrop: true });
      if (dropInfo && this.cb.onMovePin) {
        this.cb.onMovePin(nav.pin, dropInfo, restoreOrigPin);
      } else {
        restoreOrigPin();
        if (this.cb.onCancelMovePin) this.cb.onCancelMovePin(nav.pin);
      }
      return;
    }

    if (cancelled) {
      if (rollbackActiveDrag(nav)) return;
      if (nav.moved && nav.mode !== 'part_drag') {
        this.cb.onCameraChange(this.getCameraState());
      }
      return;
    }

    if (nav.mode === 'gizmo_drag') {
      this.transformGizmo?.setActiveAxis(null);
      document.getElementById('z-rot-hud')?.classList.add('hidden');
      const rings = document.getElementById('z-rot-rings');
      if (rings) { rings.classList.add('hidden'); delete rings.dataset.axis; }
      this.cb.onGizmoDragEnd?.(nav.axis);
      this.markDirty(2);
      return;
    }

    if (nav.mode === 'part_drag') {
      this.clearDragSnapGuides?.();
      this._holdPartId = null;
      this._holdPointerId = null;
      if (nav.moved) {
        if (nav.contactDrag) {
          const tf = nav.lastContactTf;
          const hasMove = Boolean(tf && (Math.hypot(tf.dx, tf.dy, tf.dz) > 0.05 || tf.quatCad));
          if (!hasMove) {
            this.revertAssemblePreview?.();
            if (nav.startPins?.length) {
              for (const sp of nav.startPins) sp.mesh.position.copy(sp.pos);
              this._updatePinScales();
            }
            return;
          }
          this.commitAssemblePreview?.();
          const transforms = [];
          const seenOids = new Set();
          for (const sid of nav.dragIds) {
            const rec = this.partMeshes.get(sid);
            if (!rec) continue;
            const iid = rec.meta?.instance_id ?? 0;
            const oidKey = rec.meta?.object_id != null ? `${rec.meta.object_id}:${iid}` : `part:${sid}`;
            if (seenOids.has(oidKey)) continue;
            seenOids.add(oidKey);
            const item = {
              part_id: sid,
              object_id: rec.meta?.object_id,
              instance_id: iid,
              dx_mm: Number(tf.dx.toFixed(4)),
              dy_mm: Number(tf.dy.toFixed(4)),
              dz_mm: Number(tf.dz.toFixed(4)),
            };
            if (tf.quatCad) {
              item.quat = tf.quatCad.map((v) => Number(v.toFixed(6)));
              item.pivot = tf.pivotCad.map((v) => Number(v.toFixed(4)));
            }
            transforms.push(item);
          }
          if (transforms.length && this.cb.onPartTransformCommit) {
            const snapEntries = [];
            for (const [sid, p0] of nav.startPositions) {
              const rec = this.partMeshes.get(sid);
              const q0 = nav.startQuats?.get(sid);
              if (rec) {
                snapEntries.push([
                  sid,
                  rec.mesh,
                  p0.clone(),
                  q0 ? q0.clone() : rec.mesh.quaternion.clone(),
                  rec.mesh.position.clone(),
                ]);
              }
            }
            const snapPins = (nav.startPins || []).map((sp) => [sp.mesh, sp.pos.clone(), sp.mesh.position.clone()]);
            const rollbackFn = () => {
              let changed = false;
              for (const [sid, meshRef, p0, q0, pEnd] of snapEntries) {
                const cur = this.partMeshes.get(sid);
                if (cur && cur.mesh === meshRef && cur.mesh.position.distanceToSquared(pEnd) < 1e-4) {
                  cur.mesh.position.copy(p0);
                  cur.mesh.quaternion.copy(q0);
                  if (cur.basePos) cur.basePos.copy(p0);
                  changed = true;
                }
              }
              for (const [pm, p0, pEnd] of snapPins) {
                if (pm.parent === this.pinGroup && pm.position.distanceToSquared(pEnd) < 1e-4) {
                  pm.position.copy(p0);
                  changed = true;
                }
              }
              if (changed) {
                this._updatePinScales();
                this._refreshSelectionBoxes();
                if (this.renderer?.shadowMap?.enabled) this.renderer.shadowMap.needsUpdate = true;
                this.markDirty(2);
              }
            };
            this.cb.onPartTransformCommit(transforms, rollbackFn);
          }
          return;
        }
        const transforms = [];
        const seenOids = new Set();
        for (const [sid, p0] of nav.startPositions) {
          const rec = this.partMeshes.get(sid);
          if (!rec) continue;
          const iid = rec.meta?.instance_id ?? 0;
          const oidKey = rec.meta?.object_id != null ? `${rec.meta.object_id}:${iid}` : `part:${sid}`;
          if (seenOids.has(oidKey)) continue;
          const dX = rec.mesh.position.x - p0.x;
          const dZ = rec.mesh.position.z - p0.z;
          if (Math.hypot(dX, dZ) > 0.25) {
            seenOids.add(oidKey);
            transforms.push({
              part_id: sid,
              object_id: rec.meta?.object_id,
              instance_id: iid,
              dx_mm: Number(dX.toFixed(3)),
              dy_mm: Number((-dZ).toFixed(3)),
            });
          }
        }
        if (transforms.length && this.cb.onPartTransformCommit) {
          // Capture per-drag rollback closure bound to exact mesh instances & pre-drag positions
          const snapEntries = [];
          for (const [sid, p0] of nav.startPositions) {
            const rec = this.partMeshes.get(sid);
            if (rec) snapEntries.push([sid, rec.mesh, p0.clone(), rec.mesh.position.clone()]);
          }
          const snapPins = (nav.startPins || []).map((sp) => [sp.mesh, sp.pos.clone(), sp.mesh.position.clone()]);
          const rollbackFn = () => {
            let changed = false;
            for (const [sid, meshRef, p0, pEnd] of snapEntries) {
              const cur = this.partMeshes.get(sid);
              if (cur && cur.mesh === meshRef && cur.mesh.position.distanceToSquared(pEnd) < 1e-4) {
                cur.mesh.position.copy(p0);
                changed = true;
              }
            }
            for (const [pm, p0, pEnd] of snapPins) {
              if (pm.parent === this.pinGroup && pm.position.distanceToSquared(pEnd) < 1e-4) {
                pm.position.copy(p0);
                changed = true;
              }
            }
            if (changed) {
              this._updatePinScales();
              this._refreshSelectionBoxes();
              if (this.renderer?.shadowMap?.enabled) this.renderer.shadowMap.needsUpdate = true;
              this.markDirty(2);
            }
          };
          this.cb.onPartTransformCommit(transforms, rollbackFn);
        }
        return;
      }
      handleTapOrClick(e.clientX, e.clientY, nav.isTouch, e.shiftKey || e.metaKey || e.ctrlKey);
      return;
    }

    if (nav.mode === 'taphold') {
      if (nav.moved) {
        this.cb.onCameraChange(this.getCameraState());
        return;
      }
      // Quick second tap without drag = Double-Tap -> zoom into pin, drill into part sub-region, or zoom to 3D point
      const pinHit = this._hitPinAtClient(e.clientX, e.clientY, 28);
      if (pinHit && this.cb.onDoubleClickPin) {
        this.cb.onDoubleClickPin(pinHit.pin);
        return;
      }
      if (
        this.view3dMode === 'model'
        && !this.cb.isPickModeActive?.()
        && !this.cb.isMultiSelectMode?.()
        && this.cb.onDoubleTapPart
        && this.cb.onDoubleTapPart(e.clientX, e.clientY)
      ) {
        return;
      }
      const pt = this._smartPivotPoint(e);
      const curOff = this.camera.position.clone().sub(this.controls.target);
      const curDir = curOff.lengthSq() > 1e-4 ? curOff.clone().normalize() : new THREE.Vector3(0.6, 0.8, 0.6).normalize();
      const curDist = Math.max(8, this.camera.position.distanceTo(pt));
      const tanCur = Math.max(0.015, Math.tan(THREE.MathUtils.degToRad(this.camera.fov / 2)));
      const hVis1 = Math.max(3.5, curDist * tanCur * 0.45);
      this._startSphericalAnim({ target1: pt, dir1: curDir, fov1: this.camera.fov, hVis1, dur: 280, animate: true });
      this._showPivotDot(pt, 600);
      return;
    }

    if (nav.moved) {
      this.cb.onCameraChange(this.getCameraState());
      return;
    }

    // Desktop short Right-Click drops a pin
    if (!nav.isTouch && nav.button === 2) {
      if (Math.hypot(e.clientX - nav.x0, e.clientY - nav.y0) <= 5) {
        const info = this.pickPinAtClient(e.clientX, e.clientY);
        if (info) this.cb.onDropPin(info);
      }
      return;
    }
    if (!nav.isTouch && nav.button !== 0) return;
    if (Math.hypot(e.clientX - nav.x0, e.clientY - nav.y0) > (nav.isTouch ? 12 : 5)) return;

    handleTapOrClick(e.clientX, e.clientY, nav.isTouch, e.shiftKey || e.metaKey || e.ctrlKey);
  };

  dom.addEventListener('pointerup', (e) => { this._setDragQuality(false); endPointer(e, false); });
  dom.addEventListener('pointercancel', (e) => { this._setDragQuality(false); endPointer(e, true); });
  dom.addEventListener('lostpointercapture', (e) => {
    if (e.pointerType === 'touch' && (this._touches.has(e.pointerId) || this._nav?.pointerId === e.pointerId)) {
      endPointer(e, true);
    }
  });
  this._resetViewportNav = resetNav;
  this._onWindowBlur = resetNav;
  window.addEventListener('blur', this._onWindowBlur);

  // Double-click any pin to zoom into it, double-click a part to drill into sub-parts (or frame), or empty canvas to fit
  dom.addEventListener('dblclick', (e) => {
    const pinHit = this._hitPinAtClient(e.clientX, e.clientY, 24);
    if (pinHit && this.cb.onDoubleClickPin) {
      this.cb.onDoubleClickPin(pinHit.pin);
      return;
    }
    if (
      this.view3dMode === 'model'
      && !this.cb.isPickModeActive?.()
      && !this.cb.isMultiSelectMode?.()
      && this.cb.onDoubleTapPart
      && this.cb.onDoubleTapPart(e.clientX, e.clientY)
    ) {
      return;
    }
    this._raycaster.setFromCamera(this._ndcFromEvent(e), this.camera);
    const hits = this._raycastPartsFast();
    if (hits.length > 0) {
      const pid = hits[0].object.userData.partId;
      if (!this.selectedIds.has(pid)) this.cb.onSelectPart(pid, false);
      this.frameSelection();
    } else {
      this.fitCamera('iso', true);
    }
  });
}
