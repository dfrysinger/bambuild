// World/Plate-Pinned 3-Axis 3D Rotate + optional Z-Lift Gizmo for Assembly & Print Model Views.
// Mobile-first direct manipulation:
//   - 3 thin, sleek color-coded rings pinned to plate axes: Red (X pitch), Green (Y roll), Blue (Z yaw)
//   - Clear circular grab-handle badges (X, Y, Z, plus ↕ for Z-lift) positioned cleanly on each ring
//   - Edge-on auto-fading so rings viewed edge-on never clutter or steal touches
//   - Live pie-wedge arc preview paired with the 3 concentric 45° -> 15° -> 1° precision rings

import * as THREE from 'three';

const AXIS_DEFS = [
  {
    key: 'x',
    label: 'X',
    color: 0xf87171,
    css: '#f87171',
    normalW: new THREE.Vector3(1, 0, 0),
    cadAxis: new THREE.Vector3(1, 0, 0),
    // Preferred base direction in ring plane (in world coords, orthogonal to normalW)
    handleDirA: new THREE.Vector3(0, 0.72, 0.69).normalize(),
    rotQuat: new THREE.Quaternion().setFromUnitVectors(new THREE.Vector3(0, 0, 1), new THREE.Vector3(1, 0, 0)),
  },
  {
    key: 'y',
    label: 'Y',
    color: 0x4ade80,
    css: '#4ade80',
    normalW: new THREE.Vector3(0, 0, -1), // Three.js -Z == CAD +Y
    cadAxis: new THREE.Vector3(0, 1, 0),
    handleDirA: new THREE.Vector3(-0.72, 0.69, 0).normalize(),
    rotQuat: new THREE.Quaternion().setFromUnitVectors(new THREE.Vector3(0, 0, 1), new THREE.Vector3(0, 0, -1)),
  },
  {
    key: 'z',
    label: 'Z',
    color: 0x38bdf8,
    css: '#38bdf8',
    normalW: new THREE.Vector3(0, 1, 0), // Three.js +Y == CAD +Z
    cadAxis: new THREE.Vector3(0, 0, 1),
    handleDirA: new THREE.Vector3(0.45, 0, 0.89).normalize(),
    rotQuat: new THREE.Quaternion().setFromUnitVectors(new THREE.Vector3(0, 0, 1), new THREE.Vector3(0, 1, 0)),
  },
];

function makeHandleTexture(glyph, accentHex) {
  const size = 128;
  const cvs = document.createElement('canvas');
  cvs.width = size;
  cvs.height = size;
  const ctx = cvs.getContext('2d');
  const cx = size / 2;
  const cy = size / 2;
  const r = 46;

  // Soft outer glow
  ctx.save();
  ctx.shadowColor = accentHex;
  ctx.shadowBlur = 14;
  ctx.beginPath();
  ctx.arc(cx, cy, r, 0, Math.PI * 2);
  ctx.fillStyle = 'rgba(18, 24, 36, 0.94)';
  ctx.fill();
  ctx.restore();

  // Crisp colored border ring (matches #z-rot-handle styling)
  ctx.beginPath();
  ctx.arc(cx, cy, r, 0, Math.PI * 2);
  ctx.lineWidth = 6;
  ctx.strokeStyle = accentHex;
  ctx.stroke();

  // Subtle top highlight arc
  ctx.beginPath();
  ctx.arc(cx, cy, r - 6, -Math.PI * 0.85, -Math.PI * 0.15);
  ctx.lineWidth = 2.5;
  ctx.strokeStyle = 'rgba(255, 255, 255, 0.28)';
  ctx.stroke();

  // Bold centered label
  ctx.fillStyle = '#f8fafc';
  ctx.font = '700 44px -apple-system, BlinkMacSystemFont, "SF Pro Display", system-ui, sans-serif';
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.fillText(glyph, cx, cy + 2);

  const tex = new THREE.CanvasTexture(cvs);
  tex.colorSpace = THREE.SRGBColorSpace;
  tex.needsUpdate = true;
  return tex;
}

