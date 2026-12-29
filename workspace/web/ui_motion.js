// Shared UI motion, accordion, sheet, chevron, and shimmer helpers across BamBuild drawers

export const CHEVRON_SVG = `<svg class="ui-chev-svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"/></svg>`;

export function chevronHtml(open = false, extraClass = '') {
  return `<span class="ui-chev${open ? ' open' : ''}${extraClass ? ` ${extraClass}` : ''}" aria-hidden="true">${CHEVRON_SVG}</span>`;
}

const closeTimers = new WeakMap();
const touchScrollGuarded = new WeakSet();

const DIRECT_GESTURE_SELECTOR = (
  'input[type="range"], .pl-grip, #v-layer-track, #prog-track, '
  + '#viewcube-scene, #btn-hud-pin, .z-rot-handle, .meas-probe-chip, #asm-hinge-handles, canvas, video'
);
const TEXT_INPUT_SELECTOR = (
  'input[type="text"], input[type="search"], input[type="number"], '
  + 'input[type="email"], input[type="url"], input[type="password"], textarea'
);
const OVERLAY_ROOT_SELECTOR = (
  '#left-panel, #right-panel, #gcode-panel, #topbar, '
  + '.op-modal, .print-drawer, .printer-dashboard, .print-history, .proj-lb, '
  + '.db-subsheet, .db-confirm-scrim, .db-confirm-card, '
  + '.fil-popover, .pin-popover, .color-menu-pop, .part-ctx-menu, .plates-gear-pop, '
  + '.canvas-bottom-bar, .canvas-tools-pill, [role="dialog"], [role="menu"]'
);

function isScrollableOverflow(val) {
  return val === 'auto' || val === 'scroll' || val === 'overlay';
}

/**
 * Pure directional scroll-boundary test used by the universal UI overlay shield.
 * `scrollDeltaX` / `scrollDeltaY` follow CSS/wheel sign convention:
 *   - scrollDeltaY < 0 => scrolling UP toward scrollTop = 0
 *   - scrollDeltaY > 0 => scrolling DOWN toward max scrollTop
 *   - scrollDeltaX < 0 => scrolling LEFT toward scrollLeft = 0
 *   - scrollDeltaX > 0 => scrolling RIGHT toward max scrollLeft
 * Stops before document.body / documentElement and stops at any overlay root boundary
 * so overscroll can never chain into underlying panels or the 3D canvas/document.
 */
export function canAncestorConsumeScroll(
  startEl,
  boundaryEl,
  scrollDeltaX = 0,
  scrollDeltaY = 0,
  getStyleFn = (el) => getComputedStyle(el),
) {
  let cur = startEl;
  const docBody = typeof document !== 'undefined' ? document.body : null;
  const docEl = typeof document !== 'undefined' ? document.documentElement : null;
  const absX = Math.abs(scrollDeltaX);
  const absY = Math.abs(scrollDeltaY);
  const hasDir = absX > 0 || absY > 0;
  const preferY = absY >= absX;
  const canConsumeY = (el, maxY) => {
    if (absY <= 0) return false;
    const top = el.scrollTop || 0;
    if (scrollDeltaY < 0 && top > 0.5) return true;
    if (scrollDeltaY > 0 && top < maxY - 1) return true;
    return false;
  };
  const canConsumeX = (el, maxX) => {
    if (absX <= 0) return false;
    const left = el.scrollLeft || 0;
    if (scrollDeltaX < 0 && left > 0.5) return true;
    if (scrollDeltaX > 0 && left < maxX - 1) return true;
    return false;
  };

  while (cur && cur !== docBody && cur !== docEl) {
    if (cur.nodeType === 1) {
      const st = getStyleFn(cur);
      const oy = st?.overflowY;
      const ox = st?.overflowX;
      const maxY = (cur.scrollHeight || 0) - (cur.clientHeight || 0);
      const maxX = (cur.scrollWidth || 0) - (cur.clientWidth || 0);
      const canY = isScrollableOverflow(oy) && maxY > 1;
      const canX = isScrollableOverflow(ox) && maxX > 1;

      if (!hasDir) {
        if (canY || canX) return true;
      } else if (preferY) {
        if (canY) {
          if (canConsumeY(cur, maxY)) return true;
        } else if (canX && canConsumeX(cur, maxX)) {
          return true;
        }
      } else if (canX) {
        if (canConsumeX(cur, maxX)) return true;
      } else if (canY && canConsumeY(cur, maxY)) {
        return true;
      }
    }
    if (cur === boundaryEl) break;
    if (cur.nodeType === 1 && typeof cur.matches === 'function' && cur.matches(OVERLAY_ROOT_SELECTOR)) {
      break;
    }
    cur = cur.parentElement;
  }
  return false;
}

