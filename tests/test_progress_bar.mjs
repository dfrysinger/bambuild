#!/usr/bin/env node
import assert from 'node:assert/strict';
import { createTimeoutProgress, createProgressBarManager } from '../workspace/web/progress_bar.js';

// 1. Single-step curve: linear through 75%, proportional 25% asymptotic tail, capped at 95% while running
{
  let t = 0;
  const ctrl = createTimeoutProgress({
    steps: [{ id: 'boot', timeoutMs: 100_000 }],
    nowFn: () => t,
  });
  let prev = ctrl.getProgress();
  let p50 = 0;
  let p75 = 0;
  for (let i = 1; i <= 90; i++) {
    t = i * 1000;
    const p = ctrl.tick(t);
    assert(p > prev, `Progress must strictly increase at ${i}s: ${p} <= ${prev}`);
    if (i === 50) p50 = p;
    if (i === 75) p75 = p;
    prev = p;
  }
  // Linear phase through 75% of budget (tailFloor = 25% = 25s kicks in after 75s)
  assert(Math.abs(p50 - 0.505) < 0.01, `Expected ~0.505 at 50/100s, got ${p50}`);
  assert(Math.abs(p75 - 0.758) < 0.01, `Expected ~0.758 at 75/100s, got ${p75}`);
  // Asymptotic tail at 90s: rem clamped to 25s so progress eases smoothly to ~0.869 (< 0.90)
  assert(Math.abs(prev - 0.8686) < 0.005, `Expected ~0.8686 at 90/100s, got ${prev}`);

  // Past timeout before completion/error arrives: still advances monotonically below the 95% cap
  t = 105_000;
  const pLate = ctrl.tick(t);
  assert(pLate > prev && pLate < 0.95, `Expected gentle monotonic tail below 0.95 cap, got ${pLate}`);

  // Far past timeout: caps strictly at 0.95 while running (never freezes at 99% or hits 1.0 early)
  let pCap = pLate;
  for (let i = 106; i <= 250; i++) {
    t = i * 1000;
    const p = ctrl.tick(t);
    assert(p >= pCap && p <= 0.95, `Progress must stay monotonic and <=0.95 at ${i}s, got ${p}`);
    pCap = p;
  }
  assert.equal(pCap, 0.95, `Expected running asymptote cap at 0.95, got ${pCap}`);
  assert.equal(ctrl.getStatus(), 'running');

  // Completing from the 95% cap smoothly animates to 1.0
  ctrl.completeAll(t);
  assert.equal(ctrl.getStatus(), 'completing');
  const pFinish = ctrl.tick(t + 400);
  assert.equal(pFinish, 1.0);
  assert.equal(ctrl.getStatus(), 'done');
}

// 2. Multi-step [100s, 50s]: NO jump on Step 1 completion, smooth speedup on Step 2
{
  let t = 0;
  const ctrl = createTimeoutProgress({
    steps: [
      { id: 'boot', timeoutMs: 100_000 },
      { id: 'slice', timeoutMs: 50_000 },
    ],
    nowFn: () => t,
  });
  // Advance 30s into 150s total -> ~0.20 (rate ~ 0.00667/s)
  for (let s = 1; s <= 30; s++) {
    t = s * 1000;
    ctrl.tick(t);
  }
  const pBeforeComplete = ctrl.getProgress();
  assert(Math.abs(pBeforeComplete - 0.20) < 0.01, `Expected ~0.20 at 30/150s, got ${pBeforeComplete}`);

  // Step 1 finishes early at t=30s -> ZERO jump!
  ctrl.completeStep('boot', t);
  const pAfterComplete = ctrl.getProgress();
  assert.equal(pAfterComplete, pBeforeComplete, 'Completing Step 1 must NOT jump progress forward');

  // Remaining distance is 0.80 over 50s -> new rate is 0.016/s (2.4x faster than 0.00667/s!)
  t += 1000;
  const p1sLater = ctrl.tick(t);
  const step2Rate = p1sLater - pAfterComplete;
  assert(step2Rate > 0.014 && step2Rate < 0.018, `Expected accelerated rate ~0.016/s, got ${step2Rate}`);

  // Step 2 completes -> smoothly ease-out animates to 1.0 over 340..580ms (clearly visible, not instant!)
  ctrl.completeStep('slice', t);
  assert.equal(ctrl.getStatus(), 'completing');
  const pMidFinish = ctrl.tick(t + 150);
  assert(pMidFinish > p1sLater && pMidFinish < 1.0, `Expected smooth mid-finish animation, got ${pMidFinish}`);
  const pDone = ctrl.tick(t + 700);
  assert.equal(pDone, 1.0);
  assert.equal(ctrl.getStatus(), 'done');
}

