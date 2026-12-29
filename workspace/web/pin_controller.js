// Pin Controller — manages 3D pin popover, auto-save edits, threaded comments,
// native 3D pin drag/spring-drop & reposition, and sidebar pin list rendering/actions.

import { apiDelete, apiPost } from './shared/api.js';
import { escHtml, safeClassToken, showToast as toast } from './shared/utils.js';
import { TOUCH_DRAG_LIFT_PX, TOUCH_DRAG_LIFT_MS, touchDragLiftPx } from './shared/cad_coords.js';

export function pinPlateView(pin) {
  if (pin?.plate_view === '3d_model' || pin?.plate_view === '3d_sliced') return pin.plate_view;
  if (pin?.mode === 'slice' || pin?.layer != null) return '3d_sliced';
  return '3d_model';
}

export function createPinController({
  $,
  getState,
  setState,
  asmView,
  printView,
  active3DView,
  getScrubbers,
  getFilamentStudio,
  getPlatesUI,
  getHudHidden,
  setHudHidden,
  isMobileViewport,
  setMobDrawer,
  ensurePrintPlateActive,
  setPlateView,
  switchWorld,
  isFreshPartialState,
  advanceContiguousStateRev,
  isPrintCanvasReady,
}) {
  let pendingPin = null;
  let pinEditTimer = null;
  let pinDirty = false;
  let movingPinReopen = null;
  let pinDrag = null;
  let pinRayRaf = 0;

  async function zoomIntoPin(pin) {
    if (!pin) return;
    closePinPopover();
    if (isMobileViewport()) setMobDrawer(null);
    const state = getState();
    const scrubbers = getScrubbers();
    if (pin.mode === 'print' || pin.mode === 'slice') {
      const targetPv = pinPlateView(pin);
      const ok = await ensurePrintPlateActive(pin.plate_id, {
        preferredView: targetPv,
      });
      if (!ok) {
        toast('That pin’s plate is no longer open', 2400);
        return;
      }
      const curState = getState();
      if (targetPv === '3d_model') {
        if (curState?.plate_view !== '3d_model') await setPlateView('3d_model', true);
        printView.zoomToPin(pin, 22, true);
      } else if (printView.slice3d && pin.layer != null) {
        if (curState?.plate_view !== '3d_sliced') await setPlateView('3d_sliced', true);
        const layers = scrubbers.getLayerList();
        const idx = layers.findIndex((l) => l.layer === pin.layer);
        if (idx >= 0) {
          await scrubbers.setActiveLayerIndex(idx, {
            prog: pin.seg_in_layer != null ? pin.seg_in_layer : undefined,
          });
        }
        printView.zoomToPin(pin, 16, true);
        const mvTxt = pin.seg_in_layer != null ? ` · move ${pin.seg_in_layer}` : '';
        toast(`Zoomed to ${pin.id || 'pin'} (L${pin.layer}${mvTxt})`, 1600);
      } else if (curState?.has_print_world) {
        if (curState?.plate_view !== targetPv) await setPlateView(targetPv, true);
        printView.zoomToPin(pin, 22, true);
      }
    } else if (pin.mode === 'assembly' && state?.has_assembly_world) {
      if (state?.world !== 'assembly') await switchWorld('assembly', true);
      asmView.zoomToPin(pin, 26, true);
    }
  }

  function flushPendingPinEdit() {
    if (pinEditTimer) { clearTimeout(pinEditTimer); pinEditTimer = null; }
    if (!pendingPin?.id || !pinDirty) return;
    pinDirty = false;
    const editId = pendingPin.id;
    const title = $('pin-title-input').value.trim() || pendingPin.title || 'Pin';
    const note = $('pin-note-input').value.trim();
    pendingPin.title = title;
    pendingPin.note = note;
    const match = (getState()?.pins || []).find((p) => p.id === editId);
    if (match) { match.title = title; match.note = note; }
    apiPost(`/api/pins/${encodeURIComponent(editId)}`, { title, note }).catch(() => {});
  }

  function schedulePendingPinEdit() {
    if (!pendingPin?.id) return;
    pinDirty = true;
    if (pinEditTimer) clearTimeout(pinEditTimer);
    pinEditTimer = setTimeout(() => {
      pinEditTimer = null;
      flushPendingPinEdit();
    }, 350);
  }

  function closePinPopover({ skipFlush = false, keepPreview = false, skipRender = false } = {}) {
    if (!skipFlush) flushPendingPinEdit();
    if (pinEditTimer) { clearTimeout(pinEditTimer); pinEditTimer = null; }
    pinDirty = false;
    pendingPin = null;
    $('pin-popover').classList.add('hidden');
    if (!keepPreview) {
      asmView.clearPinPreview();
      printView.clearPinPreview();
    }
    asmView.setActivePin(null);
    printView.setActivePin(null);
    if (!skipRender) renderPins();
    getPlatesUI()?.updateZHandlePosition?.();
  }

  function beginPinMoveFromView(pin) {
    if (pendingPin?.id && pin?.id && pendingPin.id === pin.id) {
      movingPinReopen = pin.id;
      closePinPopover({ keepPreview: true });
    } else {
      movingPinReopen = null;
    }
  }

  function cancelPinMoveFromView(view, pin) {
    if (movingPinReopen && pin?.id === movingPinReopen) {
      movingPinReopen = null;
      const latest = (getState()?.pins || []).find((p) => p.id === pin.id) || pin;
      const proj = view.projectPinToClient(latest);
      openPinPopover({ ...latest, screenX: proj?.screenX, screenY: proj?.screenY });
    }
  }

  function renderPinComments(pin) {
    const box = $('pin-comments');
    if (!box) return;
    const cmts = Array.isArray(pin?.comments) ? pin.comments : [];
    if (!cmts.length) {
      box.innerHTML = '';
      box.classList.add('hidden');
      return;
    }
    box.innerHTML = cmts.map((c) => {
      const isAgent = c.author === 'agent';
      return `<div class="pin-cmt-row${isAgent ? ' agent' : ''}">`
        + `<div class="pin-cmt-meta"><span>${escHtml(c.author || 'user')}</span><span>${escHtml(c.at || '')}</span></div>`
        + `<div class="pin-cmt-text">${escHtml(c.text || '')}</div>`
        + `</div>`;
    }).join('');
    box.classList.remove('hidden');
    box.scrollTop = box.scrollHeight;
  }

  function openPinPopover(pin) {
    if (getHudHidden()) setHudHidden(false);
    // Toggle closed when clicking the same existing pin a second time
    if (pendingPin && pendingPin.id && pin.id && pendingPin.id === pin.id) {
      closePinPopover();
      return;
    }
    if (pendingPin && pendingPin.id && pendingPin.id !== pin.id) {
      flushPendingPinEdit();
    }
    getFilamentStudio().closePopover();
    pinDirty = false;
    pendingPin = pin;
    const isExisting = !!pin.id;
    const pop = $('pin-popover');
    const dot = $('pin-pop-dot');
    dot.classList.toggle('agent', pin.author === 'agent');
    const idBadge = $('pin-pop-id');
    idBadge.textContent = pin.id || '';
    idBadge.classList.toggle('hidden', !isExisting);
    $('pin-pop-delete').classList.toggle('hidden', !isExisting);
    $('pin-title-input').value = pin.title || pin.part_name || '';
    $('pin-note-input').value = pin.note || '';
    renderPinComments(pin);
    $('pin-reply-row')?.classList.toggle('hidden', !isExisting);
    const isSlicedPin = pin.mode === 'slice' || (pin.plate_view === '3d_sliced' && pin.layer != null);
    $('pin-coords').textContent = isSlicedPin
      ? `L${pin.layer} · (${pin.x}, ${pin.y})`
      : `(${pin.x}, ${pin.y}, ${pin.z})`;

    if (isExisting) {
      asmView.clearPinPreview();
      printView.clearPinPreview();
      asmView.setActivePin(pin.id);
      printView.setActivePin(pin.id);
      renderPins();
    }

    const popW = Math.min(310, window.innerWidth - 24);
    const popH = 164;
    const topSafe = (isMobileViewport() ? 66 : 56);
    let sx = pin.screenX ?? (window.innerWidth / 2);
    let sy = pin.screenY ?? (window.innerHeight * 0.58);

    // If the popover won't fit cleanly ABOVE the 3D pin head (or near side edges), pan the 3D camera smoothly so
    // the comment box grows upward right out of the pin head without ever covering the 3D pin!
    let shiftX = 0, shiftY = 0;
    const minYForPopAbove = topSafe + popH + 14;
    if (sy < minYForPopAbove) shiftY = minYForPopAbove - sy;
    const minXForPop = 26;
    const maxXForPop = window.innerWidth - 26;
    if (sx < minXForPop) shiftX = minXForPop - sx;
    else if (sx > maxXForPop) shiftX = maxXForPop - sx;

    const anchorNow = (finalX, finalY) => {
      pop.classList.remove('hidden');
      getPlatesUI()?.updateZHandlePosition?.();
      const vw = Math.min(window.innerWidth, document.documentElement.clientWidth || window.innerWidth);
      const actualW = Math.min(pop.offsetWidth || popW, vw - 24);
      const actualH = pop.offsetHeight || popH;
      let left = finalX - actualW * 0.5;
      left = Math.max(12, Math.min(vw - actualW - 12, left));
      const tailX = Math.max(20, Math.min(actualW - 20, finalX - left));
      const top = Math.max(topSafe, finalY - actualH - 14);
      pop.style.left = `${Math.round(left)}px`;
      pop.style.top = `${Math.round(top)}px`;
      pop.style.setProperty('--pop-tail-x', `${Math.round(tailX)}px`);
      pop.classList.remove('pop-grow');
      void pop.offsetWidth;
      pop.classList.add('pop-grow');
      if (!isMobileViewport()) setTimeout(() => $('pin-note-input').focus(), 40);
    };

    if (Math.abs(shiftX) > 2 || Math.abs(shiftY) > 2) {
      active3DView().panByScreenPixelsAnimated(shiftX, shiftY, 240);
      sx += shiftX;
      sy += shiftY;
    }

    if (pin._animateDropDelayMs) {
      pop.classList.add('hidden');
      setTimeout(() => {
        if (pendingPin === pin) anchorNow(sx, sy);
      }, pin._animateDropDelayMs);
    } else {
      anchorNow(sx, sy);
    }
    return { finalX: sx, finalY: sy, shiftX, shiftY };
  }

  async function submitPinReply() {
    const inp = $('pin-reply-input');
    if (!pendingPin?.id || !inp) return;
    const text = inp.value.trim();
    if (!text) return;
    inp.value = '';
    try {
      const d = await apiPost(`/api/pins/${encodeURIComponent(pendingPin.id)}/comments`, { text, author: 'human' });
      if (d?.pin) {
        pendingPin = { ...pendingPin, ...d.pin };
        renderPinComments(pendingPin);
      }
      if (d?.state) {
        const state = getState();
        if (state) state.pins = d.state.pins;
        renderPins();
      }
    } catch (err) {
      toast(`Comment failed: ${err.message}`, 2000);
    }
  }

  async function dropAndCreatePin(view, pinDraft) {
    if (!pinDraft) return null;
    const state = getState();
    const scrubbers = getScrubbers();
    const t0 = performance.now();
    const isPrintPin = pinDraft.mode === 'print' || pinDraft.mode === 'slice';
    const pinPv = isPrintPin
      ? (pinDraft.plate_view || (state?.plate_view === '3d_sliced' ? '3d_sliced' : '3d_model'))
      : null;
    const payload = {
      mode: pinDraft.mode || (view === printView ? 'print' : 'assembly'),
      plate_id: pinDraft.plate_id || state?.active_plate_id || null,
      plate_view: pinPv,
      layer: pinPv === '3d_sliced' ? (pinDraft.layer ?? null) : null,
      seg_in_layer: pinPv === '3d_sliced'
        ? (pinDraft.seg_in_layer ?? (scrubbers.getActiveLayerProg() < scrubbers.getActiveLayerSegMax() ? scrubbers.getActiveLayerProg() : null))
        : null,
      x: pinDraft.x,
      y: pinDraft.y,
      z: pinDraft.z,
      nx: pinDraft.nx ?? null,
      ny: pinDraft.ny ?? null,
      nz: pinDraft.nz ?? null,
      camera: pinDraft.camera || view.getCameraState(),
      part_id: pinDraft.part_id || null,
      part_name: pinDraft.part_name || '',
      side: pinDraft.side || '',
      title: pinDraft.title || pinDraft.part_name || 'Pin',
      note: pinDraft.note || '',
      author: 'human',
    };
    try {
      const d = await apiPost('/api/pins', payload);
      if (isFreshPartialState(d.state)) {
        if (Array.isArray(d.state.pins)) {
          setState({ ...(getState() || {}), pins: d.state.pins });
        }
        advanceContiguousStateRev(d.state);
      }
      const savedPin = d.pin;
      // Let the drop animation settle briefly before swapping preview -> real pin + popover
      const elapsed = performance.now() - t0;
      const waitMs = Math.max(0, 175 - elapsed);
      const openNow = () => {
        renderPins();
        view.clearPinPreview();
        const proj = view.projectPinToClient(savedPin);
        openPinPopover({
          ...savedPin,
          screenX: pinDraft.screenX ?? proj?.screenX,
          screenY: pinDraft.screenY ?? proj?.screenY,
        });
      };
      if (waitMs > 16) setTimeout(openNow, waitMs);
      else openNow();
      return savedPin;
    } catch (err) {
      view.clearPinPreview();
      toast(`Could not drop pin: ${err.message}`, 2400);
      return null;
    }
  }

  async function commitPinReposition(view, pin, dropInfo, rollbackFn) {
    if (!pin?.id || !dropInfo) {
      if (typeof rollbackFn === 'function') rollbackFn();
      return;
    }
    const state = getState();
    const scrubbers = getScrubbers();
    const shouldReopen = movingPinReopen === pin.id;
    movingPinReopen = null;
    const isPrint = view === printView;
    const pv = isPrint ? (state?.plate_view === '3d_sliced' ? '3d_sliced' : '3d_model') : null;
    const curLay = pv === '3d_sliced' ? (scrubbers.getLayerList()[scrubbers.getActiveLayerIdx()]?.layer ?? null) : null;
    const curSeg = pv === '3d_sliced' ? (scrubbers.getActiveLayerProg() < scrubbers.getActiveLayerSegMax() ? scrubbers.getActiveLayerProg() : null) : null;
    const payload = {
      x: dropInfo.x,
      y: dropInfo.y,
      z: dropInfo.z,
      nx: dropInfo.nx ?? null,
      ny: dropInfo.ny ?? null,
      nz: dropInfo.nz ?? null,
      part_id: dropInfo.part_id ?? null,
      part_name: dropInfo.part_name ?? '',
      side: dropInfo.side ?? '',
      camera: view.getCameraState(),
    };
    if (isPrint) {
      payload.plate_view = pv;
      payload.layer = pv === '3d_sliced' ? (dropInfo.layer ?? curLay) : null;
      payload.seg_in_layer = pv === '3d_sliced' ? (dropInfo.seg_in_layer ?? curSeg) : null;
    }
    try {
      const d = await apiPost(`/api/pins/${encodeURIComponent(pin.id)}`, payload);
      if (isFreshPartialState(d.state)) {
        if (Array.isArray(d.state.pins)) {
          setState({ ...(getState() || {}), pins: d.state.pins });
        }
        advanceContiguousStateRev(d.state);
      }
      view.clearMovingPin();
      view.clearPinPreview();
      renderPins();
      toast(`Moved ${pin.id}`, 1500);
      if (shouldReopen && d.pin) {
        const proj = view.projectPinToClient(d.pin);
        openPinPopover({
          ...d.pin,
          screenX: proj?.screenX,
          screenY: proj?.screenY,
          _animateDropDelayMs: 120,
        });
      }
    } catch (err) {
      if (typeof rollbackFn === 'function') rollbackFn();
      toast(`Move pin failed: ${err.message}`, 2400);
    }
  }

  async function deletePinById(pinId, { skipFlush = false, showToast = false } = {}) {
    if (!pinId) return;
    if (pinEditTimer) {
      clearTimeout(pinEditTimer);
      pinEditTimer = null;
    }
    if (pendingPin?.id === pinId) closePinPopover({ skipFlush: true });
    asmView.clearPinPreview();
    printView.clearPinPreview();
    const prevState = getState();
    const prevPins = Array.isArray(prevState?.pins) ? prevState.pins : null;
    if (prevPins && prevPins.some((p) => p.id === pinId)) {
      setState({ ...prevState, pins: prevPins.filter((p) => p.id !== pinId) });
      renderPins();
    }
    if (showToast) toast(`Deleted ${pinId}`, 1500);
    try {
      const d = await apiDelete(`/api/pins/${encodeURIComponent(pinId)}`);
      if (isFreshPartialState(d?.state)) {
        if (Array.isArray(d.state.pins)) {
          setState({ ...(getState() || {}), pins: d.state.pins });
          renderPins();
        }
        advanceContiguousStateRev(d.state);
      }
    } catch (err) {
      if (prevPins) {
        setState({ ...(getState() || {}), pins: prevPins });
        renderPins();
      }
      if (showToast) toast(`Delete pin failed: ${err?.message || 'error'}`, 2200);
    }
  }

  async function deletePendingPin() {
    if (!pendingPin?.id) return;
    const delId = pendingPin.id;
    await deletePinById(delId, { skipFlush: true, showToast: true });
  }

  async function activatePinFromSidebar(pin) {
    if (!pin) return;
    if (isMobileViewport()) setMobDrawer(null);
    if (pendingPin?.id === pin.id) { closePinPopover(); return; }
    const state = getState();
    const scrubbers = getScrubbers();
    const filamentStudio = getFilamentStudio();
    const targetPv = (pin.mode === 'print' || pin.mode === 'slice') ? pinPlateView(pin) : null;
    if ((pin.mode === 'print' || pin.mode === 'slice') && state?.has_print_world) {
      const ok = await ensurePrintPlateActive(pin.plate_id, {
        preferredView: targetPv,
      });
      if (!ok) {
        toast('That pin’s plate is no longer open', 2400);
        return;
      }
      const curState = getState();
      if (targetPv === '3d_model') {
        if (curState?.plate_view !== '3d_model') await setPlateView('3d_model', true);
      } else {
        if (curState?.plate_view !== '3d_sliced') await setPlateView('3d_sliced', true);
        if (printView.slice3d && pin.layer != null) {
          const layers = scrubbers.getLayerList();
          const idx = layers.findIndex((l) => l.layer === pin.layer);
          if (idx >= 0) {
            await scrubbers.setActiveLayerIndex(idx, {
              prog: pin.seg_in_layer != null ? pin.seg_in_layer : undefined,
            });
          }
        }
      }
      if (pin.camera?.pos && pin.camera?.target) {
        printView.animateToCameraState(pin.camera, 280, () => {
          const proj = printView.projectPinToClient(pin);
          openPinPopover({ ...pin, screenX: proj?.screenX, screenY: proj?.screenY });
        });
      } else {
        printView.focusPin(pin, (proj) => {
          openPinPopover({ ...pin, screenX: proj?.screenX, screenY: proj?.screenY });
        });
      }
    } else if (pin.mode === 'assembly' && state?.has_assembly_world) {
      if (state?.world !== 'assembly') await switchWorld('assembly', true);
      if (pin.part_id) {
        asmView.selectPart(pin.part_id);
        filamentStudio.renderColorGroups();
        filamentStudio.renderPartList();
        filamentStudio.renderSelectedPartControls();
      }
      if (pin.camera?.pos && pin.camera?.target) {
        asmView.animateToCameraState(pin.camera, 280, () => {
          const proj = asmView.projectPinToClient(pin);
          openPinPopover({ ...pin, screenX: proj?.screenX, screenY: proj?.screenY });
        });
      } else {
        asmView.focusPin(pin, (proj) => {
          openPinPopover({ ...pin, screenX: proj?.screenX, screenY: proj?.screenY });
        });
      }
    }
  }

  function renderPins() {
    const state = getState();
    const list = $('pin-list');
    const pins = state?.pins || [];
    const asmPins = pins.filter((p) => p.mode === 'assembly');
    $('pin-badge').textContent = String(state?.world === 'assembly' ? asmPins.length : pins.length);
    asmView.setPins(asmPins);
    const curPv = state?.plate_view === '3d_sliced' ? '3d_sliced' : '3d_model';
    const printCanvasReady = Boolean(isPrintCanvasReady(curPv));
    printView.setPins(
      printCanvasReady
        ? pins.filter((p) => (p.mode === 'print' || p.mode === 'slice') && (!p.plate_id || p.plate_id === state?.active_plate_id) && pinPlateView(p) === curPv)
        : []
    );
    getScrubbers().renderVLayerPinTicks();
    getPlatesUI()?.renderPlatesDrawer();
    list.innerHTML = '';
    const sidebarPins = state?.world === 'assembly' ? asmPins : pins;
    for (const pin of sidebarPins) {
      const el = document.createElement('div');
      el.className = `pin-row ${safeClassToken(pin.author)}`;
      if (pendingPin?.id === pin.id) el.classList.add('active-pin');
      const pinPlate = pin.plate_id ? (state?.plates || []).find((p) => p.id === pin.plate_id) : null;
      const plLabel = pinPlate
        ? (pinPlate.name && !pinPlate.name.toLowerCase().startsWith('plate ') ? pinPlate.name : `P${pinPlate.plate_num}`)
        : (pin.plate_name || (pin.mode === 'assembly' ? 'Asm' : ''));
      const plateTag = plLabel ? `${plLabel} · ` : '';
      const isPrintPin = pin.mode === 'print' || pin.mode === 'slice';
      const targetPv = isPrintPin ? pinPlateView(pin) : null;
      const viewTag = isPrintPin ? (targetPv === '3d_sliced' ? (pin.layer != null ? `L${pin.layer} ` : 'Sliced ') : 'Model ') : '';
      const loc = `${viewTag}(${pin.x}, ${pin.y}${targetPv === '3d_sliced' ? '' : `, ${pin.z}`})`;
      const heading = pin.title || pin.part_name || pin.part_id || loc;
      el.innerHTML = `
        <div class="pin-body">
          <div class="pin-title" title="${escHtml(heading)}">${escHtml(heading)}</div>
          ${pin.note ? `<div class="pin-note">${escHtml(pin.note)}</div>` : ''}
          <div class="pin-meta">${escHtml(pin.id)} · ${escHtml(plateTag)}${escHtml(loc)}</div>
        </div>
        <button class="pin-del" title="Remove">×</button>
      `;
      el.onclick = async (e) => {
        if (e.target.closest('.pin-del')) return;
        await activatePinFromSidebar(pin);
      };
      el.ondblclick = (e) => {
        if (e.target.closest('.pin-del')) return;
        zoomIntoPin(pin);
      };
      el.querySelector('.pin-del').onclick = () => {
        deletePinById(pin.id);
      };
      list.appendChild(el);
    }
  }

  function bindEvents() {
    // Inline Pin Popover bindings (pins auto-save on drop & edit — no Save button needed!)
    $('pin-pop-close').onclick = () => closePinPopover();
    $('pin-pop-done').onclick = () => closePinPopover();
    $('pin-pop-delete').onclick = deletePendingPin;
    if ($('pin-reply-send')) $('pin-reply-send').onclick = submitPinReply;
    if ($('pin-reply-input')) {
      $('pin-reply-input').addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { e.preventDefault(); submitPinReply(); }
        else if (e.key === 'Escape') { e.preventDefault(); closePinPopover(); }
      });
    }
    $('pin-title-input').addEventListener('input', schedulePendingPinEdit);
    $('pin-note-input').addEventListener('input', schedulePendingPinEdit);
    $('pin-title-input').addEventListener('blur', flushPendingPinEdit);
    $('pin-note-input').addEventListener('blur', flushPendingPinEdit);
    $('pin-title-input').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); $('pin-note-input').focus(); }
      else if (e.key === 'Escape') { e.preventDefault(); closePinPopover(); }
    });
    $('pin-note-input').addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); closePinPopover(); }
      else if (e.key === 'Escape') { e.preventDefault(); closePinPopover(); }
    });

    // Native 3D Pin Drag & Spring-Drop (zero 2D SVG overlay hacks — single 3D pin from drag -> spring-drop -> saved pin!)
    const hudPinBtn = $('btn-hud-pin');
    const pinGhost = $('pin-drag-ghost');
    const pinGhostLabel = $('pin-drag-label');
    const pinCrosshair = $('pin-drop-crosshair');

    let pinLiftRaf = 0;
    function hidePinDragVisuals() {
      hudPinBtn.classList.remove('dragging');
      pinGhost.classList.add('hidden');
      pinCrosshair?.classList.add('hidden');
      if (pinRayRaf) { cancelAnimationFrame(pinRayRaf); pinRayRaf = 0; }
      if (pinLiftRaf) { cancelAnimationFrame(pinLiftRaf); pinLiftRaf = 0; }
    }

    function currentPinLiftOffset(drag) {
      if (!drag?.isTouch) return 0;
      const elapsed = drag.liftStartMs != null ? (performance.now() - drag.liftStartMs) : 0;
      return touchDragLiftPx(elapsed, drag.targetOffsetY, TOUCH_DRAG_LIFT_MS);
    }

    function updateHudPinPreview(drag) {
      const liftY = currentPinLiftOffset(drag);
      const tx = drag.clientX;
      const ty = Math.max(56, drag.clientY - liftY);
      drag.tx = tx;
      drag.ty = ty;
      const ghostY = Math.max(14, Math.min(ty - 58, (drag.lastHeadY ?? ty) - 20));
      pinGhost.style.transform = `translate3d(${tx}px, ${ghostY}px, 0) translate(-50%, -100%)`;
      if (!pinRayRaf) {
        pinRayRaf = requestAnimationFrame(() => {
          pinRayRaf = 0;
          if (!pinDrag || !pinDrag.active) return;
          const hit = active3DView().previewPinAtClient(pinDrag.tx, pinDrag.ty, true);
          const onModel = !!(hit && hit.overModel !== false);
          pinGhostLabel.textContent = onModel ? hit.title : 'Drop on model';
          if (hit?.headScreenY != null) {
            pinDrag.lastHeadY = hit.headScreenY;
            const gy = Math.max(14, Math.min(pinDrag.ty - 58, hit.headScreenY - 20));
            pinGhost.style.transform = `translate3d(${pinDrag.tx}px, ${gy}px, 0) translate(-50%, -100%)`;
          }
          if (pinCrosshair) pinCrosshair.classList.add('hidden');
        });
      }
    }

    function pumpHudPinLift() {
      pinLiftRaf = 0;
      if (!pinDrag || !pinDrag.active || !pinDrag.isTouch) return;
      updateHudPinPreview(pinDrag);
      if (performance.now() - pinDrag.liftStartMs < TOUCH_DRAG_LIFT_MS) {
        pinLiftRaf = requestAnimationFrame(pumpHudPinLift);
      }
    }

    hudPinBtn.addEventListener('pointerdown', (e) => {
      if (e.button !== 0 || !getState()?.file) return;
      e.preventDefault();
      getFilamentStudio().closePopover();
      closePinPopover();
      const isTouch = e.pointerType === 'touch';
      pinDrag = {
        x0: e.clientX, y0: e.clientY,
        clientX: e.clientX, clientY: e.clientY,
        tx: e.clientX, ty: e.clientY,
        isTouch,
        targetOffsetY: isTouch ? TOUCH_DRAG_LIFT_PX : 0,
        liftStartMs: null,
        lastHeadY: null,
        active: false,
      };
      try { hudPinBtn.setPointerCapture(e.pointerId); } catch (_) {}
    });
    hudPinBtn.addEventListener('pointermove', (e) => {
      if (!pinDrag) return;
      pinDrag.clientX = e.clientX;
      pinDrag.clientY = e.clientY;
      if (!pinDrag.active) {
        if (Math.hypot(e.clientX - pinDrag.x0, e.clientY - pinDrag.y0) < 4) return;
        pinDrag.active = true;
        pinDrag.liftStartMs = performance.now();
        hudPinBtn.classList.add('dragging');
        pinGhost.classList.remove('hidden');
        if (pinDrag.isTouch && navigator.vibrate) navigator.vibrate(12);
        if (pinDrag.isTouch && !pinLiftRaf) {
          pinLiftRaf = requestAnimationFrame(pumpHudPinLift);
        }
      }
      updateHudPinPreview(pinDrag);
    });
    hudPinBtn.addEventListener('pointerup', (e) => {
      if (!pinDrag) return;
      const drag = pinDrag;
      const wasActive = drag.active;
      const liftY = currentPinLiftOffset(drag);
      pinDrag = null;
      try { hudPinBtn.releasePointerCapture(e.pointerId); } catch (_) {}
      hidePinDragVisuals();
      if (!wasActive) {
        toast(e.pointerType === 'touch'
          ? 'Drag this pin onto the model, or tap & hold anywhere on the model'
          : 'Drag this pin onto the model, or right-click anywhere on the model', 2800);
        return;
      }
      const tx = e.clientX;
      const ty = Math.max(56, e.clientY - liftY);
      const view = active3DView();
      const hit = view.pickPinAtClient(tx, ty, { animateDrop: true });
      if (hit) {
        const state = getState();
        const scrubbers = getScrubbers();
        const pv = state?.world === 'print' ? (state?.plate_view === '3d_sliced' ? '3d_sliced' : '3d_model') : null;
        const curLay = pv === '3d_sliced' ? (scrubbers.getLayerList()[scrubbers.getActiveLayerIdx()]?.layer ?? null) : null;
        const curSeg = pv === '3d_sliced' ? (scrubbers.getActiveLayerProg() < scrubbers.getActiveLayerSegMax() ? scrubbers.getActiveLayerProg() : null) : null;
        dropAndCreatePin(view, {
          ...hit,
          mode: state?.world === 'print' ? 'print' : 'assembly',
          plate_view: pv,
          layer: pv === '3d_sliced' ? (hit.layer ?? curLay) : null,
          seg_in_layer: pv === '3d_sliced' ? (hit.seg_in_layer ?? curSeg) : null,
          camera: view.getCameraState(),
        });
      } else {
        asmView.clearPinPreview();
        printView.clearPinPreview();
      }
    });
    hudPinBtn.addEventListener('pointercancel', () => {
      pinDrag = null;
      hidePinDragVisuals();
      asmView.clearPinPreview();
      printView.clearPinPreview();
    });
  }

  return {
    getPendingPin: () => pendingPin,
    getActivePinId: () => pendingPin?.id || null,
    zoomIntoPin,
    flushPendingPinEdit,
    schedulePendingPinEdit,
    closePinPopover,
    beginPinMoveFromView,
    cancelPinMoveFromView,
    openPinPopover,
    renderPinComments,
    submitPinReply,
    dropAndCreatePin,
    commitPinReposition,
    deletePinById,
    deletePendingPin,
    activatePinFromSidebar,
    renderPins,
    bindEvents,
  };
}
