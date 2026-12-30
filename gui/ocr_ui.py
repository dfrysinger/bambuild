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


def _extract_on_off(word_list, x_min, x_max, cy, y_tol=26.0, on_re=r"On", off_re=r"Off"):
    ons, offs = [], []
    on_pat = re.compile(r"^(?:%s)$" % on_re, re.I)
    off_pat = re.compile(r"^(?:%s)$" % off_re, re.I)
    merged_pat = re.compile(r"^(?:%s)\s*(?:%s)$" % (on_re, off_re), re.I)
    for t, b in word_list or ():
        cx, my = box_center(b)
        if not (x_min <= cx <= x_max and abs(my - cy) <= y_tol):
            continue
        ts = t.strip()
        if on_pat.fullmatch(ts):
            ons.append((cx, my))
        elif off_pat.fullmatch(ts):
            offs.append((cx, my))
        elif merged_pat.fullmatch(ts):
            w_box = b[2] - b[0]
            ons.append((b[0] + w_box * 0.22, my))
            offs.append((b[0] + w_box * 0.78, my))
    ons.sort(key=lambda p: p[0])
    offs.sort(key=lambda p: p[0])
    return ons, offs


def find_binary_toggle(im, words, label_re, region=None, x_max=None, sibling_dx=38.0, fallback=None,
                       on_re=r"On", off_re=r"Off", languages=None):
    """Locate On/Off centers to the right of `label_re`, preferring full-image OCR words first.

    Supports localized On/Off labels via `on_re`/`off_re` (e.g. An/Aus, 打开/关闭, オン/オフ).
    Checking full-image `words` first avoids both extra Vision calls and upside-down orientation
    hallucinations on tiny isolated horizontal crops; falls back to cropped upscaled OCR only
    when one or both sides were missed (e.g. dim green text on dark mode).
    Returns `{"on": (x, y), "off": (x, y), "state": "on"|"off"}` or `None` (unless `fallback` given).
    """
    lbl = find_word(words, label_re, region=region)
    if not lbl and region is not None:
        # If the option label itself dropped from full-frame OCR, re-OCR the option band at native 1x
        band_words = ocr_crop(im, region, scale=1, languages=languages)
        lbl = find_word(band_words, label_re, region=region)
        if lbl:
            words = list(words or ()) + band_words
    if not lbl:
        if fallback:
            return {"on": fallback["on"], "off": fallback["off"], "state": binary_toggle_state(im, fallback)}
        return None
    cy = lbl["y"]
    x_min = lbl["box"][2] + 4.0
    right_bound = float(x_max) if x_max is not None else (float(region[2]) if region else float(im.width))

    ons, offs = _extract_on_off(words, x_min, right_bound, cy, on_re=on_re, off_re=off_re)
    if not (ons and offs):
        for sc in (1, 2):
            crop_words = ocr_crop(im, (x_min, cy - 28.0, right_bound, cy + 28.0), scale=sc, languages=languages)
            c_ons, c_offs = _extract_on_off(crop_words, x_min, right_bound, cy, on_re=on_re, off_re=off_re)
            if not ons:
                ons = c_ons
            if not offs:
                offs = c_offs
            if ons and offs:
                break

    coords = None
    if ons and offs:
        coords = {"on": ons[0], "off": offs[0]}
    elif ons and sibling_dx:
        coords = {"on": ons[0], "off": (ons[0][0] + sibling_dx, ons[0][1])}
    elif offs and sibling_dx:
        coords = {"on": (offs[0][0] - sibling_dx, offs[0][1]), "off": offs[0]}
    elif fallback:
        coords = fallback
    if not coords:
        return None
    return {"on": coords["on"], "off": coords["off"], "state": binary_toggle_state(im, coords)}


def _chips_from_words(word_list, region, row_bucket_px=48.0, dedup_px=30.0):
    x0, y0, x1, y1 = region
    raw = []
    seen = []
    for t, b in word_list or ():
        cx, cy = box_center(b)
        if not (x0 <= cx <= x1 and y0 <= cy <= y1):
            continue
        cleaned = re.sub(r"^[^A-Za-z]+", "", t.strip())
        m = SLOT_CHIP_RE.match(cleaned)
        if not m:
            continue
        raw_lbl = re.sub(r"[\s-]+", "", m.group(1))
        lbl = "Ext" if raw_lbl.lower() == "ext" else raw_lbl.upper()
        if any(abs(cx - px) < dedup_px and abs(cy - py) < dedup_px for px, py in seen):
            continue
        seen.append((cx, cy))
        raw.append((cy, b[0], lbl, (cx, cy)))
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
        out.extend((lbl, xy) for _, _, lbl, xy in items)
    return out


def extract_slot_chips(im, region, scales=(1, 2, 3), row_bucket_px=48.0, dedup_px=30.0, full_words=None):
    """Extract ordered `[(slot_label, (cx, cy)), ...]` from a filament strip region.

    Prioritizes `en-US` cropped single-pass OCR hits (most accurate for ASCII slot tags
    `A1..D4`/`HT1..HT8`/`Ext`, especially when `full_words` came from a CJK/non-English
    full-window Vision pass), then merges `full_words` to fill in any missed chip positions.
    """
    crop_words = []
    best = []
    for sc in scales:
        crop_w = ocr_crop(im, region, scale=sc, languages=("en-US",))
        cand = _chips_from_words(crop_w, region, row_bucket_px=row_bucket_px, dedup_px=dedup_px)
        if len(cand) > len(best):
            best = cand
        if crop_w:
            crop_words.extend(crop_w)
            union = _chips_from_words(crop_words, region, row_bucket_px=row_bucket_px, dedup_px=dedup_px)
            if len(union) > len(best):
                best = union
    if full_words:
        # Append full_words AFTER crop_words so en-US crop readings win deduplication over CJK full-frame reads
        union_all = _chips_from_words(
            crop_words + list(full_words), region, row_bucket_px=row_bucket_px, dedup_px=dedup_px,
        )
        if len(union_all) > len(best):
            best = union_all
    return best


def find_popup_slot(im, slot, region=None, scales=(2, 1, 3), a1_step_x=None):
    """Locate `slot` (A1..D4, HT1..HT8, Ext) inside a popup image or sub-region via single-pass OCR."""
    want = normalize_slot_label(slot)
    if want.startswith("HT"):
        pat = re.compile(r"^\s*HT[\s-]?%s\s*$" % re.escape(want[2:]), re.I)
    else:
        pat = re.compile(r"^\s*%s\s*$" % re.escape(want), re.I)
    box = region or (0, 0, im.width, im.height)
    for sc in scales:
        for t, b in ocr_crop(im, box, scale=sc, languages=("en-US",)):
            raw = t.strip()
            cleaned = re.sub(r"^[^A-Za-z]+|[^A-Za-z0-9]+$", "", raw)
            if pat.fullmatch(raw) or pat.fullmatch(cleaned):
                return box_center(b)
    if want == "A1" and a1_step_x:
        a2 = find_popup_slot(im, "A2", region=region, scales=scales, a1_step_x=None)
        if a2:
            # Prefer dynamic tile pitch (A3 - A2) over static fallback so any UI scale/zoom works.
            a3 = find_popup_slot(im, "A3", region=region, scales=scales, a1_step_x=None)
            pitch = (a3[0] - a2[0]) if (a3 and 30.0 <= (a3[0] - a2[0]) <= 220.0) else float(a1_step_x)
            return (a2[0] - pitch, a2[1])
    return None
