"""Printer-selector OCR, matching, and scrollable popup helpers (SSOT for Device tab, Send dialog, and Connect).

Leaf module inside `gui/`: depends only on `bsapp`, `evidence`, `i18n`, `ocr_ui`, and
`bambu_core.printer_specs` (never imports `device`, `printjob`, or `bambu_connect`).
"""
import os
import re
import sys
import time

try:
    import Quartz
except ImportError:
    Quartz = None

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

if __package__:
    from . import bsapp, evidence, i18n, ocr_ui
else:
    import bsapp
    import evidence
    import i18n
    import ocr_ui

_DEVICE_CHROME_BASE = (
    "status", "update", "device", "microsd", "hms", "printer", "printers",
    "offline", "online",
)

_SIDEBAR_CHEVRON_PREFIX_RE = re.compile(r"^.{0,6}[>›»▸►〉》]\s*")


def _device_chrome_re(cat=None):
    """Build localized regex matching Device sidebar chrome/status labels (not printer names)."""
    parts = list(_DEVICE_CHROME_BASE) + [r"failed\s+to\s+connect.*", r"connecting.*"]
    if cat is not None:
        for key in ("Status", "Update", "Device", "MicroSD", "HMS", "Printer", "Printers", "Offline", "Online"):
            for v in cat.variants(key):
                parts.append(re.escape(v))
        for prefix_key in ("Failed to connect to the printer", "Connecting"):
            for v in cat.variants(prefix_key):
                parts.append(re.escape(v) + r".*")
    return re.compile(r"^(?:" + "|".join(parts) + r")$", re.I)


def _strip_sidebar_printer_prefix(text):
    """Strip Bambu Studio's Device-sidebar printer icon + chevron OCR noise (e.g. 'І > P3C', '〉Sim P1S #1')."""
    s = str(text or "").strip()
    m = _SIDEBAR_CHEVRON_PREFIX_RE.match(s)
    if m and len(s) > m.end():
        rest = s[m.end():].strip()
        if rest:
            return rest
    return s


def _selected_printer_box(words, cat=None):
    """Locate the currently selected printer's header OCR hit in the Device tab sidebar, or None."""
    if not words:
        return None
    chrome_re = _device_chrome_re(cat if cat is not None else i18n.studio())
    cands = []
    for t, (x0, y0, x1, y1) in words:
        cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        if not (0 <= cx <= 245 and 55 <= cy <= 165):
            continue
        s = _strip_sidebar_printer_prefix(t)
        if not s or len(s) < 2 or chrome_re.fullmatch(s) or chrome_re.fullmatch(i18n._strip_accents(s)):
            continue
        is_bambu = 0 if re.search(r"bambu\s+labs?", s, re.I) else 1
        cands.append((is_bambu, cy, cx, s, (x0, y0, x1, y1)))
    if not cands:
        return None
    cands.sort()
    _, cy, cx, s, box = cands[0]
    return {"text": s, "box": box, "x": cx, "y": cy}


def _canonical_bambu_model(text):
    """Return canonical PRINTER_SPECS key if `text` is a recognized Bambu model label, else None."""
    try:
        from bambu_core import printer_specs as _printer_specs
        return _printer_specs.canonical_bambu_model(text)
    except Exception:
        return None


def _norm_printer_label(text):
    from bambu_core import printer_specs as _printer_specs
    return _printer_specs.norm_printer_label(text)


def printer_names_match(expected_name, observed_name, expected_model=None, strict_custom=False):
    """SSOT re-export of `bambu_core.printer_specs.printer_names_match`."""
    from bambu_core import printer_specs as _printer_specs
    return _printer_specs.printer_names_match(
        expected_name, observed_name, expected_model=expected_model, strict_custom=strict_custom
    )


def _strip_row_status(row_text, cat=None):
    """Strip known localized printer status / `(LAN)` suffixes via `gui.i18n` SSOT."""
    s = str(row_text or "").strip()
    if not s:
        return ""
    cleaned = i18n.status_and_lan_suffix_re(cat=cat).sub("", s).strip(" :-–—|•·")
    return cleaned or s


