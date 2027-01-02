#!/usr/bin/env node
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { registerHooks } from 'node:module';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import {
  acceptRevision,
  createModeCoordinator,
  escHtml,
  expandRigidObjectIds,
  expandAssemblySelectionIds,
  hashBufPose,
  translateCameraTargetRigid,
  safeCssColor,
  safeClassToken,
  fmtDuration,
  fmtBytes,
  fmtRelTime,
} from '../workspace/web/shared/utils.js';
import {
  cadToWorld,
  worldToCad,
  cadQuatToThree,
  radialSnapStepDeg,
  snapAngleDeg,
} from '../workspace/web/shared/cad_coords.js';
import {
  computeSettingsProjectSig,
  createSerializedWriteQueue,
  createSettingsUI,
} from '../workspace/web/settings_ui.js';
import {
  renderFieldControlHtml,
  updateSlotArrayValue,
} from '../workspace/web/settings_widgets.js';
import {
  recordRenderFrame,
  getRenderTelemetrySnapshot,
  resetRenderTelemetry,
} from '../workspace/web/telemetry.js';
import {
  computeLayerMitersFromCoords,
  computeScarfProgressU8,
  computeStepAnimDurationMs,
  HOLD_STEP_INITIAL_DELAY_MS,
  HOLD_STEP_INTERVAL_MS,
  computeHoldStepWaitMs,
  computeNozzlePanDurationMs,
  samplePolylineProgress,
  evalRoundMiterLocal,
  evalTopCapFlags,
  FEAT_TOP_TIER_MAX,
  FEAT_TOP_BIAS_STEP,
  buildFeatPriorityLut,
  buildFeatAlphaLut,
  buildFeatHyBiasLut,
  computeIroningPassWidths,
  resolveIroningBeadWidth,
  buildActiveLayerNozzlePaths,
  makeBeadGeometry,
  makeLeanBeadGeometry,
  _MITER_OPEN_FLAT_I8,
  _MITER_OPEN_I8,
  _MITER_I8_MAX,
  _MITER_MAX,
  heatRgb,
  pointToSegDistSq2D,
} from '../workspace/web/three/bead_geometry.js';
import {
  createGcodeInspector,
  tokenizeGcodeLine,
  explainGcodeToken,
  buildGcodeChapters,
  summarizeMoveChapter,
} from '../workspace/web/gcode_inspector.js';
import {
  getMeshTopology,
  tryExtractThinBedTab,
  pickSubRegionAtTri,
  buildUniqueWireEdges,
  analyzeMeshHealth,
  getMeshSnapFeatures,
  MESH_HEALTH_CLASS,
} from '../workspace/web/three/mesh_subparts.js';
import { sanitizeRichHtml } from '../workspace/web/project_details.js';
import {
  canAncestorConsumeScroll,
  installTouchScrollGuard,
} from '../workspace/web/ui_motion.js';
import {
  BUSY_STATES,
  amsUnitLabel,
  amsUnitsForGroup,
  batchSlotEligibility,
  formatTempRibbonParts,
  formatTempTileSummary,
  isPrinterBusyState,
  partitionSelectedBatchSlots,
  printerAssetForModel,
  printerStatusMeta,
  selectDashboardTileSensors,
  checkScaleZLimit,
} from '../workspace/web/shared/printer_ui_helpers.js';
import { bindHoldRepeat } from '../workspace/web/scrubbers.js';

// 1. shared/utils.js — escaping & sanitization
{
  assert.equal(
    escHtml(`<script>alert("x" & 'y')</script>`),
    '&lt;script&gt;alert(&quot;x&quot; &amp; &#39;y&#39;)&lt;/script&gt;',
  );
  assert.equal(escHtml(null), '');
  assert.equal(escHtml(undefined), '');

  assert.equal(safeCssColor('#3da5ff'), '#3da5ff');
  assert.equal(safeCssColor('#abc'), '#abc');
  assert.equal(safeCssColor('#112233aa'), '#112233aa');
  assert.equal(
    safeCssColor('linear-gradient(135deg, #888, #3da5ff)'),
    'linear-gradient(135deg, #888, #3da5ff)',
  );
  assert.equal(safeCssColor('red; background:url(javascript:alert(1))'), '#888888');
  assert.equal(safeCssColor('expression(alert(1))', '#000000'), '#000000');
  assert.equal(safeCssColor('url(https://evil.test/x.png)'), '#888888');

  assert.equal(safeClassToken('error active_1-2'), 'erroractive_1-2');
  assert.equal(safeClassToken('bad" onclick="x()'), 'badonclickx');
}

// 2. shared/utils.js — duration, byte, and relative time formatters
{
  assert.equal(fmtDuration(0), '0s');
  assert.equal(fmtDuration(45), '45s');
  assert.equal(fmtDuration(150), '2m 30s');
  assert.equal(fmtDuration(900), '15m');
  assert.equal(fmtDuration(3600), '1h');
  assert.equal(fmtDuration(5400), '1h 30m');
  assert.equal(fmtDuration(null, { empty: '—' }), '—');
  assert.equal(fmtDuration(20, { empty: '—', minMinutes: true }), '1m');

  assert.equal(fmtBytes(0), '0 B');
  assert.equal(fmtBytes(0, { emptyZero: true }), '');
  assert.equal(fmtBytes(512), '512 B');
  assert.equal(fmtBytes(2048), '2 KB');
  assert.equal(fmtBytes(1536, { decimalKb: true }), '1.5 KB');
  assert.equal(fmtBytes(3 * 1024 * 1024), '3.0 MB');

  const nowMs = 1_700_000_000_000;
  const nowSec = nowMs / 1000;
  assert.equal(fmtRelTime(0, nowMs), '');
  assert.equal(fmtRelTime(nowSec - 15, nowMs), 'just now');
  assert.equal(fmtRelTime(nowSec - 300, nowMs), '5m ago');
  assert.equal(fmtRelTime(nowSec - 7200, nowMs), '2h ago');
  assert.equal(fmtRelTime(nowSec - 3 * 86400, nowMs), '3d ago');
}

// 2b. shared/utils.js — acceptRevision monotonic fencing & server-restart reset
{
  const tracker = { bootId: null, rev: -1 };
  // Monotonic accept
  assert.equal(acceptRevision(tracker, 'boot-a', 0), true);
  assert.deepEqual(tracker, { bootId: 'boot-a', rev: 0 });
  assert.equal(acceptRevision(tracker, 'boot-a', 1), true);
  assert.equal(acceptRevision(tracker, 'boot-a', 5), true);
  assert.deepEqual(tracker, { bootId: 'boot-a', rev: 5 });

  // Stale out-of-order drop
  assert.equal(acceptRevision(tracker, 'boot-a', 3), false);
  assert.equal(acceptRevision(tracker, 'boot-a', 0), false);
  assert.deepEqual(tracker, { bootId: 'boot-a', rev: 5 });

  // Same-rev accept (allows forceReload / duplicate SSE+HTTP at latest rev)
  assert.equal(acceptRevision(tracker, 'boot-a', 5), true);
  assert.deepEqual(tracker, { bootId: 'boot-a', rev: 5 });

  // Server restart (different bootId) resets tracker cleanly even if rev starts back at 0
  assert.equal(acceptRevision(tracker, 'boot-b', 0), true);
  assert.deepEqual(tracker, { bootId: 'boot-b', rev: 0 });
  assert.equal(tracker.retiredBoots instanceof Set, true);
  assert.equal(tracker.retiredBoots.has('boot-a'), true);
  assert.equal(acceptRevision(tracker, 'boot-b', 2), true);
  assert.equal(acceptRevision(tracker, 'boot-b', 1), false);
  assert.deepEqual(tracker, { bootId: 'boot-b', rev: 2 });

  // Late HTTP response from retired boot-a MUST be rejected even with a higher rev
  assert.equal(acceptRevision(tracker, 'boot-a', 99), false);
  assert.equal(acceptRevision(tracker, 'boot-a', 0), false);
  assert.deepEqual(tracker, { bootId: 'boot-b', rev: 2 });

  // Second restart to boot-c retires boot-b too; both boot-a and boot-b stay rejected
  assert.equal(acceptRevision(tracker, 'boot-c', 0), true);
  assert.equal(acceptRevision(tracker, 'boot-a', 100), false);
  assert.equal(acceptRevision(tracker, 'boot-b', 100), false);
  assert.deepEqual(tracker, { bootId: 'boot-c', rev: 0 });

  // Backwards-safe when nextRev is missing or non-finite
  assert.equal(acceptRevision(tracker, 'boot-c', undefined), true);
  assert.equal(acceptRevision(tracker, 'boot-c', null), true);
  assert.equal(acceptRevision(tracker, 'boot-c', Number.NaN), true);
  assert.equal(acceptRevision(tracker, 'boot-c', '1'), true);
  assert.deepEqual(tracker, { bootId: 'boot-c', rev: 0 });
}

// 2c. shared/utils.js — expandRigidObjectIds SSOT rigid object_id expansion
{
  const parts = [
    { id: 'base_1', object_id: '5' },
    { id: 'base_stripe', object_id: '5' },
    { id: 'base_ring', object_id: 5 },
    { id: 'lid_1', object_id: '9' },
    { id: 'loose_null', object_id: null },
    { id: 'loose_undef', object_id: undefined },
    { id: 'loose_empty', object_id: '' },
  ];

  // Multi-subpart object expands to all siblings sharing object_id (deduped, handles numeric/string)
  assert.deepEqual(expandRigidObjectIds(['base_stripe'], parts), ['base_stripe', 'base_1', 'base_ring']);
  assert.deepEqual(expandRigidObjectIds(['base_1', 'base_1', 'base_ring'], parts), ['base_1', 'base_ring', 'base_stripe']);

  // Standalone single-part object preserves itself without pulling unrelated objects
  assert.deepEqual(expandRigidObjectIds(['lid_1'], parts), ['lid_1']);

  // Multi-object selection expands each selected object_id cleanly
  assert.deepEqual(expandRigidObjectIds(['base_1', 'lid_1'], parts), ['base_1', 'lid_1', 'base_stripe', 'base_ring']);

  // null / undefined / empty object_id parts never get grouped together
  assert.deepEqual(expandRigidObjectIds(['loose_null'], parts), ['loose_null']);
  assert.deepEqual(expandRigidObjectIds(['loose_undef'], parts), ['loose_undef']);
  assert.deepEqual(expandRigidObjectIds(['loose_empty'], parts), ['loose_empty']);

  // Map<partId, { meta: { id, object_id } }> (exact shape of AssemblyView.partMeshes)
  const partMeshesMap = new Map(parts.map((p) => [p.id, { meta: p }]));
  assert.deepEqual(expandRigidObjectIds(['base_ring'], partMeshesMap), ['base_ring', 'base_1', 'base_stripe']);
  assert.deepEqual(expandRigidObjectIds(['loose_null'], partMeshesMap), ['loose_null']);

  // Empty / null safety
  assert.deepEqual(expandRigidObjectIds([], parts), []);
  assert.deepEqual(expandRigidObjectIds(null, parts), []);
  assert.deepEqual(expandRigidObjectIds(['only_id'], null), ['only_id']);
}

// 2d. shared/utils.js — translateCameraTargetRigid preserves exact Euclidean zoom distance
{
  const dist3 = (a, b) => Math.hypot(a.x - b.x, a.y - b.y, a.z - b.z);
  const cases = [
    [{ x: 100, y: 80, z: 120 }, { x: 0, y: 0, z: 0 }, { x: 42.5, y: 12.25, z: -31.75 }],
    [{ x: -45.2, y: 190.4, z: 62.8 }, { x: 15.1, y: 4.3, z: -22.9 }, { x: -120.7, y: 65.0, z: 98.4 }],
    [{ x: 12.345, y: 0.5, z: -8.765 }, { x: 12.345, y: 0.5, z: -18.765 }, { x: 256.0, y: 128.0, z: 256.0 }],
    [{ x: 50, y: 50, z: 50 }, { x: 10, y: 20, z: 30 }, { x: 10, y: 20, z: 30 }], // zero translation
  ];
  for (const [camPos, target, nextTarget] of cases) {
    const beforeDist = dist3(camPos, target);
    const res = translateCameraTargetRigid(camPos, target, nextTarget);
    const afterDist = dist3(res.pos, res.target);
    assert(Math.abs(afterDist - beforeDist) < 1e-9, `Distance drifted: ${beforeDist} -> ${afterDist}`);
    assert.deepEqual(res.target, nextTarget);
    assert(Math.abs((res.pos.x - res.target.x) - (camPos.x - target.x)) < 1e-9);
    assert(Math.abs((res.pos.y - res.target.y) - (camPos.y - target.y)) < 1e-9);
    assert(Math.abs((res.pos.z - res.target.z) - (camPos.z - target.z)) < 1e-9);
  }

  // Repeated chained translations (100 nozzle steps) must exhibit zero cumulative zoom drift
  let curPos = { x: 85.5, y: 64.25, z: 112.75 };
  let curTgt = { x: 10.0, y: 2.4, z: -15.0 };
  const initialDist = dist3(curPos, curTgt);
  for (let step = 1; step <= 100; step++) {
    const nxt = {
      x: Math.sin(step * 0.37) * 90,
      y: 2.4 + step * 0.2,
      z: Math.cos(step * 0.29) * 90,
    };
    const r = translateCameraTargetRigid(curPos, curTgt, nxt);
    curPos = r.pos;
    curTgt = r.target;
  }
  assert(Math.abs(dist3(curPos, curTgt) - initialDist) < 1e-9, 'Chained rigid reframes drifted zoom distance');
}

// 2e. telemetry.js — real wall-clock rAF deltas (p50, p95, max, jankFrames > 33.4ms) & renderer.info capture
{
  resetRenderTelemetry();
  // Even when synchronous JS submit time is tiny (2ms), real 42ms / 58ms rAF stalls must be captured as jank!
  const samples = [16.5, 16.7, 16.6, 16.8, 17.0, 16.7, 16.9, 33.4, 33.5, 44.2, 58.6];
  for (let i = 0; i < samples.length; i++) {
    recordRenderFrame(2.1, samples[i], {
      rendererInfo: {
        render: { calls: 14 + i, triangles: 120000 + i * 100 },
        memory: { geometries: 9, textures: 3 },
      },
    });
  }
  const snap = getRenderTelemetrySnapshot();
  assert.equal(snap.frames, samples.length);
  assert.equal(snap.rafSamples, samples.length);
  assert.equal(snap.jankFrames, 3, 'Only deltas strictly > 33.4ms (33.5, 44.2, 58.6) count as jank');
  assert.equal(snap.p50Ms, 16.9);
  assert.equal(snap.p95Ms, 58.6);
  assert.equal(snap.maxMs, 58.6);
  assert.equal(snap.lastRenderMs, 2.1);
  assert.deepEqual(snap.render, { calls: 24, triangles: 121000 });
  assert.deepEqual(snap.memory, { geometries: 9, textures: 3 });
  resetRenderTelemetry();
}

// 3. three/bead_geometry.js — pure miter math (open corner, closed loop, Z-seam snap, hairpin guard)
{
  // 3a. Open 90-degree L-corner: (0,0)->(10,0) then (10,0)->(10,10)
  const x0 = new Float32Array([0, 10]);
  const z0 = new Float32Array([0, 0]);
  const x1 = new Float32Array([10, 10]);
  const z1 = new Float32Array([0, 10]);
  const y = new Float32Array([0.2, 0.2]);
  const out = new Int8Array(4);
  const mStart = new Uint8Array(2);
  const mEnd = new Uint8Array(2);
  computeLayerMitersFromCoords(x0, z0, x1, z1, y, 2, out, mStart, mEnd);

  assert.equal(out[0], _MITER_OPEN_I8, 'Open start of polyline must remain open-capped');
  assert.equal(out[3], _MITER_OPEN_I8, 'Open end of polyline must remain open-capped');
  const expectedHalfAngle90 = Math.round(((Math.PI * 0.25) / _MITER_MAX) * _MITER_I8_MAX); // 45 deg half-angle -> exact 62
  assert.equal(out[1], -expectedHalfAngle90, 'End half-angle of seg 0 at 90° left turn should be -62');
  assert.equal(out[2], expectedHalfAngle90, 'Start half-angle of seg 1 at 90° left turn should be +62');
  assert.deepEqual([...mStart], [0, 1]);
  assert.deepEqual([...mEnd], [1, 0]);

  // 3b-1. Closed 10x10 square loop with tiny 0.01mm G-code/quantization rounding:
  // all 4 corners must miter & round cleanly with ZERO coordinate movement (read-only guarantee!)
  {
    const sqX0 = new Float32Array([0, 10, 10, 0]);
    const sqZ0 = new Float32Array([0, 0, 10, 10]);
    const sqX1 = new Float32Array([10, 10, 0, 0]);
    const sqZ1 = new Float32Array([0, 10, 10, 0.01]);
    const origX0 = new Float32Array(sqX0), origZ0 = new Float32Array(sqZ0);
    const origX1 = new Float32Array(sqX1), origZ1 = new Float32Array(sqZ1);
    const sqY = new Float32Array([0.2, 0.2, 0.2, 0.2]);
    const sqOut = new Int8Array(8);
    const sqMS = new Uint8Array(4);
    const sqME = new Uint8Array(4);
    computeLayerMitersFromCoords(sqX0, sqZ0, sqX1, sqZ1, sqY, 4, sqOut, sqMS, sqME);

    assert.deepEqual([...sqMS], [1, 1, 1, 1], 'Every segment start in closed square must miter');
    assert.deepEqual([...sqME], [1, 1, 1, 1], 'Every segment end in closed square must miter');
    for (let i = 0; i < 8; i++) {
      assert.notEqual(sqOut[i], _MITER_OPEN_I8, `Closed square corner ${i} must be mitered, not open`);
    }
    assert.deepEqual([...sqX0], [...origX0], 'Mitering must NEVER mutate x0 coordinates');
    assert.deepEqual([...sqZ0], [...origZ0], 'Mitering must NEVER mutate z0 coordinates');
    assert.deepEqual([...sqX1], [...origX1], 'Mitering must NEVER mutate x1 coordinates');
    assert.deepEqual([...sqZ1], [...origZ1], 'Mitering must NEVER mutate z1 coordinates');
  }

  // 3b-2. Closed 10x10 square loop with a real 0.08mm Z-seam coast gap:
  // continuous corners still miter & round, real Z-seam gap stays honestly solid-capped (never hollow or moved!)
  {
    const sqX0 = new Float32Array([0, 10, 10, 0]);
    const sqZ0 = new Float32Array([0, 0, 10, 10]);
    const sqX1 = new Float32Array([10, 10, 0, 0]);
    const sqZ1 = new Float32Array([0, 10, 10, 0.08]); // real 0.08mm Z-seam gap (> 0.025mm touch tol)
    const origZ0 = new Float32Array(sqZ0), origZ1 = new Float32Array(sqZ1);
    const sqY = new Float32Array([0.2, 0.2, 0.2, 0.2]);
    const sqOut = new Int8Array(8);
    const sqMS = new Uint8Array(4);
    const sqME = new Uint8Array(4);
    computeLayerMitersFromCoords(sqX0, sqZ0, sqX1, sqZ1, sqY, 4, sqOut, sqMS, sqME);

    assert.deepEqual([...sqMS], [0, 1, 1, 1], 'Real Z-seam start must stay open-capped; continuous corners miter');
    assert.deepEqual([...sqME], [1, 1, 1, 0], 'Real Z-seam end must stay open-capped; continuous corners miter');
    assert.equal(sqOut[0], _MITER_OPEN_I8, 'Real Z-seam start must stay solid closed-cap (never hollow)');
    assert.equal(sqOut[7], _MITER_OPEN_I8, 'Real Z-seam end must stay solid closed-cap (never hollow)');
    assert.deepEqual([...sqZ0], [...origZ0], 'Real Z-seam start coordinate must NEVER be moved');
    assert.deepEqual([...sqZ1], [...origZ1], 'Real Z-seam end coordinate must NEVER be moved');
  }

  // 3c. Extreme 180-degree hairpin reversal must stay open-capped (no spike)
  const hpX0 = new Float32Array([0, 10]);
  const hpZ0 = new Float32Array([0, 0]);
  const hpX1 = new Float32Array([10, 0]);
  const hpZ1 = new Float32Array([0, 0]);
  const hpOut = new Int8Array(4);
  computeLayerMitersFromCoords(hpX0, hpZ0, hpX1, hpZ1, null, 2, hpOut);
  assert.equal(hpOut[1], _MITER_OPEN_I8, '180° hairpin end must stay open-capped');
  assert.equal(hpOut[2], _MITER_OPEN_I8, '180° hairpin start must stay open-capped');

  // 3c-1. Cross-feature isolation: a Top surface bead ending 0.106mm from a Gap infill segment
  // must NEVER weld or pull endpoints sideways (regression for Layer 35 top-surface cracks).
  {
    const cfX0 = new Float32Array([0, 10.0]);
    const cfZ0 = new Float32Array([0, 0.106]);
    const cfX1 = new Float32Array([10, 10.0]);
    const cfZ1 = new Float32Array([0, 2.0]);
    const cfY = new Float32Array([6.9, 6.9]);
    const cfFeat = new Uint8Array([3, 5]); // Top surface (3) vs Gap infill (5)
    const cfOut = new Int8Array(4);
    computeLayerMitersFromCoords(cfX0, cfZ0, cfX1, cfZ1, cfY, 2, cfOut, null, null, cfFeat);
    assert.equal(cfX1[0], 10, 'Top surface x1 must not be pulled toward Gap infill');
    assert.equal(cfZ1[0], 0, 'Top surface z1 must not be pulled sideways toward Gap infill');
    assert.equal(cfZ0[1], Math.fround(0.106), 'Gap infill z0 must not be pulled toward Top surface');
    assert.equal(cfOut[1], _MITER_OPEN_I8, 'Top surface end must remain open-capped across feature boundary');
    assert.equal(cfOut[2], _MITER_OPEN_I8, 'Gap infill start must remain open-capped across feature boundary');
  }

  // 3c-2. Lateral pull guard within the same feature: two parallel same-feature strokes separated
  // laterally by 0.09mm (perpendicular to travel) must NOT snap sideways in Pass 2, while forward
  // closed-loop Z-seam gaps (Test 3b above) continue to weld watertight.
  {
    const lpX0 = new Float32Array([0, 10.0]);
    const lpZ0 = new Float32Array([0, 0.09]);
    const lpX1 = new Float32Array([10, 20.0]);
    const lpZ1 = new Float32Array([0, 0.09]);
    const lpY = new Float32Array([6.9, 6.9]);
    const lpFeat = new Uint8Array([3, 3]);
    const lpOut = new Int8Array(4);
    computeLayerMitersFromCoords(lpX0, lpZ0, lpX1, lpZ1, lpY, 2, lpOut, null, null, lpFeat);
    assert.equal(lpZ1[0], 0, 'Same-feature bead end must not be yanked laterally off-axis');
    assert.equal(lpZ0[1], Math.fround(0.09), 'Same-feature bead start must not be yanked laterally off-axis');
    assert.equal(lpOut[1], _MITER_OPEN_I8, 'Laterally offset endpoint must stay open-capped');
    assert.equal(lpOut[2], _MITER_OPEN_I8, 'Laterally offset start must stay open-capped');
  }

  // 3c-3. SSOT computeScarfProgressU8 across base stack, raw top layer, and multi-layer hiResPatch
  {
    // Two layers in a hiResPatch: layer 10 has a 2-seg scarf floor (0x8000), layer 11 has a 2-seg scarf top (0x4000)
    const scCoords = new Float32Array([
      0, 0, 2, 0,   // seg 0: layer 10 scarf floor
      2, 0, 4, 0,   // seg 1: layer 10 scarf floor
      0, 0, 2, 0,   // seg 2: layer 11 scarf top
      2, 0, 4, 0,   // seg 3: layer 11 scarf top
      10, 0, 12, 0, // seg 4: layer 11 normal wall
    ]);
    const scDims = new Uint16Array([
      0x8000 | 42, 40,
      0x8000 | 42, 40,
      0x4000 | 42, 40,
      0x4000 | 42, 40,
      42, 40,
    ]);
    const scLay = new Uint16Array([10, 10, 11, 11, 11]);
    const resPatch = computeScarfProgressU8(scCoords, scDims, 5, { layerIdx: scLay });
    assert.ok(resPatch[0] > 0 && resPatch[1] > resPatch[0], 'Layer 10 scarf floor ramp must progress monotonically');
    assert.ok(resPatch[2] > 0 && resPatch[3] > resPatch[2], 'Layer 11 scarf top ramp must progress monotonically');
    assert.equal(resPatch[4], 0, 'Non-scarf segment must remain 0');
  }

  // 3c-4. SSOT rounded open nozzle cap math & flat-open scarf sentinel
  {
    const segW = 0.42;
    // Open rounded cap (+X end) must trace an exact semicircle of radius r = |posZ| * segW and close watertight at lz=0
    for (const posZ of [-0.48, -0.36, 0.36, 0.48]) {
      const rExp = Math.abs(posZ) * segW;
      const nz = posZ >= 0 ? 1 : -1;
      const shoulder = evalRoundMiterLocal({ posX: 0.30, posZ, normZ: nz, xEnd0: -3, xEnd1: 3, segW, open1: true, roundCap1: true });
      assert(Math.abs(shoulder.lx - 3) < 1e-6 && Math.abs(shoulder.lz - posZ * segW) < 1e-6, 'k=0 shoulder must match shaft seamlessly');
      const mid = evalRoundMiterLocal({ posX: 0.40, posZ, normZ: nz, xEnd0: -3, xEnd1: 3, segW, open1: true, roundCap1: true });
      assert(Math.abs(Math.hypot(mid.lx - 3, mid.lz) - rExp) < 1e-6, 'k=0.5 mid-arc must lie on exact circle r=|posZ|*segW');
      const tip = evalRoundMiterLocal({ posX: 0.50, posZ, normZ: nz, xEnd0: -3, xEnd1: 3, segW, open1: true, roundCap1: true });
      assert(Math.abs(tip.lx - (3 + rExp)) < 1e-6 && Math.abs(tip.lz) < 1e-6, 'k=1.0 tip must converge watertight to lz=0 at xEnd+r');
      assert(Math.abs(tip.normX - 1) < 1e-6 && Math.abs(tip.normZ) < 1e-6, 'k=1.0 tip normal must point straight outward (+X)');
    }
    // Flat open cap (scarf ramp: roundCap=false) and cutaway (cut=true) must both stay completely flat at xEnd
    const flatTip = evalRoundMiterLocal({ posX: 0.50, posZ: 0.48, normZ: 1, xEnd0: -3, xEnd1: 3, segW, open1: true, roundCap1: false });
    assert(Math.abs(flatTip.lx - 3) < 1e-6 && Math.abs(flatTip.lz - 0.48 * segW) < 1e-6, 'Scarf flat open end must stay flush at xEnd');
    const cutTip = evalRoundMiterLocal({ posX: 0.50, posZ: 0.48, normZ: 1, xEnd0: -3, xEnd1: 3, segW, open1: true, roundCap1: true, cut1: true });
    assert(Math.abs(cutTip.lx - 3) < 1e-6 && Math.abs(cutTip.lz - 0.48 * segW) < 1e-6, 'Cutaway open end must collapse flat at cut plane');

    // flatOpenArr marks scarf open ends with _MITER_OPEN_FLAT_I8 (126) and normal open ends with _MITER_OPEN_I8 (127)
    const fx0 = new Float32Array([0, 5]), fz0 = new Float32Array([0, 0]);
    const fx1 = new Float32Array([2, 7]), fz1 = new Float32Array([0, 0]);
    const fOut = new Int8Array(4);
    const fFlat = new Uint8Array([1, 0]);
    computeLayerMitersFromCoords(fx0, fz0, fx1, fz1, null, 2, fOut, null, null, null, fFlat);
    assert.equal(fOut[0], _MITER_OPEN_FLAT_I8, 'Scarf segment open start must get flat sentinel (126)');
    assert.equal(fOut[1], _MITER_OPEN_FLAT_I8, 'Scarf segment open end must get flat sentinel (126)');
    assert.equal(fOut[2], _MITER_OPEN_I8, 'Normal segment open start must get rounded cap sentinel (127)');
    assert.equal(fOut[3], _MITER_OPEN_I8, 'Normal segment open end must get rounded cap sentinel (127)');

    // 3c-5. Miter partner indices (for O(1) progressive move-scrubbing cap promotion on topMesh)
    const pX0 = new Float32Array([0, 10, 10, 0]);
    const pZ0 = new Float32Array([0, 0, 10, 10]);
    const pX1 = new Float32Array([10, 10, 0, 0]);
    const pZ1 = new Float32Array([0, 10, 10, 0]);
    const pOut = new Int8Array(8);
    const pPartner = new Float32Array(8);
    const pFlat = new Uint8Array([0, 1, 0, 0]); // seg 1 is scarf-flat when partner missing
    computeLayerMitersFromCoords(pX0, pZ0, pX1, pZ1, null, 4, pOut, null, null, null, pFlat, pPartner);
    assert.equal(pPartner[0], 3, 'Closed-loop start of seg 0 depends on closing seg 3');
    assert.equal(pPartner[1], 1, 'End of seg 0 depends on seg 1');
    assert.equal(pPartner[2], -2, 'Scarf seg 1 start encodes partner 0 as -(0+2)=-2');
    assert.equal(pPartner[3], -4, 'Scarf seg 1 end encodes partner 2 as -(2+2)=-4');
    assert.equal(pPartner[7], 0, 'Closing end of seg 3 depends on seg 0');

    // 3c-6. Step animation duration curve & multi-segment polyline sampler
    assert.equal(computeStepAnimDurationMs(0), 0, 'Zero-length move must not animate');
    assert.equal(computeStepAnimDurationMs(0.20), 0, 'Tiny <0.35mm curve facet must stay snappy (0ms)');
    const d2 = computeStepAnimDurationMs(2);
    const d22 = computeStepAnimDurationMs(22);
    const d120 = computeStepAnimDurationMs(120);
    assert.ok(d2 >= 150 && d2 < d22 && d22 < d120 && d120 <= 760, `Expected monotonic sub-linear duration curve, got ${d2}, ${d22}, ${d120}`);
    const cum = new Float32Array([0, 4, 10, 20]);
    const sMid = samplePolylineProgress(cum, 20, 7);
    assert.equal(sMid.segOffset, 1, 'Distance 7mm must land in segment 1 [4..10]');
    assert(Math.abs(sMid.frac - 0.5) < 1e-6, 'Distance 7mm must be 50% along segment 1');
    const sEnd = samplePolylineProgress(cum, 20, 20);
    assert.equal(sEnd.segOffset, 2);
    assert.equal(sEnd.frac, 1);
    assert.equal(computeHoldStepWaitMs(0), HOLD_STEP_INTERVAL_MS, 'Steady hold pace must stay at constant HOLD_STEP_INTERVAL_MS on instant curve facets');
    assert.equal(computeHoldStepWaitMs(420), 440, 'Held arrow must wait for in-flight straight-run animation + 20ms settle before next step');
    assert.equal(HOLD_STEP_INITIAL_DELAY_MS, 280);
    assert.ok(computeNozzlePanDurationMs(0, 0) === 280 && computeNozzlePanDurationMs(20, 500) === 500 && computeNozzlePanDurationMs(1000, 0) === 820, 'computeNozzlePanDurationMs must clamp cleanly and respect minDurMs');
  }

  // 3d. Pure math helpers sanity
  const [r0, g0, b0] = heatRgb(0);
  const [r1, g1, b1] = heatRgb(1);
  assert(b0 > r0 && r1 > b1, 'heatRgb must transition from cool blue to hot red');
  assert.equal(pointToSegDistSq2D(5, 3, 0, 0, 10, 0), 9);

  // 3e. Strategy A: Bisector-Split Round-Miter math (continuity, exact R=W/2 radius, zero overlap, cutaway flatness)
  {
    const segW = 0.42;
    const segLen = 6.0;
    // Test CW and CCW turns across extreme acute, right, and obtuse angles (30° up to 165° turns = 15° needle tips!)
    for (const deg of [-165, -155, -135, -120, -90, -60, -45, -30, 30, 45, 60, 90, 120, 135, 155, 165]) {
      const th = (deg * Math.PI) / 180;
      const u0 = [1, 0], p0 = [0, 1];
      const u1 = [Math.cos(th), Math.sin(th)];
      const p1 = [-u1[1], u1[0]];
      const halfA = th * 0.5;
      const aEndA = -halfA;
      const aStartB = halfA;
      // Outer side of turn has sign opposite to turning direction
      const outerPosZ = th > 0 ? -0.5 : 0.5;
      const outerNormZ = th > 0 ? -1.0 : 1.0;

      // Check exact circular arc radius r = |posZ| * segW at all intermediate k rings on Seg A
      const rExpected = Math.abs(outerPosZ) * segW;
      for (const posX of [0.30, 0.366667, 0.40, 0.433333, 0.50]) {
        const res = evalRoundMiterLocal({
          posX, posZ: outerPosZ, normZ: outerNormZ,
          xEnd0: -0.5 * segLen, xEnd1: 0.5 * segLen, segW,
          a0: 0, a1: aEndA,
        });
        const dxFromV = res.lx - 0.5 * segLen;
        const rActual = Math.hypot(dxFromV, res.lz);
        assert(Math.abs(rActual - rExpected) < 1e-6, `Expected exact arc radius ${rExpected} at deg=${deg}, posX=${posX}, got ${rActual}`);
        assert(Math.abs(Math.hypot(res.normX, res.normZ) - Math.abs(outerNormZ)) < 1e-6, `Rotated arc normal length must be preserved at deg=${deg}`);
      }

      // Check exact world position & world normal match across shared bisector (k=1) between Seg A end & Seg B start
      const ptA = evalRoundMiterLocal({
        posX: 0.50, posZ: outerPosZ, normZ: outerNormZ,
        xEnd0: -0.5 * segLen, xEnd1: 0.5 * segLen, segW,
        a0: 0, a1: aEndA,
      });
      const ptB = evalRoundMiterLocal({
        posX: -0.50, posZ: outerPosZ, normZ: outerNormZ,
        xEnd0: -0.5 * segLen, xEnd1: 0.5 * segLen, segW,
        a0: aStartB, a1: 0,
      });
      // Relative to shared vertex V = (0, 0): Seg A center is at -0.5*segLen*u0, Seg B center is at +0.5*segLen*u1
      const wAx = (ptA.lx - 0.5 * segLen) * u0[0] + ptA.lz * p0[0];
      const wAz = (ptA.lx - 0.5 * segLen) * u0[1] + ptA.lz * p0[1];
      const wBx = (ptB.lx + 0.5 * segLen) * u1[0] + ptB.lz * p1[0];
      const wBz = (ptB.lx + 0.5 * segLen) * u1[1] + ptB.lz * p1[1];
      assert(Math.hypot(wAx - wBx, wAz - wBz) < 1e-6, `World bisector position mismatch at deg=${deg}: A=(${wAx},${wAz}) B=(${wBx},${wBz})`);

      const nAx = ptA.normX * u0[0] + ptA.normZ * p0[0];
      const nAz = ptA.normX * u0[1] + ptA.normZ * p0[1];
      const nBx = ptB.normX * u1[0] + ptB.normZ * p1[0];
      const nBz = ptB.normX * u1[1] + ptB.normZ * p1[1];
      assert(Math.hypot(nAx - nBx, nAz - nBz) < 1e-6, `World bisector normal mismatch at deg=${deg}: A=(${nAx},${nAz}) B=(${nBx},${nBz})`);

      // Cutaway end (cut1=true) must collapse cleanly to a flat end-cap at xEnd1 with unrotated normal
      const cutA = evalRoundMiterLocal({
        posX: 0.50, posZ: outerPosZ, normZ: outerNormZ,
        xEnd0: -0.5 * segLen, xEnd1: 0.5 * segLen, segW,
        a0: 0, a1: 0, cut1: true,
      });
      assert(Math.abs(cutA.lx - 0.5 * segLen) < 1e-6 && Math.abs(cutA.lz - outerPosZ * segW) < 1e-6);
      assert.equal(cutA.normX, 0);
      assert.equal(cutA.normZ, outerNormZ);
    }

    // Verify both bead builders emit finite geometries with round-miter shoulder & arc rings
    class MiniAttr {
      constructor(arr, itemSize) { this.array = arr; this.itemSize = itemSize; this.count = arr.length / itemSize; }
    }
    class MiniGeo {
      constructor() { this.attributes = {}; this.index = null; }
      setAttribute(name, attr) { this.attributes[name] = attr; }
      setIndex(idx) { this.index = idx; }
    }
    const fakeThree = { BufferGeometry: MiniGeo, Float32BufferAttribute: MiniAttr, BufferAttribute: MiniAttr };
    const fullGeo = makeBeadGeometry(fakeThree);
    const leanGeo = makeLeanBeadGeometry(fakeThree);
    const uniqueX = (g) => [...new Set(Array.from(g.attributes.position.array).filter((_, i) => i % 3 === 0).map((v) => Math.round(v * 1000) / 1000))].sort((a, b) => a - b);
    assert.deepEqual(uniqueX(fullGeo), [-0.5, -0.433, -0.367, -0.3, 0.3, 0.367, 0.433, 0.5]);
    assert.deepEqual(uniqueX(leanGeo), [-0.5, -0.4, -0.3, 0.3, 0.4, 0.5]);
    assert(leanGeo.attributes.aCapX.count === leanGeo.attributes.position.count);

    // 3f. Short-segment S-curve bowtie non-inversion (M10 / P1-8)
    // Previously with segLen=0.20, segW=0.42, a0=-pi/4, a1=-pi/4:
    //   posZ=+0.5 gave outLx(+0.30) = -0.11 < -0.10 = outLx(-0.30) (bowtie inversion!).
    for (const a of [-Math.PI / 4, Math.PI / 4, -Math.PI / 3, Math.PI / 3]) {
      const sLen = 0.20;
      const sW = 0.42;
      const xE0 = -0.5 * sLen;
      const xE1 = 0.5 * sLen;
      for (const posZ of [-0.5, 0.5]) {
        const nz = posZ > 0 ? 1.0 : -1.0;
        const pStart = evalRoundMiterLocal({ posX: -0.30, posZ, normZ: nz, xEnd0: xE0, xEnd1: xE1, segW: sW, a0: a, a1: a });
        const pEnd = evalRoundMiterLocal({ posX: 0.30, posZ, normZ: nz, xEnd0: xE0, xEnd1: xE1, segW: sW, a0: a, a1: a });
        assert(
          pEnd.lx >= pStart.lx - 1e-9,
          `S-curve bowtie inversion for a=${a}, posZ=${posZ}: outLx(+0.30)=${pEnd.lx} < outLx(-0.30)=${pStart.lx}`,
        );
        // Full axial ring monotonicity from -0.50 -> -0.30 -> +0.30 -> +0.50
        const rings = [-0.50, -0.40, -0.30, 0.30, 0.40, 0.50].map((px) =>
          evalRoundMiterLocal({ posX: px, posZ, normZ: nz, xEnd0: xE0, xEnd1: xE1, segW: sW, a0: a, a1: a }).lx
        );
        for (let ri = 1; ri < rings.length; ri++) {
          assert(
            rings[ri] >= rings[ri - 1] - 1e-9,
            `Axial ring inversion at idx=${ri} for a=${a}, posZ=${posZ}: ${rings.join(', ')}`,
          );
        }
      }
    }

    // 3g. Split-SSOT shader constants & topSeamMesh.geometry VRAM disposal guard (P1-8)
    const sliceEngineSrc = fs.readFileSync(
      path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../workspace/web/three/slice_engine.js'),
      'utf8',
    );
    for (const sym of [
      '_ROUND_MITER_SHOULDER_X',
      '_ROUND_MITER_HALF_SPAN_X',
      '_ROUND_MITER_TAN_CLAMP',
      '_ROUND_MITER_BOWTIE_HALF_GAP',
      '_MITER_MAX',
      '_MITER_I8_MAX',
      '_MITER_OPEN_I8',
    ]) {
      assert.match(
        sliceEngineSrc,
        new RegExp(`import\\s*\\{[\\s\\S]*?\\b${sym}\\b[\\s\\S]*?\\}\\s*from\\s*'\\./bead_geometry\\.js'`),
        `slice_engine.js must import ${sym} from ./bead_geometry.js`,
      );
    }
    assert.doesNotMatch(
      sliceEngineSrc,
      /abs\(posX\)\s*-\s*0\.30\s*\)\s*\/\s*0\.20/,
      'slice_engine.js GLSL must interpolate shoulder/half-span constants, not hardcode 0.30 / 0.20',
    );
    assert.doesNotMatch(
      sliceEngineSrc,
      /MITER_UNPACK_SCALE:\s*'1\.608799'/,
      'slice_engine.js must derive MITER_UNPACK_SCALE from imported _MITER_MAX/_MITER_I8_MAX',
    );
    assert.doesNotMatch(
      sliceEngineSrc,
      /MITER_OPEN_THRESHOLD:\s*'0\.992'/,
      'slice_engine.js must derive MITER_OPEN_THRESHOLD from imported _MITER_OPEN_I8',
    );
    const dispIdx = sliceEngineSrc.indexOf('_disposeSlice3DMeshes()');
    const clearIdx = sliceEngineSrc.indexOf('clearSlice3D(', dispIdx);
    assert(dispIdx > 0 && clearIdx > dispIdx);
    const dispBlock = sliceEngineSrc.slice(dispIdx, clearIdx);
    assert.match(
      dispBlock,
      /if\s*\(s\.topSeamMesh\)\s*\{[\s\S]*?s\.topSeamMesh\.geometry\?\.dispose\(\);[\s\S]*?s\.topSeamMesh\.material\?\.dispose\(\);/,
      '_disposeSlice3DMeshes must dispose both topSeamMesh.geometry and topSeamMesh.material',
    );
  }
}