export class TransformGizmo {
  constructor() {
    this.group = new THREE.Group();
    this.group.visible = false;
    this.group.renderOrder = 335;

    this.centerWorld = new THREE.Vector3();
    this.partRadius = 20;
    this.radius = 20;
    this.showZLift = false;
    this.activeAxis = null; // 'x' | 'y' | 'z' | 'z_lift' | null
    this._rings = [];

    // Sleek, thin torus rings so the part remains completely unobstructed
    const torusGeo = new THREE.TorusGeometry(1.0, 0.012, 10, 80);
    for (const def of AXIS_DEFS) {
      const mat = new THREE.MeshBasicMaterial({
        color: def.color,
        transparent: true,
        opacity: 0.78,
        depthTest: false,
        depthWrite: false,
      });
      const mesh = new THREE.Mesh(torusGeo, mat);
      mesh.quaternion.copy(def.rotQuat);
      mesh.renderOrder = 336;
      this.group.add(mesh);

      // Clear circular grab handle badge pinned right onto this ring
      const handleTex = makeHandleTexture(def.label, def.css);
      const handleMat = new THREE.SpriteMaterial({
        map: handleTex,
        transparent: true,
        opacity: 0.96,
        depthTest: false,
        depthWrite: false,
      });
      const handleSprite = new THREE.Sprite(handleMat);
      handleSprite.renderOrder = 340;
      this.group.add(handleSprite);

      // Dynamic pie-wedge sector showing swept angle while dragging this ring
      const wedgeMat = new THREE.MeshBasicMaterial({
        color: def.color,
        transparent: true,
        opacity: 0.22,
        side: THREE.DoubleSide,
        depthTest: false,
        depthWrite: false,
      });
      const wedge = new THREE.Mesh(new THREE.BufferGeometry(), wedgeMat);
      wedge.quaternion.copy(def.rotQuat);
      wedge.visible = false;
      wedge.renderOrder = 334;
      this.group.add(wedge);

      this._rings.push({
        ...def,
        mesh,
        mat,
        handleSprite,
        handleMat,
        handleTex,
        handlePosW: new THREE.Vector3(),
        wedge,
        wedgeMat,
        facing: 1.0,
        hittable: true,
      });
    }

    // Optional vertical Z-lift stem + circular ↕ grab handle (Assembly View)
    this._zLiftGroup = new THREE.Group();
    const liftMat = new THREE.MeshBasicMaterial({
      color: 0xfbbf24,
      transparent: true,
      opacity: 0.85,
      depthTest: false,
      depthWrite: false,
    });
    this._zLiftShaft = new THREE.Mesh(new THREE.CylinderGeometry(0.013, 0.013, 1.0, 10), liftMat);
    this._zLiftShaft.position.set(0, 1.17, 0);
    this._zLiftShaft.scale.set(1, 0.34, 1);
    this._zLiftShaft.renderOrder = 336;
    this._zLiftTex = makeHandleTexture('↕', '#fbbf24');
    this._zLiftSpriteMat = new THREE.SpriteMaterial({
      map: this._zLiftTex,
      transparent: true,
      opacity: 0.96,
      depthTest: false,
      depthWrite: false,
    });
    this._zLiftSprite = new THREE.Sprite(this._zLiftSpriteMat);
    this._zLiftSprite.position.set(0, 1.34, 0);
    this._zLiftSprite.renderOrder = 340;
    this._zLiftGroup.add(this._zLiftShaft, this._zLiftSprite);
    this._zLiftMat = liftMat;
    this._zLiftGroup.visible = false;
    this._zLiftBasePosW = new THREE.Vector3();
    this._zLiftTipPosW = new THREE.Vector3();
    this.group.add(this._zLiftGroup);

    this._raycaster = new THREE.Raycaster();
  }

  get visible() {
    return this.group.visible;
  }