def _printer_row_matches(expected_name, row_text, expected_model=None, strict_custom=False):
    """True when an OCR printer-list row matches `(expected_name, expected_model)`.

    Tolerates trailing status words (e.g. 'P3C Idle', 'P3C (Online)') while preserving
    `printer_names_match`'s fail-closed distinction across models and custom names.
    """
    if not row_text:
        return False
    s = str(row_text).strip()
    if printer_names_match(expected_name, s, expected_model=expected_model, strict_custom=strict_custom):
        return True
    cleaned = _strip_row_status(s)
    if cleaned and cleaned != s:
        return printer_names_match(expected_name, cleaned, expected_model=expected_model, strict_custom=strict_custom)
    return False


def _group_ocr_rows(words, row_tol=12.0):
    """Group OCR `(text, box)` hits into left-to-right horizontal rows: `[(row_text, merged_box), ...]`."""
    items = sorted(words or [], key=lambda e: (ocr_ui.box_center(e[1])[1], e[1][0]))
    rows = []
    for t, b in items:
        s = str(t or "").strip()
        if not s:
            continue
        cy = ocr_ui.box_center(b)[1]
        if rows and abs(cy - rows[-1]["cy"]) <= row_tol:
            rows[-1]["parts"].append((b[0], s, b))
            ys = [ocr_ui.box_center(x[2])[1] for x in rows[-1]["parts"]]
            rows[-1]["cy"] = sum(ys) / len(ys)
        else:
            rows.append({"cy": cy, "parts": [(b[0], s, b)]})
    out = []
    for r in rows:
        parts = sorted(r["parts"], key=lambda x: x[0])
        txt = " ".join(p[1] for p in parts)
        x0 = min(p[2][0] for p in parts)
        y0 = min(p[2][1] for p in parts)
        x1 = max(p[2][2] for p in parts)
        y1 = max(p[2][3] for p in parts)
        out.append((txt, (x0, y0, x1, y1)))
    return out


def _pick_printer_row(rows, expected_name, expected_model=None, exclude_fn=None):
    """Select the click center `(x, y)` of the matching printer row with exact-first same-model disambiguation.

    Precedence:
      1. Exact normalized custom/canonical name match (ignoring status suffixes).
      2. Model-equivalence match ONLY when no exact match exists AND exactly one visible row matches
         the model (returns None fail-closed if 2+ same-model rows are ambiguous).
    """
    if not rows or not expected_name:
        return None
    exp_raw = str(expected_name).strip()
    if not exp_raw:
        return None
    exp_norm = _norm_printer_label(exp_raw)
    exact_hits = []
    fuzzy_hits = []
    for row_text, rbox in rows:
        if exclude_fn and exclude_fn(row_text, rbox):
            continue
        cleaned = _strip_row_status(row_text)
        if exp_norm:
            is_exact = _norm_printer_label(cleaned) == exp_norm
        else:
            is_exact = cleaned.strip().lower() == exp_raw.lower()
        if is_exact:
            exact_hits.append(rbox)
        elif _printer_row_matches(expected_name, row_text, expected_model=expected_model, strict_custom=True):
            fuzzy_hits.append(rbox)
    if len(exact_hits) == 1:
        return ocr_ui.box_center(exact_hits[0])
    if len(exact_hits) > 1:
        return None
    if len(fuzzy_hits) == 1:
        return ocr_ui.box_center(fuzzy_hits[0])
    return None


