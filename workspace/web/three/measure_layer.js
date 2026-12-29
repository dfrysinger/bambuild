// 3D Precision Caliper Probe & Snapped Measurement Layer
// Mixed into AssemblyView.prototype alongside pinLayerMethods and sliceEngineMethods.
// Renders distinct octagonal CMM/caliper stylus probes (A = Cyan, B = Amber),
// dynamic surface reticles, live CAD snap guides (corners, edges, midpoints, hole centers),
// dual-pass occluded dimension line, and floating 3D distance readout.

import * as THREE from 'three';
import { cadToWorld, worldToCad, applyPlateAxisAlignment } from '../shared/cad_coords.js';
import { pointToSegDistSq2D } from './bead_geometry.js';
import { getMeshSnapFeatures } from './mesh_subparts.js';

const PROBE_COLORS = {
  A: 0x38bdf8,
  B: 0xfbbf24,
};

function _makeCapDiscTexture(hexColor) {
  const size = 128;
  const cvs = document.createElement('canvas');
  cvs.width = size;
  cvs.height = size;
  const ctx = cvs.getContext('2d');
  ctx.clearRect(0, 0, size, size);

  // Dark machined bezel disc
  ctx.beginPath();
  ctx.arc(size / 2, size / 2, size * 0.44, 0, Math.PI * 2);
  ctx.fillStyle = '#0f172a';
  ctx.fill();

  // Crisp colored reticle ring
  ctx.beginPath();
  ctx.arc(size / 2, size / 2, size * 0.37, 0, Math.PI * 2);
  ctx.strokeStyle = hexColor;
  ctx.lineWidth = 8;
  ctx.stroke();

  // Clean center jewel dot (color-coded, no redundant letter)
  ctx.beginPath();
  ctx.arc(size / 2, size / 2, size * 0.14, 0, Math.PI * 2);
  ctx.fillStyle = hexColor;
  ctx.fill();

  const tex = new THREE.CanvasTexture(cvs);
  tex.colorSpace = THREE.SRGBColorSpace;
  tex.needsUpdate = true;
  return tex;
}

function _makeDistLabelTexture(text) {
  const cvs = document.createElement('canvas');
  const ctx = cvs.getContext('2d');
  const font = '700 32px ui-monospace, SFMono-Regular, Menlo, monospace';
  ctx.font = font;
  const tw = Math.ceil(ctx.measureText(text).width);
  const w = Math.max(128, tw + 36);
  const h = 54;
  cvs.width = w;
  cvs.height = h;

  const r = 16;
  ctx.beginPath();
  ctx.moveTo(r, 2);
  ctx.lineTo(w - r, 2);
  ctx.quadraticCurveTo(w - 2, 2, w - 2, r);
  ctx.lineTo(w - 2, h - r);
  ctx.quadraticCurveTo(w - 2, h - 2, w - r, h - 2);
  ctx.lineTo(r, h - 2);
  ctx.quadraticCurveTo(2, h - 2, 2, h - r);
  ctx.lineTo(2, r);
  ctx.quadraticCurveTo(2, 2, r, 2);
  ctx.closePath();
  ctx.fillStyle = 'rgba(14, 18, 26, 0.92)';
  ctx.fill();
  ctx.strokeStyle = 'rgba(251, 191, 36, 0.72)';
  ctx.lineWidth = 3;
  ctx.stroke();

  ctx.font = font;
  ctx.fillStyle = '#fef3c7';
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.fillText(text, w / 2, h / 2 + 1);

  const tex = new THREE.CanvasTexture(cvs);
  tex.colorSpace = THREE.SRGBColorSpace;
  tex.needsUpdate = true;
  return { tex, aspect: w / h };
}

function _projectToScreen(ptW, camera, rect, tmpV) {
  tmpV.copy(ptW).project(camera);
  return {
    x: rect.left + (tmpV.x * 0.5 + 0.5) * rect.width,
    y: rect.top + (-tmpV.y * 0.5 + 0.5) * rect.height,
    ndcZ: tmpV.z,
  };
}

