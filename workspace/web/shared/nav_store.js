// Pure canonical Workspace Navigation & Load-Fencing Store.
// Zero DOM / WebGL imports so every transition, coalescing, boot-aware settlement,
// and load-generation rule is directly unit-tested in Node.

export function extractNavTarget(st) {
  if (!st || typeof st !== 'object') {
    return { world: 'print', projectId: null, plateId: null, plateView: '3d_model' };
  }
  const n = st.nav && typeof st.nav === 'object' ? st.nav : null;
  const world = (n?.world || st.world || 'print') === 'assembly' ? 'assembly' : 'print';
  const plateId = (n ? n.plate_id : st.active_plate_id) || null;
  const projectId = (
    (n ? n.project_id : null)
    || st.active_project_id
    || st.assembly_project_id
    || (plateId && Array.isArray(st.plates) ? (st.plates.find((p) => p.id === plateId)?.project_id || null) : null)
    || null
  );
  const plateView = (n?.plate_view || st.plate_view || '3d_model');
  return { world, projectId, plateId, plateView };
}

export function sameNavTarget(a, b) {
  if (!a || !b) return false;
  return (
    a.world === b.world
    && (a.projectId || null) === (b.projectId || null)
    && (a.plateId || null) === (b.plateId || null)
    && (a.plateView || '3d_model') === (b.plateView || '3d_model')
  );
}

export function matchesPartialTarget(full, partial) {
  if (!full || !partial) return false;
  if (partial.world !== undefined && partial.world !== null && full.world !== partial.world) return false;
  if (partial.projectId !== undefined && partial.projectId !== null && (full.projectId || null) !== partial.projectId) return false;
  if (partial.plateId !== undefined && partial.plateId !== null && (full.plateId || null) !== partial.plateId) return false;
  if (partial.plateView !== undefined && partial.plateView !== null && full.plateView !== partial.plateView) return false;
  return true;
}

/**
 * Compare candidate server snapshot `cand` against baseline `base` using monotonic
 * `(server_boot_id, state_rev)` rules:
 * - A snapshot from a retired boot never wins.
 * - A snapshot with a brand-new, unretired `server_boot_id` always supersedes a prior boot
 *   even when its numeric `state_rev` restarted at 0.
 * - Within the same boot, strictly higher `state_rev` wins.
 */
export function isNewerServerSnapshot(cand, base, retiredBoots = null) {
  if (!cand || typeof cand !== 'object') return false;
  const cBoot = cand.server_boot_id || null;
  if (cBoot && retiredBoots && retiredBoots.has(cBoot)) return false;
  if (!base || typeof base !== 'object') return true;
  const bBoot = base.server_boot_id || null;
  if (cBoot && bBoot && cBoot !== bBoot) {
    // New unretired boot supersedes the previous boot even with a lower numeric rev.
    return true;
  }
  const cRev = typeof cand.state_rev === 'number' ? cand.state_rev : -1;
  const bRev = typeof base.state_rev === 'number' ? base.state_rev : -1;
  return cRev > bRev;
}