// 3. Universal manager: multiple UI views binding the same key stay 100% synced & deduplicated
{
  const mgr = createProgressBarManager();
  mgr.ensure('slice:pl_16', { steps: [{ id: 'slice', timeoutMs: 100_000 }], initialElapsedMs: 69_000 });
  const makeEl = () => ({ isConnected: true, dataset: { scaleFill: '1' }, style: {}, textContent: '', classList: { toggle() {} } });
  const cardFill = makeEl(), cardPct = makeEl();
  const pillFill = makeEl(), pillPct = makeEl();
  mgr.bind('slice:pl_16', cardFill, cardPct);
  // Re-ensuring with a stale initialElapsedMs must NEVER reset an active track backward
  mgr.ensure('slice:pl_16', { steps: [{ id: 'slice', timeoutMs: 100_000 }], initialElapsedMs: 10_000 });
  mgr.bind('slice:pl_16', pillFill, pillPct);
  mgr.bind('slice:pl_16', pillFill, pillPct); // duplicate bind
  assert.equal(pillPct.textContent, cardPct.textContent, 'Switching views must show the exact same progress %');
  assert(parseInt(pillPct.textContent, 10) >= 69, `Progress must never jump backward, got ${pillPct.textContent}`);
}

// 4. Step timeout clamping, initialElapsedMs caps, 4s budget floor, and setActiveStep zero-jump
{
  let t = 0;
  // Sub-250ms step timeout clamps up to 250ms; remainingBudgetMs enforces 4000ms floor
  const tiny = createTimeoutProgress({
    steps: [{ id: 'fast', timeoutMs: 50 }],
    nowFn: () => t,
  });
  assert.equal(tiny.getRemainingBudgetMs(), 4000, 'Short step budget must floor at 4000ms');

  // Empty/invalid steps list falls back to a default 30_000ms wait step
  const fallback = createTimeoutProgress({ steps: [{ id: 'bad', timeoutMs: 0 }], nowFn: () => t });
  assert.equal(fallback.getRemainingBudgetMs(), 30_000, 'Invalid steps must fall back to 30000ms');

  // initialElapsedMs clamps initial progress into [0, 0.96]
  const over = createTimeoutProgress({
    steps: [{ id: 's', timeoutMs: 100_000 }],
    initialElapsedMs: 250_000,
    nowFn: () => t,
  });
  assert.equal(over.getProgress(), 0.96, 'Oversized initialElapsedMs must clamp to 0.96');
  const under = createTimeoutProgress({
    steps: [{ id: 's', timeoutMs: 100_000 }],
    initialElapsedMs: -5_000,
    nowFn: () => t,
  });
  assert.equal(under.getProgress(), 0, 'Negative initialElapsedMs must clamp to 0');

  // setActiveStep skips prior steps without jumping progress and shrinks remaining budget
  const multi = createTimeoutProgress({
    steps: [
      { id: 'slicing', timeoutMs: 300_000 },
      { id: 'parsing', timeoutMs: 45_000 },
      { id: 'load_3d', timeoutMs: 60_000 },
    ],
    nowFn: () => t,
  });
  t = 30_000;
  const pBefore = multi.tick(t);
  const remBefore = multi.getRemainingBudgetMs();
  multi.setActiveStep('parsing', t);
  assert.equal(multi.getProgress(), pBefore, 'setActiveStep must not jump progress');
  assert(multi.getRemainingBudgetMs() < remBefore, 'setActiveStep must drop completed step from remaining budget');
  assert.equal(multi.getRemainingBudgetMs(), 105_000);
}

console.log('PROGRESS_BAR_TESTS_PASS');