/**
 * Universal UI overlay scroll & gesture shield.
 * Prevents touch overscroll (including pulling past the top/bottom of scrollable panels),
 * desktop wheel overscroll, and multi-touch pinch gestures inside ANY menu, drawer, modal,
 * popover, toolbar, or scrim from chaining to the document or scrolling the 3D canvas,
 * while preserving native scrolling within valid scroll bounds and leaving 3D canvases /
 * direct-manipulation controls untouched. Idempotent per element.
 */
export function installTouchScrollGuard(el) {
  if (!el || touchScrollGuarded.has(el)) return;
  touchScrollGuarded.add(el);

  let lastTouchX = 0;
  let lastTouchY = 0;
  let trackingTouch = false;
  const isDoc = typeof document !== 'undefined' && el === document;

  el.addEventListener('touchstart', (e) => {
    if (e.touches && e.touches.length === 1) {
      lastTouchX = e.touches[0].clientX;
      lastTouchY = e.touches[0].clientY;
      trackingTouch = true;
    } else {
      trackingTouch = false;
    }
  }, { passive: true });

  el.addEventListener('touchend', () => { trackingTouch = false; }, { passive: true });
  el.addEventListener('touchcancel', () => { trackingTouch = false; }, { passive: true });

  el.addEventListener('touchmove', (e) => {
    const t = e.target;
    const elem = t?.nodeType === 1 ? t : t?.parentElement;
    if (!elem) return;
    if (elem.closest?.(DIRECT_GESTURE_SELECTOR)) return;

    // Never allow accidental 2-finger pinch/scroll on any UI overlay to zoom or scroll the canvas/page
    if (e.touches && e.touches.length >= 2) {
      e.preventDefault();
      if (!isDoc) e.stopPropagation();
      return;
    }

    const pt = e.touches?.[0];
    let moveX = 0;
    let moveY = 0;
    if (pt) {
      if (trackingTouch) {
        moveX = pt.clientX - lastTouchX;
        moveY = pt.clientY - lastTouchY;
      }
      lastTouchX = pt.clientX;
      lastTouchY = pt.clientY;
      trackingTouch = true;
    }

    // Allow horizontal cursor/selection drags inside single-line text inputs
    if (Math.abs(moveX) > Math.abs(moveY) && elem.closest?.(TEXT_INPUT_SELECTOR)) {
      if (!isDoc) e.stopPropagation();
      return;
    }

    // Finger dragging DOWN (+moveY) scrolls content UP toward scrollTop=0 (-scrollDeltaY)
    if (canAncestorConsumeScroll(elem, isDoc ? null : el, -moveX, -moveY)) {
      if (!isDoc) e.stopPropagation();
      return;
    }
    e.preventDefault();
    if (!isDoc) e.stopPropagation();
  }, { passive: false });

  // Block desktop mouse/trackpad wheel overscroll & non-scrollable overlay wheel from leaking
  el.addEventListener('wheel', (e) => {
    if (e.defaultPrevented) return;
    const t = e.target;
    const elem = t?.nodeType === 1 ? t : t?.parentElement;
    if (!elem) return;
    if (elem.closest?.('canvas, video')) return;
    if (canAncestorConsumeScroll(elem, isDoc ? null : el, e.deltaX || 0, e.deltaY || 0)) {
      if (!isDoc) e.stopPropagation();
      return;
    }
    e.preventDefault();
    if (!isDoc) e.stopPropagation();
  }, { passive: false });

  // Block Safari pinch gesture zoom on non-canvas UI surfaces
  const blockGesture = (e) => {
    const t = e.target;
    const elem = t?.nodeType === 1 ? t : t?.parentElement;
    if (elem?.closest?.('canvas, video')) return;
    e.preventDefault();
  };
  el.addEventListener('gesturestart', blockGesture, { passive: false });
  el.addEventListener('gesturechange', blockGesture, { passive: false });
}