export function createNavStore({ onTargetChanged = null } = {}) {
  let committed = { world: 'print', projectId: null, plateId: null, plateView: '3d_model' };
  let committedMeta = { bootId: null, rev: -1, retiredBoots: new Set() };
  let desired = null; // { token, partial, target, showUi, nonBlocking }
  let queued = null;  // { partial, opts }
  let inFlightToken = 0;
  let deferredServerState = null;
  let loadGen = 0;
  const loadAborts = { print: null, assembly: null };

  function mergePartial(base, partial) {
    const switchingProject = Boolean(partial.projectId && partial.projectId !== base.projectId);
    return {
      world: partial.world ?? base.world,
      projectId: partial.projectId !== undefined ? partial.projectId : base.projectId,
      plateId: partial.plateId !== undefined ? partial.plateId : (switchingProject ? null : base.plateId),
      plateView: partial.plateView ?? base.plateView,
    };
  }

  function mergePartials(prevPartial, incomingPartial) {
    const prev = prevPartial || {};
    const inc = incomingPartial || {};
    const switchingProject = inc.projectId !== undefined && inc.projectId !== prev.projectId;
    const switchingPlate = inc.plateId !== undefined && inc.plateId !== prev.plateId;
    const switchingPlateWithoutProject = Boolean(
      inc.plateId && inc.plateId !== prev.plateId && inc.projectId === undefined
    );
    const merged = { ...prev };
    if (inc.world !== undefined) merged.world = inc.world;
    if (inc.projectId !== undefined) {
      merged.projectId = inc.projectId;
    } else if (switchingPlateWithoutProject) {
      delete merged.projectId;
    }
    if (inc.plateId !== undefined) {
      merged.plateId = inc.plateId;
    } else if (switchingProject) {
      delete merged.plateId;
    }
    if (inc.plateView !== undefined) {
      merged.plateView = inc.plateView;
    } else if (switchingPlate || switchingProject) {
      delete merged.plateView;
    }
    return merged;
  }

  function effectiveTarget() {
    return desired ? desired.target : committed;
  }

  function notifyIfChanged(prevEff, nextEff) {
    if (typeof onTargetChanged === 'function' && !sameNavTarget(prevEff, nextEff)) {
      onTargetChanged(prevEff, nextEff);
    }
  }

  function recordBootTransition(st) {
    const bootId = st?.server_boot_id || null;
    if (bootId && committedMeta.bootId && bootId !== committedMeta.bootId) {
      committedMeta.retiredBoots.add(committedMeta.bootId);
      committedMeta.bootId = bootId;
      committedMeta.rev = typeof st.state_rev === 'number' ? st.state_rev : -1;
    } else {
      if (bootId && !committedMeta.bootId) committedMeta.bootId = bootId;
      if (typeof st?.state_rev === 'number' && st.state_rev > committedMeta.rev) {
        committedMeta.rev = st.state_rev;
      }
    }
  }

  function request(partial, opts = {}) {
    const prevEff = effectiveTarget();
    const base = prevEff;
    const nextTarget = mergePartial(base, partial || {});
    if (!sameNavTarget(prevEff, nextTarget)) {
      // Immediately cancel any in-flight foreground mesh/meta fetches for the superseded target
      // so a slow assembly/plate load can NEVER finish and mount over the newly selected project!
      abortLoads();
    }
    if (desired !== null) {
      // Coalesce rapid taps A -> B -> C while A is still in flight, preserving projectId
      // unless explicitly changed and dropping stale plateId when projectId changes.
      const basePartial = queued ? queued.partial : desired.partial;
      const mergedPartial = mergePartials(basePartial, partial || {});
      const prevOpts = queued ? queued.opts : {};
      const mergedOpts = {
        ...prevOpts,
        ...opts,
        showUi: opts.showUi !== undefined ? Boolean(opts.showUi || prevOpts.showUi) : prevOpts.showUi,
      };
      queued = { partial: mergedPartial, opts: mergedOpts };
      desired = {
        ...desired,
        partial: mergedPartial,
        target: nextTarget,
        showUi: opts.showUi ?? desired.showUi,
        nonBlocking: opts.nonBlocking ?? desired.nonBlocking,
      };
      notifyIfChanged(prevEff, nextTarget);
      return { token: desired.token, coalesced: true };
    }
    inFlightToken += 1;
    const token = inFlightToken;
    desired = {
      token,
      partial: { ...(partial || {}) },
      target: nextTarget,
      showUi: opts.showUi ?? true,
      nonBlocking: Boolean(opts.nonBlocking),
    };
    queued = null;
    notifyIfChanged(prevEff, nextTarget);
    return { token, coalesced: false };
  }

  function isNewerThanCommitted(st) {
    if (!st || typeof st !== 'object') return false;
    const base = committedMeta.bootId
      ? { server_boot_id: committedMeta.bootId, state_rev: committedMeta.rev }
      : null;
    return isNewerServerSnapshot(st, base, committedMeta.retiredBoots);
  }

  function shouldAcceptServerState(st) {
    if (!st || typeof st !== 'object') return false;
    const bootId = st.server_boot_id || null;
    if (bootId && committedMeta.retiredBoots.has(bootId)) return false;
    const stTarget = extractNavTarget(st);
    if (desired !== null) {
      // Never accept an older matching SSE over an already-deferred strictly newer SSE (e.g. rev N+1 or new boot)!
      const deferredIsNewer = Boolean(
        deferredServerState
        && isNewerServerSnapshot(deferredServerState, st, committedMeta.retiredBoots)
      );
      if (!deferredIsNewer && matchesPartialTarget(stTarget, desired.partial) && queued === null) {
        return true;
      }
      // Retain highest-revision deferred server snapshot so settlement never loses a newer
      // agent navigation or server restart that arrived before our HTTP response returned.
      if (isNewerServerSnapshot(st, deferredServerState, committedMeta.retiredBoots)) {
        deferredServerState = st;
      }
      return false;
    }
    return true;
  }

  function commitServerState(st) {
    if (!st || typeof st !== 'object') return committed;
    const prevEff = effectiveTarget();
    recordBootTransition(st);
    committed = extractNavTarget(st);
    if (desired !== null && queued === null && matchesPartialTarget(committed, desired.partial)) {
      desired = null;
      deferredServerState = null;
    }
    const nextEff = effectiveTarget();
    notifyIfChanged(prevEff, nextEff);
    return committed;
  }

  function settleRequest(token, { ok = true, state = null, error = null } = {}) {
    if (desired === null || token !== desired.token) {
      return { action: 'ignored' };
    }
    if (queued !== null) {
      const next = queued;
      const nextTarget = mergePartial(desired.target, next.partial);
      queued = null;
      deferredServerState = null;
      inFlightToken += 1;
      desired = {
        token: inFlightToken,
        partial: next.partial,
        target: nextTarget,
        showUi: next.opts.showUi ?? true,
        nonBlocking: Boolean(next.opts.nonBlocking),
      };
      return { action: 'dispatch_queued', token: desired.token, partial: next.partial, opts: next.opts };
    }
    const prevEff = effectiveTarget();
    const deferred = deferredServerState;
    desired = null;
    deferredServerState = null;

    if (ok && state) {
      // Compare returned HTTP state against any deferred SSE snapshot using boot-aware ordering
      let winner = state;
      if (deferred) {
        const retBoot = state.server_boot_id || null;
        const defBoot = deferred.server_boot_id || null;
        const bootRetired = Boolean(retBoot && committedMeta.retiredBoots.has(retBoot));
        if (bootRetired) {
          winner = deferred;
        } else if (defBoot && retBoot && defBoot !== retBoot) {
          // If deferred came from a new unretired boot that differs from our pre-restart HTTP response,
          // prefer the new boot snapshot!
          if (!committedMeta.retiredBoots.has(defBoot) && (retBoot === committedMeta.bootId || !committedMeta.bootId)) {
            winner = deferred;
          }
        } else if (isNewerServerSnapshot(deferred, state, committedMeta.retiredBoots)) {
          winner = deferred;
        }
      }
      recordBootTransition(winner);
      committed = extractNavTarget(winner);
      notifyIfChanged(prevEff, committed);
      return { action: 'commit', state: winner, target: committed };
    }

    // HTTP error / network failure: reconcile to deferred SSE ONLY if it is strictly newer than committed (never regress boot/rev!)
    if (deferred && isNewerThanCommitted(deferred)) {
      recordBootTransition(deferred);
      committed = extractNavTarget(deferred);
      notifyIfChanged(prevEff, committed);
      return { action: 'commit', state: deferred, target: committed, recoveredFromError: true };
    }
    notifyIfChanged(prevEff, committed);
    return { action: 'revert', target: committed, error };
  }

  function abortLoads(kind = null) {
    loadGen += 1;
    const kinds = kind ? [kind] : ['print', 'assembly'];
    for (const k of kinds) {
      if (loadAborts[k]) {
        try { loadAborts[k].abort(); } catch (_) {}
        loadAborts[k] = null;
      }
    }
    return loadGen;
  }

  function beginLoad(kind = 'print', { background = false } = {}) {
    if (background) {
      // Background warming never bumps foreground loadGen or aborts the foreground world's fetches!
      const ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
      return { gen: loadGen, signal: ctrl ? ctrl.signal : undefined, background: true };
    }
    loadGen += 1;
    const gen = loadGen;
    // Foreground load cancels ALL prior foreground fetches across both worlds so stale meshes never race!
    for (const k of ['print', 'assembly']) {
      if (loadAborts[k]) {
        try { loadAborts[k].abort(); } catch (_) {}
        loadAborts[k] = null;
      }
    }
    const ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
    loadAborts[kind] = ctrl;
    return { gen, signal: ctrl ? ctrl.signal : undefined };
  }

  function setLocalPlateView(plateView) {
    if (!plateView || committed.plateView === plateView) return committed;
    const prevEff = effectiveTarget();
    committed = { ...committed, plateView };
    const nextEff = effectiveTarget();
    notifyIfChanged(prevEff, nextEff);
    return committed;
  }

  return {
    getCommitted: () => committed,
    getDesired: () => desired,
    isPending: () => desired !== null,
    effectiveTarget,
    request,
    shouldAcceptServerState,
    commitServerState,
    setLocalPlateView,
    settleRequest,
    beginLoad,
    abortLoads,
    getLoadGen: () => loadGen,
    isCurrentLoad: (gen) => gen === loadGen,
    getDeferredState: () => deferredServerState,
    reset() {
      desired = null;
      queued = null;
      deferredServerState = null;
      abortLoads();
    },
  };
}
