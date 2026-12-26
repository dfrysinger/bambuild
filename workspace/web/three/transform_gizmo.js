// World/Plate-Pinned 3-Axis 3D Rotate + optional Z-Lift Gizmo for Assembly & Print Model Views.
// Mobile-first direct manipulation:
//   - 3 color-coded rings pinned to plate axes: Red (X pitch), Green (Y roll), Blue (Z yaw)
//   - Edge-on auto-fading so rings viewed edge-on never clutter or steal touches
//   - Live pie-wedge arc preview + radial precision snap (45° -> 15° -> 1°)
//   - Optional vertical Z-lift arrow handle (Assembly View)

import * as THREE from 'three';

const AXIS_DEFS = [
  {
    key: 'x',
    label: 'X',
    color: 0xf87171,
    normalW: new THREE.Vector3(1, 0, 0),
    cadAxis: new THREE.Vector3(1, 0, 0),
    rotQuat: new THREE.Quaternion().setFromUnitVectors(new THREE.Vector3(0, 0, 1), new THREE.Vector3(1, 0, 0)),
  },
  {
    key: 'y',
    label: 'Y',
    color: 0x4ade80,
    normalW: new THREE.Vector3(0, 0, -1), // Three.js -Z == CAD +Y
    cadAxis: new THREE.Vector3(0, 1, 0),
    rotQuat: new THREE.Quaternion().setFromUnitVectors(new THREE.Vector3(0, 0, 1), new THREE.Vector3(0, 0, -1)),
  },
  {
    key: 'z',
    label: 'Z',
    color: 0x38bdf8,
    normalW: new THREE.Vector3(0, 1, 0), // Three.js +Y == CAD +Z
    cadAxis: new THREE.Vector3(0, 0, 1),
    rotQuat: new THREE.Quaternion().setFromUnitVectors(new THREE.Vector3(0, 0, 1), new THREE.Vector3(0, 1, 0)),
  },
];

export class TransformGizmo {
  constructor() {
    this.group = new THREE.Group();
    this.group.visible = false;
    this.group.renderOrder = 335;

    this.centerWorld = new THREE.Vector3();
    this.partRadius = 20;
    this.radius = 24;
    this.showZLift = false;
    this.activeAxis = null; // 'x' | 'y' | 'z' | 'z_lift' | null
    this._rings = [];

    const torusGeo = new THREE.TorusGeometry(1.0, 0.028, 12, 72);
    for (const def of AXIS_DEFS) {
      const mat = new THREE.MeshBasicMaterial({
        color: def.color,
        transparent: true,
        opacity: 0.85,
        depthTest: false,
        depthWrite: false,
      });
      const mesh = new THREE.Mesh(torusGeo, mat);
      mesh.quaternion.copy(def.rotQuat);
      mesh.renderOrder = 336;
      this.group.add(mesh);

      // Dynamic pie-wedge sector showing swept angle while dragging this ring
      const wedgeMat = new THREE.MeshBasicMaterial({
        color: def.color,
        transparent: true,
        opacity: 0.24,
        side: THREE.DoubleSide,
        depthTest: false,
        depthWrite: false,
      });
      const wedge = new THREE.Mesh(new THREE.BufferGeometry(), wedgeMat);
      wedge.quaternion.copy(def.rotQuat);
      wedge.visible = false;
      wedge.renderOrder = 334;
      this.group.add(wedge);

      this._rings.push({ ...def, mesh, mat, wedge, wedgeMat, facing: 1.0, hittable: true });
    }

    // Optional vertical Z-lift arrow (Assembly View)
    this._zLiftGroup = new THREE.Group();
    const liftMat = new THREE.MeshBasicMaterial({
      color: 0xfbbf24,
      transparent: true,
      opacity: 0.92,
      depthTest: false,
      depthWrite: false,
    });
    const shaft = new THREE.Mesh(new THREE.CylinderGeometry(0.032, 0.032, 0.30, 12), liftMat);
    shaft.position.set(0, 1.17, 0);
    shaft.renderOrder = 337;
    const tip = new THREE.Mesh(new THREE.ConeGeometry(0.095, 0.22, 16), liftMat);
    tip.position.set(0, 1.41, 0);
    tip.renderOrder = 337;
    this._zLiftGroup.add(shaft, tip);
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
        verts[(i + 1) * 3] = Math.cos(a) * 0.96;
        verts[(i + 1) * 3 + 1] = Math.sin(a) * 0.96;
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
    const rMin = vSpan * 0.135;
    const rMax = vSpan * 0.27;
    this.radius = THREE.MathUtils.clamp(Math.max(this.partRadius * 1.15, rMin), rMin, rMax);

    this.group.position.copy(this.centerWorld);
    this.group.scale.setScalar(this.radius);

    const camDir = camera.position.clone().sub(this.centerWorld).normalize();
    for (const r of this._rings) {
      const facing = Math.abs(camDir.dot(r.normalW));
      r.facing = facing;
      r.hittable = facing >= 0.18;
      if (this.activeAxis) {
        r.mat.opacity = this.activeAxis === r.key ? 1.0 : 0.13;
      } else if (facing < 0.18) {
        r.mat.opacity = 0.14;
      } else {
        const t = Math.min(1, (facing - 0.18) / 0.22);
        r.mat.opacity = 0.26 + t * 0.62;
      }
    }
    this._zLiftGroup.visible = this.showZLift;
    if (this.showZLift) {
      this._zLiftMat.opacity = this.activeAxis
        ? (this.activeAxis === 'z_lift' ? 1.0 : 0.15)
        : 0.92;
    }
  }

  getRingDef(axisKey) {
    return this._rings.find((r) => r.key === axisKey) || null;
  }

  /**
   * Hit-test the 3 rings and optional Z-lift arrow in screen/world space.
   * Returns { axis: 'x'|'y'|'z'|'z_lift', ringDef?, startAngleInRing?, centerScreen, ringRpx } or null.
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

    // 1. Check Z-lift vertical arrow handle first (top of gizmo in Assembly View)
    if (this.showZLift) {
      const p0 = proj(this.centerWorld.clone().add(new THREE.Vector3(0, this.radius * 1.02, 0)));
      const p1 = proj(this.centerWorld.clone().add(new THREE.Vector3(0, this.radius * 1.52, 0)));
      const vx = p1.x - p0.x, vy = p1.y - p0.y;
      const len2 = vx * vx + vy * vy;
      const t = len2 > 1e-4 ? THREE.MathUtils.clamp(((clientX - p0.x) * vx + (clientY - p0.y) * vy) / len2, 0, 1) : 0;
      const distPx = Math.hypot(clientX - (p0.x + t * vx), clientY - (p0.y + t * vy));
      if (distPx <= (isTouch ? 28 : 18)) {
        return { axis: 'z_lift', centerScreen, ringRpx };
      }
    }

    // 2. Check the 3 world-pinned rotation rings
    const hitBandPx = isTouch ? 26 : 16;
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
      // Prefer closest radial match, breaking ties by front-most side of sphere
      const score = radialErrPx + (rayDist - camDist) * 0.08;
      if (!best || score < best.score) {
        // Angle of hit point inside ring's local XY plane (for pie-wedge start angle)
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
      r.wedge.geometry?.dispose();
      r.wedgeMat?.dispose();
    }
    this._zLiftMat?.dispose();
  }
}