  show({ centerWorld, partRadius = 20, showZLift = false } = {}) {
    if (centerWorld) this.centerWorld.copy(centerWorld);
    this.partRadius = Math.max(4, Number(partRadius) || 20);
    this.showZLift = Boolean(showZLift);
    this.activeAxis = null;
    this._zLiftGroup.visible = this.showZLift;
    this.clearWedge();
    this.group.visible = true;
  }

  setCenter(centerWorld, partRadius = null) {
    if (centerWorld) this.centerWorld.copy(centerWorld);
    if (partRadius != null) this.partRadius = Math.max(4, Number(partRadius) || this.partRadius);
  }

  hide() {
    this.group.visible = false;
    this.activeAxis = null;
    this.clearWedge();
  }

  clearWedge() {
    for (const r of this._rings) {
      r.wedge.visible = false;
    }
  }

  setActiveAxis(axisKey) {
    this.activeAxis = axisKey || null;
    if (!this.activeAxis) this.clearWedge();
  }

  updateWedge(axisKey, startRad, deltaRad) {
    for (const r of this._rings) {
      if (r.key !== axisKey || Math.abs(deltaRad) < 0.005) {
        r.wedge.visible = false;
        continue;
      }
      const segs = Math.max(6, Math.min(48, Math.ceil(Math.abs(deltaRad) / (Math.PI / 24))));
      const verts = new Float32Array((segs + 2) * 3);
      const idxs = [];
      verts[0] = 0; verts[1] = 0; verts[2] = 0;
      for (let i = 0; i <= segs; i++) {
        const a = startRad + (deltaRad * i) / segs;
        verts[(i + 1) * 3] = Math.cos(a) * 0.97;
        verts[(i + 1) * 3 + 1] = Math.sin(a) * 0.97;
        verts[(i + 1) * 3 + 2] = 0;
        if (i > 0) idxs.push(0, i, i + 1);
      }
      r.wedge.geometry.dispose();
      const geo = new THREE.BufferGeometry();
      geo.setAttribute('position', new THREE.BufferAttribute(verts, 3));
      geo.setIndex(idxs);
      r.wedge.geometry = geo;
      r.wedge.visible = true;
    }
  }

