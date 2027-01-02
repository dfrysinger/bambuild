"""Shared Vision OCR geometry, theme-agnostic accent detection, and control parsers.

Used by `gui/tabs.py`, `gui/printjob.py`, and `gui/bambu_connect.py` so both Bambu Studio (wxWidgets,
light/dark) and Bambu Connect (Electron, dark) share one SSOT for:
  - Single-pass cropped upscaled OCR (never double-blurring with `screen_status.ocr(scale=2)`),
  - Anchor-relative modal bounding boxes (no hardcoded 1920x964 pixel assumptions),
  - HSV green-accent detection (works identically on light and dark themes),
  - Binary On/Off toggle readback, AMS slot chip parsing, and AMS popup slot selection.
"""
import colorsys
import os
import re
import sys

from PIL import Image

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)
from bambu_core import printer_specs

if __package__:
    from . import bsapp, i18n, screen_status
else:
    import bsapp
    import i18n
    import screen_status

SLOT_CHIP_RE = re.compile(
    r"\s*(HT[\s-]?[1-8]|R[1-9]|A[1-9]|[B-D][1-4]|Ext)(?=$|\s|[^A-Za-z0-9]|[vVyY](?=$|\s|[^A-Za-z0-9]))",
    re.I,
)
PRINTER_MODEL_RE = re.compile(
    r"\b(Bambu\s+Labs?\s+(?:A1\s*mini|A1|A2L|P1P|P1S|P2S|P3C|X1\s*Carbon|X1E|X1C|X1|X2D|H2S|H2D(?:\s*Pro)?|H2C|H3C)"
    r"|P1S|P1P|P2S|P3C|X1C|X1E|H2D|H2C|H2S|H3C|A1\s*mini|A1)\b",
    re.I,
)