export function cancelPendingClose(el) {
  const prev = closeTimers.get(el);
  if (prev) {
    clearTimeout(prev);
    closeTimers.delete(el);
  }
}

/** Smoothly expand a `.ui-acc` grid-rows accordion from 0fr -> 1fr. */
export function openAccordion(el) {
  if (!el) return;
  cancelPendingClose(el);
  if (el.classList.contains('open')) return;
  void el.offsetHeight;
  el.classList.add('open');
}

/** Smoothly collapse a `.ui-acc` grid-rows accordion from 1fr -> 0fr, then invoke onClosed. */
export function closeAccordion(el, { immediate = false, onClosed = null, fallbackMs = 260 } = {}) {
  if (!el) {
    if (onClosed) onClosed();
    return;
  }
  cancelPendingClose(el);
  if (immediate || !el.classList.contains('open')) {
    el.classList.remove('open');
    if (onClosed) onClosed();
    return;
  }
  el.classList.remove('open');
  let finished = false;
  const finish = () => {
    if (finished) return;
    finished = true;
    cancelPendingClose(el);
    if (!el.classList.contains('open') && onClosed) onClosed();
  };
  el.addEventListener('transitionend', finish, { once: true });
  closeTimers.set(el, setTimeout(finish, fallbackMs));
}

/** Trigger enter animation on any `.ui-acc[data-acc-enter]` inside container. */
export function animateAccordionsIn(root) {
  if (!root) return;
  const els = root.querySelectorAll('.ui-acc[data-acc-enter]');
  if (!els.length) return;
  els.forEach((el) => el.removeAttribute('data-acc-enter'));
  requestAnimationFrame(() => {
    els.forEach((el) => {
      void el.offsetHeight;
      el.classList.add('open');
    });
  });
}

/** Smoothly open a modal drawer/sheet + optional scrim. */
export function openSheet(sheetEl, scrimEl = null) {
  if (sheetEl) {
    installTouchScrollGuard(sheetEl);
    cancelPendingClose(sheetEl);
    sheetEl.classList.add('ui-sheet');
    sheetEl.classList.remove('hidden');
  }
  if (scrimEl) {
    installTouchScrollGuard(scrimEl);
    cancelPendingClose(scrimEl);
    scrimEl.classList.add('ui-scrim');
    scrimEl.classList.remove('hidden');
  }
  if (sheetEl) void sheetEl.offsetHeight;
  requestAnimationFrame(() => {
    if (sheetEl && !sheetEl.classList.contains('hidden')) sheetEl.classList.add('open');
    if (scrimEl && !scrimEl.classList.contains('hidden')) scrimEl.classList.add('open');
  });
}

/** Smoothly close a modal drawer/sheet + optional scrim, adding .hidden after animation. */
export function closeSheet(sheetEl, scrimEl = null, { immediate = false, fallbackMs = 240 } = {}) {
  const hideOne = (el) => {
    if (!el) return;
    cancelPendingClose(el);
    if (immediate || !el.classList.contains('open')) {
      el.classList.remove('open');
      el.classList.add('hidden');
      return;
    }
    el.classList.remove('open');
    let done = false;
    const finish = () => {
      if (done) return;
      done = true;
      cancelPendingClose(el);
      if (!el.classList.contains('open')) el.classList.add('hidden');
    };
    el.addEventListener('transitionend', finish, { once: true });
    closeTimers.set(el, setTimeout(finish, fallbackMs));
  };
  hideOne(sheetEl);
  hideOne(scrimEl);
}