def _find_printer_in_popup(pop, expected_name, expected_model=None, vlangs=None, max_scrolls=8):
    """Search a printer-list popup window for `(expected_name, expected_model)`, scrolling down
    (and then up if needed) when the list overflows the popup height (e.g. 10–16+ printer farms).
    Returns `(hit_xy, last_im, last_row_texts)`."""
    vlangs = vlangs or i18n.studio().vision_languages
    pim = bsapp.capture(pop["id"])
    if pim is None:
        return None, None, []

    def _scan(im_cur):
        pw = ocr_ui.call_ocr(im_cur, scale=2, languages=vlangs)
        pr = _group_ocr_rows(pw)
        h = _pick_printer_row(pr, expected_name, expected_model=expected_model)
        if h is None:
            h = _pick_printer_row(pw, expected_name, expected_model=expected_model)
        return h, [r for r, _ in pr]

    hit, rows_txt = _scan(pim)
    if hit is not None:
        return hit, pim, rows_txt

    # Scroll only when Quartz is available and the popup looks like a scrollable list
    if Quartz is None or pop["h"] < 180 or len(rows_txt) < 4:
        return None, pim, rows_txt

    cx = pop["x"] + pop["w"] * 0.5
    cy = pop["y"] + pop["h"] * 0.5
    for delta in (-6, 8):
        prev_sig = tuple(rows_txt)
        for _ in range(max_scrolls):
            bsapp._hover(cx, cy)
            ev = Quartz.CGEventCreateScrollWheelEvent(None, Quartz.kCGScrollEventUnitLine, 1, delta)
            Quartz.CGEventSetLocation(ev, (cx, cy))
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
            time.sleep(0.35)
            pim2 = bsapp.capture(pop["id"])
            if pim2 is None:
                break
            pim = pim2
            hit, rows_txt = _scan(pim)
            if hit is not None:
                return hit, pim, rows_txt
            sig = tuple(rows_txt)
            if sig == prev_sig:
                break
            prev_sig = sig
    return None, pim, rows_txt


def find_printer_in_list(all_windows_fn, main_wid, expected_name, expected_model=None, anchor_box=None, cat=None):
    """Search popup windows first (scrolling when overflowing), then the main window's left dropdown
    area, for a printer matching `(expected_name, expected_model)`. Returns `(click_xy, origin_xy)`
    or `(None, None)`."""
    eff_cat = cat if cat is not None else i18n.studio()
    vlangs = eff_cat.vision_languages
    wins = sorted(
        [w for w in all_windows_fn() if w["id"] != main_wid and w["w"] >= 120 and w["h"] >= 40],
        key=lambda w: (-w["layer"], w["y"], w["x"]),
    )
    seen_pops = []
    for pop in wins:
        hit, pim, prows_txt = _find_printer_in_popup(
            pop, expected_name, expected_model=expected_model, vlangs=vlangs,
        )
        if hit is not None:
            return hit, (pop["x"], pop["y"])
        if pim is not None:
            seen_pops.append((pop, pim, prows_txt))

    im = bsapp.capture(main_wid)
    if im is None:
        return None, None
    y_top = max(0, int(anchor_box[1]) - 35) if anchor_box else 70
    y_bot = min(im.height, (int(anchor_box[3]) if anchor_box else 140) + 480)
    reg = (0, y_top, min(im.width, 620), y_bot)
    dwords = ocr_ui.ocr_crop(im, reg, scale=2, languages=vlangs)

    def _skip_anchor(_txt, rbox):
        return bool(
            anchor_box
            and abs(ocr_ui.box_center(rbox)[1] - ocr_ui.box_center(anchor_box)[1]) < 14
            and rbox[0] < anchor_box[2]
        )

    drows = _group_ocr_rows(dwords)
    hit = _pick_printer_row(drows, expected_name, expected_model=expected_model, exclude_fn=_skip_anchor)
    if hit is None:
        hit = _pick_printer_row(dwords, expected_name, expected_model=expected_model, exclude_fn=_skip_anchor)
    if hit is not None:
        return hit, None
    for idx, (pop, pim, prows_txt) in enumerate(seen_pops[:2]):
        evidence.shot("printer selector popup %d" % idx, pim)
    evidence.step(
        "printer selector list miss",
        want=expected_name,
        expected_model=expected_model,
        popups=[{"layer": p["layer"], "w": p["w"], "h": p["h"], "rows": rtxt[:12]} for p, _, rtxt in seen_pops],
        main_rows=[r for r, _ in drows[:12]],
    )
    return None, None