// 4. gcode_inspector.js — pure G-code tokenizer, plain-English explainer & chapter builder
{
  // G0 rapid travel
  const tG0 = tokenizeGcodeLine('G0 X120.5 Y45.25 F18000 ; travel');
  assert.deepEqual(
    tG0.map((t) => [t.text, t.cls]),
    [['G0', 'cmd'], ['X120.5', 'axis'], ['Y45.25', 'axis'], ['F18000', 'spd'], ['; travel', 'cmt']],
  );
  assert.equal(explainGcodeToken('G0', 'G0').title, 'Rapid Travel');
  assert.match(explainGcodeToken('F18000', 'G0').desc, /300 mm\/s/);

  // G1 extrude & retract
  const tG1 = tokenizeGcodeLine('G1 X10.0 Y20.0 E0.4521 F3600');
  assert.equal(tG1[3].cls, 'ext');
  assert.equal(explainGcodeToken('G1', 'G1').title, 'Linear Move');
  assert.equal(explainGcodeToken('E0.4521', 'G1').title, 'Extrude Filament');
  assert.equal(explainGcodeToken('E-0.8', 'G1').title, 'Retract Filament');

  // M104 / M109 nozzle temperatures
  const tM104 = tokenizeGcodeLine('M104 S220');
  assert.equal(explainGcodeToken(tM104[0].text, tM104[0].cmd).title, 'Set Nozzle Temp');
  assert.match(explainGcodeToken(tM104[1].text, tM104[1].cmd).desc, /220°C/);

  const tM109 = tokenizeGcodeLine('M109 S220');
  assert.equal(explainGcodeToken(tM109[0].text, tM109[0].cmd).title, 'Wait for Nozzle Temp');
  assert.match(explainGcodeToken(tM109[1].text, tM109[1].cmd).desc, /220°C/);

  // M106 fan speed & channel
  const tM106 = tokenizeGcodeLine('M106 P1 S128');
  assert.equal(explainGcodeToken(tM106[0].text, tM106[0].cmd).title, 'Set Fan Speed');
  assert.match(explainGcodeToken(tM106[1].text, tM106[1].cmd).desc, /Part Cooling Fan/);
  assert.match(explainGcodeToken(tM106[2].text, tM106[2].cmd).desc, /50% speed/);

  // G28 home axes & slicer feature comment
  const tG28 = tokenizeGcodeLine('G28 ; TYPE:Outer wall');
  assert.equal(explainGcodeToken(tG28[0].text, tG28[0].cmd).title, 'Home Axes');
  assert.equal(explainGcodeToken(tG28[1].text, tG28[1].cmd).title, 'Feature Tag');
  assert.match(explainGcodeToken(tG28[1].text, tG28[1].cmd).desc, /Outer wall/);

  // Chapter builder groups strokes, transitions, and settings cleanly
  const chapters = buildGcodeChapters([
    { ln: 1, seg: 0, kind: 'setting', tag: 'fan', plain: 'Part fan 100%', sub: 'M106 P1 S255' },
    { ln: 2, seg: 1, kind: 'extrude', tag: 'extrude', feat: 'Outer wall', len: 12.5, st: [120], plain: 'Print Outer wall' },
    { ln: 3, seg: 2, kind: 'extrude', tag: 'extrude', feat: 'Outer wall', len: 8.5, st: [150], plain: 'Print Outer wall' },
    { ln: 4, seg: 2, kind: 'travel', tag: 'retract', len: 0, plain: 'Retract 0.8mm' },
    { ln: 5, seg: 2, kind: 'travel', tag: 'travel', len: 14.2, plain: 'Travel 14.2mm' },
  ]);
  assert.equal(chapters.length, 3);
  assert.equal(chapters[0].type, 'setting');
  assert.equal(chapters[1].type, 'stroke');
  assert.equal(chapters[1].moveCount, 2);
  assert.equal(chapters[1].totalLen, 21.0);
  assert.equal(chapters[2].type, 'move');
  assert.equal(summarizeMoveChapter(chapters[2]), 'Retract, travel · 14.2 mm');
}

