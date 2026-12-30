// Pure SSOT surface arbitration for slice progress bars (#canvas-progress vs #autoslice-pill).
// Zero DOM imports so every view-transition invariant is directly unit-tested in Node.
//
// Invariant: for any given slicing plate, at most ONE progress surface (center card, top pill,
// or Print Drawer) may display its progress at a time, and every surface binds to the single
// canonical progMgr track (`slice:<plateId>`).

export function resolveSliceProgressSurface({
  nav = null,
  activePlateId = null,
  runningPlateId = null,
  loading3DPlateId = null,
  hasSlice = false,
  activePlateAnim = false,
  runningAnim = false,
  queuedForActive = false,
  drawerOpen = false,
  drawerPlateId = null,
  canvasLoadVisible = false,
} = {}) {
  const world = nav?.world === 'assembly' ? 'assembly' : 'print';
  const plateView = nav?.plateView || '3d_model';
  const effActivePid = nav?.plateId || activePlateId || null;

  const activePlateRunning = Boolean(runningPlateId && effActivePid && runningPlateId === effActivePid);
  const activePlateLoading3D = Boolean(loading3DPlateId && effActivePid && loading3DPlateId === effActivePid);
  const inSlicedTab = Boolean(world === 'print' && plateView === '3d_sliced');
  const inActiveSlicedProgress = Boolean(
    inSlicedTab && (!hasSlice || activePlateRunning || activePlateLoading3D || activePlateAnim)
  );

  const showCenterCard = Boolean(
    inActiveSlicedProgress
    && !drawerOpen
    && (activePlateRunning || activePlateLoading3D || activePlateAnim || queuedForActive)
  );

  const waitingOnOtherPlate = Boolean(
    showCenterCard && queuedForActive && runningPlateId && effActivePid
    && runningPlateId !== effActivePid && !activePlateLoading3D
  );

  const drawerShowingSamePlate = Boolean(drawerOpen && runningPlateId && drawerPlateId === runningPlateId);
  const centerShowingSamePlate = Boolean(
    showCenterCard && !waitingOnOtherPlate && (!runningPlateId || runningPlateId === effActivePid)
  );
  const canvasLoadCoveringSamePlate = Boolean(
    canvasLoadVisible && inSlicedTab && (!runningPlateId || runningPlateId === effActivePid)
  );

  const showPill = Boolean(
    (runningPlateId || runningAnim)
    && !drawerShowingSamePlate
    && !centerShowingSamePlate
    && !canvasLoadCoveringSamePlate
  );

  return {
    showCenterCard,
    showPill,
    waitingOnOtherPlate,
    activePlateRunning,
    activePlateLoading3D,
    centerTrackPlateId: showCenterCard ? (effActivePid || runningPlateId || null) : null,
    pillTrackPlateId: showPill ? (runningPlateId || effActivePid || null) : null,
  };
}