def box_center(box):
    return ((box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0)


def is_green_accent(rgb):
    """Theme-agnostic green highlight detector using HSV hue/saturation/value.

    Works on both Bambu Studio light-theme green borders/fills and Bambu Connect dark-theme
    green text/buttons without brittle per-theme RGB channel offsets.
    """
    r, g, b = rgb[0], rgb[1], rgb[2]
    if g < 75 or g <= r + 15 or g <= b + 12:
        return False
    h, s, v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
    return 0.22 <= h <= 0.47 and s >= 0.24 and v >= 0.30


def normalize_slot_label(slot):
    """Validate and canonicalize an AMS mapping slot (A1..A9, B1..D4, R1..R9, HT1..HT8, Ext)."""
    try:
        return printer_specs.normalize_bsgui_slot(slot)
    except ValueError:
        raise bsapp.GuiError(
            "mapping entries must be A1..A9, B1..D4, R1..R9, HT1..HT8, or Ext (got %r)" % slot,
            exit_code=64,
        )


def is_vortek_printer(printer_name=None, printer_model=None, dialog_printer=None):
    """True when the target or Send-dialog printer is a Vortek rack model (P3C / H3C)."""
    for cand in (printer_model, printer_name, dialog_printer):
        if not cand:
            continue
        m = printer_specs.canonical_bambu_model(cand)
        if m in ("P3C", "H3C"):
            return True
        if re.search(r"\b(?:P3C|H3C)\b", str(cand), re.I):
            return True
    return False


def slot_labels_match(want, observed, *, vortek=False, observed_bare=False):
    """Compare canonical slot labels; on Vortek printers match `R1..R9` with `A1..A9` ONLY when
    the observed label came from a bare Vortek rack digit (`1..9`, `observed_bare=True`), never
    when the Send dialog showed an explicit prefixed `A1..A9` from a coexisting regular AMS."""
    if not want or not observed:
        return False
    if want == observed:
        return True
    if vortek and observed_bare:
        mw = re.fullmatch(r"[AR]([1-9])", want)
        mo = re.fullmatch(r"[AR]([1-9])", observed)
        if mw and mo and mw.group(1) == mo.group(1):
            return True
    return False


def call_ocr(im, scale=1, languages=None):
    """Invoke `screen_status.ocr`, falling back cleanly if a test monkeypatched a 1-arg lambda."""
    try:
        return screen_status.ocr(im, scale=scale, languages=languages)
    except TypeError:
        try:
            return screen_status.ocr(im, scale=scale)
        except TypeError:
            return screen_status.ocr(im)


def ocr_crop(im, box, scale=2, languages=None):
    """Crop `box = (x0, y0, x1, y1)` from `im` (using `im.info['native_im']` when present to avoid Retina blur),
    upscale once to reach `scale`, and map hits back to `im` point-space coords."""
    x0, y0, x1, y1 = [int(round(v)) for v in box]
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(im.width, x1), min(im.height, y1)
    if x1 <= x0 or y1 <= y0:
        return []
    eff = float(scale) if (scale and scale > 1) else 1.0
    want_w = max(1, int(round((x1 - x0) * eff)))
    want_h = max(1, int(round((y1 - y0) * eff)))
    native = getattr(im, "info", {}).get("native_im")
    if isinstance(native, Image.Image) and im.width > 0 and im.height > 0:
        sx = native.width / float(im.width)
        sy = native.height / float(im.height)
        nx0, ny0 = max(0, int(round(x0 * sx))), max(0, int(round(y0 * sy)))
        nx1, ny1 = min(native.width, int(round(x1 * sx))), min(native.height, int(round(y1 * sy)))
        if nx1 > nx0 and ny1 > ny0:
            crop = native.crop((nx0, ny0, nx1, ny1))
        else:
            crop = im.crop((x0, y0, x1, y1))
    else:
        crop = im.crop((x0, y0, x1, y1))
    if crop.width < want_w or crop.height < want_h:
        crop = crop.resize((want_w, want_h), Image.Resampling.LANCZOS)
    rx = (x1 - x0) / float(crop.width)
    ry = (y1 - y0) / float(crop.height)
    out = []
    for t, b in call_ocr(crop, scale=1, languages=languages):
        out.append((t, (x0 + b[0] * rx, y0 + b[1] * ry, x0 + b[2] * rx, y0 + b[3] * ry)))
    return out


def _strip_combining(text):
    """Strip Latin accents / Japanese kana dakuten while preserving Korean Hangul and Thai tone marks."""
    return i18n._strip_accents(text)


def find_all_words(words, pattern, region=None):
    """Return all OCR hits matching regex `pattern`, optionally constrained to `region=(x0, y0, x1, y1)`."""
    rx = re.compile(pattern, re.I)
    out = []
    for t, b in words or ():
        txt = t.strip()
        if not (rx.search(txt) or rx.search(_strip_combining(txt))):
            continue
        cx, cy = box_center(b)
        if region and not (region[0] <= cx <= region[2] and region[1] <= cy <= region[3]):
            continue
        out.append({"text": txt, "box": tuple(b), "x": cx, "y": cy})
    return out


def find_word(words, pattern, region=None):
    hits = find_all_words(words, pattern, region=region)
    return hits[0] if hits else None


def derive_modal_box(words, header_re, footer_re, im_size=None, pad_left=40.0, pad_right=60.0, pad_top=35.0, pad_bottom=50.0):
    """Derive a modal dialog's bounding box dynamically from its header and bottom-right footer anchors.

    Returns `(x0, y0, x1, y1)` in image coordinates, or None when anchors aren't present.
    """
    hdr = find_word(words, header_re)
    if not hdr:
        return None
    footers = find_all_words(words, footer_re)
    # Pick the footer button located below and to the right of the header
    below = [f for f in footers if f["y"] > hdr["y"] + 40 and f["x"] > hdr["x"] + 80]
    if not below:
        return None
    ftr = max(below, key=lambda f: (f["y"], f["x"]))
    x0 = hdr["box"][0] - pad_left
    y0 = hdr["box"][1] - pad_top
    x1 = ftr["box"][2] + pad_right
    y1 = ftr["box"][3] + pad_bottom
    if im_size:
        x0 = max(0.0, x0)
        y0 = max(0.0, y0)
        x1 = min(float(im_size[0]), x1)
        y1 = min(float(im_size[1]), y1)
    if x1 <= x0 + 100 or y1 <= y0 + 80:
        return None
    return (x0, y0, x1, y1)


def green_score_around(im, xy, rx=22, ry=13):
    """Count green-accent pixels in `[x-rx..x+rx, y-ry..y+ry]` around `xy`."""
    x, y = int(round(xy[0])), int(round(xy[1]))
    cnt = 0
    for i in range(max(0, x - rx), min(im.width, x + rx)):
        for j in range(max(0, y - ry), min(im.height, y + ry)):
            if is_green_accent(im.getpixel((i, j))):
                cnt += 1
    return cnt


def binary_toggle_state(im, coords, rx=22, ry=13):
    """Return 'on' or 'off' according to which half carries the green selection accent."""
    return "on" if green_score_around(im, coords["on"], rx=rx, ry=ry) > green_score_around(im, coords["off"], rx=rx, ry=ry) else "off"


def toggle_state(im, coords, rx=22, ry=13):
    """Return active toggle option ('auto', 'on', or 'off') by highest green-accent score.
    Ties (including all-zero scores on neutral/unlit toggles) default to 'off'."""
    best_k, best_score = "off", 0
    for k in ("off", "on", "auto"):
        xy = coords.get(k)
        if not xy:
            continue
        sc = green_score_around(im, xy, rx=rx, ry=ry)
        if sc > best_score:
            best_score = sc
            best_k = k
    return best_k


def _extract_auto_on_off(word_list, x_min, x_max, cy, y_tol=26.0, auto_re=r"Auto", on_re=r"On", off_re=r"Off"):
    autos, ons, offs = [], [], []
    auto_pat = re.compile(r"^(?:%s)$" % auto_re, re.I)
    on_pat = re.compile(r"^(?:%s)$" % on_re, re.I)
    off_pat = re.compile(r"^(?:%s)$" % off_re, re.I)
    tri_merged_pat = re.compile(r"^(?:%s)\s+(?:%s)\s+(?:%s)$" % (auto_re, on_re, off_re), re.I)
    merged_pat = re.compile(r"^(?:%s)\s*(?:%s)$" % (on_re, off_re), re.I)
    for t, b in word_list or ():
        cx, my = box_center(b)
        if not (x_min <= cx <= x_max and abs(my - cy) <= y_tol):
            continue
        ts = t.strip()
        if auto_pat.fullmatch(ts):
            autos.append((cx, my))
        elif on_pat.fullmatch(ts):
            ons.append((cx, my))
        elif off_pat.fullmatch(ts):
            offs.append((cx, my))
        elif tri_merged_pat.fullmatch(ts):
            w_box = b[2] - b[0]
            autos.append((b[0] + w_box * 0.17, my))
            ons.append((b[0] + w_box * 0.52, my))
            offs.append((b[0] + w_box * 0.84, my))
        elif merged_pat.fullmatch(ts):
            w_box = b[2] - b[0]
            ons.append((b[0] + w_box * 0.22, my))
            offs.append((b[0] + w_box * 0.78, my))
    autos.sort(key=lambda p: p[0])
    ons.sort(key=lambda p: p[0])
    offs.sort(key=lambda p: p[0])
    return autos, ons, offs


def _extract_on_off(word_list, x_min, x_max, cy, y_tol=26.0, on_re=r"On", off_re=r"Off"):
    _, ons, offs = _extract_auto_on_off(word_list, x_min, x_max, cy, y_tol=y_tol, on_re=on_re, off_re=off_re)
    return ons, offs


def find_binary_toggle(im, words, label_re, region=None, x_max=None, sibling_dx=38.0, fallback=None,
                       on_re=r"On", off_re=r"Off", languages=None, *, allow_auto=False, auto_re=r"Auto"):
    """Locate `[Auto | On | Off]` (when `allow_auto=True`) or `[On | Off]` centers right of `label_re`.

    Returns `{"on": xy, "off": xy, ["auto": xy,] "state": "auto"|"on"|"off"}` or `None`.
    When `x_max` is None and the label sits in the left half of a 2-column Send dialog, caps
    the search band at 52% width so right-column toggles never bleed into left-column matches.
    """
    lbl = find_word(words, label_re, region=region)
    if not lbl and region is not None:
        band_words = ocr_crop(im, region, scale=1, languages=languages)
        lbl = find_word(band_words, label_re, region=region)
        if lbl:
            words = list(words or ()) + band_words
    if not lbl:
        if fallback:
            out = dict(fallback)
            out["state"] = toggle_state(im, fallback)
            return out
        return None
    cy = lbl["y"]
    x_min = lbl["box"][2] + 4.0
    if x_max is not None:
        right_bound = float(x_max)
    elif lbl["box"][0] < im.width * 0.42:
        right_bound = float(im.width * 0.52)
    else:
        right_bound = float(region[2]) if region else float(im.width)

    autos, ons, offs = _extract_auto_on_off(
        words, x_min, right_bound, cy, auto_re=auto_re, on_re=on_re, off_re=off_re,
    )
    if not (ons and offs and (not allow_auto or autos)):
        for sc in (1, 2):
            crop_words = ocr_crop(im, (x_min, cy - 28.0, right_bound, cy + 28.0), scale=sc, languages=languages)
            c_autos, c_ons, c_offs = _extract_auto_on_off(
                crop_words, x_min, right_bound, cy, auto_re=auto_re, on_re=on_re, off_re=off_re,
            )
            if not autos:
                autos = c_autos
            if not ons:
                ons = c_ons
            if not offs:
                offs = c_offs
            if ons and offs and (not allow_auto or autos):
                break

    coords = None
    if ons and offs:
        coords = {"on": ons[0], "off": offs[0]}
        if allow_auto and autos and autos[0][0] < ons[0][0]:
            coords["auto"] = autos[0]
    elif ons and sibling_dx:
        coords = {"on": ons[0], "off": (ons[0][0] + sibling_dx, ons[0][1])}
        if allow_auto and autos and autos[0][0] < ons[0][0]:
            coords["auto"] = autos[0]
    elif offs and sibling_dx:
        coords = {"on": (offs[0][0] - sibling_dx, offs[0][1]), "off": offs[0]}
        if allow_auto and autos and autos[0][0] < coords["on"][0]:
            coords["auto"] = autos[0]
    elif fallback:
        coords = dict(fallback)
    if not coords:
        return None
    out = dict(coords)
    out["state"] = toggle_state(im, coords)
    return out


def find_toggle(im, words, label_re, region=None, x_max=None, sibling_dx=38.0, fallback=None,
                auto_re=r"Auto", on_re=r"On", off_re=r"Off", allow_auto=True, languages=None):
    """Alias for `find_binary_toggle(..., allow_auto=True)` supporting `[Auto | On | Off]` controls."""
    return find_binary_toggle(
        im, words, label_re, region=region, x_max=x_max, sibling_dx=sibling_dx,
        fallback=fallback, on_re=on_re, off_re=off_re, languages=languages,
        allow_auto=allow_auto, auto_re=auto_re,
    )


_BARE_RACK_SLOT_RE = re.compile(r"^(?:[|¦\[\](){}<>•·\-–—_]\s*)?([1-9])(?:\s*[v∨>▾▼\)\]])?$")
_VORTEK_NOZZLE_RE = re.compile(r"\b0\.[2468]\s*(?:Std|HF|Obsidian|HT)?\b", re.I)
_VORTEK_MAT_RE = re.compile(r"^(?:PLA|PETG|ABS|ASA|TPU|PA|PC|PVA|HIPS|BVOH|Support|Generic)\b", re.I)


def _vortek_card_chips(im, word_list, region):
    """Fallback for P3C/H3C Vortek filament cards (`PLA` header / `[spool] <1..9> v` / `0.4 Std` footer).

    Anchors on each card's nozzle footer + material header and runs a padded dark-border crop
    strictly on the middle slot row (excluding the spool icon and dashed divider) so isolated
    single digits (`1..9`) read reliably at both 1x and native 2x Retina resolutions.
    """
    from PIL import ImageOps
    x0, y0, x1, y1 = region
    in_reg = [
        (t.strip(), b) for t, b in (word_list or ())
        if x0 <= box_center(b)[0] <= x1 and y0 <= box_center(b)[1] <= y1
    ]
    nozzles = [(t, b) for t, b in in_reg if _VORTEK_NOZZLE_RE.search(t)]
    mats = [(t, b) for t, b in in_reg if _VORTEK_MAT_RE.match(t)]
    if not nozzles or not mats:
        return []
    out = []
    used = []
    for _, nb in sorted(nozzles, key=lambda e: (e[1][1], e[1][0])):
        ncx, ncy = box_center(nb)
        # Match nearest material header directly above this nozzle label
        best_mat = None
        for _, mb in mats:
            mcx, mcy = box_center(mb)
            dy = nb[1] - mb[3]
            if 22.0 <= dy <= 85.0 and abs(mcx - ncx) <= 55.0:
                if best_mat is None or abs(mcx - ncx) < abs(box_center(best_mat)[0] - ncx):
                    best_mat = mb
        if best_mat is None:
            continue
        click_xy = (best_mat[0] + 12.0, (best_mat[3] + nb[1]) / 2.0 - 4.0)
        if any(abs(click_xy[0] - ux) < 28.0 and abs(click_xy[1] - uy) < 28.0 for ux, uy in used):
            continue
        used.append(click_xy)
        cx0 = max(0, int(best_mat[0] - 4))
        cy0 = max(0, int(best_mat[3] + 5))
        cx1 = min(im.width, int(best_mat[0] + 42))
        cy1 = min(im.height, int(nb[1] - 16))
        lbl = None
        if cx1 > cx0 + 4 and cy1 > cy0 + 4:
            native = getattr(im, "info", {}).get("native_im")
            used_native = False
            if isinstance(native, Image.Image) and im.width > 0 and im.height > 0:
                sx = native.width / float(im.width)
                sy = native.height / float(im.height)
                nx0, ny0 = max(0, int(round(cx0 * sx))), max(0, int(round(cy0 * sy)))
                nx1, ny1 = min(native.width, int(round(cx1 * sx))), min(native.height, int(round(cy1 * sy)))
                if nx1 > nx0 and ny1 > ny0:
                    crop = native.crop((nx0, ny0, nx1, ny1))
                    used_native = True
                else:
                    crop = im.crop((cx0, cy0, cx1, cy1))
            else:
                crop = im.crop((cx0, cy0, cx1, cy1))
            bg = crop.getpixel((crop.width - 1, 0))[:3]
            border = max(24, int(round(24 * (native.width / float(im.width))))) if used_native else 24
            padded = ImageOps.expand(crop, border=border, fill=bg)
            for sc in ((1, 2, 3) if used_native else (2, 3)):
                for pt, _ in call_ocr(padded, scale=sc, languages=("en-US",)):
                    dm = _BARE_RACK_SLOT_RE.fullmatch(pt.strip())
                    if dm:
                        lbl = "A" + dm.group(1)
                        break
                if lbl:
                    break
        out.append((lbl or "?", click_xy))
    return out


def _chips_from_words(word_list, region, row_bucket_px=48.0, dedup_px=30.0, allow_bare_digits=False,
                      include_bare=False):
    x0, y0, x1, y1 = region
    raw = []
    seen = []
    for t, b in word_list or ():
        cx, cy = box_center(b)
        if not (x0 <= cx <= x1 and y0 <= cy <= y1):
            continue
        ts = t.strip()
        cleaned = re.sub(r"^[^A-Za-z]+", "", ts)
        m = SLOT_CHIP_RE.match(cleaned)
        if m:
            raw_lbl = re.sub(r"[\s-]+", "", m.group(1))
            lbl = "Ext" if raw_lbl.lower() == "ext" else raw_lbl.upper()
            is_bare = False
        elif allow_bare_digits:
            dm = _BARE_RACK_SLOT_RE.fullmatch(ts)
            if not dm:
                continue
            lbl = "A" + dm.group(1)
            is_bare = True
        else:
            continue
        if any(abs(cx - px) < dedup_px and abs(cy - py) < dedup_px for px, py in seen):
            continue
        seen.append((cx, cy))
        raw.append((cy, b[0], lbl, (cx, cy), is_bare))
    if not raw:
        return []
    # Cluster into visual rows by vertical proximity (avoids round(cy/bucket) .5 cliff-edge misordering)
    row_tol = max(16.0, float(row_bucket_px) * 0.45)
    raw.sort(key=lambda item: item[0])
    rows = []
    for item in raw:
        if rows and abs(item[0] - rows[-1][0]) <= row_tol:
            rows[-1][1].append(item)
        else:
            rows.append([item[0], [item]])
    out = []
    for _, items in rows:
        items.sort(key=lambda item: item[1])
        if include_bare:
            out.extend((lbl, xy, is_bare) for _, _, lbl, xy, is_bare in items)
        else:
            out.extend((lbl, xy) for _, _, lbl, xy, _ in items)
    return out


def extract_slot_chips(im, region, scales=(1, 2, 3), row_bucket_px=48.0, dedup_px=30.0, full_words=None,
                       allow_bare_digits=True, include_bare=False):
    """Extract ordered `[(slot_label, (cx, cy)), ...]` from a filament strip region.

    Prioritizes `en-US` cropped single-pass OCR hits (most accurate for ASCII slot tags
    `A1..D4`/`HT1..HT8`/`Ext`, especially when `full_words` came from a CJK/non-English
    full-window Vision pass), then merges `full_words` to fill in any missed chip positions.
    When no prefixed slot tags (`A1..D4`/`HT1..HT8`/`Ext`) are present and `allow_bare_digits`
    is True, falls back to bare rack slot numbers (`1..9` -> `A1..A9`, used by P3C/H3C Vortek).
    When `include_bare=True`, returns `[(slot_label, (cx, cy), is_bare), ...]` where `is_bare`
    is True only for bare Vortek rack digits (`1..9`) and False for explicit prefixed tags.
    """
    crop_words = []
    best = []
    for sc in scales:
        crop_w = ocr_crop(im, region, scale=sc, languages=("en-US",))
        cand = _chips_from_words(
            crop_w, region, row_bucket_px=row_bucket_px, dedup_px=dedup_px, include_bare=include_bare,
        )
        if len(cand) > len(best):
            best = cand
        if crop_w:
            crop_words.extend(crop_w)
            union = _chips_from_words(
                crop_words, region, row_bucket_px=row_bucket_px, dedup_px=dedup_px, include_bare=include_bare,
            )
            if len(union) > len(best):
                best = union
    if full_words:
        # Append full_words AFTER crop_words so en-US crop readings win deduplication over CJK full-frame reads
        union_all = _chips_from_words(
            crop_words + list(full_words), region, row_bucket_px=row_bucket_px, dedup_px=dedup_px,
            include_bare=include_bare,
        )
        if len(union_all) > len(best):
            best = union_all
    if not best and allow_bare_digits:
        all_words = crop_words + list(full_words or ())
        best = _chips_from_words(
            all_words, region, row_bucket_px=row_bucket_px, dedup_px=dedup_px,
            allow_bare_digits=True, include_bare=include_bare,
        )
        if not best:
            card_chips = _vortek_card_chips(im, all_words, region)
            best = [(lbl, xy, True) for lbl, xy in card_chips] if include_bare else card_chips
    return best


_VORTEK_POPUP_FOOTER_RE = re.compile(r"(?:0\.[2468]\s*mm|cutter)", re.I)


def _median(vals):
    s = sorted(vals)
    n = len(s)
    return s[n // 2] if n % 2 == 1 else (s[n // 2 - 1] + s[n // 2]) / 2.0


def _find_vortek_popup_slot(im, want, words, region=None):
    """Locate a P3C (7-slot) or H3C (9-slot) Vortek popup card from the 2-row staggered card grid.

    Vision OCR frequently drops the tiny dark-circle slot numbers (`1`, `2`, `3`, `6`, `7`),
    but reliably reads every card's footer (`0.4 mm` / `Cutter`). Top row left-to-right is
    even slots (`A2, A4, A6[, A8]`); bottom row left-to-right is odd slots (`A1, A3, A5, A7[, A9]`).
    """
    m = re.fullmatch(r"[AR]([1-9])", want)
    if not m:
        return None
    if region is not None:
        rx0, ry0, rx1, ry1 = [float(v) for v in region]
    else:
        rx0, ry0, rx1, ry1 = 0.0, 0.0, float(im.width), float(im.height)
    if (ry1 - ry0) < 260.0 or (rx1 - rx0) < 300.0:
        return None
    slot_num = int(m.group(1))
    footers = []
    for t, b in words or ():
        if _VORTEK_POPUP_FOOTER_RE.search(t.strip()):
            cx, cy = box_center(b)
            if not (rx0 <= cx <= rx1 and ry0 <= cy <= ry1):
                continue
            if not any(abs(cx - fx) < 40.0 and abs(cy - fy) < 40.0 for fx, fy in footers):
                footers.append((cx, cy))
    if len(footers) < 5:
        return None
    ys = [pt[1] for pt in footers]
    min_y, max_y = min(ys), max(ys)
    if (max_y - min_y) < 40.0:
        return None
    mid_y = (min_y + max_y) / 2.0
    top_row = sorted([pt for pt in footers if pt[1] < mid_y], key=lambda p: p[0])
    bot_row = sorted([pt for pt in footers if pt[1] >= mid_y], key=lambda p: p[0])
    if (len(top_row), len(bot_row)) not in ((3, 4), (4, 5)):
        return None
    row_dxs = []
    for r in (top_row, bot_row):
        for a, b in zip(r, r[1:]):
            row_dxs.append(b[0] - a[0])
    if not row_dxs:
        return None
    median_dx = _median(row_dxs)
    if median_dx <= 0:
        return None
    if any(dx > 1.65 * median_dx or dx < 0.35 * median_dx for dx in row_dxs):
        return None
    dy = _median([pt[1] for pt in bot_row]) - _median([pt[1] for pt in top_row])
    if dy < 40.0:
        return None
    y_off = min(110.0, max(28.0, round(dy * 0.425, 2)))
    if slot_num % 2 == 0:
        idx = (slot_num // 2) - 1
        row = top_row
    else:
        idx = slot_num // 2
        row = bot_row
    if idx < 0 or idx >= len(row):
        return None
    fx, fy = row[idx]
    # Spool center sits ~15px left and proportionally above the "0.4 mm" / "Cutter" footer label
    return (max(rx0 + 8.0, fx - 15.0), max(ry0 + 8.0, fy - y_off))


def find_popup_slot(im, slot, region=None, scales=(2, 1, 3), a1_step_x=None):
    """Locate `slot` (A1..A9, B1..D4, R1..R9, HT1..HT8, Ext) inside a popup image or sub-region via single-pass OCR.

    Supports both prefixed AMS tags (`A1..D4`) and P3C/H3C Vortek 2-row rack popups (`1..9`).
    """
    want = normalize_slot_label(slot)
    if want.startswith("HT"):
        pat = re.compile(r"^\s*HT[\s-]?%s\s*$" % re.escape(want[2:]), re.I)
    else:
        pat = re.compile(r"^\s*%s\s*$" % re.escape(want), re.I)
    box = region or (0, 0, im.width, im.height)
    bare_digit = want[1:] if re.fullmatch(r"[AR][1-9]", want) else None
    digit_pat = re.compile(r"^(?:[|¦\[\](){}<>•·\-–—_]\s*)?%s(?:\s*[\)\]])?$" % re.escape(bare_digit)) if bare_digit else None
    seen_words = []
    for sc in scales:
        words = ocr_crop(im, box, scale=sc, languages=("en-US",))
        seen_words.extend(words)
        for t, b in words:
            raw = t.strip()
            cleaned = re.sub(r"^[^A-Za-z]+|[^A-Za-z0-9]+$", "", raw)
            if pat.fullmatch(raw) or pat.fullmatch(cleaned):
                return box_center(b)
    if digit_pat is not None:
        has_prefixed = any(
            SLOT_CHIP_RE.match(re.sub(r"^[^A-Za-z]+", "", t.strip()))
            for t, _ in seen_words
        )
        if not has_prefixed:
            vortek_xy = _find_vortek_popup_slot(im, want, seen_words, region=region)
            if vortek_xy is not None:
                return vortek_xy
            bx0, by0, bx1, by1 = [float(v) for v in box]
            box_w = bx1 - bx0
            box_h = by1 - by0
            is_full_window = (region is None) or (box_w >= im.width * 0.85 and box_h >= im.height * 0.85)
            for t, b in seen_words:
                raw = t.strip()
                if digit_pat.fullmatch(raw):
                    cx, cy = box_center(b)
                    if is_full_window and box_h >= 260.0 and box_w >= 300.0:
                        cx = min(bx1 - 8.0, cx + 32.0)
                        cy = min(by1 - 8.0, cy + 35.0)
                    return (cx, cy)
    if want == "A1" and a1_step_x:
        a2 = find_popup_slot(im, "A2", region=region, scales=scales, a1_step_x=None)
        if a2:
            # Prefer dynamic tile pitch (A3 - A2) over static fallback so any UI scale/zoom works.
            a3 = find_popup_slot(im, "A3", region=region, scales=scales, a1_step_x=None)
            pitch = (a3[0] - a2[0]) if (a3 and 30.0 <= (a3[0] - a2[0]) <= 220.0) else float(a1_step_x)
            return (a2[0] - pitch, a2[1])
    return None
