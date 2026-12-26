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
    const shaft = new THREE.Mesh(new THREE.CylinderGeometry(0.013, 0.013, 0.34, 10), liftMat);
    shaft.position.set(0, 1.17, 0);
    shaft.renderOrder = 336;
    this._zLiftTex = makeHandleTexture('↕', '#fbbf24');
    this._zLiftSpriteMat = new THREE.SpriteMaterial({
      map: this._zLiftTex,
      transparent: true,
      opacity: 0.96,
      depthTest: false,
      depthWrite: false,
    });
    this._zLiftSprite = new THREE.Sprite(this._zLiftSpriteMat);
    this._zLiftSprite.position.set(0, 1.40, 0);
    this._zLiftSprite.renderOrder = 340;
    this._zLiftGroup.add(shaft, this._zLiftSprite);
    this._zLiftMat = liftMat;
    this._zLiftGroup.visible = false;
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

  update(camera) {
    if (!this.group.visible || !camera) return;
    const camDist = Math.max(1, camera.position.distanceTo(this.centerWorld));
    const vSpan = 2 * Math.tan(THREE.MathUtils.degToRad(camera.fov * 0.5)) * camDist;
    // Tighter, sleeker ring radius that frames the part without overwhelming mobile screens
    const rMin = vSpan * 0.105;
    const rMax = vSpan * 0.195;
    this.radius = THREE.MathUtils.clamp(Math.max(this.partRadius * 1.06, rMin), rMin, rMax);

    this.group.position.copy(this.centerWorld);
    this.group.scale.setScalar(this.radius);

    // Constant screen-space handle knob size (~30px visual diameter regardless of zoom!)
    const handleScaleLocal = Math.max(0.18, Math.min(0.42, (vSpan * 0.044) / Math.max(1e-4, this.radius)));
    const camDir = camera.position.clone().sub(this.centerWorld).normalize();

    for (const r of this._rings) {
      const facing = Math.abs(camDir.dot(r.normalW));
      r.facing = facing;
      r.hittable = facing >= 0.18;

      // Place each handle on the camera-facing side of its ring along its separated quadrant direction
      const dir = r.handleDirA.clone();
      if (dir.dot(camDir) < 0) dir.negate();
      // Keep strictly on the unit ring perpendicular to normalW
      dir.addScaledVector(r.normalW, -dir.dot(r.normalW)).normalize();
      r.handleSprite.position.copy(dir);
      r.handleSprite.scale.setScalar(handleScaleLocal);
      r.handlePosW.copy(this.centerWorld).addScaledVector(dir, this.radius);

      if (this.activeAxis) {
        const isMe = this.activeAxis === r.key;
        r.mat.opacity = isMe ? 0.96 : 0.10;
        // Hide handle badges while actively dragging so the concentric snap rings stay crisp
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

    this._zLiftGroup.visible = this.showZLift;
    if (this.showZLift) {
      this._zLiftSprite.scale.setScalar(handleScaleLocal);
      this._zLiftMat.opacity = this.activeAxis
        ? (this.activeAxis === 'z_lift' ? 1.0 : 0.12)
        : 0.85;
      this._zLiftSprite.visible = !this.activeAxis || this.activeAxis === 'z_lift';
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
    this.update(camera);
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

    // 1. Check Z-lift ↕ handle badge & stem (Assembly View)
    if (this.showZLift) {
      const tipW = this.centerWorld.clone().add(new THREE.Vector3(0, this.radius * 1.40, 0));
      const pTip = proj(tipW);
      if (Math.hypot(clientX - pTip.x, clientY - pTip.y) <= (isTouch ? 30 : 20)) {
        return { axis: 'z_lift', centerScreen, ringRpx };
      }
      const p0 = proj(this.centerWorld.clone().add(new THREE.Vector3(0, this.radius * 1.02, 0)));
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