// 5. Dual-review R1 frontend regression guards (Findings 3, 4, 5, 13)
{
  const webDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../workspace/web');

  // Finding 3 & 13: assembly_view.js gates ground visibility on _groundShadowOn, disposes _pinEnvRT,
  // measures renderMs before onRender, and guards async loads on _disposed / _loadGen.
  const avSrc = fs.readFileSync(path.join(webDir, 'assembly_view.js'), 'utf8');
  assert.match(avSrc, /this\._groundShadowOn\s*=\s*false;/);
  assert.match(avSrc, /this\.ground\.visible\s*=\s*Boolean\(this\._groundShadowOn\)\s*&&\s*this\.camera\.position\.y\s*>\s*-0\.5;/);
  assert.match(avSrc, /this\._pinEnvRT\s*=\s*pmrem\.fromScene\(/);
  assert.match(avSrc, /this\._pinEnvRT\?\.dispose\?\.\(\);/);
  assert.match(avSrc, /const renderMs = performance\.now\(\) - _t0;\s*\n\s*this\.cb\?\.onRender\?\.\(\);/);
  assert.match(avSrc, /if\s*\(this\._disposed\s*\|\|\s*myGen\s*!==\s*this\._loadGen\)\s*return;/);

  // Finding 4: filament / swatch colors interpolated into innerHTML go through safeCssColor
  for (const fn of ['gcode_inspector.js', 'plate_canvas_tools.js', 'plates_ui.js', 'print_ui.js']) {
    const src = fs.readFileSync(path.join(webDir, fn), 'utf8');
    assert.match(src, /\bsafeCssColor\b/, `${fn} must use safeCssColor`);
    assert.doesNotMatch(
      src,
      /style="background:\$\{(?!safeCssColor\()(?:fInfo\?\.hex|p0\?\.color_hex|tray\.color_hex|o\.color_hex|t\.color_hex|m\.model_hex|bf\.hex|f\.color_hex)/,
      `${fn} must not interpolate raw color hex into style="background:..."`,
    );
  }

  // Finding 5: partial HTTP responses use advanceContiguousStateRev instead of direct acceptRevision
  const appSrc = fs.readFileSync(path.join(webDir, 'app.js'), 'utf8');
  const sseSrc = fs.readFileSync(path.join(webDir, 'sse_sync.js'), 'utf8');
  assert.equal(
    [...appSrc.matchAll(/acceptRevision\(\s*stateRevTracker\b/g)].length,
    0,
    'app.js must delegate stateRevTracker revision gating to sse_sync.js',
  );
  const directCalls = [...sseSrc.matchAll(/acceptRevision\(\s*stateRevTracker\b/g)];
  assert.equal(
    directCalls.length,
    2,
    `Expected exactly 2 acceptRevision(stateRevTracker, ...) sites in sse_sync.js (acceptFullStateRevision, advanceContiguousStateRev), got ${directCalls.length}`,
  );
  assert.match(sseSrc, /function advanceContiguousStateRev\(st\)/);
  assert.match(sseSrc, /function acceptFullStateRevision\(st\)/);
}

// 6. Slice R2 regression guards (unified undo, phantom cleanup removal, AssemblyView cleanup, rigid groups)
{
  const webDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../workspace/web');

  // Zero phantom clearSubRegionSelection calls anywhere in workspace/web
  const scanJs = (dir) => {
    const out = [];
    for (const ent of fs.readdirSync(dir, { withFileTypes: true })) {
      if (ent.name === 'vendor') continue;
      const full = path.join(dir, ent.name);
      if (ent.isDirectory()) out.push(...scanJs(full));
      else if (ent.name.endsWith('.js')) out.push(full);
    }
    return out;
  };
  for (const fp of scanJs(webDir)) {
    const src = fs.readFileSync(fp, 'utf8');
    assert.doesNotMatch(src, /\bclearSubRegionSelection\b/, `Phantom clearSubRegionSelection found in ${fp}`);
  }

  // AssemblyView exports real revertLivePartRotation() and cancelActiveInput(), and disposes transformGizmo + _subRegionOverlay
  const avSrc = fs.readFileSync(path.join(webDir, 'assembly_view.js'), 'utf8');
  assert.match(avSrc, /\brevertLivePartRotation\(\)\s*\{/);
  assert.match(avSrc, /\bcancelActiveInput\(\)\s*\{/);
  assert.match(avSrc, /this\.transformGizmo\?\.dispose\?\.\(\);/);
  assert.match(avSrc, /this\.setSubRegionHighlight\?\.\(null\);/);

  // app.js unifies Undo/Redo through triggerUndo; subpart_drill.js prevents .3mf subPartUndoStack double-undo and resets drill/input
  const appSrc = fs.readFileSync(path.join(webDir, 'app.js'), 'utf8');
  const subSrc = fs.readFileSync(path.join(webDir, 'subpart_drill.js'), 'utf8');
  assert.match(appSrc, /async function triggerUndo\(isRedo = false\)/);
  assert.match(appSrc, /\$\('btn-undo'\)\.onclick\s*=\s*\(\)\s*=>\s*\{\s*triggerUndo\(false\);\s*\};/);
  assert.match(appSrc, /\$\('btn-redo'\)\.onclick\s*=\s*\(\)\s*=>\s*\{\s*triggerUndo\(true\);\s*\};/);
  assert.match(appSrc, /await triggerUndo\(e\.shiftKey\);/);
  assert.match(subSrc, /if\s*\(!state\?\.assembly_is_project\)\s*\{\s*\n\s*subPartUndoStack\.push\(/);
  assert.match(subSrc, /asmGroupDrillKey\s*=\s*null;/);
  assert.match(appSrc, /subpartDrill\.clearGroupDrillKey\(\);/);
  assert.match(appSrc, /printView\.cancelActiveInput\?\.\(\);/);
  assert.match(appSrc, /asmView\.cancelActiveInput\?\.\(\);/);

  // assembly_tools.js delegates rigid-group expansion to expandAssemblySelectionIds with drilledObjKey
  const atSrc = fs.readFileSync(path.join(webDir, 'assembly_tools.js'), 'utf8');
  assert.match(atSrc, /\bexpandAssemblySelectionIds\b/);
  assert.match(atSrc, /\bgetDrilledObjKey\b/);

  // Behavioral check of expandAssemblySelectionIds with rigid groups + drilledObjKey
  const metaParts = [
    { id: 'p5_a', object_id: '5', instance_id: 0 },
    { id: 'p5_b', object_id: '5', instance_id: 0 },
    { id: 'p6_a', object_id: '6', instance_id: 0 },
    { id: 'p7_a', object_id: '7', instance_id: 0 },
  ];
  const groups = [{ id: 'g1', name: 'G1', members: [{ oid: '5', iid: 0 }, { oid: '6', iid: 0 }] }];
  assert.deepEqual(
    expandAssemblySelectionIds(['p5_a'], metaParts, groups).sort(),
    ['p5_a', 'p5_b', 'p6_a'],
  );
  assert.deepEqual(
    expandAssemblySelectionIds(['p5_a'], metaParts, groups, { drilledObjKey: '5:0' }).sort(),
    ['p5_a', 'p5_b'],
  );
}

// 7. three/mesh_subparts.js — disconnected shells, thin bed-tab extraction, flat face vs curved region
{
  const pushTri = (out, a, b, c) => {
    out.push(a[0], a[1], a[2], b[0], b[1], b[2], c[0], c[1], c[2]);
  };
  const pushBox = (out, x0, y0, z0, x1, y1, z1) => {
    const v = [
      [x0, y0, z0], [x1, y0, z0], [x1, y0, z1], [x0, y0, z1],
      [x0, y1, z0], [x1, y1, z0], [x1, y1, z1], [x0, y1, z1],
    ];
    // Three.js Y-up outward CCW faces
    // Bottom (-Y)
    pushTri(out, v[0], v[1], v[2]); pushTri(out, v[0], v[2], v[3]);
    // Top (+Y)
    pushTri(out, v[4], v[6], v[5]); pushTri(out, v[4], v[7], v[6]);
    // Front (+Z)
    pushTri(out, v[3], v[2], v[6]); pushTri(out, v[3], v[6], v[7]);
    // Back (-Z)
    pushTri(out, v[0], v[5], v[1]); pushTri(out, v[0], v[4], v[5]);
    // Left (-X)
    pushTri(out, v[0], v[3], v[7]); pushTri(out, v[0], v[7], v[4]);
    // Right (+X)
    pushTri(out, v[1], v[5], v[6]); pushTri(out, v[1], v[6], v[2]);
  };
  const makeGeom = (coords) => {
    const arr = new Float32Array(coords);
    return { attributes: { position: { array: arr, count: arr.length / 3 } } };
  };

  // 7a. Disconnected shells: main 20x20x20 cube (12 tris) + secondary 5x2x5 shell (12 tris)
  const twoCoords = [];
  pushBox(twoCoords, 0, 0, 0, 20, 20, 20);       // tris 0..11 (main shell, tied -> first wins)
  pushBox(twoCoords, 0, 20, 0, 20, 30, 20);      // tris 12..23 (welded to main shell -> 24 tris)
  pushBox(twoCoords, 35, 0, 0, 40, 2, 5);        // tris 24..35 (disconnected 12-tri shell)
  const twoGeom = makeGeom(twoCoords);
  const twoTopo = getMeshTopology(twoGeom);
  assert.equal(twoTopo.shellCounts.length, 2, 'Expected 2 disconnected shells');
  const secPick = pickSubRegionAtTri(twoGeom, 25);
  assert.equal(secPick.kind, 'shell');
  assert.equal(secPick.canHide, true);
  assert.equal(secPick.tris.length, 12);

  // 7b. Thin bed-level tab boolean-merged onto a taller main body (single connected shell!)
  const tabCoords = [];
  // Tall main body [0,20] x [0,15] x [0,20] with split right face so tab welds along x=20, y=0
  pushBox(tabCoords, 0, 0, 0, 20, 15, 20);       // tris 0..11
  pushBox(tabCoords, 0, 15, 0, 20, 25, 20);      // tris 12..23 (extra body tris so tab < 45%)
  pushBox(tabCoords, 0, 25, 0, 20, 35, 20);      // tris 24..35
  const tabStartTri = tabCoords.length / 9;
  // Thin 0.4mm bed tab protruding from x=20..28, y=0..0.4, z=0..20 (shares corners (20,0,0) & (20,0,20) -> 1 shell!)
  pushBox(tabCoords, 20, 0, 0, 28, 0.4, 20);     // tris 36..47; top face (+Y) is tris 38, 39
  const tabGeom = makeGeom(tabCoords);
  const tabTopo = getMeshTopology(tabGeom);
  assert.equal(tabTopo.shellCounts.length, 1, 'Boolean-merged tab must belong to single connected shell');
  const directTab = tryExtractThinBedTab(tabGeom, tabTopo, tabStartTri + 2, null);
  assert.ok(directTab, 'tryExtractThinBedTab must extract thin bed-level tab');
  assert.equal(directTab.kind, 'tab');
  assert.equal(directTab.tris.length, 12, 'Tab extraction should isolate the 12 tab triangles cleanly');
  const pickTab = pickSubRegionAtTri(tabGeom, tabStartTri + 2);
  assert.equal(pickTab.kind, 'tab');
  assert.equal(pickTab.canHide, true);
  assert.equal(pickTab.tris.length, 12);

  // 7c. Flat planar face vs curved region segmentation on a 24-segment cylinder (r=2mm, h=2mm)
  const cylCoords = [];
  const segs = 24;
  const rCyl = 2.0;
  const hCyl = 2.0;
  const topC = [0, hCyl, 0];
  const botC = [0, 0, 0];
  const ringTop = [];
  const ringBot = [];
  for (let k = 0; k < segs; k++) {
    const ang = (2 * Math.PI * k) / segs;
    const x = rCyl * Math.cos(ang);
    const z = rCyl * Math.sin(ang);
    ringTop.push([x, hCyl, z]);
    ringBot.push([x, 0, z]);
  }
  const topCapStart = cylCoords.length / 9;
  for (let k = 0; k < segs; k++) {
    const kn = (k + 1) % segs;
    pushTri(cylCoords, topC, ringTop[kn], ringTop[k]); // +Y outward
  }
  const botCapStart = cylCoords.length / 9;
  for (let k = 0; k < segs; k++) {
    const kn = (k + 1) % segs;
    pushTri(cylCoords, botC, ringBot[k], ringBot[kn]); // -Y outward
  }
  const wallStart = cylCoords.length / 9;
  for (let k = 0; k < segs; k++) {
    const kn = (k + 1) % segs;
    pushTri(cylCoords, ringBot[k], ringTop[k], ringTop[kn]); // radially outward
    pushTri(cylCoords, ringBot[k], ringTop[kn], ringBot[kn]);
  }
  const cylGeom = makeGeom(cylCoords);
  const flatPick = pickSubRegionAtTri(cylGeom, topCapStart);
  assert.equal(flatPick.kind, 'face', 'Cylinder flat cap must segment as planar face');
  assert.equal(flatPick.tris.length, segs, 'Flat cap must contain exactly the 24 top-cap triangles');

  const curvedPick = pickSubRegionAtTri(cylGeom, wallStart);
  assert.equal(curvedPick.kind, 'region', 'Smooth cylinder wall must segment as curved region');
  assert.equal(curvedPick.tris.length, segs * 2, 'Curved region must span all 48 wall tris without bleeding into flat caps');
  assert.ok(curvedPick.tris.every((ti) => ti >= wallStart), 'Curved wall must not bleed into flat cap triangles');
}

// 8. project_details.js — sanitizeRichHtml strips XSS payloads while preserving safe HTML
{
  // Minimal faithful HTML DOMParser shim for Node (only installed when running headless outside browser)
  const VOID_TAGS = new Set(['BR', 'HR', 'IMG', 'INPUT', 'META', 'LINK', 'SOURCE']);
  const RAW_TAGS = new Set(['SCRIPT', 'STYLE']);
  class MiniDOMParser {
    parseFromString(html) {
      const makeEl = (tagName, attrs = {}) => ({
        nodeType: 1,
        tagName: tagName.toUpperCase(),
        childNodes: [],
        getAttribute(name) {
          const k = String(name || '').toLowerCase();
          return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null;
        },
      });
      const makeText = (textContent) => ({ nodeType: 3, textContent });
      const body = makeEl('BODY');
      const stack = [body];
      let i = 0;
      const s = String(html || '');
      const n = s.length;
      while (i < n) {
        const lt = s.indexOf('<', i);
        if (lt === -1) {
          if (i < n) stack[stack.length - 1].childNodes.push(makeText(s.slice(i)));
          break;
        }
        if (lt > i) {
          stack[stack.length - 1].childNodes.push(makeText(s.slice(i, lt)));
        }
        if (s.startsWith('<!--', lt)) {
          const endC = s.indexOf('-->', lt + 4);
          i = endC === -1 ? n : endC + 3;
          continue;
        }
        const gt = s.indexOf('>', lt + 1);
        if (gt === -1) {
          stack[stack.length - 1].childNodes.push(makeText(s.slice(lt)));
          break;
        }
        const rawTag = s.slice(lt + 1, gt).trim();
        i = gt + 1;
        if (!rawTag) continue;
        if (rawTag.startsWith('/')) {
          const closeName = rawTag.slice(1).trim().toUpperCase();
          for (let k = stack.length - 1; k >= 1; k--) {
            if (stack[k].tagName === closeName) {
              stack.length = k;
              break;
            }
          }
          continue;
        }
        const selfClose = rawTag.endsWith('/');
        const tagBody = selfClose ? rawTag.slice(0, -1).trim() : rawTag;
        const nameMatch = /^([A-Za-z][A-Za-z0-9:-]*)/.exec(tagBody);
        if (!nameMatch) continue;
        const tagName = nameMatch[1].toUpperCase();
        const attrStr = tagBody.slice(nameMatch[0].length);
        const attrs = {};
        const attrRe = /([A-Za-z_:][A-Za-z0-9_.:-]*)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?/g;
        let am;
        while ((am = attrRe.exec(attrStr)) !== null) {
          attrs[am[1].toLowerCase()] = am[2] ?? am[3] ?? am[4] ?? '';
        }
        const el = makeEl(tagName, attrs);
        stack[stack.length - 1].childNodes.push(el);
        if (RAW_TAGS.has(tagName) && !selfClose) {
          const closeRe = new RegExp(`</${tagName}\\s*>`, 'i');
          const rest = s.slice(i);
          const cm = closeRe.exec(rest);
          if (cm) {
            if (cm.index > 0) el.childNodes.push(makeText(rest.slice(0, cm.index)));
            i += cm.index + cm[0].length;
          } else {
            if (rest) el.childNodes.push(makeText(rest));
            i = n;
          }
          continue;
        }
        if (!selfClose && !VOID_TAGS.has(tagName)) {
          stack.push(el);
        }
      }
      return { body };
    }
  }

  const prevDOMParser = globalThis.DOMParser;
  if (typeof globalThis.DOMParser === 'undefined') {
    globalThis.DOMParser = MiniDOMParser;
  }
  try {
    // Dangerous payloads MUST be stripped completely
    const xss = [
      '<p onclick="alert(1)">Safe <strong>bold</strong></p>',
      '<script>alert("xss")</script>',
      '<img src="https://example.com/ok.png" onerror="alert(2)" alt="Part" />',
      '<a href="javascript:alert(3)">BadLink</a>',
      '<svg onload="alert(4)"><circle r="5"/></svg>',
      '<iframe src="https://evil.test/embed"></iframe>',
      '<ul><li>Step 1</li><li><a href="https://makerworld.com/models/1">Guide</a></li></ul>',
    ].join('');
    const out = sanitizeRichHtml(xss);
    assert.doesNotMatch(out, /<script/i, 'Must strip <script> tags');
    assert.doesNotMatch(out, /alert\(/i, 'Must strip script bodies and event handlers');
    assert.doesNotMatch(out, /onerror\s*=/i, 'Must strip onerror attribute');
    assert.doesNotMatch(out, /onclick\s*=/i, 'Must strip onclick attribute');
    assert.doesNotMatch(out, /javascript:/i, 'Must strip javascript: URLs');
    assert.doesNotMatch(out, /<svg/i, 'Must strip <svg> tags');
    assert.doesNotMatch(out, /<iframe/i, 'Must strip <iframe> tags');

    // Safe HTML MUST be preserved cleanly
    assert.match(out, /<p>Safe <strong>bold<\/strong><\/p>/);
    assert.match(out, /<ul><li>Step 1<\/li><li><a href="https:\/\/makerworld\.com\/models\/1" target="_blank" rel="noopener noreferrer">Guide<\/a><\/li><\/ul>/);
    assert.match(out, /<img src="https:\/\/example\.com\/ok\.png" alt="Part" loading="lazy" \/>/);
    assert.match(out, /BadLink/, 'Unsafe link keeps plain text without href');

    // Plain text fallback escapes HTML & splits paragraphs
    assert.equal(
      sanitizeRichHtml('Line 1 & "quoted"\nLine 2\n\nPara 2'),
      '<p>Line 1 &amp; &quot;quoted&quot;<br>Line 2</p><p>Para 2</p>',
    );
  } finally {
    if (prevDOMParser === undefined) delete globalThis.DOMParser;
    else globalThis.DOMParser = prevDOMParser;
  }
}

// 9. three/snap_geometry.js — real vendored Three.js in Node: hole alignment, 1-hole hinge vs 2-hole lock, slot centering
{
  const repoWebDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../workspace/web');
  const threeVendorUrl = pathToFileURL(path.join(repoWebDir, 'vendor', 'three.module.min.js')).href;
  const gltfVendorUrl = pathToFileURL(path.join(repoWebDir, 'vendor', 'loaders', 'GLTFLoader.js')).href;
  registerHooks({
    resolve(specifier, context, nextResolve) {
      if (specifier === 'three') {
        return { url: threeVendorUrl, shortCircuit: true };
      }
      if (specifier === 'three/addons/loaders/GLTFLoader.js') {
        return { url: gltfVendorUrl, shortCircuit: true };
      }
      return nextResolve(specifier, context);
    },
  });

  const THREE = await import('three');
  const {
    findHoleAlignments,
    findSharedHingePivots,
    computeSlotCenterGap,
  } = await import('../workspace/web/three/snap_geometry.js');

  // 9a. findHoleAlignments: 2-hole constellation rotated 90 deg + translated recovers exact spinDeg & (x, y)
  const holesA = [
    { u: 0, v: 0, r: 3.0 },
    { u: 20, v: 0, r: 3.0 },
  ];
  const holesB = [
    { u: 10, v: 5, r: 3.0 },
    { u: 10, v: 25, r: 3.0 },
  ];
  const alns2 = findHoleAlignments(holesA, holesB, 0, 0, 0);
  assert.ok(alns2.length >= 1, 'Expected 2-hole alignment result');
  assert.equal(alns2[0].count, 2);
  assert.ok(Math.abs(alns2[0].spinDeg - 90) < 0.1 || Math.abs(alns2[0].spinDeg + 90) < 0.1);
  // Check that applying (spinDeg, x, y) maps holesA onto holesB within < 0.05 mm
  const rad0 = (alns2[0].spinDeg * Math.PI) / 180;
  for (const ha of holesA) {
    const ru = ha.u * Math.cos(rad0) - ha.v * Math.sin(rad0) + alns2[0].x;
    const rv = ha.u * Math.sin(rad0) + ha.v * Math.cos(rad0) + alns2[0].y;
    const minErr = Math.min(...holesB.map((hb) => Math.hypot(ru - hb.u, rv - hb.v)));
    assert.ok(minErr < 0.05, `Aligned hole (${ru}, ${rv}) missed target by ${minErr}`);
  }

  // 1-hole fallback
  const alns1 = findHoleAlignments([{ u: 2, v: 3, r: 3.0 }], [{ u: 12, v: 8, r: 3.0 }], 0, 0, 0);
  assert.equal(alns1[0].count, 1);
  assert.equal(alns1[0].x, 10);
  assert.equal(alns1[0].y, 5);

  // Helper: build a CAD-space (Z-up) plate with 16-segment circular through-holes, converted to Three.js Y-up Mesh
  // Note: BamBuild convention: Three.js (x, y, z) = CAD (x, z, -y)
  const buildPlateMeshThree = (z0, z1, holes, cellSize = 20, segs = 16) => {
    const halfS = cellSize * 0.5;
    const pos = [];
    const pushCadTri = (a, b, c) => {
      // Convert CAD (x, y, z) -> Three.js (x, z, -y)
      pos.push(a[0], a[2], -a[1], b[0], b[2], -b[1], c[0], c[2], -c[1]);
    };
    const pushCadQuad = (a, b, c, d) => {
      pushCadTri(a, b, c);
      pushCadTri(a, c, d);
    };
    for (const [cx, cy, r] of holes) {
      const outer = [];
      const inner = [];
      for (let k = 0; k < segs; k++) {
        const ang = (2 * Math.PI * k) / segs;
        const ca = Math.cos(ang), sa = Math.sin(ang);
        const sc = halfS / Math.max(Math.abs(ca), Math.abs(sa));
        outer.push([cx + ca * sc, cy + sa * sc]);
        inner.push([cx + r * ca, cy + r * sa]);
      }
      for (let k = 0; k < segs; k++) {
        const kn = (k + 1) % segs;
        const ot0 = [outer[k][0], outer[k][1], z1], ot1 = [outer[kn][0], outer[kn][1], z1];
        const ob0 = [outer[k][0], outer[k][1], z0], ob1 = [outer[kn][0], outer[kn][1], z0];
        const it0 = [inner[k][0], inner[k][1], z1], it1 = [inner[kn][0], inner[kn][1], z1];
        const ib0 = [inner[k][0], inner[k][1], z0], ib1 = [inner[kn][0], inner[kn][1], z0];
        pushCadQuad(ot0, ot1, it1, it0); // +Z top
        pushCadQuad(ob0, ib0, ib1, ob1); // -Z bottom
        pushCadQuad(it0, it1, ib1, ib0); // bore wall
        pushCadQuad(ob0, ob1, ot1, ot0); // outer wall
      }
    }
    const geom = new THREE.BufferGeometry();
    geom.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3));
    geom.computeVertexNormals();
    const mesh = new THREE.Mesh(geom);
    mesh.updateMatrixWorld(true);
    return mesh;
  };

  // 9b. findSharedHingePivots: 1-hole contacting pair -> hinge; 2-hole contacting pair -> rigid lock (empty!)
  const base1Mesh = buildPlateMeshThree(0, 4, [[10, 10, 3.0]]);
  const arm1Mesh = buildPlateMeshThree(4.2, 8.2, [[10, 10, 3.0]]);
  const pivots1 = findSharedHingePivots([arm1Mesh], [{ meshes: [base1Mesh] }]);
  assert.equal(pivots1.length, 1, '1-hole contacting plate pair must yield exactly 1 hinge pivot');
  assert.ok(Math.abs(pivots1[0].pivotCad[0] - 10) < 0.15);
  assert.ok(Math.abs(pivots1[0].pivotCad[1] - 10) < 0.15);
  assert.ok(Math.abs(pivots1[0].radius - 3.0) < 0.1);
  assert.ok(Math.abs(pivots1[0].axisCad.z) > 0.99);

  const base2Mesh = buildPlateMeshThree(0, 4, [[10, 10, 3.0], [30, 10, 3.0]]);
  const arm2Mesh = buildPlateMeshThree(4.0, 8.0, [[10, 10, 3.0], [30, 10, 3.0]]);
  const pivots2 = findSharedHingePivots([arm2Mesh], [{ meshes: [base2Mesh] }]);
  assert.equal(pivots2.length, 0, '2-hole contacting plate pair is a rigid lock, not a 1-DOF hinge');

  const farMesh = buildPlateMeshThree(24, 28, [[10, 10, 3.0]]);
  const pivotsFar = findSharedHingePivots([farMesh], [{ meshes: [base1Mesh] }]);
  assert.equal(pivotsFar.length, 0, 'Distant non-contacting plate pair must not yield a hinge');

  // 9c. computeSlotCenterGap: fork/clevis (inner slot 10.6mm) straddling solid tongue (10.0mm) -> +0.3mm center gap
  const makeBoxMeshThree = (cx, cy, cz, sx, sy, sz) => {
    const geom = new THREE.BoxGeometry(sx, sy, sz);
    const mesh = new THREE.Mesh(geom);
    mesh.position.set(cx, cy, cz);
    mesh.updateMatrixWorld(true);
    return mesh;
  };
  // Fork A has two cheeks along X: left cheek x in [-8, -5.3] (inner wall at x=-5.3, normal +X),
  // right cheek x in [5.3, 8] (inner wall at x=+5.3, normal -X) -> inner slotWidth = 10.6mm!
  const forkLeft = makeBoxMeshThree(-6.65, 10, 0, 2.7, 20, 20);
  const forkRight = makeBoxMeshThree(6.65, 10, 0, 2.7, 20, 20);
  // Solid tongue B has width 10.0mm along X: x in [-5, +5] (left wall at x=-5, normal -X; right wall at x=+5, normal +X)
  const tongueB = makeBoxMeshThree(0, 10, 0, 10.0, 20, 20);
  const gap = computeSlotCenterGap(
    [forkLeft, forkRight], new THREE.Vector3(-5.3, 10, 0), new THREE.Vector3(1, 0, 0),
    [tongueB], new THREE.Vector3(-5.0, 10, 0), new THREE.Vector3(-1, 0, 0),
  );
  assert.ok(Math.abs(gap - 0.3) < 1e-4, `Expected symmetric slot center gap 0.3mm, got ${gap}`);

  // Two solid blocks (no opposing slot) -> 0mm gap
  const solidA = makeBoxMeshThree(-10, 10, 0, 10, 20, 20);
  const gapNone = computeSlotCenterGap(
    [solidA], new THREE.Vector3(-5, 10, 0), new THREE.Vector3(1, 0, 0),
    [tongueB], new THREE.Vector3(-5, 10, 0), new THREE.Vector3(-1, 0, 0),
  );
  assert.equal(gapNone, 0, 'Non-slot solid-to-solid contact must return 0 center gap');
}

// 10. Slice R5: shared/cad_coords.js — exact CAD<->Three roundtrip, quaternion mapping, & radial snap
{
  const origin = { cx: 128, cy: 128, cz: 0 };
  const samples = [
    [128, 128, 0],
    [0, 0, 0],
    [256, 180.5, 42.25],
    [-15.75, 99.125, -3.5],
  ];
  for (const [x, y, z] of samples) {
    const w = cadToWorld(x, y, z, origin);
    assert.equal(w.x, x - origin.cx);
    assert.equal(w.y, z - origin.cz);
    assert.equal(w.z, origin.cy - y);
    const back = worldToCad(w.x, w.y, w.z, origin);
    assert.ok(Math.abs(back.x - x) < 1e-9, `x roundtrip mismatch: ${back.x} vs ${x}`);
    assert.ok(Math.abs(back.y - y) < 1e-9, `y roundtrip mismatch: ${back.y} vs ${y}`);
    assert.ok(Math.abs(back.z - z) < 1e-9, `z roundtrip mismatch: ${back.z} vs ${z}`);
  }
  // Without origin (direction/delta vectors)
  const dirW = cadToWorld(1, 2, 3);
  assert.deepEqual(dirW, { x: 1, y: 3, z: -2 });
  assert.deepEqual(worldToCad(dirW.x, dirW.y, dirW.z), { x: 1, y: 2, z: 3 });

  // cadQuatToThree: 90° around CAD +Z -> 90° around Three +Y
  const s45 = Math.SQRT1_2;
  const qThreeZ = cadQuatToThree(0, 0, s45, s45);
  assert.ok(Math.abs(qThreeZ.x) < 1e-9);
  assert.ok(Math.abs(qThreeZ.y - s45) < 1e-9);
  assert.ok(Math.abs(qThreeZ.z) < 1e-9);
  assert.ok(Math.abs(qThreeZ.w - s45) < 1e-9);

  // 90° around CAD +Y -> 90° around Three -Z (and normalizes non-unit input)
  const qThreeY = cadQuatToThree(0, 2, 0, 2);
  assert.ok(Math.abs(qThreeY.x) < 1e-9);
  assert.ok(Math.abs(qThreeY.y) < 1e-9);
  assert.ok(Math.abs(qThreeY.z + s45) < 1e-9);
  assert.ok(Math.abs(qThreeY.w - s45) < 1e-9);

  // Zero-length fallback -> identity quaternion
  assert.deepEqual(cadQuatToThree(0, 0, 0, 0), { x: 0, y: 0, z: 0, w: 1 });

  // Radial snap-ring thresholds (inner < 70 -> 45°, mid 70..130 -> 15°, outer >= 130 -> 1°)
  assert.equal(radialSnapStepDeg(30), 45);
  assert.equal(radialSnapStepDeg(69.9), 45);
  assert.equal(radialSnapStepDeg(70), 15);
  assert.equal(radialSnapStepDeg(100), 15);
  assert.equal(radialSnapStepDeg(130), 1);
  assert.equal(radialSnapStepDeg(160), 1);

  // snapAngleDeg (plain and normalized to (-180, 180])
  assert.equal(snapAngleDeg(23, 45), 45);
  assert.equal(snapAngleDeg(-22, 45), 0);
  assert.equal(snapAngleDeg(37, 15), 30);
  assert.equal(snapAngleDeg(38, 15), 45);
  assert.equal(snapAngleDeg(210, 45, { normalize: true }), -135);
  assert.equal(snapAngleDeg(-210, 45, { normalize: true }), 135);
}

// 11. Slice R5: settings_ui.js — createSerializedWriteQueue strict ordering & coalescing
{
  const commits = [];
  let inFlight = 0;
  let maxConcurrency = 0;
  let serverVal = null;

  const queue = createSerializedWriteQueue(async (item) => {
    inFlight += 1;
    maxConcurrency = Math.max(maxConcurrency, inFlight);
    const delayMs = item.patch.wall_loops === '2' ? 40 : 2; // Request 1 intentionally much slower!
    await new Promise((r) => setTimeout(r, delayMs));
    serverVal = item.patch.wall_loops;
    commits.push({ ...item.patch });
    inFlight -= 1;
    return serverVal;
  });

  // Rapid stepper burst: 2 -> 3 -> 4 (plus unrelated key on same target coalesced into pending batch)
  const p1 = queue.enqueue('pl_1|project|||', { wall_loops: '2' });
  const p2 = queue.enqueue('pl_1|project|||', { wall_loops: '3', sparse_infill_density: '20%' });
  const p3 = queue.enqueue('pl_1|project|||', { wall_loops: '4' });
  const results = await Promise.all([p1, p2, p3]);

  assert.equal(maxConcurrency, 1, 'Write queue must never execute overlapping commits concurrently');
  assert.equal(commits.length, 2, 'Queued 3 and 4 must coalesce into a single follow-up commit');
  assert.deepEqual(commits[0], { wall_loops: '2' });
  assert.deepEqual(commits[1], { wall_loops: '4', sparse_infill_density: '20%' });
  assert.equal(serverVal, '4', 'Final server value must be 4, never clobbered by slower request');
  assert.deepEqual(results, ['2', '4', '4']);

  // Exclusive barrier waits for queued commits and runs strictly in order
  const order = [];
  const q2 = createSerializedWriteQueue(async (item) => {
    await new Promise((r) => setTimeout(r, 15));
    order.push(`patch:${item.patch.k}`);
  });
  const a = q2.enqueue('t1', { k: '1' });
  const b = q2.runExclusive(async () => { order.push('barrier'); });
  const c = q2.enqueue('t1', { k: '2' });
  await Promise.all([a, b, c]);
  assert.deepEqual(order, ['patch:1', 'barrier', 'patch:2']);
}

// 12. Slice R5: shared/utils.js — createModeCoordinator flat transitions & re-entrancy safety
{
  const log = [];
  const coord = createModeCoordinator({
    idle: 'idle',
    handlers: {
      pose: {
        enter: () => log.push('pose:enter'),
        exit: () => {
          log.push('pose:exit');
          // Re-entrant exitMode inside exit hook must be a safe no-op
          coord.exitMode('pose');
        },
      },
      snap_face: {
        enter: () => log.push('snap_face:enter'),
        exit: () => log.push('snap_face:exit'),
      },
    },
  });

  assert.equal(coord.getMode(), 'idle');
  assert.equal(coord.isIdle(), true);

  coord.setMode('pose');
  assert.equal(coord.getMode(), 'pose');
  assert.equal(coord.isMode('pose'), true);

  // Entering snap_face from pose MUST invoke pose.exit strictly before snap_face.enter
  coord.setMode('snap_face');
  assert.equal(coord.getMode(), 'snap_face');
  assert.deepEqual(log, ['pose:enter', 'pose:exit', 'snap_face:enter']);

  // Mismatched expectedMode is ignored
  coord.exitMode('pose');
  assert.equal(coord.getMode(), 'snap_face');

  // Entering 'idle' cleanly exits active mode
  coord.setMode('idle');
  assert.equal(coord.getMode(), 'idle');
  assert.equal(coord.isIdle(), true);
  assert.deepEqual(log, ['pose:enter', 'pose:exit', 'snap_face:enter', 'snap_face:exit']);
}

// 13. Slice R5: settings_ui.js — printer-aware project sig, SSE echo deduplication, & zero dup snap-ring math
{
  const sigX1C = computeSettingsProjectSig({
    assembly_project_id: 'proj_abc',
    selected_printer_id: 'x1c_1',
  });
  const sigA1M = computeSettingsProjectSig({
    assembly_project_id: 'proj_abc',
    selected_printer_id: 'a1mini_1',
  });
  assert.notEqual(sigX1C, sigA1M, 'computeSettingsProjectSig must distinguish printers to invalidate preset backups');
  assert.match(sigX1C, /x1c_1/);
  assert.match(sigA1M, /a1mini_1/);

  // Behavioral check: SSE state echo during & after commit with same state_rev does NOT trigger double refresh()
  let curState = {
    active_plate_id: 'pl_1',
    selected_printer_id: 'x1c_1',
    assembly_project_id: 'proj_1',
    server_boot_id: 'boot_1',
    state_rev: 10,
  };
  let stateGets = 0;
  const ui = createSettingsUI({
    $: () => null,
    getState: () => curState,
    getSelectedPartInfo: () => null,
    apiGet: async (url) => {
      if (url.startsWith('/api/slicer/schema')) {
        return { ok: true, tabs: [], fields: [{ key: 'wall_loops', label: 'Walls', scopes: ['project'], tier: 'essential' }], presets: [] };
      }
      stateGets += 1;
      return { ok: true, plate_num: 1, project: { wall_loops: '2' }, project_modified: [], preset_defaults: { wall_loops: '2' }, sliced: true };
    },
    apiPost: async () => ({ ok: true, state: { ...curState, state_rev: curState.state_rev + 1 } }),
    toast: () => {},
    onStateUpdated: (st) => { curState = st; },
  });
  ui.setVisible(true);
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(stateGets, 1, 'Initial setVisible(true) loads slicer state once');

  // External SSE arrives at rev 11 -> refreshes once
  curState = { ...curState, state_rev: 11 };
  ui.onWorkspaceStateChanged(false);
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(stateGets, 2, 'New external state_rev 11 triggers refresh');

  // Duplicate SSE echo at rev 11 -> ignored!
  ui.onWorkspaceStateChanged(false);
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(stateGets, 2, 'Duplicate SSE echo at same state_rev 11 must be ignored');

  // Verify settings_ui.js debounces search (120ms) & updates #ss-scroll-body partially,
  // and that radial snap math is deduplicated to shared/cad_coords.js
  const webDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../workspace/web');
  const settingsSrc = fs.readFileSync(path.join(webDir, 'settings_ui.js'), 'utf8');
  assert.match(settingsSrc, /updateSearchBodyOnly/);
  assert.match(settingsSrc, /,\s*120\s*\)/);
  assert.match(settingsSrc, /inFlightCommits/);
  assert.match(settingsSrc, /lastHandledStateRev/);

  for (const rel of ['assembly_tools.js', 'plate_canvas_tools.js', 'three/viewport_input.js']) {
    const src = fs.readFileSync(path.join(webDir, rel), 'utf8');
    assert.match(src, /\bradialSnapStepDeg\b/, `${rel} must import radialSnapStepDeg from shared/cad_coords.js`);
    assert.doesNotMatch(src, /<\s*70\s*\?\s*45\s*:/, `${rel} must not duplicate inline 45/15/1 radial snap ternary`);
  }
}

// 14. Chunk 1 C1-1: settings_widgets.js — stride-aware variant-preserving array widgets
{
  // 1-filament x 2-variant array (P1S/X1C Standard + High Flow)
  assert.deepEqual(
    updateSlotArrayValue(['220', '220'], 1, 0, '235'),
    ['235', '235'],
    '1-fil x 2-var edit must preserve length 2 and update both variant entries',
  );

  // 2-filament x 2-variant array (length 4): edit logical slot 1 -> updates indices [2, 3], preserves slot 0 [0, 1]
  assert.deepEqual(
    updateSlotArrayValue(['220', '230', '240', '250'], 2, 1, '260'),
    ['220', '230', '260', '260'],
    '2-fil x 2-var edit on slot 1 must preserve length 4 and write across slot 1 variant slice',
  );
  assert.deepEqual(
    updateSlotArrayValue(['220', '230', '240', '250'], 2, 0, '215'),
    ['215', '215', '240', '250'],
    '2-fil x 2-var edit on slot 0 must preserve length 4 and leave slot 1 untouched',
  );

  // Non-divisible length (3 elements for 2 slots): never truncate trailing element!
  assert.deepEqual(
    updateSlotArrayValue(['220', '230', '240'], 2, 1, '235'),
    ['220', '235', '240'],
    'non-divisible array edit must not drop trailing elements',
  );

  // Render checks: 2 filaments with 4-element variant array displays cur[i * stride] (220 and 240, NOT 220 and 230!)
  const twoFils = [
    { index: 0, slot_num: 1, color: '#ff0000', type: 'PLA', name: 'F1' },
    { index: 1, slot_num: 2, color: '#0000ff', type: 'PETG', name: 'F2' },
  ];
  const filHtml = renderFieldControlHtml(
    { key: 'nozzle_temperature', type: 'per_filament_array', elem_type: 'int', unit: '°C' },
    ['220', '230', '240', '250'],
    { filaments: twoFils, nozzleCount: 1 },
  );
  assert.match(filHtml, /data-idx="0"[^>]*value="220"/);
  assert.match(filHtml, /data-idx="1"[^>]*value="240"/);

  // Per-extruder widget with 2 nozzles x 2 variants (length 4) displays cur[i * stride] (0.8 and 1.2)
  const extHtml = renderFieldControlHtml(
    { key: 'retraction_length', type: 'per_extruder_array', elem_type: 'float', unit: 'mm' },
    ['0.8', '0.9', '1.2', '1.3'],
    { filaments: twoFils, nozzleCount: 2 },
  );
  assert.match(extHtml, /data-idx="0"[^>]*value="0\.8"/);
  assert.match(extHtml, /data-idx="1"[^>]*value="1\.2"/);
}

// 15. Chunk 2 (C2-4, C2-6, C2-7, C2-9a): print_mesh buf_pose hash, fenced hidden_subregions, pending-queue undo, & resetNav drag rollback
{
  // C2-4: hashBufPose produces deterministic compact hashes that change whenever buf_pose changes
  const bp1 = { cx: 128, cy: 128, rot_z_deg: 0, scale: 1, scale_x: 1, scale_y: 1, scale_z: 1 };
  const bp2 = { cx: 140, cy: 128, rot_z_deg: 0, scale: 1, scale_x: 1, scale_y: 1, scale_z: 1 };
  const bp3 = { cx: 128, cy: 128, rot_z_deg: 90, scale: 1, scale_x: 1, scale_y: 1, scale_z: 1 };
  const bp4 = { cx: 128, cy: 128, rot_z_deg: 0, scale: 1, scale_x: 1, scale_y: 1, scale_z: 1.5 };
  assert.equal(hashBufPose(null), '');
  assert.ok(hashBufPose(bp1).length > 0);
  assert.equal(hashBufPose(bp1), hashBufPose({ ...bp1 }));
  assert.notEqual(hashBufPose(bp1), hashBufPose(bp2), 'hashBufPose must distinguish cx change');
  assert.notEqual(hashBufPose(bp1), hashBufPose(bp3), 'hashBufPose must distinguish rot_z_deg change');
  assert.notEqual(hashBufPose(bp1), hashBufPose(bp4), 'hashBufPose must distinguish scale_z change');

  const webDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../workspace/web');
  const appSrc = fs.readFileSync(path.join(webDir, 'app.js'), 'utf8');
  const vpSrc = fs.readFileSync(path.join(webDir, 'three/viewport_input.js'), 'utf8');

  // C2-4: print_mesh cache key and version query include hashBufPose(p.buf_pose)
  assert.match(appSrc, /hashBufPose\(p\.buf_pose\)/);
  assert.match(appSrc, /print_mesh:\$\{CACHE_SCHEMA_VER\}:\$\{vTag\}:\$\{pid\}/);

  // C2-6: persistHiddenSubRegionItems in subpart_drill.js captures origPlateId & origFile before enqueueAsmEdit and fences d.state
  const subSrc = fs.readFileSync(path.join(webDir, 'subpart_drill.js'), 'utf8');
  const persistIdx = subSrc.indexOf('async function persistHiddenSubRegionItems');
  const persistSnippet = subSrc.slice(persistIdx, persistIdx + 950);
  assert.ok(persistIdx > 0);
  assert.match(persistSnippet, /const origPlateId\s*=\s*state\?\.active_plate_id \|\| null;/);
  assert.match(persistSnippet, /const origFile\s*=\s*state\?\.file \|\| null;/);
  assert.ok(
    persistSnippet.indexOf('origPlateId') < persistSnippet.indexOf('enqueueAsmEdit'),
    'origPlateId must be captured before enqueueAsmEdit',
  );
  assert.match(persistSnippet, /plate_id:\s*origPlateId/);
  assert.match(persistSnippet, /if\s*\(d\.state\s*&&\s*curState\?\.file\s*===\s*origFile\)/);

  // C2-9a: triggerUndo awaits asmEditQueue when pendingAsmEditCount > 0 before checking can_undo / can_redo
  const undoIdx = appSrc.indexOf('async function triggerUndo');
  const undoSnippet = appSrc.slice(undoIdx, undoIdx + 950);
  assert.ok(undoIdx > 0);
  assert.match(undoSnippet, /if\s*\(pendingAsmEditCount\s*>\s*0\)/);
  assert.ok(
    undoSnippet.indexOf('await asmEditQueue') < undoSnippet.indexOf('state?.can_undo'),
    'triggerUndo must await asmEditQueue before checking state?.can_undo',
  );

  // C2-7: resetNav rolls back active part_drag & gizmo_drag BEFORE clearing this._nav
  const resetIdx = vpSrc.indexOf('const resetNav = () =>');
  const resetSnippet = vpSrc.slice(resetIdx, resetIdx + 550);
  assert.ok(resetIdx > 0);
  assert.match(resetSnippet, /rollbackActiveDrag\(this\._nav\)/);
  assert.ok(
    resetSnippet.indexOf('rollbackActiveDrag(this._nav)') < resetSnippet.indexOf('this._nav = null'),
    'resetNav must roll back active drags before nulling this._nav',
  );
  assert.match(vpSrc, /const rollbackActiveDrag\s*=\s*\(nav\)\s*=>/);
}

// 16. Chunk 3 (C3-4, C3-5, C3-6): writeQueue exclusive barrier coalescing, hasPendingPatch, preFetchState, & pendingExternalRefresh
{
  // C3-4 & C3-6: patch3 enqueued AFTER exclusive Cancel must NEVER coalesce into patch2 ahead of Cancel,
  // and hasPendingPatch() returns false when next pending item is exclusive.
  const order = [];
  const hasPatchSnapshots = [];
  let releaseFirst = null;
  const firstInFlight = new Promise((r) => { releaseFirst = r; });

  let q3;
  q3 = createSerializedWriteQueue(async (item) => {
    order.push(`patch:${item.patch.k}`);
    if (item.patch.k === '1') {
      await firstInFlight;
    }
    hasPatchSnapshots.push({
      after: item.patch.k,
      hasPending: q3.hasPending(),
      hasPendingPatch: q3.hasPendingPatch(),
    });
  });

  const p1 = q3.enqueue('t1', { k: '1' }); // immediately in-flight
  const p2 = q3.enqueue('t1', { k: '2' }); // queued before exclusive barrier
  const cancelP = q3.runExclusive(async () => {
    order.push('cancel');
  });
  const p3 = q3.enqueue('t1', { k: '3' }); // queued AFTER exclusive barrier — must NOT coalesce into p2!
  const p4 = q3.enqueue('t1', { k: '4' }); // queued AFTER p3 — SHOULD coalesce into p3 (still after cancel)

  releaseFirst();
  await Promise.all([p1, p2, cancelP, p3, p4]);

  assert.deepEqual(order, ['patch:1', 'patch:2', 'cancel', 'patch:4']);
  // After patch:1 completes, next pending item is patch:2 -> hasPendingPatch() === true
  assert.deepEqual(hasPatchSnapshots[0], { after: '1', hasPending: true, hasPendingPatch: true });
  // After patch:2 completes, next pending item is exclusive cancel -> hasPending() === true, hasPendingPatch() === false!
  assert.deepEqual(hasPatchSnapshots[1], { after: '2', hasPending: true, hasPendingPatch: false });
  // After patch:4 completes, queue is empty -> both false
  assert.deepEqual(hasPatchSnapshots[2], { after: '4', hasPending: false, hasPendingPatch: false });

  // C3-5: Behavioral check that refresh() records preFetchState (captured BEFORE GET /api/slicer/state),
  // so an SSE advancing state_rev during the GET is NOT erroneously marked as already handled.
  let curState = {
    active_plate_id: 'pl_1',
    selected_printer_id: 'x1c_1',
    assembly_project_id: 'proj_1',
    server_boot_id: 'boot_1',
    state_rev: 20,
  };
  let releaseStateGet = null;
  let stateGets = 0;
  const ui = createSettingsUI({
    $: () => null,
    getState: () => curState,
    getSelectedPartInfo: () => null,
    apiGet: async (url) => {
      if (url.startsWith('/api/slicer/schema')) {
        return { ok: true, tabs: [], fields: [{ key: 'wall_loops', label: 'Walls', scopes: ['project'], tier: 'essential' }], presets: [] };
      }
      stateGets += 1;
      if (stateGets === 1) {
        await new Promise((r) => { releaseStateGet = r; });
      }
      return { ok: true, plate_num: 1, project: { wall_loops: '2' }, project_modified: [], preset_defaults: { wall_loops: '2' }, sliced: true };
    },
    apiPost: async () => ({ ok: true, state: { ...curState, state_rev: curState.state_rev + 1 } }),
    toast: () => {},
    onStateUpdated: (st) => { curState = st; },
  });

  ui.setVisible(true);
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(stateGets, 1);
  // Advance curState to rev 21 BEFORE the rev-20 GET finishes
  curState = { ...curState, state_rev: 21 };
  releaseStateGet();
  await new Promise((r) => setTimeout(r, 10));
  // Now notify onWorkspaceStateChanged for rev 21 -> must NOT be dropped as duplicate echo!
  ui.onWorkspaceStateChanged(false);
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(stateGets, 2, 'rev 21 arrived during rev 20 fetch; preFetchState capture must ensure rev 21 still refreshes');

  // C3-4, C3-5, C3-6 static source guards in settings_ui.js
  const webDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../workspace/web');
  const settingsSrc = fs.readFileSync(path.join(webDir, 'settings_ui.js'), 'utf8');
  assert.match(settingsSrc, /const preFetchState\s*=\s*getState\(\);/);
  assert.match(settingsSrc, /recordHandledStateRev\(preFetchState\);/);
  assert.match(settingsSrc, /let pendingExternalRefresh\s*=\s*false;/);
  assert.match(settingsSrc, /if\s*\(!isDuplicateStateEcho\(st\)\)\s*pendingExternalRefresh\s*=\s*true;/);
  assert.match(settingsSrc, /!writeQueue\.hasPendingPatch\(\)/);
  assert.match(settingsSrc, /const editsToRevert\s*=\s*new Map\(sessionEdits\);/);
  assert.match(settingsSrc, /const presetBackupToRevert\s*=\s*sessionPresetBackup;/);
  assert.match(settingsSrc, /sessionEdits\.clear\(\);\s*sessionPresetBackup\s*=\s*null;/);
  assert.match(settingsSrc, /if\s*\(!sessionEdits\.has\(rId\)\)/);
}

// 17. Round 2 Closure Fixes (R2-claude-1/R2-codex-7, R2-codex-4, R2-codex-5)
{
  const webDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../workspace/web');
  const settingsSrc = fs.readFileSync(path.join(webDir, 'settings_ui.js'), 'utf8');
  const vpSrc = fs.readFileSync(path.join(webDir, 'three/viewport_input.js'), 'utf8');
  const toolsSrc = fs.readFileSync(path.join(webDir, 'assembly_tools.js'), 'utf8');
  const appSrc = fs.readFileSync(path.join(webDir, 'app.js'), 'utf8');

  // R2-claude-1 + R2-codex-7: cancelSessionEdits clears sessionEdits/sessionPresetBackup at click time
  // before runExclusive, so post-Cancel edits are never deleted by Cancel completion, and restores on failure.
  const cancelIdx = settingsSrc.indexOf('async function cancelSessionEdits()');
  const cancelSnippet = settingsSrc.slice(cancelIdx, cancelIdx + 4200);
  assert.ok(cancelIdx > 0);
  assert.ok(
    cancelSnippet.indexOf('sessionEdits.clear()') < cancelSnippet.indexOf('writeQueue.runExclusive'),
    'cancelSessionEdits must clear sessionEdits before enqueueing runExclusive',
  );
  assert.ok(
    cancelSnippet.indexOf('sessionPresetBackup = null') < cancelSnippet.indexOf('writeQueue.runExclusive'),
    'cancelSessionEdits must clear sessionPresetBackup before enqueueing runExclusive',
  );
  assert.match(cancelSnippet, /catch\s*\(err\)\s*\{[\s\S]*if\s*\(sessionProjectSig\s*===\s*cancelSig\)[\s\S]*sessionEdits\.set\(rId,\s*rec\)/);

  // R2-codex-4: rollbackActiveDrag calls onGizmoDragCancel (falling back to onGizmoDragEnd),
  // assembly_tools.js implements & exports handleGizmoDragCancel, and app.js wires it on both views.
  const rbIdx = vpSrc.indexOf('const rollbackActiveDrag = (nav) =>');
  const rbSnippet = vpSrc.slice(rbIdx, rbIdx + 650);
  assert.ok(rbIdx > 0);
  assert.match(rbSnippet, /typeof this\.cb\.onGizmoDragCancel === 'function'/);
  assert.match(rbSnippet, /this\.cb\.onGizmoDragCancel\(nav\.axis\)/);
  assert.match(rbSnippet, /this\.cb\.onGizmoDragEnd\?\.\(nav\.axis\)/);

  const gCancelIdx = toolsSrc.indexOf('function handleGizmoDragCancel()');
  const gCancelSnippet = toolsSrc.slice(gCancelIdx, gCancelIdx + 400);
  assert.ok(gCancelIdx > 0);
  assert.match(gCancelSnippet, /poseQuat\.copy\(poseDragBaseQuat\)/);
  assert.match(gCancelSnippet, /poseDz\s*=\s*poseDragBaseDz/);
  assert.match(gCancelSnippet, /applyLivePosePreview\(\)/);
  assert.match(toolsSrc, /\bhandleGizmoDragCancel,/);
  const gizmoCancelWirings = appSrc.match(/onGizmoDragCancel:\s*\(axis\)\s*=>\s*asmTools\?\.handleGizmoDragCancel\?\.\(axis\)/g) || [];
  assert.equal(gizmoCancelWirings.length, 2, 'app.js must wire onGizmoDragCancel on both asmView and printView');

  // R2-codex-5: updateUndoRedoBtns includes pendingAsmEditCount > 0 and enqueueAsmEdit updates buttons on enqueue/finish
  const undoBtnIdx = appSrc.indexOf('function updateUndoRedoBtns()');
  const undoBtnSnippet = appSrc.slice(undoBtnIdx, undoBtnIdx + 700);
  assert.ok(undoBtnIdx > 0);
  assert.match(undoBtnSnippet, /state\?\.can_undo\s*\|\|\s*pendingAsmEditCount\s*>\s*0/);
  const enqIdx = appSrc.indexOf('function enqueueAsmEdit(fn)');
  const enqSnippet = appSrc.slice(enqIdx, enqIdx + 350);
  assert.ok(enqIdx > 0);
  assert.equal((enqSnippet.match(/updateUndoRedoBtns\(\)/g) || []).length, 2);
}

// 18. Slice F2: All-fleet printer SVG silhouettes, Z-height scale guard, & incremental dashboard DOM patching
{
  const webDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../workspace/web');

  // 18a. printerAssetForModel across all 16 Bambu Lab models (+ raw label variations & fallback)
  const expectedFleetAssets = [
    ['A1_MINI', '/assets/printer-a1-mini.svg'],
    ['A1 mini', '/assets/printer-a1-mini.svg'],
    ['Bambu Lab A1 mini 0.4 nozzle', '/assets/printer-a1-mini.svg'],
    ['A1', '/assets/printer-a1.svg'],
    ['A2L', '/assets/printer-a1.svg'],
    ['P1P', '/assets/printer-p1s.svg'],
    ['P1S', '/assets/printer-p1s.svg'],
    ['P2S', '/assets/printer-p1s.svg'],
    ['P3C', '/assets/printer-p3c.svg'],
    ['X1', '/assets/printer-x1c.svg'],
    ['X1C', '/assets/printer-x1c.svg'],
    ['Bambu Lab X1 Carbon', '/assets/printer-x1c.svg'],
    ['X1E', '/assets/printer-x1c.svg'],
    ['X2D', '/assets/printer-x1c.svg'],
    ['H2S', '/assets/printer-h2d.svg'],
    ['H2D', '/assets/printer-h2d.svg'],
    ['H2D_PRO', '/assets/printer-h2d.svg'],
    ['H2D Pro', '/assets/printer-h2d.svg'],
    ['H2C', '/assets/printer-h2d.svg'],
    ['H3C', '/assets/printer-h3c.svg'],
    ['', '/assets/printer-p1s.svg'],
    [null, '/assets/printer-p1s.svg'],
    ['Unknown Future Model', '/assets/printer-p1s.svg'],
  ];
  const seenAssets = new Set();
  for (const [model, expected] of expectedFleetAssets) {
    const got = printerAssetForModel(model);
    assert.equal(got, expected, `printerAssetForModel(${JSON.stringify(model)}) expected ${expected}, got ${got}`);
    seenAssets.add(got);
  }
  assert.equal(seenAssets.size, 7, 'All 7 printer silhouette SVG families must be covered');
  for (const relAsset of seenAssets) {
    assert.match(relAsset, /^\/assets\/printer-[a-z0-9-]+\.svg$/);
    const fullPath = path.join(webDir, relAsset.replace(/^\//, ''));
    assert.ok(fs.existsSync(fullPath), `Referenced printer silhouette SVG missing on disk: ${fullPath}`);
    const svgText = fs.readFileSync(fullPath, 'utf8');
    assert.match(svgText, /<svg\b[^>]*viewBox="0 0 120 120"/, `${relAsset} must contain valid <svg viewBox="0 0 120 120">`);
    assert.match(svgText, /<\/svg>\s*$/, `${relAsset} must close </svg> cleanly`);
  }

  // 18b. checkScaleZLimit (below limit, exact limit, exceeding limit with exact fitFactor & overByMm, invalid inputs)
  assert.deepEqual(checkScaleZLimit(120, 180), { exceeds: false, maxZMm: 180, overByMm: 0, fitFactor: 1 });
  assert.deepEqual(checkScaleZLimit(180, 180), { exceeds: false, maxZMm: 180, overByMm: 0, fitFactor: 1 });
  assert.deepEqual(checkScaleZLimit(250, 250), { exceeds: false, maxZMm: 250, overByMm: 0, fitFactor: 1 });

  const overA1m = checkScaleZLimit(200, 180);
  assert.equal(overA1m.exceeds, true);
  assert.equal(overA1m.maxZMm, 180);
  assert.equal(overA1m.overByMm, 20);
  assert.ok(Math.abs(overA1m.fitFactor - 0.9) < 1e-9);

  const overP1s = checkScaleZLimit(275.5, 250);
  assert.equal(overP1s.exceeds, true);
  assert.equal(overP1s.maxZMm, 250);
  assert.equal(overP1s.overByMm, 25.5);
  assert.ok(Math.abs(overP1s.fitFactor - (250 / 275.5)) < 1e-9);
  // Applying fitFactor brings height cleanly within limit
  assert.equal(checkScaleZLimit(275.5 * overP1s.fitFactor, 250).exceeds, false);

  assert.deepEqual(checkScaleZLimit(200, null), { exceeds: false, maxZMm: null, overByMm: 0, fitFactor: 1 });
  assert.deepEqual(checkScaleZLimit(0, 250), { exceeds: false, maxZMm: 250, overByMm: 0, fitFactor: 1 });

  // 18c. Static checks: dashboard_ui.js incremental DOM patching & printerAssetForModel wiring, plate_canvas_tools.js Z guard
  const dashSrc = fs.readFileSync(path.join(webDir, 'dashboard_ui.js'), 'utf8');
  assert.match(dashSrc, /\bconst renderTopoKey\s*=/, 'dashboard_ui.js must compute renderTopoKey');
  assert.match(dashSrc, /if\s*\(renderedTopoKey === renderTopoKey && el\.querySelector\('\.db-shell'\)\)/, 'dashboard_ui.js must patch DOM in place when renderTopoKey is unchanged');
  assert.match(dashSrc, /renderedTopoKey\s*=\s*renderTopoKey;/, 'dashboard_ui.js must record renderedTopoKey after full render');
  for (const liveKey of [
    'status-dot', 'head-state', 'prog-pct', 'prog-fill', 'layer', 'remaining', 'eta',
    'temp-ribbon', 'light-btn', 'speed-btn', 'plug-sub', 'tray-sub',
  ]) {
    assert.ok(dashSrc.includes(`data-db-live="${liveKey}"`), `dashboard_ui.js missing data-db-live="${liveKey}" hook`);
  }
  assert.ok(dashSrc.includes("liveKey: 'temp-opt-nozzle'"), 'dashboard_ui.js must wire options_grid temp tiles');
  assert.ok(dashSrc.includes("gridId: 'temps'"), 'dashboard_ui.js must reuse options_grid for Temperatures');
  assert.ok(dashSrc.includes("gridId: 'presets'"), 'dashboard_ui.js must scope presets options_grid');
  assert.ok(dashSrc.includes('data-batch-select="'), 'dashboard_ui.js must expose single Select toggle for rack AMS');
  assert.ok(dashSrc.includes('data-batch-run="load:'), 'dashboard_ui.js must expose Load button in multi-select footer');
  assert.ok(dashSrc.includes('data-batch-run="unload:'), 'dashboard_ui.js must expose Unload button in multi-select footer');
  assert.match(dashSrc, /\bprinterAssetForModel\(pr\.model\)/);

  // 18d. 3-tier dashboard & P3C/H3C batch load/unload helpers
  assert.equal(amsUnitLabel({ id: 32, ams_type_name: 'ams_3h' }), 'AMS 3H Rack');
  assert.equal(amsUnitLabel({ id: 33, ams_type_name: 'ams_3p' }), 'AMS 3P Rack');
  assert.equal(amsUnitLabel({ id: 0, ams_type_name: 'ams_2_pro' }), 'AMS A (2 Pro)');
  assert.equal(amsUnitLabel({ id: 128, ams_type_name: 'ams_ht' }), 'AMS HT 1');

  const rackLoaded = { slot: 'A1', material: 'PLA', color_hex: '#FF0000', in_hotend: true };
  const rackStandby = { slot: 'A2', material: 'PETG', color_hex: '#00FF00', in_hotend: false };
  const extSpool = { slot: 'EXT', material: 'PLA', color_hex: '#888888' };
  assert.equal(batchSlotEligibility(rackLoaded, 'batch_unload').canSelect, true);
  assert.equal(batchSlotEligibility(rackStandby, 'batch_unload').canSelect, false);
  assert.equal(batchSlotEligibility(rackLoaded, 'batch_load').canSelect, false);
  assert.equal(batchSlotEligibility(rackStandby, 'batch_load').canSelect, true);
  assert.equal(batchSlotEligibility(extSpool, 'batch_load').canSelect, false);
  assert.deepEqual(
    partitionSelectedBatchSlots([rackLoaded, rackStandby, extSpool], new Set(['A1', 'A2', 'EXT'])),
    { loadable: ['A2'], unloadable: ['A1'] },
  );

  assert.equal(formatTempTileSummary(24.4, 0), '24° · Off');
  assert.equal(formatTempTileSummary(215.2, 220), '215° → 220°C');
  assert.equal(formatTempTileSummary(38.6, 0, { offLabel: null }), '39°C');
  assert.equal(formatTempTileSummary(null, 0, { offLabel: null }), '—');
  const rib = formatTempRibbonParts(
    { nozzle: 24, nozzle_target: 0, nozzle_right: 25, nozzle_right_target: 210, bed: 60, bed_target: 60, chamber: 35, chamber_target: 0, chamber_source: 'sidecar' },
    [
      { id: 'c', label: 'Chamber', placement: 'both', bind: 'chamber_temp', value: 35, display: '35°C', available: true },
      { id: 'rh', label: 'RH', placement: 'both', bind: null, value: 22, display: '22%', available: true },
      { id: 'pw', label: 'Power', placement: 'tile', bind: 'plug_power_w', value: 140, display: '140 W', available: true },
      { id: 'dr', label: 'Door', placement: 'ribbon', bind: null, value: null, display: 'Open', available: true, alert: true },
    ],
  );
  assert.deepEqual(rib.map((x) => [x.label, x.value, x.heating]), [
    ['L', '24°', false],
    ['R', '25°→210°', true],
    ['Bed', '60°→60°', true],
    ['Chamber', '35°', false],
    ['RH', '22%', false],
    ['Door', 'Open', true],
  ]);
  // Tile-only sidecar chamber_temp binding must NOT leak into the ribbon (even if a non-numeric ribbon chamber sensor precedes it)
  const ribTileOnly = formatTempRibbonParts(
    { nozzle: 24, bed: 60, chamber: 35, chamber_source: 'sidecar' },
    [
      { id: 'c-bad', label: 'Bad', placement: 'ribbon', bind: 'chamber_temp', value: null, display: 'Error', available: true },
      { id: 'c', label: 'Chamber', placement: 'tile', bind: 'chamber_temp', value: 35, display: '35°C', available: true },
    ],
  );
  assert.deepEqual(ribTileOnly.map((x) => x.label), ['Nozzle', 'Bed', 'Bad']);
  // Ribbon-only sensors remain visible when printer is disconnected
  const ribOffline = formatTempRibbonParts(
    { nozzle: null, bed: null, chamber: null },
    [{ id: 'dr', label: 'Door', placement: 'ribbon', bind: null, display: 'Open', available: true, alert: true }],
    { connected: false },
  );
  assert.deepEqual(ribOffline, [{ label: 'Door', value: 'Open', heating: true }]);
  const tiles = selectDashboardTileSensors([
    { id: 'c', entity_id: 'sensor.t', placement: 'both', label: 'Chamber', display: '35°C' },
    { id: 'dr', entity_id: 'binary_sensor.door', placement: 'ribbon', label: 'Door', display: 'Open' },
    { id: 'pw', entity_id: 'sensor.p', placement: 'tile', label: 'Power', display: '140 W' },
  ]);
  assert.deepEqual(tiles.map((t) => [t.id, t.display]), [['c', '35°C'], ['pw', '140 W']]);
  const matched = amsUnitsForGroup(
    { key: 'RACK', trays: [{ slot: 'A1', unit_id: 33 }] },
    [{ id: 33, ams_type_name: 'ams_3p', is_rack: true }],
  );
  assert.equal(matched.length, 1);
  assert.equal(matched[0].id, 33);

  const printSrc = fs.readFileSync(path.join(webDir, 'print_ui.js'), 'utf8');
  assert.match(printSrc, /\bprinterAssetForModel\(pr\.model\)/);
  assert.match(printSrc, /\bprinterAssetForModel\(p\.model\)/);

  const appSrc = fs.readFileSync(path.join(webDir, 'app.js'), 'utf8');
  assert.match(appSrc, /\bprinterAssetForModel\(/);

  const toolsSrc = fs.readFileSync(path.join(webDir, 'plate_canvas_tools.js'), 'utf8');
  assert.match(toolsSrc, /\bcheckScaleZLimit\(/);
  assert.match(toolsSrc, /id="scale-fit-z"/);
  assert.match(toolsSrc, /Exceeds Z limit/);
}

// 19. three/mesh_subparts.js — buildUniqueWireEdges & analyzeMeshHealth (micro-facets, slivers, micro-creases, open edges)
{
  const makeGeom = (tris) => {
    const arr = new Float32Array(tris.length * 9);
    for (let i = 0; i < tris.length; i++) {
      const [a, b, c] = tris[i];
      arr.set([a[0], a[1], a[2], b[0], b[1], b[2], c[0], c[1], c[2]], i * 9);
    }
    return { attributes: { position: { array: arr, count: tris.length * 3 } } };
  };

  // 19a. Clean watertight 10x10x10 mm cube: 12 tris, 18 unique edges, 0 defects
  const s = 10;
  const cubeTris = [
    // +Z
    [[0, 0, s], [s, 0, s], [s, s, s]], [[0, 0, s], [s, s, s], [0, s, s]],
    // -Z
    [[s, 0, 0], [0, 0, 0], [0, s, 0]], [[s, 0, 0], [0, s, 0], [s, s, 0]],
    // +X
    [[s, 0, s], [s, 0, 0], [s, s, 0]], [[s, 0, s], [s, s, 0], [s, s, s]],
    // -X
    [[0, 0, 0], [0, 0, s], [0, s, s]], [[0, 0, 0], [0, s, s], [0, s, 0]],
    // +Y
    [[0, s, s], [s, s, s], [s, s, 0]], [[0, s, s], [s, s, 0], [0, s, 0]],
    // -Y
    [[0, 0, 0], [s, 0, 0], [s, 0, s]], [[0, 0, 0], [s, 0, s], [0, 0, s]],
  ];
  const cubeGeo = makeGeom(cubeTris);
  const cubeEdges = buildUniqueWireEdges(cubeGeo);
  assert.equal(cubeEdges.length / 6, 18, 'Watertight cube must deduplicate 36 half-edges into 18 unique edges');
  const cubeHealth = analyzeMeshHealth(cubeGeo);
  assert.equal(cubeHealth.stats.nTris, 12);
  assert.equal(cubeHealth.stats.microFacetCount, 0);
  assert.equal(cubeHealth.stats.sliverCount, 0);
  assert.equal(cubeHealth.stats.microCreaseEdges, 0);
  assert.equal(cubeHealth.stats.openEdges, 0);
  assert.equal(cubeHealth.stats.nonManifoldEdges, 0);

  // 19b. Synthetic defects: 1 micro-facet (0.045 mm²), 1 needle sliver (20mm x 0.05mm), 2 adjacent tris with 3° micro-crease
  const rad3 = (3 * Math.PI) / 180;
  const defectGeo = makeGeom([
    // Tri 0: micro-facet (0.3 x 0.3 / 2 = 0.045 mm², equilateral-ish aspect < 12)
    [[0, 0, 0], [0.3, 0, 0], [0.15, 0, 0.3]],
    // Tri 1: needle sliver (base 20mm, height 0.05mm -> aspect 400 >> 12)
    [[5, 0, 0], [25, 0, 0], [15, 0, 0.05]],
    // Tri 2 & Tri 3: share edge (0,10,0)-(10,10,0) with 3° dihedral ripple
    [[0, 10, 0], [10, 10, 0], [5, 10, 10]],
    [[10, 10, 0], [0, 10, 0], [5, 10 + Math.sin(rad3) * 10, -Math.cos(rad3) * 10]],
  ]);
  const dh = analyzeMeshHealth(defectGeo);
  assert.equal(dh.triClass[0], MESH_HEALTH_CLASS.MICRO_FACET);
  assert.equal(dh.triClass[1], MESH_HEALTH_CLASS.SLIVER);
  assert.equal(dh.triClass[2], MESH_HEALTH_CLASS.CLEAN);
  assert.equal(dh.triClass[3], MESH_HEALTH_CLASS.CLEAN);
  assert.equal(dh.stats.microFacetCount, 1);
  assert.equal(dh.stats.sliverCount, 1);
  assert.equal(dh.stats.microCreaseEdges, 1, '3° dihedral seam between tri 2 and tri 3 must register as a micro-crease');
  assert.equal(dh.microCreasePositions.length, 6);
  assert.equal(dh.stats.openEdges, 10, '4 open triangles sharing 1 interior edge have 10 open boundary edges');
  assert.equal(dh.defectEdgePositions.length, 60);

  // 20. three/mesh_subparts.js — getMeshSnapFeatures (corners, collinear-merged edges, midpoints, circular holes)
  const cubeSnap = getMeshSnapFeatures(cubeGeo);
  assert.equal(cubeSnap.corners.length, 8, '10x10x10 cube must expose exactly 8 true corners');
  assert.equal(cubeSnap.edges.length, 12, '10x10x10 cube must expose 12 sharp CAD edges (excluding 6 flat diagonals)');
  assert.equal(cubeSnap.circles.length, 0);
  for (const e of cubeSnap.edges) {
    assert.ok(Math.abs(e.len - 10) < 1e-4, `Expected 10mm cube edge, got ${e.len}`);
  }

  // 20b. Split collinear edge on a flat plate (20x10 rectangle split at x=10 along y=0): must merge into one 20mm edge, 4 corners (not 5!)
  const splitRectGeo = makeGeom([
    [[0, 0, 0], [10, 0, 0], [0, 0, 10]],
    [[10, 0, 0], [20, 0, 0], [20, 0, 10]],
    [[10, 0, 0], [20, 0, 10], [0, 0, 10]],
  ]);
  const splitSnap = getMeshSnapFeatures(splitRectGeo);
  assert.equal(splitSnap.corners.length, 4, 'Collinear mid-edge split vertex must NOT create a bogus 5th corner');
  assert.equal(splitSnap.edges.length, 4, 'Split collinear boundary edges must merge into 4 logical rectangle edges');
  const longEdges = splitSnap.edges.filter((e) => Math.abs(e.len - 20) < 1e-4);
  assert.equal(longEdges.length, 2, 'Both 20mm edges must be merged cleanly');
  assert.ok(longEdges.some((e) => Math.abs(e.mid[0] - 10) < 1e-4 && Math.abs(e.mid[2]) < 1e-4), 'Merged 20mm edge midpoint must sit at x=10');

  // 20c. 24-segment cylinder (R=6mm, H=10mm): must detect top & bottom circular rims with radius ~6mm and center (0, 0/10, 0)
  const cylTris = [];
  const segs = 24;
  const R = 6;
  const H = 10;
  for (let i = 0; i < segs; i++) {
    const a0 = (i / segs) * Math.PI * 2;
    const a1 = ((i + 1) / segs) * Math.PI * 2;
    const x0 = Math.cos(a0) * R, z0 = Math.sin(a0) * R;
    const x1 = Math.cos(a1) * R, z1 = Math.sin(a1) * R;
    // Side quad
    cylTris.push([[x0, 0, z0], [x1, 0, z1], [x1, H, z1]]);
    cylTris.push([[x0, 0, z0], [x1, H, z1], [x0, H, z0]]);
    // Top cap
    cylTris.push([[0, H, 0], [x1, H, z1], [x0, H, z0]]);
    // Bottom cap
    cylTris.push([[0, 0, 0], [x0, 0, z0], [x1, 0, z1]]);
  }
  const cylSnap = getMeshSnapFeatures(makeGeom(cylTris));
  assert.equal(cylSnap.circles.length, 2, 'Cylinder must detect 2 circular rims (top & bottom)');
  for (const c of cylSnap.circles) {
    assert.ok(Math.abs(c.radius - 6) < 0.05, `Expected circle radius 6mm, got ${c.radius}`);
    assert.ok(Math.abs(c.center[0]) < 0.05 && Math.abs(c.center[2]) < 0.05, `Circle center X/Z must be ~0, got ${c.center}`);
  }
}

// 21. Smooth touch drag lift, shrunk pin head, optimistic pin delete, & measure probe plate-axis alignment
{
  const {
    TOUCH_DRAG_LIFT_PX,
    TOUCH_DRAG_LIFT_MS,
    touchDragLiftPx,
    applyPlateAxisAlignment,
  } = await import('../workspace/web/shared/cad_coords.js');

  // 21a. Touch drag lift starts at 0, eases smoothly upward, and settles at 40px (~1cm lower than old 78px)
  assert.equal(TOUCH_DRAG_LIFT_PX, 40);
  assert.equal(touchDragLiftPx(0), 0);
  const midLift = touchDragLiftPx(TOUCH_DRAG_LIFT_MS / 2);
  assert.ok(midLift > 25 && midLift < 40, `Expected ease-out-cubic midpoint > 25px, got ${midLift}`);
  assert.equal(touchDragLiftPx(TOUCH_DRAG_LIFT_MS), 40);
  assert.equal(touchDragLiftPx(999), 40);

  // 21b. applyPlateAxisAlignment along a snapped straight edge parallel to Y
  const edgeSnap = applyPlateAxisAlignment({
    candidateCad: [50, 43.1, 10],
    otherCad: [10, 42, 10],
    edgeCadA: [50, 0, 10],
    edgeCadB: [50, 100, 10],
    normalCad: [0, 0, 1],
    tolMm: 2.0,
  });
  assert.ok(edgeSnap, 'Expected Y-axis alignment along edge');
  assert.deepEqual(edgeSnap.pointCad, [50, 42, 10]);
  assert.ok(edgeSnap.alignedAxes.includes('Y'), `Expected Y in alignedAxes, got ${edgeSnap.alignedAxes}`);

  // 21c. applyPlateAxisAlignment on a horizontal top surface
  const surfSnap = applyPlateAxisAlignment({
    candidateCad: [65, 31.2, 10],
    otherCad: [20, 30, 10],
    normalCad: [0, 0, 1],
    tolMm: 2.0,
  });
  assert.ok(surfSnap, 'Expected surface plate-axis alignment');
  assert.deepEqual(surfSnap.pointCad, [65, 30, 10]);
  assert.ok(surfSnap.alignedAxes.includes('Y'));

  // 21d. applyPlateAxisAlignment on a sloped face preserves plane equation dot(p - cand, n) == 0
  const slopeN = [0, Math.SQRT1_2, Math.SQRT1_2];
  const slopeSnap = applyPlateAxisAlignment({
    candidateCad: [21.1, 40, 20],
    otherCad: [20, 10, 10],
    normalCad: slopeN,
    tolMm: 2.0,
  });
  assert.ok(slopeSnap, 'Expected X-axis alignment on sloped face');
  assert.equal(slopeSnap.pointCad[0], 20);
  const planeErr = (slopeSnap.pointCad[0] - 21.1) * slopeN[0]
    + (slopeSnap.pointCad[1] - 40) * slopeN[1]
    + (slopeSnap.pointCad[2] - 20) * slopeN[2];
  assert.ok(Math.abs(planeErr) < 1e-3, `Aligned point drifted off sloped face by ${planeErr}`);

  // 21e. Outside tolerance returns null
  const miss = applyPlateAxisAlignment({
    candidateCad: [65, 45, 10],
    otherCad: [20, 30, 25],
    normalCad: [0, 0, 1],
    tolMm: 2.0,
  });
  assert.equal(miss, null, 'Points far from all plate axes must not align');

  // 21f. Static verification: smaller pin head & instant optimistic pin deletion
  const avSrc = fs.readFileSync(path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../workspace/web/assembly_view.js'), 'utf8');
  assert.ok(avSrc.includes('new THREE.SphereGeometry(1.04,'), 'Expected shrunk 1.04-radius pin head geometry');
  const pcSrc = fs.readFileSync(path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../workspace/web/pin_controller.js'), 'utf8');
  const delBody = pcSrc.slice(pcSrc.indexOf('async function deletePinById'), pcSrc.indexOf('async function deletePendingPin'));
  assert.ok(delBody.indexOf('renderPins()') > 0 && delBody.indexOf('renderPins()') < delBody.indexOf('await apiDelete'), 'deletePinById must optimistically renderPins() before awaiting apiDelete');
}

// 22. Unified Top Toast/Pill & Bottom Canvas Toolbar Design Patterns
{
  const webDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../workspace/web');
  const html = fs.readFileSync(path.join(webDir, 'index.html'), 'utf8');
  const css = fs.readFileSync(path.join(webDir, 'styles.css'), 'utf8');

  // 22a. Top toast & all canvas top status pills use the shared .canvas-top-pill pattern
  const topStackStart = html.indexOf('id="canvas-top-stack"');
  const bottomDockStart = html.indexOf('id="canvas-bottom-dock"');
  assert.ok(topStackStart > 0 && bottomDockStart > topStackStart, 'Expected #canvas-top-stack and #canvas-bottom-dock in index.html');
  const topStackSlice = html.slice(topStackStart, bottomDockStart);
  for (const id of ['viol-revisit-pill', 'autoslice-pill', 'z-rot-hud', 'gesture-pill']) {
    const re = new RegExp(`id="${id}"[^>]*class="[^"]*canvas-top-pill`);
    assert.ok(re.test(topStackSlice), `Top status pill #${id} must live in #canvas-top-stack and use .canvas-top-pill`);
  }
  assert.ok(/id="toast"[^>]*class="[^"]*canvas-top-pill/.test(html), '#toast must use .canvas-top-pill');

  // 22b. All bottom canvas toolbars (including Mesh Health/Wireframe #mesh-stats-pill) live in #canvas-bottom-dock and share .canvas-bottom-bar
  const bottomDockEnd = html.indexOf('id="canvas-progress"', bottomDockStart);
  assert.ok(bottomDockEnd > bottomDockStart);
  const bottomDockSlice = html.slice(bottomDockStart, bottomDockEnd);
  for (const id of [
    'save-error-bar',
    'violation-bar',
    'mesh-stats-pill',
    'measure-bar',
    'asm-steps-bar',
    'asm-snap-bar',
    'dup-dock',
    'scale-dock',
    'asm-pose-dock',
    'print-bulk-chip',
    'sel-float-chip',
  ]) {
    const re = new RegExp(`id="${id}"[^>]*class="[^"]*canvas-bottom-bar`);
    assert.ok(re.test(bottomDockSlice), `Bottom toolbar #${id} must live in #canvas-bottom-dock and use .canvas-bottom-bar`);
  }
  assert.ok(!topStackSlice.includes('mesh-stats-pill'), '#mesh-stats-pill must be a bottom toolbar, not a top toast');

  // 22c. Shared CSS design tokens and touch-action isolation exist
  for (const tok of ['--top-pill-top:', '--top-pill-bg:', '--bottom-bar-b:', '--bottom-bar-bg:', '--bottom-bar-radius:']) {
    assert.ok(css.includes(tok), `Expected shared CSS token ${tok}`);
  }
  assert.ok(css.includes('.canvas-bottom-bar, .canvas-top-pill'), 'Expected touch-action: none to cover .canvas-bottom-bar and .canvas-top-pill');
}

// 23. Universal UI Overlay Scroll, Wheel & Gesture Shield (ui_motion.js)
{
  const makeNode = (opts = {}) => ({
    nodeType: 1,
    parentElement: opts.parent || null,
    scrollTop: opts.scrollTop ?? 0,
    scrollLeft: opts.scrollLeft ?? 0,
    scrollHeight: opts.scrollHeight ?? 200,
    clientHeight: opts.clientHeight ?? 200,
    scrollWidth: opts.scrollWidth ?? 200,
    clientWidth: opts.clientWidth ?? 200,
    _style: { overflowY: opts.overflowY || 'visible', overflowX: opts.overflowX || 'visible' },
    _matches: opts.matches || '',
    _closest: opts.closest || '',
    matches(sel) { return Boolean(this._matches && sel.includes(this._matches)); },
    closest(sel) { return this._closest && sel.includes(this._closest) ? this : null; },
  });
  const styleOf = (el) => el._style;

  // Nested DOM: rightPanel -> settingsPane -> scrollBody -> row
  const rightPanel = makeNode({ matches: '#right-panel', overflowY: 'hidden' });
  const settingsPane = makeNode({ parent: rightPanel, overflowY: 'hidden' });
  const scrollBody = makeNode({
    parent: settingsPane,
    overflowY: 'auto',
    scrollTop: 0,
    clientHeight: 500,
    scrollHeight: 1400,
  });
  const row = makeNode({ parent: scrollBody });

  // At top (scrollTop=0): scrolling UP past top (scrollDeltaY < 0) MUST be blocked
  assert.equal(canAncestorConsumeScroll(row, null, 0, -10, styleOf), false, 'Overscroll past top must not chain to canvas/document');
  // At top (scrollTop=0): scrolling DOWN into list (scrollDeltaY > 0) MUST be allowed
  assert.equal(canAncestorConsumeScroll(row, null, 0, 10, styleOf), true, 'Scrolling down from top must be allowed');
  // Mid-list: both UP and DOWN allowed
  scrollBody.scrollTop = 300;
  assert.equal(canAncestorConsumeScroll(row, null, 0, -10, styleOf), true);
  assert.equal(canAncestorConsumeScroll(row, null, 0, 10, styleOf), true);
  // At bottom (scrollTop=900, 900+500=1400): scrolling DOWN past bottom blocked, UP allowed
  scrollBody.scrollTop = 900;
  assert.equal(canAncestorConsumeScroll(row, null, 0, 10, styleOf), false, 'Overscroll past bottom must be blocked');
  assert.equal(canAncestorConsumeScroll(row, null, 0, -10, styleOf), true);

  // Non-scrollable sticky header inside rightPanel: both directions blocked
  const stickyHead = makeNode({ parent: settingsPane, overflowY: 'visible' });
  assert.equal(canAncestorConsumeScroll(stickyHead, null, 0, -10, styleOf), false);
  assert.equal(canAncestorConsumeScroll(stickyHead, null, 0, 10, styleOf), false);

  // Popover inside a scrollable panel: overscroll at top of popover MUST NOT chain into panel behind it
  const bgPanel = makeNode({ overflowY: 'auto', scrollTop: 120, clientHeight: 400, scrollHeight: 1200 });
  const pop = makeNode({ parent: bgPanel, matches: '.plates-gear-pop', overflowY: 'auto', scrollTop: 0, clientHeight: 150, scrollHeight: 300 });
  const popItem = makeNode({ parent: pop });
  assert.equal(canAncestorConsumeScroll(popItem, null, 0, -12, styleOf), false, 'Popover overscroll must stop at popover root');
  assert.equal(canAncestorConsumeScroll(popItem, null, 0, 12, styleOf), true);

  // Horizontal tab bar: allowed within scrollWidth bounds, blocked past left/right edges
  const tabsBar = makeNode({ parent: settingsPane, overflowX: 'auto', scrollLeft: 0, clientWidth: 260, scrollWidth: 620 });
  const tabBtn = makeNode({ parent: tabsBar });
  assert.equal(canAncestorConsumeScroll(tabBtn, null, -15, 0, styleOf), false, 'Horizontal overscroll past left edge blocked');
  assert.equal(canAncestorConsumeScroll(tabBtn, null, 15, 0, styleOf), true, 'Horizontal scroll right allowed');
  tabsBar.scrollLeft = 360;
  assert.equal(canAncestorConsumeScroll(tabBtn, null, 15, 0, styleOf), false, 'Horizontal overscroll past right edge blocked');

  // Event-level installTouchScrollGuard test: touchstart -> pull down at top (blocked) -> reverse pull up (allowed) + wheel + canvas pass-through
  const listeners = new Map();
  const fakeDoc = {
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
  };
  const prevGetComputedStyle = globalThis.getComputedStyle;
  globalThis.getComputedStyle = styleOf;
  try {
    installTouchScrollGuard(fakeDoc);
    const dispatch = (type, ev) => {
      for (const fn of (listeners.get(type) || [])) fn(ev);
      return ev;
    };
    const mkEv = (target, extra = {}) => ({
      target,
      defaultPrevented: false,
      preventDefault() { this.defaultPrevented = true; },
      stopPropagation() {},
      ...extra,
    });

    scrollBody.scrollTop = 0;
    dispatch('touchstart', mkEv(row, { touches: [{ clientX: 100, clientY: 200 }] }));
    // Finger drags DOWN (+12px) at scrollTop=0 -> overscroll past top -> MUST preventDefault
    const evTopOverscroll = dispatch('touchmove', mkEv(row, { touches: [{ clientX: 100, clientY: 212 }] }));
    assert.equal(evTopOverscroll.defaultPrevented, true, 'Pulling down at top of slicer settings must preventDefault');
    // Same gesture reverses UP (-20px) without lifting finger -> scrolling down into list -> MUST allow
    const evReverseDown = dispatch('touchmove', mkEv(row, { touches: [{ clientX: 100, clientY: 192 }] }));
    assert.equal(evReverseDown.defaultPrevented, false, 'Reversing upward mid-drag must smoothly resume native scrolling');
    // 2-finger pinch on overlay -> MUST preventDefault
    const evPinch = dispatch('touchmove', mkEv(row, { touches: [{ clientX: 100, clientY: 190 }, { clientX: 140, clientY: 220 }] }));
    assert.equal(evPinch.defaultPrevented, true, 'Two-finger gesture on UI overlay must be blocked');
    // Desktop wheel past top (deltaY = -24 at scrollTop=0) -> MUST preventDefault
    const evWheelTop = dispatch('wheel', mkEv(row, { deltaX: 0, deltaY: -24 }));
    assert.equal(evWheelTop.defaultPrevented, true, 'Wheel overscroll past top must be blocked');
    // Desktop wheel down into list (deltaY = +24 at scrollTop=0) -> MUST allow
    const evWheelDown = dispatch('wheel', mkEv(row, { deltaX: 0, deltaY: 24 }));
    assert.equal(evWheelDown.defaultPrevented, false, 'Wheel scroll down inside list must be allowed');
    // 3D canvas element -> MUST NOT be intercepted by overlay shield
    const fakeCanvas = makeNode({ closest: 'canvas' });
    const evCanvasWheel = dispatch('wheel', mkEv(fakeCanvas, { deltaX: 0, deltaY: -24 }));
    assert.equal(evCanvasWheel.defaultPrevented, false, 'Canvas wheel must pass through to viewport_input.js');
  } finally {
    globalThis.getComputedStyle = prevGetComputedStyle;
  }

  // 23b. Slice S2: diagonal thumb-jitter scroll tolerance on single-axis scrollers & .db-subsheet containment
  {
    // Vertical-only scroller: diagonal dx=4, dy=3 (absX > absY) must still consume scroll when scrolling down in bounds
    scrollBody.scrollTop = 0;
    assert.equal(canAncestorConsumeScroll(row, null, 4, 3, styleOf), true, 'Vertical-only scroller must tolerate diagonal dx=4, dy=3 downward scroll');
    assert.equal(canAncestorConsumeScroll(row, null, 4, -3, styleOf), false, 'Vertical-only scroller at top must still block diagonal upward overscroll');
    assert.equal(canAncestorConsumeScroll(row, null, 10, 0, styleOf), false, 'Vertical-only scroller must still block pure horizontal swipe');

    // Horizontal-only scroller: diagonal dx=3, dy=4 (absY > absX) must still consume scroll when scrolling right in bounds
    tabsBar.scrollLeft = 0;
    assert.equal(canAncestorConsumeScroll(tabBtn, null, 3, 4, styleOf), true, 'Horizontal-only scroller must tolerate diagonal dx=3, dy=4 rightward scroll');
    assert.equal(canAncestorConsumeScroll(tabBtn, null, -3, 4, styleOf), false, 'Horizontal-only scroller at left edge must still block diagonal leftward overscroll');

    // Nested .db-subsheet inside .db-scroll: overscroll at top of #db-ams-editor stops at .db-subsheet and never chains into .db-scroll
    const dbScroll = makeNode({ overflowY: 'auto', scrollTop: 150, clientHeight: 500, scrollHeight: 1400 });
    const dbSubsheet = makeNode({
      parent: dbScroll,
      matches: '.db-subsheet',
      overflowY: 'auto',
      scrollTop: 0,
      clientHeight: 300,
      scrollHeight: 600,
    });
    const amsRow = makeNode({ parent: dbSubsheet });
    assert.equal(canAncestorConsumeScroll(amsRow, null, 0, -12, styleOf), false, 'Overscroll inside .db-subsheet must not chain into .db-scroll');
    assert.equal(canAncestorConsumeScroll(amsRow, null, 0, 12, styleOf), true, 'In-bounds downward scroll inside .db-subsheet must be allowed');
  }
}

// 24. Slice S2: computeDashboardTopoKey (AMS editor state, <170C cold-extrude threshold, active_slot, nozzle_target)
{
  const { computeDashboardTopoKey } = await import('../workspace/web/dashboard_ui.js');
  const baseArgs = () => ({
    dash: { printer: { name: 'P1S', model: 'P1S' }, status: { connected: true, state: 'IDLE', active_slot: 'A1' } },
    printerId: 'p1s-default',
    pr: { name: 'P1S', model: 'P1S' },
    st: { connected: true, state: 'IDLE', active_slot: 'A1' },
    active: false,
    paused: false,
    maintOpen: true,
    temps: { nozzle: 25, nozzle_target: 0, bed: 24, bed_target: 0 },
    amsEditState: null,
    amsProfilesLoading: false,
    amsProfiles: [],
  });

  // 24a. AMS slot editor loading -> loaded, material, color, profile_id, search changes must all change topo key
  const kClosed = computeDashboardTopoKey(baseArgs());
  const kLoading = computeDashboardTopoKey({
    ...baseArgs(),
    amsEditState: { slot: 'A1', material: 'PLA', color_hex: '#112233', profile_id: '', profile_name: '', is_rfid: false, search: '' },
    amsProfilesLoading: true,
    amsProfiles: [],
  });
  const kLoaded = computeDashboardTopoKey({
    ...baseArgs(),
    amsEditState: { slot: 'A1', material: 'PLA', color_hex: '#112233', profile_id: '', profile_name: '', is_rfid: false, search: '' },
    amsProfilesLoading: false,
    amsProfiles: [{ id: 'p1' }, { id: 'p2' }],
  });
  const kMatChanged = computeDashboardTopoKey({
    ...baseArgs(),
    amsEditState: { slot: 'A1', material: 'PETG', color_hex: '#112233', profile_id: '', profile_name: '', is_rfid: false, search: '' },
    amsProfilesLoading: false,
    amsProfiles: [{ id: 'p1' }, { id: 'p2' }],
  });
  const kColorChanged = computeDashboardTopoKey({
    ...baseArgs(),
    amsEditState: { slot: 'A1', material: 'PETG', color_hex: '#FF0000', profile_id: '', profile_name: '', is_rfid: false, search: '' },
    amsProfilesLoading: false,
    amsProfiles: [{ id: 'p1' }, { id: 'p2' }],
  });
  const kProfChanged = computeDashboardTopoKey({
    ...baseArgs(),
    amsEditState: { slot: 'A1', material: 'PETG', color_hex: '#FF0000', profile_id: 'p2', profile_name: 'Bambu PETG', is_rfid: false, search: '' },
    amsProfilesLoading: false,
    amsProfiles: [{ id: 'p1' }, { id: 'p2' }],
  });
  const kSearchChanged = computeDashboardTopoKey({
    ...baseArgs(),
    amsEditState: { slot: 'A1', material: 'PETG', color_hex: '#FF0000', profile_id: 'p2', profile_name: 'Bambu PETG', is_rfid: false, search: 'matte' },
    amsProfilesLoading: false,
    amsProfiles: [{ id: 'p1' }, { id: 'p2' }],
  });
  assert.notEqual(kClosed, kLoading);
  assert.notEqual(kLoading, kLoaded, 'Finishing profile load must bust dashboard topo key');
  assert.notEqual(kLoaded, kMatChanged, 'Changing AMS material chip must bust dashboard topo key');
  assert.notEqual(kMatChanged, kColorChanged, 'Changing AMS swatch color must bust dashboard topo key');
  assert.notEqual(kColorChanged, kProfChanged, 'Selecting AMS profile must bust dashboard topo key');
  assert.notEqual(kProfChanged, kSearchChanged, 'Changing AMS search must bust dashboard topo key');

  // 24b. Cold-extrude <170C threshold, active_slot, and nozzle_target > 0
  const kCold25 = computeDashboardTopoKey({ ...baseArgs(), temps: { nozzle: 25, nozzle_target: 0 } });
  const kCold169 = computeDashboardTopoKey({ ...baseArgs(), temps: { nozzle: 169.4, nozzle_target: 0 } });
  const kHot170 = computeDashboardTopoKey({ ...baseArgs(), temps: { nozzle: 170, nozzle_target: 0 } });
  const kHeating = computeDashboardTopoKey({ ...baseArgs(), temps: { nozzle: 25, nozzle_target: 220 } });
  const kSlotB2 = computeDashboardTopoKey({ ...baseArgs(), st: { connected: true, state: 'IDLE', active_slot: 'B2' } });
  const kRunA1 = computeDashboardTopoKey({ ...baseArgs(), active: true, st: { connected: true, state: 'RUNNING', active_slot: 'A1' } });
  const kRunA2 = computeDashboardTopoKey({ ...baseArgs(), active: true, st: { connected: true, state: 'RUNNING', active_slot: 'A2' } });
  assert.equal(kCold25, kCold169, 'Temperatures below 170C stay on fast incremental patch path');
  assert.notEqual(kCold169, kHot170, 'Crossing 170C cold-extrude guard must change topo key');
  assert.notEqual(kCold25, kHeating, 'Enabling nozzle target temp must change topo key');
  assert.notEqual(kCold25, kSlotB2, 'Changing active_slot while IDLE must change topo key');
  assert.equal(kRunA1, kRunA2, 'Changing active_slot during an active RUNNING print must stay on fast incremental patch path');
  // 24c. Kills M10: sidecarKey changes and temps.chamber null <-> non-null transitions bust topo key
  const kSidecarNone = computeDashboardTopoKey({ ...baseArgs(), sidecarKey: '' });
  const kSidecarAdded = computeDashboardTopoKey({ ...baseArgs(), sidecarKey: 's1:tile::Chamber:sensor.c|0' });
  const kSidecarLabel = computeDashboardTopoKey({ ...baseArgs(), sidecarKey: 's1:tile::Enclosure:sensor.c|0' });
  const kChamberNull = computeDashboardTopoKey({ ...baseArgs(), temps: { nozzle: 25, bed: 24, chamber: null } });
  const kChamberVal = computeDashboardTopoKey({ ...baseArgs(), temps: { nozzle: 25, bed: 24, chamber: 34 } });
  assert.notEqual(kSidecarNone, kSidecarAdded, 'Adding sidecar sensor must bust dashboard topo key (M10)');
  assert.notEqual(kSidecarAdded, kSidecarLabel, 'Changing sidecar sensor label must bust dashboard topo key (M10)');
  assert.notEqual(kChamberNull, kChamberVal, 'Transitioning temps.chamber null -> value must bust dashboard topo key (M10)');

  // 24d. Slice 3: Busy-state SSOT, status-badge SSOT, consistent chamber ribbon, and Dashboard/Print guards
  assert.deepEqual([...BUSY_STATES], ['RUNNING', 'PREPARE', 'PAUSE', 'PAUSED', 'SLICING']);
  assert.equal(Object.isFrozen(BUSY_STATES), true);
  assert.equal(isPrinterBusyState({ connected: true, busy: false, state: 'SLICING' }), true);
  assert.equal(isPrinterBusyState({ connected: true, busy: false, state: 'SLICING' }, { requireConnected: true }), true);
  assert.equal(isPrinterBusyState({ connected: false, busy: false, state: 'SLICING' }, { requireConnected: true }), false);
  assert.equal(isPrinterBusyState({ connected: false, busy: false, state: 'SLICING' }), true);
  assert.equal(isPrinterBusyState({ connected: true, busy: true, state: 'IDLE' }, { requireConnected: true }), true);
  assert.equal(isPrinterBusyState({ connected: true, busy: false, state: 'IDLE' }), false);
  assert.equal(isPrinterBusyState(null), false);

  assert.deepEqual(printerStatusMeta({ connected: true, state: 'RUNNING', progress: 42.4 }), { cls: 'printing', label: 'Printing 42%' });
  assert.deepEqual(printerStatusMeta({ connected: true, state: 'SLICING' }), { cls: 'printing', label: 'Preparing' });
  assert.deepEqual(printerStatusMeta({ connected: false, plug_state: 'OFF' }), { cls: 'off', label: 'Off' });
  assert.deepEqual(printerStatusMeta({ connected: false, plug_state: 'OFF' }, { offLabel: 'Powered Off' }), { cls: 'off', label: 'Powered Off' });
  assert.deepEqual(printerStatusMeta({ status_pending: true, connected: false }), { cls: 'off', label: 'Checking…' });
  assert.equal(printerStatusMeta({ connected: null }, { allowNullWhenUnknown: true }), null);

  // Offline sidecar chamber_temp uses compact degree format consistent with online ribbon
  const ribOfflineChamber = formatTempRibbonParts(
    { nozzle: null, bed: null, chamber: null },
    [{ id: 'c', label: 'Chamber', placement: 'ribbon', bind: 'chamber_temp', value: 35.4, display: '35°C', available: true }],
    { connected: false },
  );
  assert.deepEqual(ribOfflineChamber, [{ label: 'Chamber', value: '35°', heating: false }]);

  const webDir3 = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../workspace/web');
  const dashSrc = fs.readFileSync(path.join(webDir3, 'dashboard_ui.js'), 'utf8');
  const printSrc3 = fs.readFileSync(path.join(webDir3, 'print_ui.js'), 'utf8');
  const appSrc3 = fs.readFileSync(path.join(webDir3, 'app.js'), 'utf8');

  // P1-7: locked tray card keeps data-db-tray-slot (without data-db-edit-slot) and fast-path patches [data-db-tray-slot]
  const lockedTrayMatch = dashSrc.match(/if\s*\(active\)\s*\{\s*return\s*`([\s\S]*?)`;\s*\}/);
  assert.ok(lockedTrayMatch, 'dashboard_ui.js must render locked tray card when active');
  assert.ok(lockedTrayMatch[1].includes('data-db-tray-slot='), 'Locked tray card must keep data-db-tray-slot for live patching');
  assert.ok(!lockedTrayMatch[1].includes('data-db-edit-slot'), 'Locked tray card must omit data-db-edit-slot so clicks stay disabled');
  assert.ok(dashSrc.includes("el.querySelectorAll('[data-db-tray-slot]')"), 'Dashboard 3s fast path must query [data-db-tray-slot]');
  assert.ok(dashSrc.includes("card.getAttribute('data-db-tray-slot')"), 'Dashboard 3s fast path must read data-db-tray-slot');
  assert.ok(dashSrc.includes('if (!lv || !lv.id) continue;'), 'Dashboard 3s fast-path sensor loop must guard missing lv/id');
  assert.ok(!dashSrc.includes('zero Home Assistant dependency'), 'Stale zero Home Assistant dependency header must be updated');
  assert.ok(dashSrc.includes('pollReqSeq') && dashSrc.includes('lastAppliedPollSeq'), 'refreshDashboard must fence out-of-order responses');
  assert.ok(dashSrc.includes("new CustomEvent('bambuild:printer-config-changed'"), 'dashboard_ui.js must broadcast printer config changes');
  assert.ok(printSrc3.includes("window.addEventListener('bambuild:printer-config-changed'"), 'print_ui.js must invalidate cache on printer config changes');
  assert.ok(!dashSrc.includes("'p1s-default'"), 'dashboard_ui.js must not hardcode p1s-default fallback');
  assert.ok(!printSrc3.includes("'p1s-default'"), 'print_ui.js must not hardcode p1s-default fallback');
  assert.ok(dashSrc.includes('const isEnclosed = pr.enclosed !== false && pr.capabilities?.enclosed !== false;'), 'dashboard_ui.js must gate aux/chamber fans on enclosed capability');
  assert.ok(appSrc3.includes('return printerStatusMeta(p);'), 'app.js sidebarPrinterStatusMeta must delegate to printerStatusMeta');
}

// 25. Slice S2: sse_sync.js applyRemoteFocus invokes real printUI openDrawer / closeDrawer
{
  const { createSseSyncController } = await import('../workspace/web/sse_sync.js');
  const calls = [];
  const fakePrintUI = {
    openDrawer: () => calls.push('print.openDrawer'),
    closeDrawer: () => calls.push('print.closeDrawer'),
  };
  const fakeDashUI = { close: () => calls.push('dash.close'), open: () => calls.push('dash.open') };
  const fakeHistUI = { close: () => calls.push('hist.close'), open: () => calls.push('hist.open') };
  const fakeProjUI = { close: () => calls.push('proj.close'), open: () => calls.push('proj.open') };
  const ctrl = createSseSyncController({
    $: () => null,
    getState: () => ({}),
    getPlateSwitchPending: () => false,
    getSliceMeta: () => null,
    setSliceMeta: () => {},
    getAsmMeta: () => null,
    getPrintMeta: () => null,
    asmView: {},
    printView: {},
    active3DView: () => ({}),
    getScrubbers: () => ({}),
    getFilamentStudio: () => ({}),
    getPlatesUI: () => ({}),
    getPrintUI: () => fakePrintUI,
    getProjectDetailsUI: () => fakeProjUI,
    getDashboardUI: () => fakeDashUI,
    getHistoryUI: () => fakeHistUI,
    setHudHidden: () => {},
    closePinPopover: () => calls.push('pin.close'),
    openPinPopover: () => {},
    setRightPanelTab: () => {},
    isMobileViewport: () => false,
    setMobDrawer: () => {},
    setPlateView: async () => {},
    setSliceColorMode: () => {},
    updateSliceLegend: () => {},
    renderFindingList: () => {},
    setSeamsVisible: () => {},
    onLoaded: () => {},
    onRemoteState: () => {},
  });

  await ctrl.applyRemoteFocus({ panel: 'print_dialog', seq: 1 }, {});
  assert.deepEqual(calls, ['print.openDrawer'], 'panel: print_dialog must invoke printUI.openDrawer()');

  calls.length = 0;
  await ctrl.applyRemoteFocus({ panel: 'close', seq: 2 }, {});
  assert.ok(calls.includes('print.closeDrawer'), 'panel: close must invoke printUI.closeDrawer()');
  assert.ok(calls.includes('dash.close') && calls.includes('hist.close') && calls.includes('proj.close') && calls.includes('pin.close'));
}

// 26. Slice S2: settings_ui.js computeSettingsProjectSig changes when slicer_engine changes
{
  const sigBambu = computeSettingsProjectSig({
    assembly_project_id: 'proj-eng',
    selected_printer_id: 'p1s-default',
    slicer_engine: 'bambu_studio',
  });
  const sigOrca = computeSettingsProjectSig({
    assembly_project_id: 'proj-eng',
    selected_printer_id: 'p1s-default',
    slicer_engine: 'orcaslicer',
  });
  assert.notEqual(sigBambu, sigOrca, 'computeSettingsProjectSig must change when slicer_engine switches');
}

// 27. Slice S2: AssemblyView._disposeMaterial & dispose() free overlays, origMat, CanvasTextures, and _resetViewportNav
{
  const { AssemblyView } = await import('../workspace/web/assembly_view.js');
  const disposed = [];
  const track = (name, extra = {}) => ({
    dispose() { disposed.push(name); },
    ...extra,
  });

  // 27a. _disposeMaterial disposes map/alphaMap/emissiveMap, skips shared textures and envMap
  const mat = track('mat', {
    map: track('mapTex'),
    alphaMap: track('alphaTex'),
    emissiveMap: track('emissiveTex', { userData: { shared: true } }),
    envMap: track('envTex'),
  });
  AssemblyView.prototype._disposeMaterial(mat);
  assert.deepEqual(disposed, ['mapTex', 'alphaTex', 'mat']);

  // 27b. dispose() calls _resetViewportNav before clearing it, and disposes wire/health overlays, origMat, & badge cache
  disposed.length = 0;
  let navResetCalled = false;
  const fakeMeshMat = track('meshMat');
  const fakeOrigMat = track('origMat', { map: track('origMap') });
  const fakeView = {
    _disposeMaterial: AssemblyView.prototype._disposeMaterial,
    _disposeObject3D: AssemblyView.prototype._disposeObject3D,
    _resetViewportNav() { navResetCalled = true; },
    _measureDistBadgeCache: { text: '12.34 mm', tex: track('badgeTex'), aspect: 2.5 },
    partMeshes: new Map([
      ['p1', {
        mesh: { geometry: track('meshGeo'), material: fakeMeshMat },
        origMat: fakeOrigMat,
        edgesGeo: track('edgesGeo'),
        wireOverlay: { geometry: track('wireGeo') },
        healthFaceOverlay: { geometry: track('healthFaceGeo') },
        healthCreaseOverlay: { geometry: track('healthCreaseGeo') },
        healthDefectOverlay: { geometry: track('healthDefectGeo') },
      }],
    ]),
  };
  AssemblyView.prototype.dispose.call(fakeView);
  assert.equal(navResetCalled, true, 'dispose() must invoke _resetViewportNav() before nulling it');
  assert.equal(fakeView._resetViewportNav, null);
  assert.equal(fakeView._measureDistBadgeCache, null);
  for (const name of ['wireGeo', 'healthFaceGeo', 'healthCreaseGeo', 'healthDefectGeo', 'meshGeo', 'meshMat', 'origMap', 'origMat', 'edgesGeo', 'badgeTex']) {
    assert.ok(disposed.includes(name), `Expected dispose() to dispose ${name}, got: ${JSON.stringify(disposed)}`);
  }

  // 27c. _rebuildMeasureLine caches the formatted distance CanvasTexture when distMm.toFixed(2) is unchanged
  const THREE = await import('three');
  let canvasCreates = 0;
  const prevDoc = globalThis.document;
  globalThis.document = {
    createElement(tag) {
      if (tag === 'canvas') canvasCreates += 1;
      return {
        width: 0,
        height: 0,
        getContext() {
          return {
            font: '',
            measureText: (t) => ({ width: t.length * 16 }),
            beginPath() {},
            moveTo() {},
            lineTo() {},
            quadraticCurveTo() {},
            closePath() {},
            fill() {},
            stroke() {},
            fillText() {},
          };
        },
      };
    },
  };
  try {
    const fakeMeasureView = {
      _measureLineGroup: new THREE.Group(),
      _measureState: {
        A: { pointWorld: new THREE.Vector3(0, 0, 0), pointCad: [0, 0, 0], overModel: true },
        B: { pointWorld: new THREE.Vector3(10, 0, 0), pointCad: [10, 0, 0], overModel: true },
      },
      _disposeGroupChildren: AssemblyView.prototype._disposeGroupChildren,
      _rebuildMeasureLine: AssemblyView.prototype._rebuildMeasureLine,
      _updateMeasureScales() {},
    };
    fakeMeasureView._rebuildMeasureLine();
    assert.equal(canvasCreates, 1, 'First measure line build should create 1 distance badge canvas');
    const firstTex = fakeMeasureView._measureDistBadgeCache.tex;
    // Rebuild with identical distance (10.00 mm) at shifted world coords -> must reuse cached texture without creating a new canvas
    fakeMeasureView._measureState.A.pointWorld.set(1, 0, 0);
    fakeMeasureView._measureState.B.pointWorld.set(11, 0, 0);
    fakeMeasureView._rebuildMeasureLine();
    assert.equal(canvasCreates, 1, 'Unchanged formatted distance must reuse cached CanvasTexture');
    assert.equal(fakeMeasureView._measureDistBadgeCache.tex, firstTex);
    // Change distance -> creates a new CanvasTexture
    fakeMeasureView._measureState.B.pointCad = [15.5, 0, 0];
    fakeMeasureView._rebuildMeasureLine();
    assert.equal(canvasCreates, 2, 'Changed formatted distance must recreate distance badge canvas');
    assert.notEqual(fakeMeasureView._measureDistBadgeCache.tex, firstTex);
    fakeMeasureView._measureDistBadgeCache.tex.dispose();
  } finally {
    if (prevDoc === undefined) delete globalThis.document;
    else globalThis.document = prevDoc;
  }
}

// 28. Round 1 Dual-Review frontend regressions (print_ui pendingRetryTimer, dashboard ctrlSeq / amsProfilesRev / iOS FS)
{
  const { computeDashboardTopoKey } = await import('../workspace/web/dashboard_ui.js');
  const webDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../workspace/web');

  // 28a. computeDashboardTopoKey changes when amsProfilesRev increments even with equal-length profile arrays
  const baseArgs = {
    dash: { camera: { available: true } },
    printerId: 'p1s',
    pr: { name: 'P1S', model: 'P1S' },
    st: { connected: true, state: 'IDLE' },
    amsEditState: { slot: 'A1', material: 'PETG', color_hex: '#FFFFFF', profile_id: 'p1', profile_name: 'P1', is_rfid: false, search: '' },
    amsProfilesLoading: false,
    amsProfiles: [{ id: 'a' }, { id: 'b' }, { id: 'c' }],
    amsProfilesRev: 1,
  };
  const tk1 = computeDashboardTopoKey(baseArgs);
  const tk2 = computeDashboardTopoKey({ ...baseArgs, amsProfilesRev: 2 });
  assert.notEqual(tk1, tk2, 'computeDashboardTopoKey must change when amsProfilesRev increments (even for equal-length lists)');

  // 28b. print_ui.js: stopPolling() does NOT clear pendingRetryTimer; closeDrawer() and onActivePrinterChanged() do
  const printUiSrc = fs.readFileSync(path.join(webDir, 'print_ui.js'), 'utf8');
  const stopPollMatch = printUiSrc.match(/function stopPolling\(\)\s*\{([\s\S]*?)\n  \}/);
  assert.ok(stopPollMatch, 'stopPolling() must exist in print_ui.js');
  assert.doesNotMatch(stopPollMatch[1], /pendingRetryTimer/, 'stopPolling() must not cancel pendingRetryTimer');
  const closeDrawerMatch = printUiSrc.match(/function closeDrawer\(\)\s*\{([\s\S]*?)\n  \}/);
  assert.ok(closeDrawerMatch && /clearTimeout\(pendingRetryTimer\)/.test(closeDrawerMatch[1]), 'closeDrawer() must clear pendingRetryTimer');

  // 28c. dashboard_ui.js: independent ctrlSeq in runControl, shared amsProfReqSeq, and iOS readyState < 1 fullscreen guard
  const dashSrc = fs.readFileSync(path.join(webDir, 'dashboard_ui.js'), 'utf8');
  assert.match(dashSrc, /const myCtrlSeq = \+\+ctrlSeq;/);
  assert.match(dashSrc, /if \(myCtrlSeq === ctrlSeq && reqPid === printerId\)/);
  assert.match(dashSrc, /const req = \+\+amsProfReqSeq;/);
  assert.match(dashSrc, /req !== amsProfReqSeq[\s\S]*amsEditState !== editRef[\s\S]*editRef\.material !== reqMat/);
  assert.match(dashSrc, /vid\.readyState >= 1/);
  assert.match(dashSrc, /addEventListener\('loadedmetadata'/);
  assert.match(dashSrc, /querySelectorAll\('\[data-cam-fs\]'\)/);
}

// 29. shared/nav_store.js — Workspace Navigation & Load-Fencing State Machine
{
  const {
    createNavStore,
    extractNavTarget,
    matchesPartialTarget,
  } = await import('../workspace/web/shared/nav_store.js');

  const transitions = [];
  const nav = createNavStore({
    onTargetChanged: (prev, next) => transitions.push({ prev, next }),
  });

  // Initial commit from canonical st.nav
  const stA = {
    server_boot_id: 'boot-1',
    state_rev: 1,
    nav: { world: 'print', project_id: 'proj_A', plate_id: 'pl_A1', plate_view: '3d_model' },
    world: 'print',
    active_plate_id: 'pl_A1',
    assembly_project_id: 'proj_A',
    plate_view: '3d_model',
  };
  assert.equal(nav.shouldAcceptServerState(stA), true);
  nav.commitServerState(stA);
  assert.deepEqual(nav.effectiveTarget(), { world: 'print', projectId: 'proj_A', plateId: 'pl_A1', plateView: '3d_model' });
  assert.equal(transitions.length, 1);

  // Rapid coalescing A -> B -> C while B is in flight
  const r1 = nav.request({ projectId: 'proj_B', world: 'assembly' });
  assert.equal(r1.coalesced, false);
  assert.equal(nav.effectiveTarget().projectId, 'proj_B');
  assert.equal(nav.effectiveTarget().world, 'assembly');
  const r2 = nav.request({ projectId: 'proj_C', world: 'assembly' });
  assert.equal(r2.coalesced, true);
  assert.equal(nav.effectiveTarget().projectId, 'proj_C');
  // Late server state for proj_B is rejected while proj_C is queued
  const stB = {
    server_boot_id: 'boot-1', state_rev: 2,
    nav: { world: 'assembly', project_id: 'proj_B', plate_id: 'pl_B1', plate_view: '3d_model' },
  };
  assert.equal(nav.shouldAcceptServerState(stB), false);
  // Settling r1 dispatches queued proj_C next
  const s1 = nav.settleRequest(r1.token, { ok: true, state: stB });
  assert.equal(s1.action, 'dispatch_queued');
  assert.equal(s1.partial.projectId, 'proj_C');
  // Partial target matching works for {projectId, world}
  const stC = {
    server_boot_id: 'boot-1', state_rev: 3,
    nav: { world: 'assembly', project_id: 'proj_C', plate_id: 'pl_C1', plate_view: '3d_model' },
  };
  assert.equal(matchesPartialTarget(extractNavTarget(stC), { projectId: 'proj_C', world: 'assembly' }), true);
  const s2 = nav.settleRequest(s1.token, { ok: true, state: stC });
  assert.equal(s2.action, 'commit');
  assert.equal(nav.isPending(), false);
  assert.equal(nav.effectiveTarget().projectId, 'proj_C');
  assert.equal(nav.effectiveTarget().plateId, 'pl_C1');

  // Settlement on HTTP failure reverts desired back to committed
  const rFail = nav.request({ projectId: 'proj_D', world: 'assembly' });
  assert.equal(nav.effectiveTarget().projectId, 'proj_D');
  const sFail = nav.settleRequest(rFail.token, { ok: false, error: new Error('404') });
  assert.equal(sFail.action, 'revert');
  assert.equal(nav.isPending(), false);
  assert.equal(nav.effectiveTarget().projectId, 'proj_C');

  // Settlement on server clamping (requested 3d_sliced, server clamped to 3d_model) commits clamped authoritative state
  const rClamp = nav.request({ plateId: 'pl_C1', world: 'print', plateView: '3d_sliced' });
  const stClamped = {
    server_boot_id: 'boot-1', state_rev: 4,
    nav: { world: 'print', project_id: 'proj_C', plate_id: 'pl_C1', plate_view: '3d_model' },
  };
  const sClamp = nav.settleRequest(rClamp.token, { ok: true, state: stClamped });
  assert.equal(sClamp.action, 'commit');
  assert.equal(nav.isPending(), false);
  assert.equal(nav.effectiveTarget().plateView, '3d_model');

  // Monotonic SSE reconciliation: rev N+1 agent switch arrives BEFORE rev N HTTP response returns
  const rSlow = nav.request({ projectId: 'proj_A', world: 'assembly' });
  const stAgent = {
    server_boot_id: 'boot-1', state_rev: 6,
    nav: { world: 'print', project_id: 'proj_B', plate_id: 'pl_B1', plate_view: '3d_model' },
  };
  assert.equal(nav.shouldAcceptServerState(stAgent), false); // deferred while rSlow is in flight
  const stSlowResp = {
    server_boot_id: 'boot-1', state_rev: 5,
    nav: { world: 'assembly', project_id: 'proj_A', plate_id: 'pl_A1', plate_view: '3d_model' },
  };
  const sSlow = nav.settleRequest(rSlow.token, { ok: true, state: stSlowResp });
  assert.equal(sSlow.action, 'commit');
  assert.equal(sSlow.state.state_rev, 6, 'rev N+1 deferred SSE must win over rev N HTTP response');
  assert.equal(nav.effectiveTarget().projectId, 'proj_B');

  // Failure path also reconciles to deferred rev N+1 SSE instead of reverting to stale pre-request state
  const rFailDeferred = nav.request({ projectId: 'proj_A', world: 'assembly' });
  const stAgent2 = {
    server_boot_id: 'boot-1', state_rev: 7,
    nav: { world: 'assembly', project_id: 'proj_C', plate_id: 'pl_C1', plate_view: '3d_model' },
  };
  assert.equal(nav.shouldAcceptServerState(stAgent2), false);
  const sFailDef = nav.settleRequest(rFailDeferred.token, { ok: false, error: new Error('network') });
  assert.equal(sFailDef.action, 'commit');
  assert.equal(nav.effectiveTarget().projectId, 'proj_C');

  // Cross-boot restart: lower-rev new server_boot_id SSE wins over higher-rev prior-boot HTTP response!
  const rRestart = nav.request({ projectId: 'proj_A', world: 'assembly' });
  const stNewBoot = {
    server_boot_id: 'boot-2', state_rev: 0,
    nav: { world: 'print', project_id: 'proj_B', plate_id: 'pl_B1', plate_view: '3d_model' },
  };
  assert.equal(nav.shouldAcceptServerState(stNewBoot), false);
  const stOldBootResp = {
    server_boot_id: 'boot-1', state_rev: 99,
    nav: { world: 'assembly', project_id: 'proj_A', plate_id: 'pl_A1', plate_view: '3d_model' },
  };
  const sRestart = nav.settleRequest(rRestart.token, { ok: true, state: stOldBootResp });
  assert.equal(sRestart.action, 'commit');
  assert.equal(sRestart.state.server_boot_id, 'boot-2', 'New server_boot_id SSE must beat prior-boot HTTP response even with lower numeric rev');
  assert.equal(nav.effectiveTarget().projectId, 'proj_B');

  // Local plateView sync keeps effectiveTarget().plateView in sync & triggers onTargetChanged
  const changesBeforePv = transitions.length;
  nav.setLocalPlateView('3d_sliced');
  assert.equal(nav.effectiveTarget().plateView, '3d_sliced');
  assert.equal(transitions.length, changesBeforePv + 1, 'setLocalPlateView must invoke onTargetChanged');
  nav.setLocalPlateView('3d_sliced');
  assert.equal(transitions.length, changesBeforePv + 1, 'No-op setLocalPlateView must not double-fire onTargetChanged');

  // Deferred snapshot hygiene: newer deferred SSE (rev 12) is NEVER overtaken by older matching SSE (rev 11)
  const navDef = createNavStore();
  navDef.commitServerState({
    server_boot_id: 'boot-1', state_rev: 10,
    nav: { world: 'print', project_id: 'proj_A', plate_id: 'pl_A1', plate_view: '3d_model' },
  });
  const rWantB = navDef.request({ projectId: 'proj_B', world: 'assembly' });
  const stC12 = {
    server_boot_id: 'boot-1', state_rev: 12,
    nav: { world: 'print', project_id: 'proj_C', plate_id: 'pl_C1', plate_view: '3d_model' },
  };
  const stB11 = {
    server_boot_id: 'boot-1', state_rev: 11,
    nav: { world: 'assembly', project_id: 'proj_B', plate_id: 'pl_B1', plate_view: '3d_model' },
  };
  assert.equal(navDef.shouldAcceptServerState(stC12), false); // deferred rev 12
  assert.equal(navDef.shouldAcceptServerState(stB11), false, 'Older matching SSE rev 11 must not overtake deferred rev 12');
  const settledDef = navDef.settleRequest(rWantB.token, { ok: true, state: stB11 });
  assert.equal(settledDef.action, 'commit');
  assert.equal(settledDef.state.state_rev, 12);
  assert.equal(navDef.effectiveTarget().projectId, 'proj_C');

  // Leftover stale deferred snapshot is cleared when matching SSE commits & cannot poison a later failed request
  const rWantA = navDef.request({ projectId: 'proj_A', world: 'assembly' });
  const stOldDeferred = {
    server_boot_id: 'boot-1', state_rev: 13,
    nav: { world: 'print', project_id: 'proj_C', plate_id: 'pl_C1', plate_view: '3d_model' },
  };
  assert.equal(navDef.shouldAcceptServerState(stOldDeferred), false);
  const stMatchA14 = {
    server_boot_id: 'boot-1', state_rev: 14,
    nav: { world: 'assembly', project_id: 'proj_A', plate_id: 'pl_A1', plate_view: '3d_model' },
  };
  assert.equal(navDef.shouldAcceptServerState(stMatchA14), true);
  navDef.commitServerState(stMatchA14);
  assert.equal(navDef.getDeferredState(), null, 'commitServerState must clear deferredServerState when desired clears');
  const rFailNext = navDef.request({ projectId: 'proj_B', world: 'assembly' });
  const sFailClean = navDef.settleRequest(rFailNext.token, { ok: false, error: new Error('offline') });
  assert.equal(sFailClean.action, 'revert');
  assert.equal(navDef.effectiveTarget().projectId, 'proj_A');

  // Load generation fencing + AbortController across BOTH worlds + background warming isolation
  const load1 = nav.beginLoad('assembly');
  assert.equal(nav.isCurrentLoad(load1.gen), true);
  assert.equal(load1.signal.aborted, false);
  const bgLoad = nav.beginLoad('print', { background: true });
  assert.equal(load1.signal.aborted, false, 'Background print warming must NOT abort foreground assembly load');
  assert.equal(nav.isCurrentLoad(load1.gen), true, 'Background warming must NOT invalidate foreground loadGen');
  assert.equal(bgLoad.gen, load1.gen);
  const load2 = nav.beginLoad('print');
  assert.equal(load1.signal.aborted, true, 'Starting new foreground print load must abort prior assembly load');
  assert.equal(nav.isCurrentLoad(load1.gen), false);
  assert.equal(nav.isCurrentLoad(load2.gen), true);

  // Switching between assemblies/targets via nav.request() IMMEDIATELY aborts any in-flight load
  const asmSlow = nav.beginLoad('assembly');
  assert.equal(asmSlow.signal.aborted, false);
  nav.request({ projectId: 'proj_C', world: 'assembly' });
  assert.equal(asmSlow.signal.aborted, true, 'nav.request() to a new project must abort in-flight assembly load on frame 1');
  assert.equal(nav.isCurrentLoad(asmSlow.gen), false, 'nav.request() must immediately invalidate superseded loadGen');

  // Stale-token settlement fence (M6): token !== desired.token MUST return { action: 'ignored' }
  // and MUST NOT mutate committed, clear desired, or emit target changes.
  {
    const { isNewerServerSnapshot } = await import('../workspace/web/shared/nav_store.js');
    const staleEvents = [];
    const navFence = createNavStore({
      onTargetChanged: (prev, next) => staleEvents.push({ prev, next }),
    });
    const stInit = {
      server_boot_id: 'boot-1', state_rev: 10,
      nav: { world: 'print', project_id: 'proj_A', plate_id: 'pl_A1', plate_view: '3d_model' },
    };
    navFence.commitServerState(stInit);

    // Request B then coalesce C; settling B advances desired.token to disp.token (rendering rB.token stale)
    const rB = navFence.request({ projectId: 'proj_B', world: 'assembly' });
    navFence.request({ projectId: 'proj_C', world: 'assembly' });
    const stRespB = {
      server_boot_id: 'boot-1', state_rev: 11,
      nav: { world: 'assembly', project_id: 'proj_B', plate_id: 'pl_B1', plate_view: '3d_model' },
    };
    const disp = navFence.settleRequest(rB.token, { ok: true, state: stRespB });
    assert.equal(disp.action, 'dispatch_queued');
    assert.notEqual(disp.token, rB.token);

    const eventsBeforeStale = staleEvents.length;
    const committedBeforeStale = { ...navFence.getCommitted() };
    const desiredBeforeStale = navFence.getDesired();

    // Late duplicate success, late error, and bogus token MUST all be ignored without side effects
    for (const staleCall of [
      () => navFence.settleRequest(rB.token, { ok: true, state: stRespB }),
      () => navFence.settleRequest(rB.token, { ok: false, error: new Error('late-timeout') }),
      () => navFence.settleRequest(disp.token + 99, { ok: true, state: stRespB }),
    ]) {
      const res = staleCall();
      assert.deepEqual(res, { action: 'ignored' });
      assert.equal(navFence.isPending(), true, 'Stale settleRequest must not clear desired');
      assert.equal(navFence.getDesired(), desiredBeforeStale, 'Stale settleRequest must preserve active desired');
      assert.deepEqual(navFence.getCommitted(), committedBeforeStale, 'Stale settleRequest must not mutate committed');
      assert.equal(navFence.effectiveTarget().projectId, 'proj_C');
      assert.equal(staleEvents.length, eventsBeforeStale, 'Stale settleRequest must not fire onTargetChanged');
    }

    // Active token still settles cleanly to proj_C
    const stRespC = {
      server_boot_id: 'boot-1', state_rev: 12,
      nav: { world: 'assembly', project_id: 'proj_C', plate_id: 'pl_C1', plate_view: '3d_model' },
    };
    const settledC = navFence.settleRequest(disp.token, { ok: true, state: stRespC });
    assert.equal(settledC.action, 'commit');
    assert.equal(navFence.isPending(), false);
    assert.equal(navFence.getCommitted().projectId, 'proj_C');

    // Settling again when desired === null MUST also be ignored without mutating committed
    const eventsIdle = staleEvents.length;
    assert.deepEqual(navFence.settleRequest(disp.token, { ok: true, state: stRespB }), { action: 'ignored' });
    assert.equal(navFence.getCommitted().projectId, 'proj_C');
    assert.equal(staleEvents.length, eventsIdle);

    // Coalescing partial updates preserves projectId across request({projectId:'P2', world:'assembly'})
    // + request({world:'print'}), keeps resolved pending target on settleRequest, and clears deferredServerState
    const navCoal = createNavStore();
    navCoal.commitServerState({
      server_boot_id: 'boot-1', state_rev: 1,
      nav: { world: 'print', project_id: 'P1', plate_id: 'pl_1', plate_view: '3d_model' },
    });
    const reqP2Asm = navCoal.request({ projectId: 'P2', world: 'assembly' }, { showUi: false });
    // Deferred SSE from P1 arrives while P2 assembly is in flight
    assert.equal(navCoal.shouldAcceptServerState({
      server_boot_id: 'boot-1', state_rev: 2,
      nav: { world: 'print', project_id: 'P1', plate_id: 'pl_1', plate_view: '3d_model' },
    }), false);
    assert.notEqual(navCoal.getDeferredState(), null);
    // Coalesced tap requests { world: 'print' } without repeating projectId
    const reqP2Print = navCoal.request({ world: 'print' }, { showUi: true });
    assert.equal(reqP2Print.coalesced, true);
    assert.equal(navCoal.effectiveTarget().projectId, 'P2', 'Coalesced world-only switch must keep P2');
    assert.equal(navCoal.effectiveTarget().world, 'print');
    // Settling first request must dispatch queued with merged projectId:'P2' + world:'print',
    // keep effectiveTarget().projectId === 'P2' (never snap back to committed 'P1'!), and clear deferredServerState!
    const dispCoal = navCoal.settleRequest(reqP2Asm.token, {
      ok: true,
      state: {
        server_boot_id: 'boot-1', state_rev: 3,
        nav: { world: 'assembly', project_id: 'P2', plate_id: 'pl_2', plate_view: '3d_model' },
      },
    });
    assert.equal(dispCoal.action, 'dispatch_queued');
    assert.equal(dispCoal.partial.projectId, 'P2', 'Queued partial must preserve projectId: P2');
    assert.equal(dispCoal.partial.world, 'print');
    assert.equal(dispCoal.opts.showUi, true, 'Queued opts must preserve showUi: true from coalesced tap');
    assert.equal(navCoal.effectiveTarget().projectId, 'P2', 'dispatch_queued must preserve resolved P2 target, not snap back to committed P1');
    assert.equal(navCoal.effectiveTarget().world, 'print');
    assert.equal(navCoal.getDeferredState(), null, 'dispatch_queued must clear stale deferredServerState');

    // Coalescing project change drops stale plateId from earlier queued partial
    const navDropPl = createNavStore();
    navDropPl.commitServerState({
      server_boot_id: 'boot-1', state_rev: 1,
      nav: { world: 'print', project_id: 'P1', plate_id: 'pl_1', plate_view: '3d_model' },
    });
    const rDrop1 = navDropPl.request({ projectId: 'P2', plateId: 'pl_2', world: 'print' });
    navDropPl.request({ projectId: 'P3', world: 'assembly' });
    const dispDrop = navDropPl.settleRequest(rDrop1.token, { ok: false, error: new Error('cancelled') });
    assert.equal(dispDrop.action, 'dispatch_queued');
    assert.equal(dispDrop.partial.projectId, 'P3');
    assert.equal(dispDrop.partial.plateId, undefined, 'Switching projectId in coalesced tap must drop stale plateId');
    assert.equal(navDropPl.effectiveTarget().plateId, null);

    // Coalescing plate/project change drops stale plateView when incoming partial omits plateView
    const navDropView = createNavStore();
    navDropView.commitServerState({
      server_boot_id: 'boot-1', state_rev: 1,
      nav: { world: 'print', project_id: 'P1', plate_id: 'pl_A', plate_view: '3d_model' },
    });
    const rView1 = navDropView.request({ plateId: 'pl_A', plateView: '3d_sliced', world: 'print' });
    navDropView.request({ plateId: 'pl_B', world: 'print' });
    const dispView = navDropView.settleRequest(rView1.token, { ok: false, error: new Error('cancelled') });
    assert.equal(dispView.action, 'dispatch_queued');
    assert.equal(dispView.partial.plateId, 'pl_B');
    assert.equal(dispView.partial.plateView, undefined, 'Switching plateId must not bleed Plate A plateView onto Plate B');

    const navDropProjView = createNavStore();
    navDropProjView.commitServerState({
      server_boot_id: 'boot-1', state_rev: 1,
      nav: { world: 'print', project_id: 'P1', plate_id: 'pl_A', plate_view: '3d_model' },
    });
    const rProjV1 = navDropProjView.request({ projectId: 'P1', plateId: 'pl_A', plateView: '3d_sliced', world: 'print' });
    navDropProjView.request({ projectId: 'P2', world: 'print' });
    const dispProjV = navDropProjView.settleRequest(rProjV1.token, { ok: false, error: new Error('cancelled') });
    assert.equal(dispProjV.action, 'dispatch_queued');
    assert.equal(dispProjV.partial.projectId, 'P2');
    assert.equal(dispProjV.partial.plateView, undefined, 'Switching projectId must drop stale plateView when omitted');

    // Boot-epoch & revision fencing: retiring boot-1 rejects higher-rev boot-1 snapshots everywhere
    const stBoot2 = {
      server_boot_id: 'boot-2', state_rev: 0,
      nav: { world: 'print', project_id: 'proj_D', plate_id: 'pl_D1', plate_view: '3d_model' },
    };
    assert.equal(navFence.shouldAcceptServerState(stBoot2), true);
    navFence.commitServerState(stBoot2);
    assert.equal(navFence.getCommitted().projectId, 'proj_D');

    const stRetiredBoot1 = {
      server_boot_id: 'boot-1', state_rev: 999,
      nav: { world: 'assembly', project_id: 'proj_A', plate_id: 'pl_A1', plate_view: '3d_model' },
    };
    assert.equal(navFence.shouldAcceptServerState(stRetiredBoot1), false, 'Retired boot-1 must be rejected even at rev 999');

    // While a new request is in flight on boot-2, retired boot-1 SSE is ignored and cannot poison deferred state
    const rE = navFence.request({ projectId: 'proj_E', world: 'assembly' });
    assert.equal(navFence.shouldAcceptServerState(stRetiredBoot1), false);
    assert.equal(navFence.getDeferredState(), null, 'Retired boot snapshot must not enter deferredServerState');

    // Same-boot older/equal rev SSE cannot recover an error over committed boot-2 rev 0; strictly newer boot-2 rev 1 can
    const stBoot2Old = {
      server_boot_id: 'boot-2', state_rev: 0,
      nav: { world: 'assembly', project_id: 'proj_X', plate_id: 'pl_X1', plate_view: '3d_model' },
    };
    assert.equal(navFence.shouldAcceptServerState(stBoot2Old), false);
    const sFailSameRev = navFence.settleRequest(rE.token, { ok: false, error: new Error('503') });
    assert.equal(sFailSameRev.action, 'revert', 'Equal-rev deferred snapshot must not override committed state on error');
    assert.equal(navFence.getCommitted().projectId, 'proj_D');

    // Pure snapshot comparator checks: retired boot, new unretired boot, same-boot strict rev monotonicity
    const retired = new Set(['boot-1']);
    assert.equal(isNewerServerSnapshot(stRetiredBoot1, stBoot2, retired), false);
    assert.equal(isNewerServerSnapshot({ server_boot_id: 'boot-3', state_rev: 0 }, stBoot2, retired), true);
    assert.equal(isNewerServerSnapshot({ server_boot_id: 'boot-2', state_rev: 1 }, stBoot2, retired), true);
    assert.equal(isNewerServerSnapshot({ server_boot_id: 'boot-2', state_rev: 0 }, stBoot2, retired), false);
  }
}

// 30. Static regression guards for Workspace Navigation & Per-View State Machine (AC-1, AC-6, AC-7, AC-8)
{
  const webDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../workspace/web');
  const platesSrc = fs.readFileSync(path.join(webDir, 'plates_ui.js'), 'utf8');
  const appSrc = fs.readFileSync(path.join(webDir, 'app.js'), 'utf8');
  const printSrc = fs.readFileSync(path.join(webDir, 'print_ui.js'), 'utf8');
  const sseSrc = fs.readFileSync(path.join(webDir, 'sse_sync.js'), 'utf8');
  const asmViewSrc = fs.readFileSync(path.join(webDir, 'assembly_view.js'), 'utf8');
  const loadOneIdx = asmViewSrc.indexOf('const loadOnePart = async (p) =>');
  assert.ok(loadOneIdx > 0);
  const loadOneBlock = asmViewSrc.slice(loadOneIdx, loadOneIdx + 550);
  assert.ok(!loadOneBlock.includes('if (!ab) {'), 'assembly_view.js loadOnePart must NOT fall back to unscoped fetch when fetchPartBuffer returns null');

  // plates_ui.js: no fallback highlight on missing assembly_project_id, no duplicate pending/desired flags
  assert.ok(!platesSrc.includes('!curSt.assembly_project_id'), 'plates_ui.js must not use !curSt.assembly_project_id fallback highlight');
  for (const oldFlag of ['pendingPlateId', 'desiredPlateId', 'selectInFlight']) {
    assert.ok(!new RegExp(`\\b${oldFlag}\\b`).test(platesSrc), `plates_ui.js must not reintroduce ${oldFlag}`);
  }

  // app.js: no scattered nav flags, no view yank in onOpenPlateEditRefresh, no browser camera_3d pushes, fenced loadAssemblyWorld
  for (const oldFlag of ['slicedIntentPlateId', 'pendingSwitchTargetId', 'plateSwitchPending', 'lastHandledLoadedVersion', 'printLoadSeq', 'printLoadAbort']) {
    assert.ok(!new RegExp(`\\b${oldFlag}\\b`).test(appSrc), `app.js must not reintroduce ${oldFlag}`);
  }
  const editRefreshIdx = appSrc.indexOf('onOpenPlateEditRefresh:');
  assert.ok(editRefreshIdx > 0, 'app.js must define onOpenPlateEditRefresh');
  const editRefreshBlock = appSrc.slice(editRefreshIdx, editRefreshIdx + 900);
  assert.ok(!editRefreshBlock.includes("setPlateView('3d_sliced'"), 'onOpenPlateEditRefresh must never yank user to 3d_sliced');
  assert.ok(!/pushStateDebounced\([^)]*camera_3d\s*:/.test(appSrc), 'Browser camera emitters must send scoped camera_print/camera_assembly, never camera_3d');
  const loadAsmIdx = appSrc.indexOf('async function loadAssemblyWorld(');
  assert.ok(loadAsmIdx > 0);
  const loadAsmBlock = appSrc.slice(loadAsmIdx, loadAsmIdx + 1200);
  assert.ok(loadAsmBlock.includes("navStore.beginLoad('assembly')"), 'loadAssemblyWorld must fence with navStore.beginLoad("assembly")');
  assert.ok(loadAsmBlock.includes('navStore.isCurrentLoad('), 'loadAssemblyWorld must check navStore.isCurrentLoad after awaits');
  assert.ok(loadAsmBlock.includes('project_id='), 'loadAssemblyWorld must scope /api/assembly/* requests with project_id=');

  // print_ui.js: always label #as-jump, 3-part viewingThisSlicedPlate guard on slice completion
  const jumpIdx = printSrc.indexOf("const jumpBtn = $('as-jump');");
  assert.ok(jumpIdx > 0);
  const jumpBlock = printSrc.slice(jumpIdx, jumpIdx + 360);
  assert.ok(jumpBlock.includes('describeSliceTarget('), 'print_ui.js #as-jump must always include project/plate label via describeSliceTarget');
  assert.ok(!jumpBlock.includes(": 'Slicing…'"), 'print_ui.js #as-jump must not fall back to bare Slicing…');
  assert.ok(printSrc.includes('viewingThisSlicedPlate'), 'print_ui.js onSliceProgressEvent must gate hydration on viewingThisSlicedPlate');
  assert.ok(sseSrc.includes('for_project_id') && sseSrc.includes('for_world'), 'sse_sync.js pushState must attach for_project_id and for_world');
}

  // progress_bar.js: multi-phase slicing progress never slams to 99% and freezes during long steps
  const { createTimeoutProgress, createProgressBarManager } = await import('../workspace/web/progress_bar.js');
  const { resolveSliceProgressSurface } = await import('../workspace/web/shared/slice_progress_state.js');
  let fakeNow = 0;
  const tp = createTimeoutProgress({
    steps: [
      { id: 'slicing', timeoutMs: 300000 },
      { id: 'parsing', timeoutMs: 45000 },
      { id: 'load_3d', timeoutMs: 60000 },
    ],
    nowFn: () => fakeNow,
  });
  // Simulate a huge slice running 2x over its initial 300s budget — must stay strictly <= 0.95 (never frozen at 99%!)
  for (let i = 0; i < 600; i += 1) {
    fakeNow += 1000;
    tp.tick(fakeNow);
  }
  assert.ok(tp.getProgress() <= 0.95, `Running progress must cap at <=0.95, got ${tp.getProgress()}`);
  assert.ok(tp.getProgress() > 0.70, `Running progress should advance smoothly, got ${tp.getProgress()}`);
  // Advancing to parsing & load_3d never jumps backwards, and completeAll reaches 1.0 cleanly
  const pBeforeParse = tp.getProgress();
  tp.setActiveStep('parsing', fakeNow);
  assert.equal(tp.getProgress(), pBeforeParse);
  tp.setActiveStep('load_3d', fakeNow);
  assert.equal(tp.getProgress(), pBeforeParse);
  tp.completeAll(fakeNow);
  fakeNow += 400;
  assert.equal(tp.tick(fakeNow), 1);

// 31. Single-SSOT slice progress surface arbitration & drift regression guards
{
  // 31a. Sliced -> Model -> Sliced transitions on actively slicing plate NEVER show both surfaces
  const sOnSliced = resolveSliceProgressSurface({
    nav: { world: 'print', plateId: 'pl_1', plateView: '3d_sliced' },
    activePlateId: 'pl_1',
    runningPlateId: 'pl_1',
    hasSlice: false,
    activePlateAnim: true,
    runningAnim: true,
  });
  assert.equal(sOnSliced.showCenterCard, true);
  assert.equal(sOnSliced.showPill, false);
  assert.equal(sOnSliced.centerTrackPlateId, 'pl_1');

  // Even with stale hasSlice: true while active plate is re-slicing, center card owns it and pill stays hidden
  const sStaleHasSlice = resolveSliceProgressSurface({
    nav: { world: 'print', plateId: 'pl_1', plateView: '3d_sliced' },
    activePlateId: 'pl_1',
    runningPlateId: 'pl_1',
    hasSlice: true,
    activePlateAnim: true,
    runningAnim: true,
  });
  assert.equal(sStaleHasSlice.showCenterCard, true);
  assert.equal(sStaleHasSlice.showPill, false);

  // Switching to Model hands off cleanly to #autoslice-pill on the same track
  const sOnModel = resolveSliceProgressSurface({
    nav: { world: 'print', plateId: 'pl_1', plateView: '3d_model' },
    activePlateId: 'pl_1',
    runningPlateId: 'pl_1',
    hasSlice: false,
    activePlateAnim: true,
    runningAnim: true,
  });
  assert.equal(sOnModel.showCenterCard, false);
  assert.equal(sOnModel.showPill, true);
  assert.equal(sOnModel.pillTrackPlateId, 'pl_1');

  // Switching back to Sliced while load overlay is momentarily up STILL hides #autoslice-pill (never dual bars!)
  const sLoadCovering = resolveSliceProgressSurface({
    nav: { world: 'print', plateId: 'pl_1', plateView: '3d_sliced' },
    activePlateId: 'pl_1',
    runningPlateId: 'pl_1',
    hasSlice: false,
    activePlateAnim: false,
    runningAnim: true,
    canvasLoadVisible: true,
  });
  assert.equal(sLoadCovering.showPill, false);

  // Viewing Assembly or another plate B while plate A slices shows pill ONLY for plate A
  const sInAssembly = resolveSliceProgressSurface({
    nav: { world: 'assembly', plateId: 'pl_1', plateView: '3d_sliced' },
    activePlateId: 'pl_1',
    runningPlateId: 'pl_1',
    hasSlice: false,
    activePlateAnim: true,
    runningAnim: true,
  });
  assert.equal(sInAssembly.showCenterCard, false);
  assert.equal(sInAssembly.showPill, true);
  assert.equal(sInAssembly.pillTrackPlateId, 'pl_1');

  // Plate B queued behind slicing plate A on Plate B Sliced view: center card = B queued, pill = A slicing
  const sQueuedBehindOther = resolveSliceProgressSurface({
    nav: { world: 'print', plateId: 'pl_B', plateView: '3d_sliced' },
    activePlateId: 'pl_B',
    runningPlateId: 'pl_A',
    hasSlice: false,
    queuedForActive: true,
    runningAnim: true,
  });
  assert.equal(sQueuedBehindOther.showCenterCard, true);
  assert.equal(sQueuedBehindOther.waitingOnOtherPlate, true);
  assert.equal(sQueuedBehindOther.showPill, true);
  assert.equal(sQueuedBehindOther.pillTrackPlateId, 'pl_A');

  // Print Drawer open on slicing plate A suppresses BOTH center card and top pill
  const sDrawerSame = resolveSliceProgressSurface({
    nav: { world: 'print', plateId: 'pl_1', plateView: '3d_sliced' },
    activePlateId: 'pl_1',
    runningPlateId: 'pl_1',
    drawerOpen: true,
    drawerPlateId: 'pl_1',
    runningAnim: true,
  });
  assert.equal(sDrawerSame.showCenterCard, false);
  assert.equal(sDrawerSame.showPill, false);

  // Exhaustive mutual-exclusion invariant sweep: whenever runningPlateId === effActivePid,
  // showCenterCard and showPill can NEVER BOTH be true!
  for (const world of ['print', 'assembly']) {
    for (const plateView of ['3d_model', '3d_sliced']) {
      for (const hasSlice of [false, true]) {
        for (const loading3D of [null, 'pl_1']) {
          for (const drawerOpen of [false, true]) {
            for (const canvasLoadVisible of [false, true]) {
              const r = resolveSliceProgressSurface({
                nav: { world, plateId: 'pl_1', plateView },
                activePlateId: 'pl_1',
                runningPlateId: 'pl_1',
                loading3DPlateId: loading3D,
                hasSlice,
                activePlateAnim: true,
                runningAnim: true,
                drawerOpen,
                drawerPlateId: drawerOpen ? 'pl_1' : null,
                canvasLoadVisible,
              });
              assert.equal(
                r.showCenterCard && r.showPill,
                false,
                `Mutual exclusion violated for same slicing plate: ${JSON.stringify({ world, plateView, hasSlice, loading3D, drawerOpen, canvasLoadVisible, r })}`,
              );
            }
          }
        }
      }
    }
  }

  // 31b. Shared-track binding invariance: binding center card & pill to slice:<plateId> yields identical %
  const mkMockEl = () => ({
    isConnected: true,
    dataset: { scaleFill: '1' },
    style: {},
    classList: { toggle() {} },
    textContent: '',
  });
  const mgr = createProgressBarManager();
  const trackKey = 'slice:pl_1';
  mgr.ensure(trackKey, {
    steps: [{ id: 'slicing', timeoutMs: 300000 }, { id: 'parsing', timeoutMs: 45000 }, { id: 'load_3d', timeoutMs: 60000 }],
    initialElapsedMs: 45000,
  });
  const cardFill = mkMockEl();
  const cardPct = mkMockEl();
  const pillFill = mkMockEl();
  const pillPct = mkMockEl();
  mgr.bind(trackKey, cardFill, cardPct);
  const pct1 = parseInt(cardPct.textContent, 10);
  assert.ok(pct1 >= 10 && pct1 <= 20, `Expected ~11% initial progress, got ${cardPct.textContent}`);
  mgr.bind(trackKey, pillFill, pillPct);
  const pct2 = parseInt(pillPct.textContent, 10);
  assert.equal(cardPct.textContent, pillPct.textContent, 'Center card and pill bound to the same track must display identical %');
  assert.ok(pct2 >= pct1, 'Switching binding to pill must never jump backwards');
  mgr.bind(trackKey, cardFill, cardPct);
  const pct3 = parseInt(cardPct.textContent, 10);
  assert.ok(pct3 >= pct2, 'Re-binding center card on Sliced return must never jump backwards or reset');

  // Guard 22: Exclusive DOM element ownership across competing tracks + unbindElements
  const competeKey = 'app_load';
  mgr.ensure(competeKey, { steps: [{ id: 'load', timeoutMs: 10000 }], initialElapsedMs: 1000 });
  mgr.bind(competeKey, cardFill, cardPct);
  const loadPct = parseInt(cardPct.textContent, 10);
  assert.ok(loadPct <= 15, `Expected app_load ~10%, got ${cardPct.textContent}`);
  // Completing/failing the evicted trackKey MUST NOT overwrite cardFill/cardPct now owned by app_load!
  mgr.fail(trackKey);
  assert.equal(parseInt(cardPct.textContent, 10), loadPct, 'Evicted track must never mutate DOM owned by another track');
  // Re-claiming cardFill/cardPct for a new slice track steals ownership back from app_load
  mgr.ensure('slice:pl_2', { steps: [{ id: 'slicing', timeoutMs: 100000 }], initialElapsedMs: 55000 });
  mgr.bind('slice:pl_2', cardFill, cardPct);
  assert.ok(parseInt(cardPct.textContent, 10) >= 55);
  mgr.fail(competeKey);
  assert.ok(parseInt(cardPct.textContent, 10) >= 55, 'Evicted app_load must never overwrite slice:pl_2 DOM');
  // unbindElements silences future updates to those elements
  const beforeUnbind = cardPct.textContent;
  mgr.unbindElements(cardFill, cardPct);
  mgr.fail('slice:pl_2');
  assert.equal(cardPct.textContent, beforeUnbind, 'unbindElements must detach DOM from all tracks');
  mgr.clear(trackKey);
  mgr.clear(competeKey);
  mgr.clear('slice:pl_2');

  // 31c. Static regression guards preventing drift or dual-track regressions
  const webDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../workspace/web');
  const printSrc = fs.readFileSync(path.join(webDir, 'print_ui.js'), 'utf8');
  const appSrc = fs.readFileSync(path.join(webDir, 'app.js'), 'utf8');

  assert.match(printSrc, /import\s*\{\s*resolveSliceProgressSurface\s*\}\s*from\s*'\.\/shared\/slice_progress_state\.js';/);
  assert.ok(printSrc.includes('resolveSliceProgressSurface({'), 'print_ui.js must delegate surface arbitration to resolveSliceProgressSurface');

  const updatePillIdx = printSrc.indexOf('function updateAutoSlicePill()');
  assert.ok(updatePillIdx > 0);
  const updatePillBlock = printSrc.slice(updatePillIdx, updatePillIdx + 4200);
  assert.ok(!/run\??\.pct\b/.test(updatePillBlock), 'updateAutoSlicePill must NOT fall back to raw run.pct — both surfaces must bind to progMgr');

  const finIdx = printSrc.indexOf('finishSlice3DLoad(plateId)');
  assert.ok(finIdx > 0);
  const finBlock = printSrc.slice(finIdx, finIdx + 450);
  assert.ok(finBlock.includes('if (loading3DPlateId !== pid)'), 'finishSlice3DLoad must guard loading3DPlateId !== pid so switching tabs cannot kill an active slice track');

  const setPvIdx = appSrc.indexOf('async function setPlateView(');
  const nextFnIdx = appSrc.indexOf('async function switchWorld(', setPvIdx);
  assert.ok(setPvIdx > 0 && nextFnIdx > setPvIdx);
  const setPvBlock = appSrc.slice(setPvIdx, nextFnIdx);
  assert.ok(setPvBlock.includes('printUI?.isPlateSlicing?.('), 'setPlateView("3d_sliced") must check printUI.isPlateSlicing before spawning APP_LOAD_KEY');
  const modelBranchIdx = setPvBlock.indexOf('// Switching to Model view');
  assert.ok(modelBranchIdx > 0);
  const modelBranchBlock = setPvBlock.slice(modelBranchIdx);
  assert.ok(!modelBranchBlock.includes('finishSlice3DLoad'), 'setPlateView("3d_model") must NOT call finishSlice3DLoad and kill active slice tracking');

  // 31d. Frame-1 Assembly switch transition & cross-project asmMeta scoping guards
  const platesSrc = fs.readFileSync(path.join(webDir, 'plates_ui.js'), 'utf8');
  assert.ok(platesSrc.includes('const asmMetaMatchesProject = (projId) =>'), 'plates_ui.js must scope asmMeta strictly by project_id');
  assert.ok(platesSrc.includes('asmMetaMatchesProject(proj.id) && asmObjs.length'), 'Assembly card part count must gate on asmMetaMatchesProject(proj.id)');
  assert.ok(platesSrc.includes('asmMetaMatchesProject(proj.id) && asmParts.length > 0'), 'Expanded Assembly parts list must gate on asmMetaMatchesProject(proj.id)');

  assert.ok(appSrc.includes('function beginAssemblySwitchTransition('), 'app.js must define beginAssemblySwitchTransition for frame-1 Print -> Assembly switches');
  assert.ok(appSrc.includes('function beginNavigationTransition('), 'app.js must route navigateTo transitions through unified beginNavigationTransition');
  const asmTransIdx = appSrc.indexOf('function beginAssemblySwitchTransition(');
  const navTransIdx = appSrc.indexOf('function beginNavigationTransition(', asmTransIdx);
  assert.ok(asmTransIdx > 0 && navTransIdx > asmTransIdx);
  const asmTransBlock = appSrc.slice(asmTransIdx, navTransIdx);
  assert.ok(asmTransBlock.includes("$('print-host')?.classList.add('hidden')"), 'beginAssemblySwitchTransition must hide #print-host on frame 1');
  assert.ok(asmTransBlock.includes("$('assembly-host')?.classList.remove('hidden')"), 'beginAssemblySwitchTransition must reveal #assembly-host on frame 1');
  assert.ok(asmTransBlock.includes('asmView.clearModel()'), 'beginAssemblySwitchTransition must clear prior project assembly geometry before loading a new project');
  assert.ok(asmTransBlock.includes('loadProgMgr.clear(APP_LOAD_KEY)'), 'beginAssemblySwitchTransition must reset APP_LOAD_KEY progress bar when switching to a new assembly');
  assert.ok(appSrc.includes('const prevEffBeforeReq = navStore.effectiveTarget();'), 'navigateTo must diff against navStore.effectiveTarget() so A -> B -> A mid-load immediately swaps the loading card');

  // 31e. Initial WebGL camera pose guard: constructor must never leave camera at (0,0,0) inside the build plate
  const avSrc = fs.readFileSync(path.join(webDir, 'assembly_view.js'), 'utf8');
  const camInitIdx = avSrc.indexOf('this.camera = new THREE.PerspectiveCamera(');
  assert.ok(camInitIdx > 0);
  const camInitBlock = avSrc.slice(camInitIdx, camInitIdx + 650);
  assert.ok(camInitBlock.includes('this.camera.position.copy(') && camInitBlock.includes('this.camera.lookAt('), 'AssemblyView constructor must initialize camera to a 3/4 isometric pose, never default (0,0,0)');
  assert.ok(avSrc.includes('fitCameraToWorldBbox(') && avSrc.includes('fitBuildPlate('), 'AssemblyView must provide fitCameraToWorldBbox and fitBuildPlate for zero-jump pre-load framing');
  assert.ok(appSrc.includes('printView.fitCameraToWorldBbox?.('), 'app.js must pre-frame camera from plate bbox before meshes finish streaming');

  // 31f. Slice miter feature-isolation & top-layer anti-moiré guards
  const seSrc = fs.readFileSync(path.join(webDir, 'three/slice_engine.js'), 'utf8');
  const miterCalls = seSrc.match(/computeLayerMitersFromCoords\([\s\S]*?\);/g) || [];
  assert.equal(miterCalls.length, 3, 'Expected 3 computeLayerMitersFromCoords call sites in slice_engine.js');
  for (const call of miterCalls) {
    assert.ok(
      /,\s*(lFeat,\s*lFlat|tFeat,\s*tFlat,\s*topMiterPartners|pFeat\.subarray\(pStart,\s*pEnd\),\s*pFlat\.subarray\(pStart,\s*pEnd\))\s*\);/.test(call),
      `Every computeLayerMitersFromCoords call in slice_engine.js must pass both featArr and flatOpenArr (plus topMiterPartners on topMesh): ${call}`
    );
  }
  assert.ok(seSrc.includes('MITER_ROUND_CAP_THRESHOLD') && seSrc.includes('_roundCap0') && seSrc.includes('_tRoundCap0'), 'Both lower-layer and top-layer bead shaders must wire unified rounded open nozzle caps');
  assert.ok(seSrc.includes('attribute vec2 aMiterPartner;') && seSrc.includes('uniform float uSegLimit;'), 'topMat must gate miters against uSegLimit via aMiterPartner so partially printed beads stay solid-capped');
  assert.ok(seSrc.includes('uniform float uActiveSegIdx;') && seSrc.includes('uniform float uActiveSegFrac;'), 'topMat must support smooth GPU partial-extrusion animation via uActiveSegIdx/uActiveSegFrac');
  assert.ok(seSrc.includes('_tPartnerGrowing0') && seSrc.includes('_tPartnerGrowing1'), 'topMat must defer corner mitering on both sides until an animating segment finishes so no triangular hole opens mid-extrusion');
  assert.ok(avSrc.includes('this._tickStepAnim?.(') && avSrc.includes('easeInOut: !!opts.onlyIfOutOfFrame'), 'AssemblyView must tick step animations and use smoothstep ease-in-out on nozzle reframes');
  const scrubSrc = fs.readFileSync(path.join(webDir, 'scrubbers.js'), 'utf8');
  const gcodeSrc = fs.readFileSync(path.join(webDir, 'gcode_inspector.js'), 'utf8');
  assert.ok(!scrubSrc.includes('maxCruise') && scrubSrc.includes('createSteadyStepHoldOpts('), 'scrubbers.js must use SSOT createSteadyStepHoldOpts (no accelerating stride)');
  assert.ok(!gcodeSrc.includes('ms > 1400') && gcodeSrc.includes('createSteadyStepHoldOpts('), 'gcode_inspector.js must share SSOT createSteadyStepHoldOpts (no duplicate interval config)');
  const stylesSrc = fs.readFileSync(path.join(webDir, 'styles.css'), 'utf8');
  assert.ok(stylesSrc.includes('.pd-issue-txt > span {') && !stylesSrc.includes('.pd-issue-txt span {'), 'styles.css must scope .pd-issue-txt > span to direct children so inline .pd-cluster-cnt badges do not stretch full-width');
  assert.ok(seSrc.includes("bindSliceCutUniforms(shader.uniforms, sliceCutUniforms, ['uCutNear', 'uProjScaleY'])"), 'topMat must bind uProjScaleY for Nyquist anti-moiré mipmapping');
  assert.ok(seSrc.includes('float _tBeadFade = 1.0;') && seSrc.includes('_tBeadFade = smoothstep('), 'topMat must attenuate sub-pixel bead AO/normal modulation via _tBeadFade');
  assert.ok(seSrc.includes('vColor.rgb = _tAo * instanceColor.rgb;'), 'topMat anti-moiré AO blend must preserve instanceColor.rgb');
  const bgSrc = fs.readFileSync(path.join(webDir, 'three/bead_geometry.js'), 'utf8');
  const miterFnIdx = bgSrc.indexOf('export function computeLayerMitersFromCoords(');
  const nextExportIdx = bgSrc.indexOf('export function makeJointCapGeometry(', miterFnIdx);
  assert.ok(miterFnIdx > 0 && nextExportIdx > miterFnIdx);
  const miterFnBody = bgSrc.slice(miterFnIdx, nextExportIdx);
  assert.ok(!/\b(?:x0Arr|z0Arr|x1Arr|z1Arr|yArr)\s*\[[^\]]+\]\s*=/.test(miterFnBody), 'computeLayerMitersFromCoords must be strictly read-only on all input coordinate arrays');
  assert.ok(!seSrc.includes('scarfU8: null'), 'slice_engine.js must never hardcode scarfU8: null on hiResPatch (breaks lower-layer scarf coloring on zoom)');
  const ssPySrc = fs.readFileSync(path.resolve(webDir, '../slice_stream.py'), 'utf8');
  const regFnIdx = ssPySrc.indexOf('def build_slice_region_3d_payload(');
  assert.ok(regFnIdx > 0);
  const regFnSrc = ssPySrc.slice(regFnIdx);
  assert.ok(
    ssPySrc.includes('def _pack_segment_record(')
    && ssPySrc.includes('0x4000')
    && regFnSrc.includes('_pack_segment_record(')
    && regFnSrc.includes('scarf_top_ids'),
    'build_slice_region_3d_payload must delegate to unified _pack_segment_record with scarf_top_ids (0x4000)'
  );

  // 31g. Kills M6: evalTopCapFlags truth table + GLSL !wasOpen / brick-mask roundCap clearing guards
  {
    // Open flat scarf segment while partially animating MUST stay flat-capped (roundCap === false!)
    const scarfOpen = evalTopCapFlags({
      aMiter0: _MITER_OPEN_FLAT_I8,
      aMiter1: _MITER_OPEN_FLAT_I8,
      partner0: -1,
      partner1: -1,
      segLimit: 50,
      activeSegIdx: 12,
      activeSegFrac: 0.4,
      isPartial: true,
    });
    assert.equal(scarfOpen.open0, true);
    assert.equal(scarfOpen.open1, true);
    assert.equal(scarfOpen.roundCap0, false, 'Open flat scarf start must NOT bulge into round cap during step animation');
    assert.equal(scarfOpen.roundCap1, false, 'Open flat scarf end must NOT bulge into round cap during step animation');

    // Open round nozzle stop preserves roundCap === true
    const openStop = evalTopCapFlags({
      aMiter0: _MITER_OPEN_I8,
      aMiter1: _MITER_OPEN_I8,
      partner0: -1,
      partner1: -1,
      segLimit: 50,
      isPartial: false,
    });
    assert.equal(openStop.open0, true);
    assert.equal(openStop.roundCap0, true);
    assert.equal(openStop.open1, true);
    assert.equal(openStop.roundCap1, true);

    // Growing partner opens mitered joint into roundCap when not flat, flat when partner encoded flat (< -1.5)
    const growingRound = evalTopCapFlags({
      aMiter0: 62,
      aMiter1: -62,
      partner0: 5,
      partner1: 7,
      segLimit: 20,
      activeSegIdx: 5,
      activeSegFrac: 0.5,
      isPartial: false,
    });
    assert.equal(growingRound.open0, true);
    assert.equal(growingRound.roundCap0, true);
    assert.equal(growingRound.open1, false);
    assert.equal(growingRound.roundCap1, false);

    const growingFlat = evalTopCapFlags({
      aMiter0: 62,
      aMiter1: -62,
      partner0: -(5 + 2),
      partner1: 7,
      segLimit: 20,
      activeSegIdx: 5,
      activeSegFrac: 0.5,
      isPartial: false,
    });
    assert.equal(growingFlat.open0, true);
    assert.equal(growingFlat.roundCap0, false, 'Flat-encoded scarf partner must stay flat-capped while growing');

    // Unprinted partner (partner >= segLimit) opens joint with roundCap
    const unprinted = evalTopCapFlags({
      aMiter0: 62,
      aMiter1: -62,
      partner0: 4,
      partner1: 12,
      segLimit: 10,
      activeSegIdx: -1,
      activeSegFrac: 1.0,
      isPartial: false,
    });
    assert.equal(unprinted.open0, false);
    assert.equal(unprinted.roundCap0, false);
    assert.equal(unprinted.open1, true);
    assert.equal(unprinted.roundCap1, true);

    // Completed miter joint stays welded (open === false, roundCap === false)
    const welded = evalTopCapFlags({
      aMiter0: 62,
      aMiter1: -62,
      partner0: 4,
      partner1: 6,
      segLimit: 20,
      activeSegIdx: -1,
      activeSegFrac: 1.0,
      isPartial: false,
    });
    assert.equal(welded.open0, false);
    assert.equal(welded.open1, false);
    assert.equal(welded.roundCap0, false);
    assert.equal(welded.roundCap1, false);

    // Static GLSL mirror guards in slice_engine.js
    assert.ok(seSrc.includes('!_tWasOpen0') && seSrc.includes('!_tWasOpen1'), 'topMat must gate missing-partner round caps on !_tWasOpen0 / !_tWasOpen1');
    const clipIdx = seSrc.indexOf('bool _bamApplyBrickMaskClip(');
    assert.ok(clipIdx > 0);
    const clipBlock = seSrc.slice(clipIdx, clipIdx + 1200);
    assert.ok(
      clipBlock.includes('inout bool roundCap0, inout bool roundCap1')
      && clipBlock.includes('roundCap0 = false')
      && clipBlock.includes('roundCap1 = false'),
      '_bamApplyBrickMaskClip must clear roundCap0/roundCap1 on bisected brick ends'
    );
  }

  // 31h. Name-based feature depth-bias SSOT + static forbidden hardcoded-index guards
  {
    const featNames = [
      'Outer wall',
      'Inner wall',
      'Overhang wall',
      'Bridge',
      'Internal Bridge',
      'Top surface',
      'Bottom surface',
      'Floating vertical shell',
      'Internal solid infill',
      'Sparse infill',
      'Gap infill',
      'Ironing',
      'Support',
    ];
    const lut = buildFeatHyBiasLut(featNames);
    const idxOf = (nm) => featNames.indexOf(nm);
    assert.ok(lut[idxOf('Outer wall')] > lut[idxOf('Inner wall')], 'Outer wall must outrank Inner wall');
    assert.ok(lut[idxOf('Inner wall')] > lut[idxOf('Ironing')], 'Inner wall must strictly outrank Ironing');
    assert.ok(lut[idxOf('Ironing')] > lut[idxOf('Top surface')], 'Ironing must strictly outrank Top surface');
    assert.ok(lut[idxOf('Outer wall')] > lut[idxOf('Ironing')], 'Outer wall must strictly outrank Ironing');

    // Exact 16-bucket aCol.a encoding round-trip matching compact shader floor(aCol.a * 16.0)
    const prioLut = buildFeatPriorityLut(featNames);
    const alphaLut = buildFeatAlphaLut(featNames);
    for (let i = 0; i < featNames.length; i++) {
      const normA = alphaLut[i] / 255.0;
      const fCode = Math.floor(normA * 16.0);
      const decTier = Math.floor(fCode * 0.5);
      const decIron = fCode % 2;
      assert.equal(decTier, prioLut[i], `aCol.a tier round-trip failed for ${featNames[i]}`);
      assert.equal(decIron, featNames[i].toLowerCase().includes('ironing') ? 1 : 0, `aCol.a ironing flag failed for ${featNames[i]}`);
      const shaderTopBias = (decTier - FEAT_TOP_TIER_MAX) * FEAT_TOP_BIAS_STEP;
      assert.ok(Math.abs(shaderTopBias - lut[i]) < 1e-9, `shader topBias must match buildFeatHyBiasLut for ${featNames[i]}`);
    }

    // Ironing step-over spacing measurement ignores short turnarounds & non-ironing features,
    // and resolves independent spacings per contiguous ironing run on multi-object layers
    const ix0 = new Float32Array([0, 66.462, 66.462, 66.312, 66.312, 66.162, 66.162, 66.012]);
    const iz0 = new Float32Array([0, 170.0,  173.0,  173.0,  170.0,  170.0,  173.0,  173.0]);
    const ix1 = new Float32Array([10, 66.462, 66.312, 66.312, 66.162, 66.162, 66.012, 66.012]);
    const iz1 = new Float32Array([0, 173.0,  173.0,  170.0,  170.0,  173.0,  173.0,  170.0]);
    const iFeat = new Uint8Array([0, 5, 5, 5, 5, 5, 5, 5]);
    const singleRun = computeIroningPassWidths(ix0, iz0, ix1, iz1, iFeat, ix0.length, 5, 0.40);
    assert.equal(singleRun[0], 0, 'non-ironing segment should report 0 ironing width');
    assert.ok(Math.abs(singleRun[1] - 0.15) < 0.002, `expected ~0.15mm ironing spacing, got ${singleRun[1]}`);
    const isolated = computeIroningPassWidths(ix0, iz0, ix1, iz1, new Uint8Array([0, 5, 0, 0, 0, 0, 0, 0]), 8, 5, 0.40);
    assert.equal(isolated[1], 0, 'isolated single ironing pass should report 0 spacing');
    // Cropped hiResPatch fallback preserves cached per-layer spacing instead of ballooning to raw header width
    assert.ok(Math.abs(resolveIroningBeadWidth(0.40, 0, 0.15) - 0.15) < 1e-6, 'layerFallbackW must clamp cropped patch ironing width');
    assert.ok(Math.abs(resolveIroningBeadWidth(0.40, 0.12, 0.15) - 0.12) < 1e-6, 'measured runW must win over layerFallbackW');
    assert.ok(Math.abs(resolveIroningBeadWidth(0.10, 0.15, 0.15) - 0.10) < 1e-6, 'rawW narrower than spacing must not be inflated');
    // Multi-object layer: Run A (0.10mm spacing at X=10) + >3mm jump + Run B (0.22mm spacing at X=40)
    const mx0 = new Float32Array([10.0, 10.10, 10.20, 40.0, 40.22, 40.44]);
    const mz0 = new Float32Array([0.0,  3.0,   0.0,   0.0,  3.0,   0.0]);
    const mx1 = new Float32Array([10.0, 10.10, 10.20, 40.0, 40.22, 40.44]);
    const mz1 = new Float32Array([3.0,  0.0,   3.0,   3.0,  0.0,   3.0]);
    const mFeat = new Uint8Array([5, 5, 5, 5, 5, 5]);
    const perRun = computeIroningPassWidths(mx0, mz0, mx1, mz1, mFeat, 6, 5, 0.40);
    assert.ok(Math.abs(perRun[0] - 0.10) < 0.002 && Math.abs(perRun[2] - 0.10) < 0.002, `Run A expected ~0.10mm, got ${perRun[0]}`);
    assert.ok(Math.abs(perRun[3] - 0.22) < 0.002 && Math.abs(perRun[5] - 0.22) < 0.002, `Run B expected ~0.22mm, got ${perRun[3]}`);

    // Active-layer nozzle path overlay builds exact extrusion centerlines + travel gaps + cumulative draw ranges
    const px0 = new Float32Array([0, 10, 20]);
    const pz0 = new Float32Array([0,  0,  5]);
    const px1 = new Float32Array([10, 15, 25]);
    const pz1 = new Float32Array([0,  0,  5]);
    const pyT = new Float32Array([22.9, 22.9, 22.9]);
    const paths = buildActiveLayerNozzlePaths(px0, pz0, px1, pz1, pyT, 3);
    assert.equal(paths.extPos.length, 18, '3 extrusion segments = 6 vertices = 18 floats');
    assert.equal(paths.travelPos.length, 6, '1 disconnected jump (15,0)->(20,5) = 2 travel vertices = 6 floats');
    assert.deepEqual([...paths.segExtVertEnd], [2, 4, 6]);
    assert.deepEqual([...paths.segTravelVertEnd], [0, 0, 2]);
    assert.ok(
      lut[idxOf('Internal solid infill')] > lut[idxOf('Sparse infill')],
      'Internal solid infill must strictly outrank Sparse infill'
    );
    assert.ok(
      lut[idxOf('Floating vertical shell')] > lut[idxOf('Sparse infill')],
      'Floating vertical shell must strictly outrank Sparse infill'
    );
    assert.equal(lut[idxOf('Gap infill')], lut[idxOf('Top surface')]);
    // Reordered feature table still maps strictly by name, never by index!
    const shuffled = ['Sparse infill', 'Internal solid infill', 'Outer wall', 'Floating vertical shell'];
    const sLut = buildFeatHyBiasLut(shuffled);
    assert.equal(sLut[2], 0.0, 'Outer wall must map to 0.0 regardless of index');
    assert.ok(sLut[1] > sLut[0], 'Internal solid infill must outrank Sparse infill at any index');
    assert.ok(sLut[3] > sLut[0], 'Floating vertical shell must outrank Sparse infill at any index');

    assert.ok(!/featIdx\s*===\s*\d+/.test(bgSrc), 'bead_geometry.js must not hardcode numeric featIdx comparisons');
    assert.ok(!/\bfi\s*===\s*0\b/.test(seSrc), 'slice_engine.js must not hardcode fi === 0 for Outer wall');
  }

  // 31i. Kills M7: bindHoldRepeat async generation guard, false termination, disabled & visibilitychange stop
  {
    const prevWindow = globalThis.window;
    const prevDocument = globalThis.document;
    const fakeWin = new EventTarget();
    const fakeDoc = new EventTarget();
    fakeDoc.hidden = false;
    globalThis.window = fakeWin;
    globalThis.document = fakeDoc;

    const makeFakeBtn = () => {
      const btn = new EventTarget();
      btn.disabled = false;
      btn.isConnected = true;
      btn.offsetParent = {};
      btn.classList = {
        _set: new Set(),
        add(c) { this._set.add(c); },
        remove(c) { this._set.delete(c); },
        has(c) { return this._set.has(c); },
      };
      btn.setPointerCapture = () => {};
      btn.releasePointerCapture = () => {};
      return btn;
    };
    const mkPtrEvt = (type, pointerId = 1) => {
      const e = new Event(type);
      e.button = 0;
      e.pointerId = pointerId;
      e.preventDefault = () => {};
      return e;
    };

    try {
      // (a) stepFn returning false terminates immediately (no subsequent timer ticks)
      {
        const btn = makeFakeBtn();
        let calls = 0;
        const teardown = bindHoldRepeat(btn, () => {
          calls += 1;
          return false;
        }, { initialDelay: 35, interval: 35 });
        btn.dispatchEvent(mkPtrEvt('pointerdown', 1));
        await new Promise((r) => setTimeout(r, 110));
        assert.equal(calls, 1, 'bindHoldRepeat must stop immediately when stepFn returns false');
        assert.equal(btn.classList.has('holding'), false);
        teardown();
      }

      // (b) rapid release + re-press across in-flight async stepFn NEVER spawns two concurrent timer chains
      {
        const btn = makeFakeBtn();
        let resolveHold1 = null;
        let hold1Calls = 0;
        const tickTimestamps = [];
        let mode = 'hold1';
        const teardown = bindHoldRepeat(btn, async () => {
          if (mode === 'hold1') {
            hold1Calls += 1;
            await new Promise((r) => { resolveHold1 = r; });
            return true;
          }
          tickTimestamps.push(performance.now());
          return true;
        }, { initialDelay: 40, interval: 40 });

        // Start hold 1 (in-flight async promise), release, immediately start hold 2
        btn.dispatchEvent(mkPtrEvt('pointerdown', 10));
        assert.equal(hold1Calls, 1);
        btn.dispatchEvent(mkPtrEvt('pointerup', 10));
        mode = 'hold2';
        btn.dispatchEvent(mkPtrEvt('pointerdown', 11));
        // Now resolve stale hold 1 promise while hold 2 is active!
        resolveHold1();
        await new Promise((r) => setTimeout(r, 155));
        btn.dispatchEvent(mkPtrEvt('pointerup', 11));
        const countAfterRelease = tickTimestamps.length;
        await new Promise((r) => setTimeout(r, 90));
        assert.equal(tickTimestamps.length, countAfterRelease, 'No stale timer chain may continue after pointerup');
        // With 40ms interval over 155ms: tick 0 + at most 4 ticks (~3-4); two overlapping chains would produce 6-8+
        assert.ok(countAfterRelease >= 2 && countAfterRelease <= 5, `Expected single timer chain (2..5 ticks), got ${countAfterRelease}`);
        teardown();
      }

      // (c) el.disabled = true stops active hold cleanly
      {
        const btn = makeFakeBtn();
        let calls = 0;
        const teardown = bindHoldRepeat(btn, () => {
          calls += 1;
          if (calls === 2) btn.disabled = true;
          return true;
        }, { initialDelay: 35, interval: 35 });
        btn.dispatchEvent(mkPtrEvt('pointerdown', 20));
        await new Promise((r) => setTimeout(r, 140));
        assert.equal(calls, 2, 'bindHoldRepeat must stop immediately once button becomes disabled');
        assert.equal(btn.classList.has('holding'), false);
        teardown();
      }

      // (d) document.hidden = true + visibilitychange stops active hold cleanly
      {
        const btn = makeFakeBtn();
        let calls = 0;
        const teardown = bindHoldRepeat(btn, () => {
          calls += 1;
          return true;
        }, { initialDelay: 35, interval: 35 });
        btn.dispatchEvent(mkPtrEvt('pointerdown', 30));
        await new Promise((r) => setTimeout(r, 55));
        fakeDoc.hidden = true;
        fakeDoc.dispatchEvent(new Event('visibilitychange'));
        const frozenCalls = calls;
        await new Promise((r) => setTimeout(r, 110));
        assert.equal(calls, frozenCalls, 'visibilitychange with document.hidden=true must stop active hold');
        assert.equal(btn.classList.has('holding'), false);
        teardown();
      }
    } finally {
      if (prevWindow === undefined) delete globalThis.window; else globalThis.window = prevWindow;
      if (prevDocument === undefined) delete globalThis.document; else globalThis.document = prevDocument;
    }
  }

  // gcode_inspector.js: pending async step() must return false and NEVER restart progression after world switch to Assembly
  {
    const prevFetch = globalThis.fetch;
    const prevDoc = globalThis.document;
    const els = new Map();
    const makeEl = () => ({
      innerHTML: '',
      textContent: '',
      scrollTop: 0,
      clientHeight: 200,
      style: {},
      classList: {
        _s: new Set(),
        toggle(k, f) { if (f === undefined) { if (this._s.has(k)) this._s.delete(k); else this._s.add(k); } else if (f) this._s.add(k); else this._s.delete(k); },
        add(k) { this._s.add(k); },
        remove(k) { this._s.delete(k); },
      },
      querySelectorAll: () => [],
      querySelector: () => null,
      appendChild: () => {},
    });
    const fake$ = (id) => {
      if (!els.has(id)) els.set(id, makeEl());
      return els.get(id);
    };
    let resolveFetch = null;
    globalThis.fetch = () => new Promise((r) => { resolveFetch = r; });
    globalThis.document = {
      createElement: () => makeEl(),
      createDocumentFragment: () => makeEl(),
      querySelectorAll: () => [],
    };
    try {
      let curWorld = 'print';
      let progCalls = 0;
      const insp = createGcodeInspector({
        $: fake$,
        toast: () => {},
        printView: {
          slice3d: null,
          setNozzleKeepVisibleAtEnd: () => {},
          setNozzlePose: () => {},
        },
        bindHoldRepeat: () => {},
        getState: () => ({ world: curWorld }),
        getSliceMeta: () => ({ total_layers: 2 }),
        getLoadedPlateKey: () => 'plate_1',
        getFilData: () => null,
        getLayerList: () => [{ layer: 1, z: 0.2 }, { layer: 2, z: 0.4 }],
        getActiveLayerIdx: () => 0,
        getActiveLayerProg: () => 0,
        setLayerProgression: () => { progCalls += 1; },
        setActiveLayerIndex: async () => {},
        pushState: () => {},
        syncViewportHeight: () => {},
        paintProgMinimap: () => {},
      });
      insp.setOpen(true, false);
      const pendingStep = insp.step(+1, { animateStep: true });
      // Switch world to Assembly while /api/slice/layer/1/gcode fetch is still in flight
      curWorld = 'assembly';
      resolveFetch({
        ok: true,
        json: async () => ({
          lines: [
            { ln: 1, raw: 'G1 X10 Y10 E0.5', kind: 'extrude', seg: 1, plain: 'Print wall' },
            { ln: 2, raw: 'G1 X20 Y10 E0.5', kind: 'extrude', seg: 2, plain: 'Print wall' },
          ],
        }),
      });
      const stepRes = await pendingStep;
      assert.equal(stepRes, false, 'step() must return false if world switched away from print while awaiting G-code');
      assert.equal(progCalls, 0, 'step() must NOT call setLayerProgression after switching to Assembly');
    } finally {
      if (prevFetch === undefined) delete globalThis.fetch; else globalThis.fetch = prevFetch;
      if (prevDoc === undefined) delete globalThis.document; else globalThis.document = prevDoc;
    }
  }
}

// Remote Access UI helpers (formatBindBadge + truthful LAN warning constant) & ffmpeg topo key
{
  const mod = await import('../workspace/web/remote_access_ui.js');
  assert.deepEqual(mod.formatBindBadge({ bind_host: '127.0.0.1', port: 8012 }), {
    kind: 'local',
    label: 'Local Only (127.0.0.1:8012)',
  });
  assert.deepEqual(mod.formatBindBadge({ bind_host: '0.0.0.0', port: 8012 }), {
    kind: 'lan',
    label: 'LAN Exposed (0.0.0.0:8012)',
  });
  assert.match(mod.LAN_SECURITY_WARNING, /no login password/i);
  assert.match(mod.LAN_SECURITY_WARNING, /Tailscale/i);

  const dashMod = await import('../workspace/web/dashboard_ui.js');
  const kMissing = dashMod.computeDashboardTopoKey({ printerId: 'p1', ffmpegBannerKey: '0:1:0:' });
  const kInstalled = dashMod.computeDashboardTopoKey({ printerId: 'p1', ffmpegBannerKey: '1:1:0:' });
  assert.notEqual(kMissing, kInstalled, 'computeDashboardTopoKey must react to ffmpeg readiness changes');

  // Verify remote_access_ui.js close() clears #remote-access hash via history.replaceState
  // and renders the opt-in "Allow in Windows Firewall" button ONLY on Windows when LAN is enabled.
  const prevWindow = globalThis.window;
  const prevDoc = globalThis.document;
  const prevFetch = globalThis.fetch;
  try {
    let replacedUrl = null;
    const makeClassList = () => {
      const set = new Set();
      return {
        add: (c) => set.add(c),
        remove: (c) => set.delete(c),
        toggle: (c, f) => (f ? set.add(c) : set.delete(c)),
        has: (c) => set.has(c),
      };
    };
    const bodyEl = {
      innerHTML: '',
      querySelector: () => null,
      querySelectorAll: () => [],
    };
    const els = {
      'remote-access-scrim': { classList: makeClassList(), addEventListener: () => {} },
      'remote-access-modal': { classList: makeClassList(), addEventListener: () => {} },
      'remote-access-body': bodyEl,
      'btn-remote-access': { classList: makeClassList(), addEventListener: () => {}, title: '' },
      'ra-modal-close': { addEventListener: () => {} },
    };
    globalThis.window = {
      location: { pathname: '/', search: '?open=remote-access', hash: '#remote-access' },
      history: {
        replaceState: (_s, _t, url) => {
          replacedUrl = url;
          globalThis.window.location.hash = '';
          globalThis.window.location.search = '';
        },
      },
      addEventListener: () => {},
      dispatchEvent: () => {},
    };
    globalThis.document = {
      addEventListener: () => {},
    };
    let mockOs = 'windows';
    let mockBind = '0.0.0.0';
    globalThis.fetch = async (url) => {
      if (String(url).includes('/api/desktop/network')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            ok: true,
            bind_host: mockBind,
            configured_bind_host: mockBind,
            port: 8012,
            lan_warning_acknowledged: mockBind === '0.0.0.0',
            managed_by: 'tauri',
            lan_urls: mockBind === '0.0.0.0' ? ['http://192.168.1.50:8012'] : [],
            can_edit: true,
            active_print_job: false,
            restart_required: false,
          }),
        };
      }
      if (String(url).includes('/api/desktop/capabilities')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            ok: true,
            os: mockOs,
            platform: mockOs === 'windows' ? 'win32' : 'darwin',
            ffmpeg_installed: true,
            ffmpeg_path: 'C:\\ffmpeg\\ffmpeg.exe',
            install_method: 'winget',
            can_install_ffmpeg: false,
            is_remote: false,
          }),
        };
      }
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    };

    const ui = mod.createRemoteAccessUI({ $: (id) => els[id] || null, toast: () => {} });
    ui.open();
    await new Promise((r) => setTimeout(r, 20));
    assert.match(bodyEl.innerHTML, /id="ra-win-firewall"/, 'Windows + LAN enabled must show Allow in Windows Firewall button');
    assert.match(bodyEl.innerHTML, /Allow in Windows Firewall/);

    // macOS must NOT render the Windows Firewall button
    mockOs = 'macos';
    await ui.refresh();
    assert.doesNotMatch(bodyEl.innerHTML, /id="ra-win-firewall"/, 'Non-Windows must not show Windows Firewall button');

    // Windows + local-only must NOT render the Windows Firewall button
    mockOs = 'windows';
    mockBind = '127.0.0.1';
    await ui.refresh();
    assert.doesNotMatch(bodyEl.innerHTML, /id="ra-win-firewall"/, 'Local-only mode must not show Windows Firewall button');

    // close() must clear #remote-access and ?open=remote-access via history.replaceState
    ui.close();
    assert.equal(replacedUrl, '/', 'close() must clear #remote-access hash and ?open=remote-access param');
    assert.equal(ui.isOpen(), false);

    // waitForServerBack() must ignore old PID and mismatched bind_host until new PID + targetHost appear
    const healthSeq = [
      { ok: true, json: async () => ({ ok: true, pid: 1001, bind_host: '127.0.0.1' }) }, // old process still shutting down
      { ok: false, json: async () => ({ ok: false }) }, // transient 503
      { ok: true, json: async () => ({ ok: true, pid: 1001, bind_host: '0.0.0.0' }) }, // stale PID
      { ok: true, json: async () => ({ ok: true, pid: 2002, bind_host: '127.0.0.1' }) }, // wrong bind_host
      { ok: true, json: async () => ({ ok: true, pid: 2002, bind_host: '0.0.0.0' }) }, // new PID + targetHost!
    ];
    let pollCount = 0;
    let readyData = null;
    const okBack = await mod.waitForServerBack('0.0.0.0', 1001, {
      pollIntervalMs: 1,
      timeoutMs: 1000,
      fetchFn: async () => {
        const idx = Math.min(pollCount, healthSeq.length - 1);
        pollCount += 1;
        return healthSeq[idx];
      },
      onReady: async (d) => { readyData = d; },
    });
    assert.equal(okBack, true);
    assert.equal(pollCount, 5, 'waitForServerBack must keep polling until BOTH new PID and target bind_host match');
    assert.equal(readyData?.pid, 2002);
    assert.equal(readyData?.bind_host, '0.0.0.0');

    // A10: waitForServerBack() must abort a stalled /health request via AbortController signal
    // so a hanging fetch never outlasts the deadline.
    let abortObserved = 0;
    const t0 = Date.now();
    const stalledRes = await mod.waitForServerBack('0.0.0.0', 1001, {
      pollIntervalMs: 5,
      timeoutMs: 280,
      fetchFn: (_url, opts) => new Promise((_resolve, reject) => {
        assert.ok(opts?.signal, 'waitForServerBack must pass AbortController signal to fetchFn');
        opts.signal.addEventListener('abort', () => {
          abortObserved += 1;
          reject(new Error('aborted'));
        });
      }),
    });
    const elapsedMs = Date.now() - t0;
    assert.equal(stalledRes, false, 'stalled /health must resolve false after deadline');
    assert.ok(abortObserved >= 1, 'stalled /health request must be aborted via AbortController signal');
    assert.ok(elapsedMs < 1500, `stalled waitForServerBack should finish promptly after abort, took ${elapsedMs}ms`);

    // print_ui.js resolvePrintCtaTitle() honors manual_handoff local vs remote labels
    const printMod = await import('../workspace/web/print_ui.js');
    assert.equal(
      printMod.resolvePrintCtaTitle({ resolvedTransport: 'manual_handoff', isRemote: false, printerName: 'P1S' }),
      'Slice & Open in Bambu Studio',
    );
    assert.equal(
      printMod.resolvePrintCtaTitle({ resolvedTransport: 'manual_handoff', isRemote: true, printerName: 'P1S' }),
      'Prepare Print File',
    );
    assert.equal(
      printMod.resolvePrintCtaTitle({ resolvedTransport: 'bsgui', isRemote: false, printerName: 'P1S' }),
      'Print on P1S',
    );
    assert.equal(
      printMod.resolvePrintCtaTitle({ resolvedTransport: 'lan_ftps', isRemote: false, amsOffline: true, printerName: 'P1S' }),
      'Print via External Spool',
    );

    // Round 9 Slice 1: ams_editor.js model-scoped profile cache + blob_cache.js buildPrintThumbSig
    const amsEditorMod = await import('../workspace/web/ams_editor.js');
    const blobCacheMod = await import('../workspace/web/blob_cache.js');
    amsEditorMod.clearFilamentProfilesCache();
    const profUrls = [];
    globalThis.fetch = async (url) => {
      profUrls.push(String(url));
      const model = new URL(`http://localhost${url}`).searchParams.get('printer_model') || 'ANY';
      return {
        ok: true,
        status: 200,
        json: async () => ({ ok: true, profiles: [{ id: `prof-${model}`, name: `PLA @ ${model}`, material: 'PLA' }] }),
      };
    };
    const p1sProfs = await amsEditorMod.loadFilamentProfiles('PLA', { printerModel: 'P1S' });
    const h2dProfs = await amsEditorMod.loadFilamentProfiles('PLA', { printerModel: 'H2D' });
    const p1sProfsCached = await amsEditorMod.loadFilamentProfiles('PLA', { printerModel: 'P1S' });
    assert.equal(profUrls.length, 2, 'Different printer models must fetch separate filament profile lists');
    assert.match(profUrls[0], /printer_model=P1S/);
    assert.match(profUrls[1], /printer_model=H2D/);
    assert.equal(p1sProfs[0].id, 'prof-P1S');
    assert.equal(h2dProfs[0].id, 'prof-H2D');
    assert.equal(p1sProfsCached[0].id, 'prof-P1S');

    const ts1 = blobCacheMod.buildPrintThumbSig({ print_sig: 'sigA', selected_printer_id: 'p1s', bed_mm: [256, 256] });
    const ts2 = blobCacheMod.buildPrintThumbSig({ print_sig: 'sigA', selected_printer_id: 'h2d', bed_mm: [350, 320] });
    assert.notEqual(ts1, ts2, 'buildPrintThumbSig must change when printer_id or bed_mm changes');
    assert.equal(blobCacheMod.buildPrintThumbSig({ print_sig: '' }), null);
  } finally {
    globalThis.window = prevWindow;
    globalThis.document = prevDoc;
    globalThis.fetch = prevFetch;
  }
}

  console.log('WEB_MODULES_TESTS_PASS');