  update(camera, dom = null) {
    if (!this.group.visible || !camera) return;
    const camDist = Math.max(1, camera.position.distanceTo(this.centerWorld));
    const vSpan = 2 * Math.tan(THREE.MathUtils.degToRad(camera.fov * 0.5)) * camDist;
    const aspect = Number(camera.aspect) || 1;
    const hSpan = vSpan * aspect;

    // Safe viewport metrics (clears top HUD pill/status bar & bottom Rotate dock, works on portrait mobile!)
    const rect = dom ? dom.getBoundingClientRect() : null;
    const vw = rect?.width || 800;
    const vh = rect?.height || (800 / Math.max(0.25, aspect));
    const safeL = 28;
    const safeR = Math.max(safeL + 60, vw - 28);
    const safeT = 76;
    const safeB = Math.max(safeT + 80, vh - 144);
    const safeW = safeR - safeL;
    const safeH = safeB - safeT;
    const worldPerPx = vSpan / Math.max(1, vh);

    const projLocal = (ptW) => {
      const p = ptW.clone().project(camera);
      return {
        x: (p.x * 0.5 + 0.5) * vw,
        y: (-p.y * 0.5 + 0.5) * vh,
        inFront: p.z >= -1 && p.z <= 1,
      };
    };
    const distOutsideSafe = (pt) => {
      if (!pt.inFront) return 1e6;
      const dx = pt.x < safeL ? (safeL - pt.x) : (pt.x > safeR ? (pt.x - safeR) : 0);
      const dy = pt.y < safeT ? (safeT - pt.y) : (pt.y > safeB ? (pt.y - safeB) : 0);
      return Math.hypot(dx, dy);
    };

    // Fit rings + optional Z-lift stem cleanly inside the safe viewport on both portrait & landscape!
    const cScr = projLocal(this.centerWorld);
    const zFactor = this.showZLift ? 1.36 : 1.08;
    const maxPxByDim = Math.min(safeW * 0.38, (safeH * 0.44) / zFactor);
    let maxPxByPos = maxPxByDim;
    if (cScr.inFront) {
      const availY = Math.max(cScr.y - safeT, safeB - cScr.y);
      const availX = Math.max(cScr.x - safeL, safeR - cScr.x);
      if (availY > 40) maxPxByPos = Math.min(maxPxByPos, Math.max(58, availY / zFactor));
      if (availX > 40) maxPxByPos = Math.min(maxPxByPos, Math.max(58, availX * 0.92));
    }
    const rMin = Math.min(vSpan, hSpan) * 0.11;
    const rMax = Math.max(rMin, Math.min(maxPxByDim, maxPxByPos) * worldPerPx);
    this.radius = THREE.MathUtils.clamp(Math.max(this.partRadius * 1.02, rMin), rMin, rMax);

    this.group.position.copy(this.centerWorld);
    this.group.scale.setScalar(this.radius);

    // Constant screen-space handle knob size (~30px visual diameter regardless of zoom!)
    const handleScaleLocal = Math.max(0.18, Math.min(0.46, (worldPerPx * 30) / Math.max(1e-4, this.radius)));
    const camDir = camera.position.clone().sub(this.centerWorld).normalize();
    const placedHandlePts = [];

    // 1. Smart on-screen placement for Z-lift ↕ handle (shortens or flips below ring if top is clipped!)
    this._zLiftGroup.visible = this.showZLift;
    if (this.showZLift) {
      const candsT = [1.34, 1.18, 1.05, -1.34, -1.18, -1.05, 0.78, -0.78, 0.35, -0.35, 0.0];
      let bestT = 1.34;
      let bestOut = Infinity;
      let bestPt = null;
      const tmpW = new THREE.Vector3();
      for (let i = 0; i < candsT.length; i++) {
        const t = candsT[i];
        tmpW.copy(this.centerWorld).add(new THREE.Vector3(0, this.radius * t, 0));
        const sp = projLocal(tmpW);
        const out = distOutsideSafe(sp);
        if (out === 0) {
          bestT = t;
          bestOut = 0;
          bestPt = sp;
          break;
        }
        if (out < bestOut) {
          bestOut = out;
          bestT = t;
          bestPt = sp;
        }
      }
      const signT = bestT >= 0 ? 1 : -1;
      const absT = Math.abs(bestT);
      const baseT = absT >= 1.02 ? signT * 1.0 : 0.0;
      const stemLen = Math.max(0.05, Math.abs(bestT - baseT));
      this._zLiftSprite.position.set(0, bestT, 0);
      this._zLiftSprite.scale.setScalar(handleScaleLocal);
      this._zLiftShaft.visible = stemLen >= 0.08;
      this._zLiftShaft.position.set(0, (bestT + baseT) * 0.5, 0);
      this._zLiftShaft.scale.set(1, stemLen, 1);
      this._zLiftBasePosW.copy(this.centerWorld).add(new THREE.Vector3(0, this.radius * baseT, 0));
      this._zLiftTipPosW.copy(this.centerWorld).add(new THREE.Vector3(0, this.radius * bestT, 0));
      if (bestPt && bestOut < 40) placedHandlePts.push(bestPt);

      this._zLiftMat.opacity = this.activeAxis
        ? (this.activeAxis === 'z_lift' ? 1.0 : 0.12)
        : 0.85;
      this._zLiftSprite.visible = !this.activeAxis || this.activeAxis === 'z_lift';
    }

    // 2. Smart on-screen placement for each ring handle (X, Y, Z): slides along its own ring to stay on screen!
    const tmpDir = new THREE.Vector3();
    const tmpW = new THREE.Vector3();
    const uBasis = new THREE.Vector3();
    const vBasis = new THREE.Vector3();
    for (const r of this._rings) {
      const facing = Math.abs(camDir.dot(r.normalW));
      r.facing = facing;
      r.hittable = facing >= 0.18;

      // Preferred camera-facing quadrant direction on this ring
      const prefDir = r.handleDirA.clone();
      if (prefDir.dot(camDir) < 0) prefDir.negate();
      prefDir.addScaledVector(r.normalW, -prefDir.dot(r.normalW));
      if (prefDir.lengthSq() < 1e-6) {
        const ref = Math.abs(r.normalW.x) < 0.9 ? new THREE.Vector3(1, 0, 0) : new THREE.Vector3(0, 1, 0);
        prefDir.crossVectors(r.normalW, ref);
      }
      prefDir.normalize();
      uBasis.copy(prefDir);
      vBasis.crossVectors(r.normalW, uBasis).normalize();

      let bestDir = prefDir;
      let bestScore = Infinity;
      let bestScr = null;
      const SAMPLES = 24;
      for (let i = 0; i < SAMPLES; i++) {
        const ang = (i * Math.PI * 2) / SAMPLES;
        tmpDir.copy(uBasis).multiplyScalar(Math.cos(ang)).addScaledVector(vBasis, Math.sin(ang));
        tmpW.copy(this.centerWorld).addScaledVector(tmpDir, this.radius);
        const sp = projLocal(tmpW);
        const out = distOutsideSafe(sp);
        let overlapPen = 0;
        for (let k = 0; k < placedHandlePts.length; k++) {
          const d = Math.hypot(sp.x - placedHandlePts[k].x, sp.y - placedHandlePts[k].y);
          if (d < 42) overlapPen += (42 - d) * 3.5;
        }
        // Small preference for staying near prefDir & camera-facing side when multiple spots are on-screen
        const prefPen = (1 - tmpDir.dot(prefDir)) * 8.0 + (tmpDir.dot(camDir) < 0 ? 6.0 : 0);
        const score = out * 20.0 + overlapPen + prefPen;
        if (score < bestScore) {
          bestScore = score;
          bestDir = tmpDir.clone();
          bestScr = sp;
        }
      }

      r.handleSprite.position.copy(bestDir);
      r.handleSprite.scale.setScalar(handleScaleLocal);
      r.handlePosW.copy(this.centerWorld).addScaledVector(bestDir, this.radius);
      if (bestScr && r.hittable) placedHandlePts.push(bestScr);

      if (this.activeAxis) {
        const isMe = this.activeAxis === r.key;
        r.mat.opacity = isMe ? 0.96 : 0.10;
        r.handleSprite.visible = false;
      } else if (facing < 0.18) {
        r.mat.opacity = 0.12;
        r.handleSprite.visible = false;
      } else {
        const t = Math.min(1, (facing - 0.18) / 0.22);
        r.mat.opacity = 0.24 + t * 0.56;
        r.handleMat.opacity = 0.45 + t * 0.52;
        r.handleSprite.visible = true;
      }
    }
  }