export const measureLayerMethods = {
  _ensureMeasureGroup() {
    if (this._measureGroup) return this._measureGroup;
    this._measureGroup = new THREE.Group();
    this._measureGroup.name = 'MeasureProbeLayer';
    this.scene.add(this._measureGroup);

    this._measureProbes = {
      A: this._createMeasureProbeMesh('A', PROBE_COLORS.A),
      B: this._createMeasureProbeMesh('B', PROBE_COLORS.B),
    };
    this._measureProbes.A.visible = false;
    this._measureProbes.B.visible = false;
    this._measureGroup.add(this._measureProbes.A, this._measureProbes.B);

    this._measureLineGroup = new THREE.Group();
    this._measureGroup.add(this._measureLineGroup);

    this._measureGuideGroup = new THREE.Group();
    this._measureGroup.add(this._measureGuideGroup);

    this._measureState = { A: null, B: null, draggingSlot: null };
    return this._measureGroup;
  },

  _createMeasureProbeMesh(slot, colorHex) {
    const root = new THREE.Group();
    const cssHex = slot === 'A' ? '#38bdf8' : '#fbbf24';

    // Surface reticle (circular ring for surface/center)
    const circleRetGeo = new THREE.RingGeometry(0.95, 1.38, 28);
    circleRetGeo.rotateX(-Math.PI / 2);
    const circleRet = new THREE.Mesh(
      circleRetGeo,
      new THREE.MeshBasicMaterial({
        color: colorHex, transparent: true, opacity: 0.92,
        side: THREE.DoubleSide, depthTest: false, depthWrite: false,
      })
    );
    circleRet.position.y = 0.04;
    circleRet.renderOrder = 995;
    root.add(circleRet);

    // Diamond reticle (for corner / edge midpoint snap)
    const diamRetGeo = new THREE.RingGeometry(1.05, 1.55, 4);
    diamRetGeo.rotateX(-Math.PI / 2);
    const diamRet = new THREE.Mesh(
      diamRetGeo,
      new THREE.MeshBasicMaterial({
        color: 0xffffff, transparent: true, opacity: 0.95,
        side: THREE.DoubleSide, depthTest: false, depthWrite: false,
      })
    );
    diamRet.position.y = 0.05;
    diamRet.renderOrder = 996;
    diamRet.visible = false;
    root.add(diamRet);

    // Tiny contact dot right at (0,0,0)
    const tipDot = new THREE.Mesh(
      new THREE.SphereGeometry(0.28, 12, 10),
      new THREE.MeshBasicMaterial({ color: 0xffffff, depthTest: false, depthWrite: false })
    );
    tipDot.renderOrder = 997;
    root.add(tipDot);

    // Stylus body (lifted slightly while hovering/dragging)
    const body = new THREE.Group();

    const steelMat = new THREE.MeshStandardMaterial({
      color: 0xe2e8f0,
      metalness: 0.88,
      roughness: 0.2,
      envMap: this._pinEnvMap || null,
      envMapIntensity: 1.3,
    });
    const collarMat = new THREE.MeshPhysicalMaterial({
      color: colorHex,
      roughness: 0.22,
      metalness: 0.25,
      clearcoat: 0.85,
      clearcoatRoughness: 0.08,
      emissive: colorHex,
      emissiveIntensity: 0.22,
    });
    const darkMat = new THREE.MeshStandardMaterial({
      color: 0x111827,
      metalness: 0.4,
      roughness: 0.35,
    });

    // Inverted precision cone tip touching (0, 0, 0)
    const coneGeo = new THREE.ConeGeometry(0.46, 3.0, 16);
    coneGeo.rotateX(Math.PI);
    coneGeo.translate(0, 1.5, 0);
    const cone = new THREE.Mesh(coneGeo, steelMat);
    cone.renderOrder = 991;

    // Slim tapered caliper stem
    const stemGeo = new THREE.CylinderGeometry(0.22, 0.38, 2.2, 12);
    stemGeo.translate(0, 4.0, 0);
    const stem = new THREE.Mesh(stemGeo, steelMat);
    stem.renderOrder = 991;

    // Machined octagonal caliper puck (distinct from round pushpin!)
    const puckGeo = new THREE.CylinderGeometry(1.58, 1.48, 0.72, 8);
    puckGeo.translate(0, 5.42, 0);
    const puck = new THREE.Mesh(puckGeo, collarMat);
    puck.renderOrder = 992;

    // Inner dark collar bezel
    const bezelGeo = new THREE.CylinderGeometry(1.22, 1.22, 0.78, 16);
    bezelGeo.translate(0, 5.44, 0);
    const bezel = new THREE.Mesh(bezelGeo, darkMat);
    bezel.renderOrder = 992;

    // Clean color-coded bezel cap sitting neatly centered on the puck
    const capTex = _makeCapDiscTexture(cssHex);
    const capSprite = new THREE.Sprite(
      new THREE.SpriteMaterial({ map: capTex, transparent: true, depthTest: false, depthWrite: false })
    );
    capSprite.position.set(0, 5.5, 0);
    capSprite.scale.set(2.35, 2.35, 1);
    capSprite.renderOrder = 998;

    // Occluded X-ray silhouette when probe is behind geometry
    const ghostPuck = new THREE.Mesh(
      puckGeo,
      new THREE.MeshBasicMaterial({
        color: colorHex, transparent: true, opacity: 0.28,
        depthTest: true, depthFunc: THREE.GreaterDepth, depthWrite: false,
      })
    );
    ghostPuck.renderOrder = 994;

    const ghostCone = new THREE.Mesh(
      coneGeo,
      new THREE.MeshBasicMaterial({
        color: 0xe2e8f0, transparent: true, opacity: 0.24,
        depthTest: true, depthFunc: THREE.GreaterDepth, depthWrite: false,
      })
    );
    ghostCone.renderOrder = 994;

    body.add(cone, stem, puck, bezel, capSprite, ghostPuck, ghostCone);
    root.add(body);

    root.userData = {
      slot,
      body,
      circleRet,
      diamRet,
      tipDot,
      capSprite,
      normal: new THREE.Vector3(0, 1, 0),
    };
    return root;
  },

  _measureScaleForDist(dist) {
    const halfVisH = dist * Math.tan(THREE.MathUtils.degToRad(this.camera.fov * 0.5));
    return THREE.MathUtils.clamp(halfVisH * 0.021, 0.22, 1.65);
  },

  _disposeGroupChildren(grp) {
    if (!grp) return;
    while (grp.children.length) {
      const ch = grp.children.pop();
      ch.traverse((o) => {
        if (o.geometry) o.geometry.dispose();
        if (o.material) {
          if (o.material.map && !o.material.map.userData?.shared) o.material.map.dispose();
          o.material.dispose();
        }
      });
    }
  },

  _placeMeasureProbeObj(probeObj, hit, { hoverLift = 0, showReticle = true } = {}) {
    if (!probeObj || !hit?.pointWorld) {
      if (probeObj) probeObj.visible = false;
      return 1;
    }
    const wp = hit.pointWorld;
    const wn = (hit.normalWorld && hit.normalWorld.lengthSq() > 0.01)
      ? hit.normalWorld.clone().normalize()
      : new THREE.Vector3(0, 1, 0);
    const dist = this.camera.position.distanceTo(wp);
    const s = this._measureScaleForDist(dist);
    probeObj.position.copy(wp);
    probeObj.quaternion.setFromUnitVectors(new THREE.Vector3(0, 1, 0), wn);
    probeObj.scale.setScalar(s);
    const ud = probeObj.userData;
    ud.normal.copy(wn);
    ud.body.position.y = hoverLift;
    const isDiam = hit.snapKind === 'corner' || hit.snapKind === 'midpoint';
    ud.circleRet.visible = showReticle && !isDiam;
    ud.diamRet.visible = showReticle && isDiam;
    ud.tipDot.visible = showReticle;
    probeObj.visible = true;
    return s;
  },

  _measureProbeHeadScreenPos(worldPt, normalWorld, scale, extraLift = 0) {
    this.camera.updateMatrixWorld();
    const rect = this.renderer.domElement.getBoundingClientRect();
    const n = (normalWorld && normalWorld.lengthSq() > 0.01) ? normalWorld : new THREE.Vector3(0, 1, 0);
    const tmp = new THREE.Vector3();
    const tip = _projectToScreen(worldPt, this.camera, rect, tmp);
    const headW = worldPt.clone().addScaledVector(n, (6.4 + extraLift) * scale);
    const head = _projectToScreen(headW, this.camera, rect, tmp);
    return {
      screenX: head.x,
      screenY: Math.min(tip.y, head.y),
      tipX: tip.x,
      tipY: tip.y,
    };
  },

  setMeasureProbes(hitA, hitB, { draggingSlot = null } = {}) {
    this._ensureMeasureGroup();
    this._measureState.A = hitA || null;
    this._measureState.B = hitB || null;
    this._measureState.draggingSlot = draggingSlot;

    if (hitA?.pointWorld) {
      this._placeMeasureProbeObj(this._measureProbes.A, hitA, {
        hoverLift: draggingSlot === 'A' ? 1.8 : 0,
        showReticle: hitA.overModel !== false,
      });
    } else {
      this._measureProbes.A.visible = false;
    }

    if (hitB?.pointWorld) {
      this._placeMeasureProbeObj(this._measureProbes.B, hitB, {
        hoverLift: draggingSlot === 'B' ? 1.8 : 0,
        showReticle: hitB.overModel !== false,
      });
    } else {
      this._measureProbes.B.visible = false;
    }

    this._rebuildMeasureLine();
    this.markDirty(3);
  },

  _rebuildMeasureLine() {
    if (!this._measureLineGroup) return;
    this._disposeGroupChildren(this._measureLineGroup);
    const a = this._measureState?.A;
    const b = this._measureState?.B;
    if (!a?.pointWorld || !b?.pointWorld || a.overModel === false || b.overModel === false) return;

    const pA = a.pointWorld;
    const pB = b.pointWorld;
    const lineGeo = new THREE.BufferGeometry().setFromPoints([pA, pB]);

    // Visible front pass
    const lineFront = new THREE.Line(
      lineGeo,
      new THREE.LineBasicMaterial({ color: 0xfbbf24, transparent: true, opacity: 0.96, depthTest: true })
    );
    lineFront.renderOrder = 990;
    this._measureLineGroup.add(lineFront);

    // Subtle X-ray pass when line passes through solid geometry
    const lineBack = new THREE.Line(
      lineGeo.clone(),
      new THREE.LineBasicMaterial({
        color: 0xfbbf24, transparent: true, opacity: 0.36,
        depthTest: true, depthFunc: THREE.GreaterDepth, depthWrite: false,
      })
    );
    lineBack.renderOrder = 993;
    this._measureLineGroup.add(lineBack);

    // Floating 3D distance badge at midpoint (reuse cached CanvasTexture when formatted text is unchanged)
    const dx = (b.pointCad?.[0] ?? 0) - (a.pointCad?.[0] ?? 0);
    const dy = (b.pointCad?.[1] ?? 0) - (a.pointCad?.[1] ?? 0);
    const dz = (b.pointCad?.[2] ?? 0) - (a.pointCad?.[2] ?? 0);
    const distMm = Math.hypot(dx, dy, dz);
    const mid = pA.clone().add(pB).multiplyScalar(0.5);
    const labelText = `${distMm.toFixed(2)} mm`;
    let badgeEntry = this._measureDistBadgeCache;
    if (!badgeEntry || badgeEntry.text !== labelText || !badgeEntry.tex) {
      badgeEntry?.tex?.dispose?.();
      const created = _makeDistLabelTexture(labelText);
      created.tex.userData = { ...(created.tex.userData || {}), shared: true };
      badgeEntry = { text: labelText, tex: created.tex, aspect: created.aspect };
      this._measureDistBadgeCache = badgeEntry;
    }
    const badge = new THREE.Sprite(
      new THREE.SpriteMaterial({ map: badgeEntry.tex, transparent: true, depthTest: false, depthWrite: false })
    );
    badge.position.copy(mid);
    badge.userData.isMeasureDistBadge = true;
    badge.userData.aspect = badgeEntry.aspect;
    badge.renderOrder = 999;
    this._measureLineGroup.add(badge);
    this._updateMeasureScales();
  },

  setMeasureSnapGuide(hit) {
    this._ensureMeasureGroup();
    this._disposeGroupChildren(this._measureGuideGroup);
    if (!hit || hit.overModel === false) {
      this.markDirty(2);
      return;
    }
    const kind = hit.snapKind;
    if ((kind === 'edge' || kind === 'edge_axis' || kind === 'midpoint') && hit.snapEdgeA && hit.snapEdgeB) {
      const geo = new THREE.BufferGeometry().setFromPoints([hit.snapEdgeA, hit.snapEdgeB]);
      const line = new THREE.Line(
        geo,
        new THREE.LineBasicMaterial({ color: 0x38bdf8, transparent: true, opacity: 0.96, depthTest: false })
      );
      line.renderOrder = 996;
      this._measureGuideGroup.add(line);
      // Small midpoint tick dot if snapped to midpoint
      if (kind === 'midpoint' && hit.pointWorld) {
        const s = this._measureScaleForDist(this.camera.position.distanceTo(hit.pointWorld));
        const dot = new THREE.Mesh(
          new THREE.OctahedronGeometry(0.62 * s, 0),
          new THREE.MeshBasicMaterial({ color: 0xffffff, depthTest: false })
        );
        dot.position.copy(hit.pointWorld);
        dot.renderOrder = 997;
        this._measureGuideGroup.add(dot);
      }
    } else if (kind === 'corner' && hit.pointWorld) {
      const s = this._measureScaleForDist(this.camera.position.distanceTo(hit.pointWorld));
      const oct = new THREE.Mesh(
        new THREE.OctahedronGeometry(0.68 * s, 0),
        new THREE.MeshBasicMaterial({ color: 0xffffff, wireframe: false, transparent: true, opacity: 0.92, depthTest: false })
      );
      oct.position.copy(hit.pointWorld);
      oct.renderOrder = 997;
      this._measureGuideGroup.add(oct);
    } else if (kind === 'center' && hit.snapRimWorld && hit.snapRimWorld.length >= 9) {
      const geo = new THREE.BufferGeometry();
      geo.setAttribute('position', new THREE.BufferAttribute(hit.snapRimWorld, 3));
      const loop = new THREE.Line(
        geo,
        new THREE.LineBasicMaterial({ color: 0x38bdf8, transparent: true, opacity: 0.92, depthTest: false })
      );
      loop.renderOrder = 996;
      this._measureGuideGroup.add(loop);
    }
    // Crisp CAD-colored plate-axis alignment guide connecting the aligned probe to the other probe
    if (Array.isArray(hit.alignedAxes) && hit.alignedAxes.length && hit.alignedOtherWorld && hit.pointWorld) {
      const axisColor = hit.alignedAxes.length === 1
        ? (hit.alignedAxes[0] === 'X' ? 0xf87171 : (hit.alignedAxes[0] === 'Y' ? 0x34d399 : 0x60a5fa))
        : 0x34d399;
      const geo = new THREE.BufferGeometry().setFromPoints([hit.alignedOtherWorld, hit.pointWorld]);
      const axisLine = new THREE.Line(
        geo,
        new THREE.LineBasicMaterial({ color: axisColor, transparent: true, opacity: 0.92, depthTest: false })
      );
      axisLine.renderOrder = 996;
      this._measureGuideGroup.add(axisLine);
      const s = this._measureScaleForDist(this.camera.position.distanceTo(hit.pointWorld));
      const tick = new THREE.Mesh(
        new THREE.OctahedronGeometry(0.56 * s, 0),
        new THREE.MeshBasicMaterial({ color: axisColor, depthTest: false })
      );
      tick.position.copy(hit.pointWorld);
      tick.renderOrder = 997;
      this._measureGuideGroup.add(tick);
    }
    this.markDirty(2);
  },

  clearMeasureProbes() {
    if (!this._measureGroup) return;
    this._measureState = { A: null, B: null, draggingSlot: null };
    if (this._measureProbes?.A) this._measureProbes.A.visible = false;
    if (this._measureProbes?.B) this._measureProbes.B.visible = false;
    this._disposeGroupChildren(this._measureLineGroup);
    this._disposeGroupChildren(this._measureGuideGroup);
    this._measureDistBadgeCache?.tex?.dispose?.();
    this._measureDistBadgeCache = null;
    this.markDirty(2);
  },

  _updateMeasureScales() {
    if (!this._measureGroup) return;
    for (const slot of ['A', 'B']) {
      const pObj = this._measureProbes?.[slot];
      const st = this._measureState?.[slot];
      if (!pObj || !pObj.visible || !st?.pointWorld) continue;
      const dist = this.camera.position.distanceTo(pObj.position);
      const s = this._measureScaleForDist(dist);
      pObj.scale.setScalar(s);
    }
    if (this._measureLineGroup) {
      for (const ch of this._measureLineGroup.children) {
        if (!ch.userData?.isMeasureDistBadge) continue;
        const dist = this.camera.position.distanceTo(ch.position);
        const s = this._measureScaleForDist(dist);
        const h = 2.65 * s;
        ch.scale.set(h * (ch.userData.aspect || 2.4), h, 1);
      }
    }
  },

  hitMeasureProbeAtClient(clientX, clientY, radiusPx = 30) {
    if (!this._measureGroup || !this._measureProbes) return null;
    this.camera.updateMatrixWorld();
    const rect = this.renderer.domElement.getBoundingClientRect();
    const tmp = new THREE.Vector3();
    let bestSlot = null;
    let bestD2 = radiusPx * radiusPx;

    for (const slot of ['A', 'B']) {
      const pObj = this._measureProbes[slot];
      if (!pObj || !pObj.visible) continue;
      const base = pObj.position;
      const n = pObj.userData?.normal || new THREE.Vector3(0, 1, 0);
      const s = pObj.scale.x || 1;
      const head = base.clone().addScaledVector(n, 5.5 * s);
      const p0 = _projectToScreen(base, this.camera, rect, tmp);
      const p1 = _projectToScreen(head, this.camera, rect, tmp);
      if (p0.ndcZ > 1.05 && p1.ndcZ > 1.05) continue;
      const d2Seg = pointToSegDistSq2D(clientX, clientY, p0.x, p0.y, p1.x, p1.y);
      const d2Head = (clientX - p1.x) ** 2 + (clientY - p1.y) ** 2;
      const d2 = Math.min(d2Seg, d2Head);
      if (d2 <= bestD2) {
        bestD2 = d2;
        bestSlot = slot;
      }
    }
    return bestSlot;
  },

  pickMeasurePointAt(clientX, clientY, { snap = true, isTouch = false, otherHit = null } = {}) {
    let baseHit = this.pickSurfaceAt(clientX, clientY);
    if (!baseHit && snap) {
      // Forgiving silhouette halo so outer corners & edges snap cleanly even right off the edge
      const rad = isTouch ? 15 : 10;
      const dirs = [[1, 0], [-1, 0], [0, 1], [0, -1], [0.707, 0.707], [-0.707, 0.707], [0.707, -0.707], [-0.707, -0.707]];
      for (const [dx, dy] of dirs) {
        baseHit = this.pickSurfaceAt(clientX + dx * rad, clientY + dy * rad);
        if (baseHit) break;
      }
    }
    if (!baseHit) return null;

    const result = {
      ...baseHit,
      overModel: true,
      snapKind: 'surface',
      snapLabel: 'Surface',
    };

    if (!snap || !baseHit.partId) return result;
    const rec = this.partMeshes.get(baseHit.partId);
    if (!rec?.mesh?.geometry) return result;

    const feats = getMeshSnapFeatures(rec.mesh.geometry);
    if (!feats) return result;

    rec.mesh.updateWorldMatrix(true, false);
    const mw = rec.mesh.matrixWorld;
    const nMat = new THREE.Matrix3().getNormalMatrix(mw);
    this.camera.updateMatrixWorld();
    const rect = this.renderer.domElement.getBoundingClientRect();
    const camPos = this.camera.position;
    const hitDist = camPos.distanceTo(baseHit.pointWorld);
    const maxWorldFromHit = Math.max(8, hitDist * 0.22);
    const snapPx = isTouch ? 19 : 13;

    const vTmp = new THREE.Vector3();
    const vTmp2 = new THREE.Vector3();
    const vMid = new THREE.Vector3();
    const projTmp = new THREE.Vector3();

    let best = null;
    const consider = (priority, distPx, payload) => {
      if (distPx > snapPx) return;
      if (!best || priority < best.priority || (priority === best.priority && distPx < best.distPx)) {
        best = { priority, distPx, ...payload };
      }
    };

    // Priority 1: True CAD Corners
    for (let i = 0; i < feats.corners.length; i++) {
      const c = feats.corners[i];
      vTmp.set(c.p[0], c.p[1], c.p[2]).applyMatrix4(mw);
      if (vTmp.distanceTo(baseHit.pointWorld) > maxWorldFromHit) continue;
      // Reject back-side corners noticeably behind the raycast hit
      if (camPos.distanceTo(vTmp) > hitDist + Math.max(2.5, maxWorldFromHit * 0.22)) continue;
      const sc = _projectToScreen(vTmp, this.camera, rect, projTmp);
      const dPx = Math.hypot(sc.x - clientX, sc.y - clientY);
      if (dPx <= snapPx) {
        const nw = new THREE.Vector3(c.normal[0], c.normal[1], c.normal[2]).applyMatrix3(nMat).normalize();
        consider(1, dPx, {
          snapKind: 'corner',
          snapLabel: 'Corner',
          pointWorld: vTmp.clone(),
          normalWorld: nw,
        });
      }
    }

    // Priority 2: Circular Hole / Arc Centers
    for (let i = 0; i < feats.circles.length; i++) {
      const ci = feats.circles[i];
      vTmp.set(ci.center[0], ci.center[1], ci.center[2]).applyMatrix4(mw);
      const maxHoleR = Math.max(maxWorldFromHit, ci.radius * 2.4);
      if (vTmp.distanceTo(baseHit.pointWorld) > maxHoleR) continue;
      const sc = _projectToScreen(vTmp, this.camera, rect, projTmp);
      const dPx = Math.hypot(sc.x - clientX, sc.y - clientY);
      if (dPx <= snapPx * 1.15) {
        const nw = new THREE.Vector3(ci.normal[0], ci.normal[1], ci.normal[2]).applyMatrix3(nMat).normalize();
        // Flip normal toward camera if facing away
        if (nw.dot(camPos.clone().sub(vTmp)) < 0) nw.negate();
        const rimW = new Float32Array(ci.rimPts.length);
        for (let k = 0; k < ci.rimPts.length; k += 3) {
          vTmp2.set(ci.rimPts[k], ci.rimPts[k + 1], ci.rimPts[k + 2]).applyMatrix4(mw);
          rimW[k] = vTmp2.x; rimW[k + 1] = vTmp2.y; rimW[k + 2] = vTmp2.z;
        }
        // Approximate world diameter using uniform scale magnitude
        const sx = new THREE.Vector3().setFromMatrixColumn(mw, 0).length();
        const diamW = ci.diameter * sx;
        consider(2, dPx, {
          snapKind: 'center',
          snapLabel: `Center · Ø${diamW.toFixed(1)}`,
          pointWorld: vTmp.clone(),
          normalWorld: nw,
          snapRimWorld: rimW,
          snapDiameter: +diamW.toFixed(2),
        });
      }
    }

    // Priority 3 (Midpoints) & Priority 4 (Merged Straight Edges)
    for (let i = 0; i < feats.edges.length; i++) {
      const e = feats.edges[i];
      vTmp.set(e.a[0], e.a[1], e.a[2]).applyMatrix4(mw);
      vTmp2.set(e.b[0], e.b[1], e.b[2]).applyMatrix4(mw);
      const sa = _projectToScreen(vTmp, this.camera, rect, projTmp);
      const sb = _projectToScreen(vTmp2, this.camera, rect, projTmp);

      // Quick 2D bounding-box cull in screen pixels
      const minX = Math.min(sa.x, sb.x) - snapPx;
      const maxX = Math.max(sa.x, sb.x) + snapPx;
      const minY = Math.min(sa.y, sb.y) - snapPx;
      const maxY = Math.max(sa.y, sb.y) + snapPx;
      if (clientX < minX || clientX > maxX || clientY < minY || clientY > maxY) continue;

      const sdx = sb.x - sa.x;
      const sdy = sb.y - sa.y;
      const len2 = sdx * sdx + sdy * sdy;
      if (len2 < 1) continue;
      const t = Math.max(0, Math.min(1, ((clientX - sa.x) * sdx + (clientY - sa.y) * sdy) / len2));
      const px = sa.x + t * sdx;
      const py = sa.y + t * sdy;
      const dPx = Math.hypot(clientX - px, clientY - py);
      if (dPx > snapPx) continue;

      // Closest 3D point on the edge segment
      vMid.copy(vTmp).lerp(vTmp2, t);
      if (vMid.distanceTo(baseHit.pointWorld) > maxWorldFromHit) continue;
      if (camPos.distanceTo(vMid) > hitDist + Math.max(2.5, maxWorldFromHit * 0.22)) continue;

      const nw = new THREE.Vector3(e.normal[0], e.normal[1], e.normal[2]).applyMatrix3(nMat).normalize();

      // Check midpoint snap first (if edge is long enough to be meaningful)
      const mid3 = vTmp.clone().add(vTmp2).multiplyScalar(0.5);
      const scMid = _projectToScreen(mid3, this.camera, rect, projTmp);
      const dMidPx = Math.hypot(scMid.x - clientX, scMid.y - clientY);
      if (e.len >= 1.5 && dMidPx <= snapPx * 0.85) {
        consider(3, dMidPx, {
          snapKind: 'midpoint',
          snapLabel: 'Midpoint',
          pointWorld: mid3,
          normalWorld: nw,
          snapEdgeA: vTmp.clone(),
          snapEdgeB: vTmp2.clone(),
        });
      } else {
        consider(4, dPx, {
          snapKind: 'edge',
          snapLabel: 'Edge',
          pointWorld: vMid.clone(),
          normalWorld: nw,
          snapEdgeA: vTmp.clone(),
          snapEdgeB: vTmp2.clone(),
        });
      }
    }

    let out = result;
    if (best) {
      const pCad = worldToCad(best.pointWorld.x, best.pointWorld.y, best.pointWorld.z, this.originOffset);
      const nCad = worldToCad(best.normalWorld.x, best.normalWorld.y, best.normalWorld.z);
      out = {
        ...result,
        ...best,
        pointCad: [+pCad.x.toFixed(3), +pCad.y.toFixed(3), +pCad.z.toFixed(3)],
        normalCad: [+nCad.x.toFixed(5), +nCad.y.toFixed(5), +nCad.z.toFixed(5)],
      };
    }

    // Plate-axis alignment snap against the other placed probe (X / Y / Z) when on a surface or sliding along an edge
    if (snap && otherHit?.overModel !== false && Array.isArray(otherHit?.pointCad) && (!best || best.snapKind === 'edge')) {
      const edgeCadA = out.snapEdgeA
        ? (() => { const c = worldToCad(out.snapEdgeA.x, out.snapEdgeA.y, out.snapEdgeA.z, this.originOffset); return [c.x, c.y, c.z]; })()
        : null;
      const edgeCadB = out.snapEdgeB
        ? (() => { const c = worldToCad(out.snapEdgeB.x, out.snapEdgeB.y, out.snapEdgeB.z, this.originOffset); return [c.x, c.y, c.z]; })()
        : null;
      const tolMm = Math.max(0.8, Math.min(4.5, hitDist * 0.015));
      const aligned = applyPlateAxisAlignment({
        candidateCad: out.pointCad,
        otherCad: otherHit.pointCad,
        edgeCadA,
        edgeCadB,
        normalCad: out.normalCad,
        tolMm,
      });
      if (aligned && aligned.alignedAxes.length) {
        const w = cadToWorld(aligned.pointCad[0], aligned.pointCad[1], aligned.pointCad[2], this.originOffset);
        const alignedWorld = new THREE.Vector3(w.x, w.y, w.z);
        const sc = _projectToScreen(alignedWorld, this.camera, rect, projTmp);
        if (Math.hypot(sc.x - clientX, sc.y - clientY) <= snapPx * 1.2) {
          const axLbl = aligned.alignedAxes.join(',');
          out = {
            ...out,
            pointWorld: alignedWorld,
            pointCad: aligned.pointCad,
            alignedAxes: aligned.alignedAxes,
            alignedOtherWorld: otherHit.pointWorld ? otherHit.pointWorld.clone() : null,
            snapKind: best ? 'edge_axis' : 'axis',
            snapLabel: best ? `Edge · Align ${axLbl}` : `Align ${axLbl}`,
          };
        }
      }
    }
    return out;
  },

  previewMeasureProbeAtClient(slot, clientX, clientY, { snap = true, isTouch = false } = {}) {
    this._ensureMeasureGroup();
    const otherSlot = slot === 'A' ? 'B' : 'A';
    const otherHit = this._measureState?.[otherSlot] || null;
    const hit = this.pickMeasurePointAt(clientX, clientY, { snap, isTouch, otherHit });

    if (hit) {
      const nextA = slot === 'A' ? hit : otherHit;
      const nextB = slot === 'B' ? hit : otherHit;
      this.setMeasureProbes(nextA, nextB, { draggingSlot: slot });
      this.setMeasureSnapGuide(hit);
      const s = this._measureScaleForDist(this.camera.position.distanceTo(hit.pointWorld));
      const head = this._measureProbeHeadScreenPos(hit.pointWorld, hit.normalWorld, s, 1.8);
      hit.headScreenX = head.screenX;
      hit.headScreenY = head.screenY;
      return hit;
    }

    // Floating preview in camera plane when dragged off-model (matching pin drag smoothness)
    this._raycaster.setFromCamera(this._ndcFromClient(clientX, clientY), this.camera);
    const camDir = new THREE.Vector3();
    this.camera.getWorldDirection(camDir);
    const camPlane = new THREE.Plane().setFromNormalAndCoplanarPoint(camDir, this.controls.target);
    const airPt = new THREE.Vector3();
    if (!this._raycaster.ray.intersectPlane(camPlane, airPt)) {
      const dist = Math.max(40, this.camera.position.distanceTo(this.controls.target));
      this._raycaster.ray.at(dist, airPt);
    }
    const camUp = new THREE.Vector3(0, 1, 0).applyQuaternion(this.camera.quaternion);
    const airHit = {
      overModel: false,
      snapKind: 'air',
      snapLabel: 'Aim on model',
      pointWorld: airPt,
      normalWorld: camUp,
    };
    const nextA = slot === 'A' ? airHit : otherHit;
    const nextB = slot === 'B' ? airHit : otherHit;
    this.setMeasureProbes(nextA, nextB, { draggingSlot: slot });
    this.setMeasureSnapGuide(null);
    const s = this._measureScaleForDist(this.camera.position.distanceTo(airPt));
    const head = this._measureProbeHeadScreenPos(airPt, camUp, s, 1.8);
    airHit.headScreenX = head.screenX;
    airHit.headScreenY = head.screenY;
    return airHit;
  },
};