  getRingDef(axisKey) {
    return this._rings.find((r) => r.key === axisKey) || null;
  }

  /**
   * Hit-test the circular handle badges first (generous thumb targets!), then the thin 3D rings.
   */
  hitTest(clientX, clientY, camera, dom, isTouch = false) {
    if (!this.group.visible || !camera || !dom) return null;
    this.update(camera, dom);
    const rect = dom.getBoundingClientRect();
    const ndc = new THREE.Vector2(
      ((clientX - rect.left) / Math.max(1, rect.width)) * 2 - 1,
      -(((clientY - rect.top) / Math.max(1, rect.height)) * 2 - 1),
    );
    this._raycaster.setFromCamera(ndc, camera);

    const proj = (ptW) => {
      const p = ptW.clone().project(camera);
      return {
        x: rect.left + (p.x * 0.5 + 0.5) * rect.width,
        y: rect.top + (-p.y * 0.5 + 0.5) * rect.height,
        z: p.z,
      };
    };

    const centerScreen = proj(this.centerWorld);
    const camDist = Math.max(1, camera.position.distanceTo(this.centerWorld));
    const vSpan = 2 * Math.tan(THREE.MathUtils.degToRad(camera.fov * 0.5)) * camDist;
    const worldPerPx = vSpan / Math.max(1, rect.height);
    const ringRpx = this.radius / Math.max(1e-5, worldPerPx);

    // 1. Check Z-lift ↕ handle badge & dynamic stem (Assembly View)
    if (this.showZLift) {
      const pTip = proj(this._zLiftTipPosW);
      if (Math.hypot(clientX - pTip.x, clientY - pTip.y) <= (isTouch ? 30 : 20)) {
        return { axis: 'z_lift', centerScreen, ringRpx };
      }
      const p0 = proj(this._zLiftBasePosW);
      const vx = pTip.x - p0.x, vy = pTip.y - p0.y;
      const len2 = vx * vx + vy * vy;
      const t = len2 > 1e-4 ? THREE.MathUtils.clamp(((clientX - p0.x) * vx + (clientY - p0.y) * vy) / len2, 0, 1) : 0;
      if (Math.hypot(clientX - (p0.x + t * vx), clientY - (p0.y + t * vy)) <= (isTouch ? 22 : 14)) {
        return { axis: 'z_lift', centerScreen, ringRpx };
      }
    }

    // 2. Check the 3 circular axis handle knobs (X, Y, Z) first — crispest thumb target!
    const handleHitPx = isTouch ? 30 : 20;
    let bestHandle = null;
    for (const r of this._rings) {
      if (!r.hittable || !r.handleSprite.visible) continue;
      const hp = proj(r.handlePosW);
      const d = Math.hypot(clientX - hp.x, clientY - hp.y);
      if (d <= handleHitPx && (!bestHandle || d < bestHandle.d)) {
        const loc = r.handlePosW.clone().sub(this.centerWorld).applyQuaternion(r.rotQuat.clone().invert());
        bestHandle = {
          axis: r.key,
          ringDef: r,
          startAngleInRing: Math.atan2(loc.y, loc.x),
          centerScreen,
          ringRpx,
          d,
        };
      }
    }
    if (bestHandle) return bestHandle;

    // 3. Fallback: grabbing directly anywhere along one of the 3 thin 3D rings
    const hitBandPx = isTouch ? 22 : 14;
    const plane = new THREE.Plane();
    const hitPt = new THREE.Vector3();
    let best = null;

    for (const r of this._rings) {
      if (!r.hittable) continue;
      plane.setFromNormalAndCoplanarPoint(r.normalW, this.centerWorld);
      if (!this._raycaster.ray.intersectPlane(plane, hitPt)) continue;
      const radialDist = hitPt.distanceTo(this.centerWorld);
      const radialErrPx = Math.abs(radialDist - this.radius) / Math.max(1e-5, worldPerPx);
      if (radialErrPx > hitBandPx) continue;
      const rayDist = hitPt.distanceTo(camera.position);
      const score = radialErrPx + (rayDist - camDist) * 0.08;
      if (!best || score < best.score) {
        const loc = hitPt.clone().sub(this.centerWorld).applyQuaternion(r.rotQuat.clone().invert());
        const startAngleInRing = Math.atan2(loc.y, loc.x);
        best = { axis: r.key, ringDef: r, startAngleInRing, centerScreen, ringRpx, score };
      }
    }
    return best;
  }

  dispose() {
    for (const r of this._rings) {
      r.mesh.geometry?.dispose();
      r.mat?.dispose();
      r.handleTex?.dispose();
      r.handleMat?.dispose();
      r.wedge.geometry?.dispose();
      r.wedgeMat?.dispose();
    }
    this._zLiftTex?.dispose();
    this._zLiftSpriteMat?.dispose();
    this._zLiftMat?.dispose();
  }
}
