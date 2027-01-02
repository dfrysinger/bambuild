"""Send a print through the official app: headless CLI slice (--min-save) -> open on Preview -> Send print job.

Slicing and plate selection run headlessly through Bambu Studio's official CLI (`gui/slicer.py`), producing a
pure gcode `.gcode.3mf` (`--min-save`) that Studio opens directly on the Preview tab with "Print plate"
already green. Studio's GUI is only used to open the Send print job dialog, apply AMS mapping/options, and
click Send; start confirmation is verified against the cloud report.
"""
import os
import re
import shutil
import subprocess
import sys
import time

from PIL import Image

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)
from bambu_core import printer_specs

if __package__:
    from . import bsapp, cloud, device, evidence, i18n, ocr_ui, printer_picker, screen_status, slicer
else:
    import bsapp
    import cloud
    if not hasattr(cloud, "read"):
        from gui import cloud
    import device
    import i18n
    import ocr_ui
    import printer_picker
    import screen_status
    import slicer
    import evidence

_SLOT_CHIP_RE = ocr_ui.SLOT_CHIP_RE
_PRINTER_MODEL_RE = ocr_ui.PRINTER_MODEL_RE
APP = bsapp.APP_PATH


def normalize_slot_label(slot):
    """Validate and canonicalize an AMS mapping slot (A1..A9, B1..D4, R1..R9, HT1..HT8, Ext)."""
    return ocr_ui.normalize_slot_label(slot)


def _is_vortek_printer(printer_name=None, printer_model=None, dialog_printer=None):
    """True when the target or Send-dialog printer is a Vortek rack model (P3C / H3C)."""
    return ocr_ui.is_vortek_printer(printer_name=printer_name, printer_model=printer_model, dialog_printer=dialog_printer)


def _slot_labels_match(want, observed, *, vortek=False, observed_bare=False):
    """Compare canonical slot labels; delegates to `ocr_ui.slot_labels_match` SSOT."""
    return ocr_ui.slot_labels_match(want, observed, vortek=vortek, observed_bare=observed_bare)


def _find_popup_slot_in_image(im, slot):
    """Dynamically locate `slot` inside a filament mapping popup capture via single-pass OCR."""
    return ocr_ui.find_popup_slot(im, slot, scales=(1, 2))


def _ocr_window(wid, languages=None):
    im = bsapp.capture(wid)
    return im, ocr_ui.call_ocr(im, scale=2, languages=languages)


def open_file(d, path, timeout=90):
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise bsapp.GuiError("no such file: %s" % path, exit_code=64)
    cat = d._cat() if hasattr(d, "_cat") else i18n.studio()
    save_titles = cat.dialog_titles("Save", prefix="Bambu Studio - ")
    save_arg = save_titles[0] if len(save_titles) == 1 else save_titles
    loading_titles = set(cat.dialog_titles("Loading..."))
    print_plate_re = cat.exact_re("Print plate")
    stem = os.path.basename(path).split(".")[0]
    bsapp.open_studio_file(d.pid, path, app_path=APP if APP != bsapp.APP_PATH else None)
    end = time.time() + timeout
    while time.time() < end:
        time.sleep(1.0)
        save = d.dialog(save_arg, 0.1)
        if save:
            no_xy = d._find_in_window(save, cat.exact_re("No"), (524, 138),
                                      region=(0, save["h"] * 0.5, save["w"], save["h"]),
                                      what="Save dialog No", allow_fallback=True)
            with bsapp.Foreground(d.pid):
                time.sleep(0.3)
                bsapp.click(*no_xy, origin=(save["x"], save["y"]))    # "No": don't save the scratch project
            continue
        names = [w["name"] for w in d.all_windows()]
        if any(n in loading_titles for n in names):
            continue
        d.refresh()
        main = [n for n in names if n.lstrip("* ").startswith(stem)]
        if main and d.find(print_plate_re):
            return {"opened": path}
    raise bsapp.GuiError("file did not finish loading", exit_code=6, shot=bsapp.save_shot(bsapp.capture(d.wid), "open"))


def _print_plate_enabled(d):
    cat = d._cat() if hasattr(d, "_cat") else i18n.studio()
    p = d.find(cat.exact_re("Print plate"))
    if not p:
        return False
    # Sample the button fill across the padded OCR box rather than one hardcoded (x - 40) pixel,
    # which lands on white letter strokes in longer localized labels (de/es/ru/ko).
    x0, y0, x1, y1 = [int(v) for v in p["box"]]
    green_px = sum(
        1
        for x in range(max(0, x0 - 12), min(d.im.width, x1 + 12), 3)
        for y in range(max(0, y0 - 8), min(d.im.height, y1 + 8), 2)
        if ocr_ui.is_green_accent(d.im.getpixel((x, y))[:3])
    )
    return green_px >= 20


def _read_filament_chips(im, fallback_words=()):
    """Read AMS slot chips (A1..A9, B1..D4, R1..R9, HT1..HT8, Ext) from a single-pass upscaled crop.

    Covers both single-row (1-4 colors) and wrapped multi-row strips (5-9 colors on P3C/H3C).
    Returns `[(x, label, (cx, cy), is_bare), ...]` preserving whether each label came from a bare
    Vortek rack digit (`1..9`) vs an explicit prefixed tag (`A1`, `R1`, `B2`, `HT1`, `Ext`).
    """
    region = (im.width * 0.03, im.height * 0.50, im.width * 0.97, im.height * 0.74)
    raw_chips = ocr_ui.extract_slot_chips(
        im, region, scales=(1, 2, 3), row_bucket_px=36.0, dedup_px=28.0, full_words=fallback_words,
        include_bare=True,
    )
    return [(xy[0], lbl, xy, bool(is_bare)) for lbl, xy, is_bare in raw_chips]


def _read_send_dialog_printer_info(im, words, cat):
    """Locate the Send dialog's printer selector and return `(printer_name, click_xy)`.

    Fails closed (`(None, None)`) if the printer selector region is empty or unreadable.
    """
    vlangs = cat.vision_languages
    hdr_re = re.compile(
        r"(?:%s)|^(?:Enable AMS|Use AMS|AMS|Filament)$" % cat.pattern("Send print job"),
        re.I,
    )
    # Bambu Studio 2.x draws a circular `(?)` tooltip icon next to the "Printer" section header;
    # Vision OCR frequently reads that glyph as `®`, `©`, `?`, `ⓘ`, or a circled digit (`①`/`②`).
    printer_lbl_re = re.compile(
        r"^(?:%s)\s*[:：]?(?:\s*(?:\(\?\)|[\?？®©ⓘℹ○◎\u2460-\u2473]))?$" % cat.pattern("Printer"),
        re.I,
    )
    help_glyph_re = re.compile(r"^(?:\(\?\)|[\?？®©ⓘℹ○◎•·\u2460-\u2473]+)$")

    def _top_visual_row(items):
        """Return only the top horizontal text line from `items`, sorted left-to-right.

        Real Bambu Studio 2.x renders a 2-line printer card:
          Line 1: `<Printer Name>(LAN)`        [refresh icon ⟳ on far right]
          Line 2: `Bambu Lab <Model>  0.4mm` (gray subtitle)
        Isolating Line 1 and trimming any detached far-right icon glyph (`⟳` read as 'C'/'O'/'G')
        keeps the printer name clean across all 23 locales without hardcoding subtitle tokens.
        """
        cleaned_items = [
            (t, b) for t, b in items
            if t.strip() and not help_glyph_re.match(t.strip())
        ]
        if not cleaned_items:
            return []
        by_y = sorted(cleaned_items, key=lambda e: (ocr_ui.box_center(e[1])[1], e[1][0]))
        top_box = by_y[0][1]
        top_cy = ocr_ui.box_center(top_box)[1]
        top_h = max(8.0, float(top_box[3] - top_box[1]))
        line_tol = max(8.0, top_h * 0.75)
        row = sorted(
            [e for e in by_y if abs(ocr_ui.box_center(e[1])[1] - top_cy) <= line_tol],
            key=lambda e: e[1][0],
        )
        # Drop far-right detached icon tokens (e.g. green refresh icon `⟳` OCR'd as 'C' 100px+ to the right)
        gap_thr = max(48.0, top_h * 3.0)
        while len(row) >= 2:
            tail_t, tail_b = row[-1]
            prev_b = row[-2][1]
            if len(tail_t.strip()) <= 2 and (tail_b[0] - prev_b[2]) > gap_thr:
                row.pop()
            else:
                break
        return row

    pr_words = []
    fallback_xy = None
    # 1. Anchor to localized "Printer" label in the upper half of the dialog
    lbl_boxes = [
        b for t, b in words
        if printer_lbl_re.match(t.strip()) and ocr_ui.box_center(b)[1] < im.height * 0.52
    ]
    if lbl_boxes:
        lx0, ly0, lx1, ly1 = sorted(lbl_boxes, key=lambda b: (b[1], b[0]))[0]
        lcy = (ly0 + ly1) / 2.0
        fallback_xy = (min(im.width * 0.75, lx1 + 90.0), lcy)
        row_tol = max(24.0, (ly1 - ly0) * 1.8)
        pr_words = _top_visual_row([
            (t, b) for t, b in words
            if b[0] >= lx1 - 4.0
            and abs(ocr_ui.box_center(b)[1] - lcy) <= row_tol
            and not hdr_re.search(t.strip())
        ])
        if not pr_words:
            pr_words = _top_visual_row([
                (t, b) for t, b in words
                if (ly1 - 4.0) <= ocr_ui.box_center(b)[1] <= (ly1 + im.height * 0.09)
                and (lx0 - 16.0) <= ocr_ui.box_center(b)[0] <= (im.width * 0.85)
                and not hdr_re.search(t.strip())
            ])
        if not pr_words:
            sel_reg = (lx1, max(0.0, ly0 - 10.0), im.width * 0.96, min(im.height * 0.50, ly1 + 14.0))
            pr_words = _top_visual_row([
                (t, b) for t, b in ocr_ui.ocr_crop(im, sel_reg, scale=2, languages=vlangs)
                if not hdr_re.search(t.strip())
            ])
    else:
        # 2. Fallback to the dedicated printer selector band (below title/time/weight, above filament chips)
        pr_region = (im.width * 0.02, im.height * 0.22, im.width * 0.65, im.height * 0.48)
        pr_words = _top_visual_row([
            (t, b) for t, b in words
            if pr_region[0] <= ocr_ui.box_center(b)[0] <= pr_region[2]
            and pr_region[1] <= ocr_ui.box_center(b)[1] <= pr_region[3]
            and not hdr_re.search(t.strip())
        ])
        if not pr_words:
            pr_words = _top_visual_row([
                (t, b) for t, b in ocr_ui.ocr_crop(im, pr_region, scale=2, languages=vlangs)
                if not hdr_re.search(t.strip())
            ])

    click_xy = fallback_xy
    if pr_words:
        x0 = min(b[0] for _, b in pr_words)
        y0 = min(b[1] for _, b in pr_words)
        x1 = max(b[2] for _, b in pr_words)
        y1 = max(b[3] for _, b in pr_words)
        click_xy = ((x0 + x1) / 2.0, (y0 + y1) / 2.0)

    pr_text = " ".join(t.strip() for t, _ in pr_words).strip()
    if not pr_text:
        return None, click_xy
    # Preserve the full selected printer label (stripping only trailing dropdown chevrons and
    # status suffixes, NOT collapsing custom names like "Workshop P3C" down to "P3C") so
    # same-model printers stay distinguishable.
    cleaned = re.sub(r"(?:\s+[v∨>▾▼]+|[∨>▾▼]+)$", "", pr_text).strip()
    if cleaned:
        cleaned = device._strip_row_status(cleaned, cat=cat)
        cleaned = re.sub(r"(?:\s+[v∨>▾▼]+|[∨>▾▼]+)$", "", cleaned).strip()
    return (cleaned or None), click_xy


def _read_send_dialog_printer(im, words, cat):
    """Locate the Send dialog's printer selector and extract its printer name (custom or stock).

    Fails closed (returns None) if the printer selector region is empty or unreadable.
    """
    name, _ = _read_send_dialog_printer_info(im, words, cat)
    return name


def _send_button_enabled(im, words, cat):
    """Return True if the Send dialog's `Send` button is green/enabled, False if gray/disabled, None if not read."""
    if im is None or not words:
        return None
    send_re = cat.exact_re("Send")
    hits = [
        b for t, b in words
        if (b[0] + b[2]) / 2.0 >= im.width * 0.50
        and (b[1] + b[3]) / 2.0 >= im.height * 0.80
        and (re.search(send_re, t, re.I) or re.search(send_re, i18n._strip_accents(t), re.I))
    ]
    if not hits:
        return None
    x0, y0, x1, y1 = sorted(hits, key=lambda b: (-b[1], -b[0]))[0]
    rx0, ry0 = max(0, int(x0) - 18), max(0, int(y0) - 8)
    rx1, ry1 = min(im.width - 1, int(x1) + 18), min(im.height - 1, int(y1) + 8)
    green_px = 0
    total_px = 0
    for y in range(ry0, ry1 + 1, 2):
        for x in range(rx0, rx1 + 1, 2):
            r, g, b = im.getpixel((x, y))[:3]
            total_px += 1
            if g > 110 and g > r + 25 and g > b + 20:
                green_px += 1
    if total_px < 10:
        return None
    return green_px >= max(12, int(total_px * 0.15))


def _send_dialog_error_banner(im, words, cat):
    """Return localized offline/error banner text inside the Send dialog if present, else None."""
    if im is None or not words:
        return None
    err_re = i18n.upload_error_re(cat=cat)
    for t, b in words:
        cy = (b[1] + b[3]) / 2.0
        if im.height * 0.25 <= cy <= im.height * 0.72:
            m = err_re.search(t.strip())
            if m:
                return t.strip()
    return None


def _toggle_coords(info):
    if not info:
        return None
    out = {"on": info["on"], "off": info["off"]}
    if "auto" in info:
        out["auto"] = info["auto"]
    return out


def read_send_dialog(w, catalog=None):
    cat = catalog or i18n.studio()
    im, words = _ocr_window(w["id"], languages=cat.vision_languages)
    return _parse_send_dialog_image(im, words, catalog=cat)


def _parse_send_dialog_image(im, words, catalog=None):
    """Pure parser for a Send Print Job dialog capture (used by live `read_send_dialog` and offline tests)."""
    cat = catalog or i18n.studio()
    text = " ".join(t for t, _ in words)
    chips = _read_filament_chips(im, fallback_words=words)
    opt_region = (0, im.height * 0.72, im.width, im.height * 0.90)
    auto_re = cat.pattern("Auto")
    on_re = cat.pattern("On")
    off_re = cat.pattern("Off")
    tl_info = ocr_ui.find_toggle(
        im, words, cat.pattern("Timelapse"), region=opt_region, x_max=im.width * 0.52,
        on_re=on_re, off_re=off_re, allow_auto=False, languages=cat.vision_languages,
    )
    bl_info = ocr_ui.find_toggle(
        im, words, cat.prefix_re("Auto Bed Leveling", "Bed Leveling", "Bed Level"),
        region=opt_region, auto_re=auto_re, on_re=on_re, off_re=off_re,
        allow_auto=True, languages=cat.vision_languages,
    )
    flow_info = ocr_ui.find_toggle(
        im, words, cat.prefix_re("Flow Dynamics Calibration", "Flow Dynamics", "Flow Calibration"),
        region=opt_region, auto_re=auto_re, on_re=on_re, off_re=off_re,
        allow_auto=True, languages=cat.vision_languages,
    )
    offset_info = ocr_ui.find_toggle(
        im, words, cat.prefix_re("Nozzle Offset Calibration", "Nozzle Offset"),
        region=opt_region, auto_re=auto_re, on_re=on_re, off_re=off_re,
        allow_auto=True, languages=cat.vision_languages,
    )
    lidar_info = ocr_ui.find_toggle(
        im, words, cat.prefix_re("First Layer Inspection", "First Layer"),
        region=opt_region, auto_re=auto_re, on_re=on_re, off_re=off_re,
        allow_auto=True, languages=cat.vision_languages,
    )
    title_cands = sorted(
        ((b[1], b[0], t) for t, b in words if (im.height * 0.12) < b[1] < (im.height * 0.18) and b[0] > (im.width * 0.25)),
    )
    job = title_cands[0][2] if title_cands else None
    printer_name, printer_xy = _read_send_dialog_printer_info(im, words, cat)
    return {"job": job, "time": (re.search(r"(\d+h)?\d+m\d+s|\d+h\d+m", text) or [None])[0],
            "weight_g": float(re.search(r"(\d+\.\d+)\s*g", text).group(1)) if re.search(r"(\d+\.\d+)\s*g", text) else None,
            "printer": printer_name,
            "printer_xy": printer_xy,
            "send_enabled": _send_button_enabled(im, words, cat),
            "error_banner": _send_dialog_error_banner(im, words, cat),
            "mapping": [c[1] for c in chips],
            "mapping_bare": [bool(c[3]) if len(c) > 3 else False for c in chips],
            "chip_xy": [c[2] for c in chips],
            "toggle_xy": {
                "timelapse": _toggle_coords(tl_info),
                "bed_leveling": _toggle_coords(bl_info),
                "flow_calibration": _toggle_coords(flow_info),
                "nozzle_offset_calibration": _toggle_coords(offset_info),
                "first_layer_inspect": _toggle_coords(lidar_info),
            },
            "timelapse": tl_info["state"] if tl_info else None,
            "bed_leveling": bl_info["state"] if bl_info else None,
            "flow_calibration": flow_info["state"] if flow_info else None,
            "nozzle_offset_calibration": offset_info["state"] if offset_info else None,
            "first_layer_inspect": lidar_info["state"] if lidar_info else None}


def sliced_layers(path, plate=None):
    """Total layer count embedded for `plate` (or the sole sliced plate), or None."""
    sp = slicer.sliced_plates(path)
    if plate is not None:
        return sp.get(plate)
    return next(iter(sp.values())) if len(sp) == 1 else None


def _strip_ellipsis(text):
    """If `text` is UI-ellipsized (e.g. 'foo_P3C Replaceme... 4'), return the text before the ellipsis; else None."""
    m = re.search(r"(.+?)(?:\.{2,}|…)(?:\s*\S{1,3})?\s*$", (text or "").strip())
    return m.group(1) if m else None


def _send_dialog_matches_plate(job_text, want_name, all_names=None):
    """True when Send dialog's job title names `want_name`, allowing Bambu Studio's '...' truncation on long titles."""
    job = (job_text or "").strip()
    if not want_name:
        return True
    if want_name in job:
        return True
    prefix = _strip_ellipsis(job)
    if not prefix:
        return False
    min_match = min(len(want_name), 6)
    others = [v for v in (all_names or {}).values() if v and v != want_name]
    for k in range(min(len(want_name), len(prefix)), min_match - 1, -1):
        cand = want_name[:k]
        if prefix.endswith(cand):
            # Fail closed if another plate in the same multi-plate file shares this truncated prefix
            if any(o.startswith(cand) for o in others):
                return False
            return True
    return False


def _job_matches(job, stem, plate_name):
    """The app names a job "<file stem>_<plate name>" (e.g. "bam_test.gcode_Head and lids"); OCR may mangle
    punctuation or Bambu Studio may ellipsize long titles, so compare letters and digits only."""
    norm = lambda t: re.sub(r"[^a-z0-9]", "", (t or "").lower())
    j = norm(job)
    ns = norm(stem)
    np_ = norm(plate_name)
    if not j or not ns:
        return False
    if ns in j and (not np_ or np_ in j):
        return True
    pre = _strip_ellipsis(job)
    if pre:
        jp = norm(pre)
        full = ns + np_
        if jp.startswith(ns) and full.startswith(jp):
            return (not np_) or (len(jp) - len(ns) >= min(len(np_), 6))
    return False


def confirm_sent(d, w, path, plate, plate_name, before, timeout=150, use_cloud=None,
                 printer_name=None, printer_model=None):
    """After clicking Send: prove THIS job reached the printer, not just that something is printing.
      1. the send dialog closes without an error message (it shows upload progress first);
      2. Printing Progress names this file and plate;
      3. its layer total equals the count sliced into this plate (when the file is pre-sliced);
      4. it is a fresh start: PREPARE, or RUNNING at layer <= 1.
    Every check lands in the evidence bundle."""
    stem = re.sub(r"\.3mf$", "", os.path.basename(path))
    layers = sliced_layers(path, plate)
    evidence.step("expecting job", stem=stem, plate_name=plate_name, sliced_layers=layers, before=before)
    cat = d._cat() if hasattr(d, "_cat") else i18n.studio()
    send_titles = cat.dialog_titles("Send print job")
    send_arg = send_titles[0] if len(send_titles) == 1 else send_titles
    end = time.time() + timeout
    err_re = i18n.upload_error_re(cat=cat)
    while d.dialog(send_arg, 0.1) and time.time() < end:
        im = bsapp.capture(w["id"])
        if im is not None:
            txt = " ".join(t for t, _ in ocr_ui.call_ocr(im, scale=2, languages=cat.vision_languages))
            err = err_re.search(txt) or err_re.search(i18n._strip_accents(txt))
            evidence.expect(not err, "the send dialog shows no error while sending", expected="no error",
                            observed=err.group(0) if err else None, im=im, exit_code=6)
        time.sleep(2)
    still_open = d.dialog(send_arg, 0.1)
    evidence.expect(not still_open, "the send dialog closes after Send", expected="closed",
                    observed=("still open after %ds" % timeout) if still_open else "closed", exit_code=6)
    r = None
    c_init = cloud.read_for_printer(printer_name=printer_name, printer_model=printer_model)
    if use_cloud is None:
        use_cloud = c_init is not None
    else:
        use_cloud = bool(use_cloud) and (c_init is not None)
    c = c_init if use_cloud else None
    while time.time() < end:
        c = cloud.read_for_printer(printer_name=printer_name, printer_model=printer_model) if use_cloud else None
        c_ready = (not use_cloud) or (
            c is not None
            and c["state"] in ("RUNNING", "PREPARE")
            and _job_matches(c["subtask_name"], stem, plate_name)
            and (not layers or c["total_layers"] == layers)
        )
        if use_cloud and c_ready:
            d.show_device_tab(printer_name=printer_name, printer_model=printer_model)
            r = d.read()
            break
        if not use_cloud:
            d.show_device_tab(printer_name=printer_name, printer_model=printer_model)
            r = d.read()
            if r["state"] in ("RUNNING", "PREPARE") and _job_matches(r["subtask_name"], stem, plate_name):
                break
        time.sleep(2)
    if r is None:
        d.show_device_tab(printer_name=printer_name, printer_model=printer_model)
        r = d.read()
    r = r or {}
    g = d.geom() if d.control_header() else None
    box = g["progress_region"] if g else None
    evidence.expect(r.get("state") in ("RUNNING", "PREPARE"), "the printer starts a job after Send",
                    expected="RUNNING/PREPARE", observed=r.get("state"), im=d.im, box=box, exit_code=6,
                    soft=use_cloud)
    evidence.expect(_job_matches(r.get("subtask_name"), stem, plate_name),
                    "Printing Progress names the file and plate just sent", expected="%s_%s" % (stem, plate_name),
                    observed=r.get("subtask_name"), im=d.im, box=box, exit_code=6, soft=use_cloud)
    if layers:
        evidence.expect(r.get("total_layers") == layers, "the job's layer total matches the sliced plate",
                        expected=layers, observed=r.get("total_layers"), im=d.im, box=box, exit_code=6,
                        soft=use_cloud)
    else:
        evidence.step("layer total not checked: file is not pre-sliced", observed=r.get("total_layers"))
    evidence.expect(r.get("state") == "PREPARE" or (r.get("layer_num") or 0) <= 1,
                    "it is a fresh start (preparing, or layer <= 1)", expected="PREPARE or layer <= 1",
                    observed="PREPARE" if r.get("state") == "PREPARE" else r.get("layer_num"),
                    im=d.im, box=box, exit_code=6, soft=use_cloud)
    if use_cloud:
        evidence.expect(c is not None and c.get("state") in ("RUNNING", "PREPARE"),
                        "cloud report confirms the printer started a job after Send",
                        expected="RUNNING/PREPARE", observed=c.get("state") if c else None, exit_code=6)
        evidence.expect(c is not None and _job_matches(c.get("subtask_name"), stem, plate_name),
                        "cloud report names the file and plate just sent", expected="%s_%s" % (stem, plate_name),
                        observed=c.get("subtask_name") if c else None, exit_code=6)
        if layers:
            evidence.expect(c is not None and c.get("total_layers") == layers,
                            "cloud report layer total matches the sliced plate", expected=layers,
                            observed=c.get("total_layers") if c else None, exit_code=6)
        evidence.expect(c is not None and (c.get("state") == "PREPARE" or (c.get("layer_num") or 0) <= 1),
                        "cloud report confirms a fresh start (preparing, or layer <= 1)", expected="PREPARE or layer <= 1",
                        observed=("PREPARE" if c and c.get("state") == "PREPARE" else (c.get("layer_num") if c else None)),
                        exit_code=6)
        state_out = c
    else:
        evidence.step("cloud report unavailable; print start verified on screen only")
        state_out = r
    evidence.shot("job started", d.im, boxes=[box] if box else ())
    evidence.claim("printer started %s (%s, layer %s/%s)" % (state_out.get("subtask_name"), state_out.get("state"),
                   state_out.get("layer_num"), state_out.get("total_layers")),
                   job=state_out.get("subtask_name"), sliced_layers=layers, before=before, cloud_verified=use_cloud)
    return dict(state_out, cloud_verified=use_cloud)


def send(path, timelapse=False, bed_leveling=True, mapping=None, dry_run=False, plate=None, skip_objects=None,
         pre_sliced=False, printer_name=None, printer_model=None, calib=None):
    """Print `path` (a .3mf, .gcode.3mf, or .stl). mapping: list like ["A1"] for the file's filaments in order.
    Slices headlessly via Bambu Studio's CLI (`--slice N --min-save --export-3mf`) so Studio opens directly
    on Preview with "Print plate" enabled (no GUI slicing or thumbnail-strip plate selection).
    When `pre_sliced=True`, requires a valid `--min-save` .gcode.3mf containing `plate` (failing closed
    with GuiError otherwise, never silently falling back to an un-profiled CLI re-slice).
    dry_run stops with the Send dialog filled in, reads it back, and closes it without sending."""
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise bsapp.GuiError("no such file: %s" % path, exit_code=64)
    d = device.Device(printer_name=printer_name, printer_model=printer_model)
    out = {"file": path}
    d.show_device_tab(printer_name=printer_name, printer_model=printer_model)  # switch first, then verify online
    d.verify_selected_printer(printer_name, expected_model=printer_model)
    if cloud.is_printer_explicitly_offline(printer_name, printer_model):
        raise bsapp.GuiError("Target printer %r is offline" % (printer_name or printer_model), exit_code=4)
    c_pre = cloud.read_for_printer(printer_name=printer_name, printer_model=printer_model)
    use_cloud = c_pre is not None
    if not dry_run:
        c = c_pre
        before = d.read()
        screen_busy = d.icon_state() != "idle" or before.get("state") in cloud.BUSY_STATES
        if screen_busy or (c is not None and c["state"] in cloud.BUSY_STATES):
            raise bsapp.GuiError("printer is busy (%s)" % (c["state"] if c and c["state"] in cloud.BUSY_STATES
                                                           else (before.get("state") if before.get("state") in cloud.BUSY_STATES else d.icon_state())), exit_code=4)
        out["before"] = {k: before.get(k) for k in ("state", "subtask_name", "layer_num", "total_layers")}

    requested_plate = plate
    names = slicer.plate_names(path)
    if plate is not None and len(names) == 1 and not pre_sliced:
        evidence.step("single-plate file: plate number ignored", asked=plate, file_plate=sorted(names)[0])
        plate = None
    if plate is not None and not pre_sliced:
        if names and plate not in names:
            raise bsapp.GuiError("the file has plates %s, not %d" % (sorted(names), plate), exit_code=64)
    elif len(names) > 1 and plate is None:
        raise bsapp.GuiError("the file has %d plates; say which (--plate N)" % len(names), exit_code=64)

    temp_dir = None
    cli_info = None
    open_path = path
    if pre_sliced:
        sliced_map = slicer.sliced_plates(path)
        if not slicer.is_min_save(path):
            raise bsapp.GuiError("pre_sliced=True requires a --min-save .gcode.3mf artifact", exit_code=64)
        if requested_plate is not None and requested_plate not in sliced_map:
            raise bsapp.GuiError("pre_sliced artifact does not contain sliced plate %s (has %s)"
                                 % (requested_plate, sorted(sliced_map)), exit_code=64)
        already_ready = True
    else:
        already_ready = (
            slicer.is_min_save(path)
            and not timelapse
            and not skip_objects
            and (plate is None or plate in slicer.sliced_plates(path))
        )
    try:
        if already_ready:
            evidence.step("input is already a --min-save gcode.3mf; skipping CLI slice")
        else:
            try:
                cli_info = slicer.slice_file(path, plate=plate, timelapse=timelapse, min_save=True,
                                             skip_objects=skip_objects, printer_model=printer_model)
            except slicer.SlicerError as e:
                raise bsapp.GuiError(str(e), exit_code=e.exit_code)
            temp_dir = cli_info.get("temp_dir")
            open_path = cli_info["file"]
            out["cli_slice"] = {k: cli_info.get(k) for k in ("plate", "plate_name", "layers", "estimated_time",
                                                             "filaments", "warnings")}
            evidence.step("sliced headlessly via BambuStudio CLI", plate=cli_info["plate"],
                          estimated_time=cli_info["estimated_time"], layers=cli_info["layers"])

        cat = d._cat() if hasattr(d, "_cat") else i18n.studio()
        send_titles = cat.dialog_titles("Send print job")
        send_arg = send_titles[0] if len(send_titles) == 1 else send_titles
        out.update(open_file(d, open_path))
        p_btn = d.find(cat.exact_re("Print plate"))
        evidence.expect(p_btn is not None and _print_plate_enabled(d),
                        "Print plate is enabled on open after CLI --min-save slice",
                        expected="Print plate green/enabled", observed="enabled" if _print_plate_enabled(d) else "disabled",
                        im=d.im, box=p_btn["box"] if p_btn else None, exit_code=6)
        tot_lbl = cat.pattern("Total time")
        total = re.search(r"(?:%s)\s*[:：]?\s*([\dhms ]+)" % tot_lbl, " ".join(t for t, _ in d.words), re.I)
        est = (cli_info or {}).get("estimated_time") or (total.group(1).strip() if total else None)
        s = {"sliced": False, "total_time": est, "print_plate": p_btn}
        out["total_time"] = s["total_time"]
        with bsapp.Foreground(d.pid):
            time.sleep(0.3)
            # Focus canvas at window-proportional safe point before clicking Print plate
            fw, fh = (d.im.width, d.im.height) if d.im is not None else bsapp.target_frame()[2:4]
            bsapp.click(fw * 0.55, fh * 0.55)
            time.sleep(0.3)
            bsapp.click(s["print_plate"]["x"], s["print_plate"]["y"])
            w = d.dialog(send_arg, 10)
            if not w:
                raise bsapp.GuiError("Send print job did not open", exit_code=3,
                                     shot=bsapp.save_shot(bsapp.capture(d.wid), "send"))
            time.sleep(2.5)                     # it fetches printer state before the controls settle
            state = read_send_dialog(w, catalog=cat)
            if printer_name and not device.printer_names_match(
                printer_name, state.get("printer"), expected_model=printer_model, strict_custom=True
            ):
                pxy = state.get("printer_xy")
                if pxy:
                    picked_xy, picked_origin = None, None
                    for _attempt in range(2):
                        bsapp.click(*pxy, origin=(w["x"], w["y"]))
                        pops = []
                        for _ in range(15):
                            time.sleep(0.2)
                            pops = [
                                x for x in d.all_windows()
                                if x["id"] not in (d.wid, w["id"]) and x["w"] >= 120 and x["h"] >= 40
                            ]
                            if pops:
                                time.sleep(0.2)
                                break
                        for pop in sorted(pops, key=lambda x: -x["layer"]):
                            hit, _, _ = printer_picker._find_printer_in_popup(
                                pop, printer_name, expected_model=printer_model, vlangs=cat.vision_languages,
                            )
                            if hit is not None:
                                picked_xy, picked_origin = hit, (pop["x"], pop["y"])
                                break
                        if picked_xy is not None:
                            break
                        if not pops:
                            # Rescan once for a late-opening popup right after initial poll window
                            time.sleep(0.3)
                            late_pops = [
                                x for x in d.all_windows()
                                if x["id"] not in (d.wid, w["id"]) and x["w"] >= 120 and x["h"] >= 40
                            ]
                            for pop in sorted(late_pops, key=lambda x: -x["layer"]):
                                hit, _, _ = printer_picker._find_printer_in_popup(
                                    pop, printer_name, expected_model=printer_model, vlangs=cat.vision_languages,
                                )
                                if hit is not None:
                                    picked_xy, picked_origin = hit, (pop["x"], pop["y"])
                                    break
                            if picked_xy is not None:
                                break
                        dlg_im = bsapp.capture(w["id"])
                        if dlg_im is not None:
                            dd_reg = (0, max(0, pxy[1] + 8), dlg_im.width, min(dlg_im.height, pxy[1] + 320))
                            dd_words = ocr_ui.ocr_crop(dlg_im, dd_reg, scale=2, languages=cat.vision_languages)
                            rows = printer_picker._group_ocr_rows(dd_words)
                            hit = printer_picker._pick_printer_row(rows, printer_name, expected_model=printer_model)
                            if hit is not None:
                                picked_xy, picked_origin = hit, (w["x"], w["y"])
                                break
                        if pops:
                            break
                    if picked_xy:
                        bsapp.click(*picked_xy, origin=picked_origin)
                        time.sleep(2.5)
                        state = read_send_dialog(w, catalog=cat)
                    else:
                        bsapp.key("escape")
                        time.sleep(0.3)
            if printer_name and not device.printer_names_match(
                printer_name, state.get("printer"), expected_model=printer_model, strict_custom=True
            ):
                shot = bsapp.save_shot(bsapp.capture(w["id"]), "printer-mismatch")
                bsapp.key("escape")
                raise bsapp.GuiError(
                    "send dialog printer mismatch: expected %r but dialog targets %r"
                    % (printer_name, state.get("printer")),
                    exit_code=4,
                    shot=shot,
                )
            is_vortek = _is_vortek_printer(printer_name, printer_model, state.get("printer"))
            norm_mapping = [normalize_slot_label(s) for s in (mapping or [])]
            mapping_bare = state.get("mapping_bare") or []
            for i, slot in enumerate(norm_mapping):
                obs_bare = bool(mapping_bare[i]) if i < len(mapping_bare) else False
                if i < len(state["mapping"]) and _slot_labels_match(
                    slot, state["mapping"][i], vortek=is_vortek, observed_bare=obs_bare,
                ):
                    continue
                if i >= len(state["chip_xy"]):
                    shot = bsapp.save_shot(bsapp.capture(w["id"]), "send-chips")
                    bsapp.key("escape")
                    raise bsapp.GuiError(
                        "filament chip %d not found by OCR in Send dialog (visible chips: %s)"
                        % (i, state["mapping"]),
                        exit_code=3,
                        shot=shot,
                    )
                chip_xy = state["chip_xy"][i]
                pre_ids = {x["id"] for x in d.all_windows()}
                bsapp.click(*chip_xy, origin=(w["x"], w["y"]))
                time.sleep(1.0)
                cand_pops = [x for x in d.all_windows() if x["layer"] >= 100 and x["w"] > 200]
                new_pops = [x for x in cand_pops if x["id"] not in pre_ids]
                pop = sorted(new_pops or cand_pops, key=lambda x: -x["layer"])
                if not pop:
                    raise bsapp.GuiError("filament mapping popup did not open", exit_code=3)
                target_pop = pop[0]
                pop_im = bsapp.capture(target_pop["id"])
                slot_xy = _find_popup_slot_in_image(pop_im, slot)
                if slot_xy is None:
                    shot = bsapp.save_shot(pop_im, "map-popup")
                    bsapp.key("escape")
                    raise bsapp.GuiError("AMS slot %r not found in filament mapping popup" % slot,
                                         exit_code=3, shot=shot)
                evidence.shot(
                    "filament mapping popup (%s)" % slot,
                    pop_im,
                    boxes=[(slot_xy[0] - 12, slot_xy[1] - 12, slot_xy[0] + 12, slot_xy[1] + 12)],
                )
                bsapp.click(*slot_xy, origin=(target_pop["x"], target_pop["y"]))
                time.sleep(0.6)
                # P3C/H3C Vortek popups (layer-101 non-key panel) may require a second click / double-click
                # to commit the selection after the first click activates the popup.
                if any(x["id"] == target_pop["id"] for x in d.all_windows()):
                    bsapp.click(*slot_xy, origin=(target_pop["x"], target_pop["y"]))
                    time.sleep(0.6)
                if any(x["id"] == target_pop["id"] for x in d.all_windows()):
                    bsapp.double_click(*slot_xy, origin=(target_pop["x"], target_pop["y"]), settle=0.8)
                # Dismiss any still-open popup before re-reading the Send dialog (prevents zombie popovers)
                if any(x["id"] == target_pop["id"] for x in d.all_windows()):
                    bsapp.key("escape")
                    time.sleep(0.4)
                if any(x["id"] == target_pop["id"] for x in d.all_windows()):
                    bsapp.click(max(12.0, min(w["w"] - 12.0, 20.0)), 14.0, origin=(w["x"], w["y"]))
                    time.sleep(0.4)
            cal_targets = printer_specs.calib_to_studio_targets(calib, bed_leveling=bed_leveling)
            state = read_send_dialog(w, catalog=cat)
            want = {"timelapse": "on" if timelapse else "off"}
            for opt in ("bed_leveling", "flow_calibration", "nozzle_offset_calibration", "first_layer_inspect"):
                if opt not in cal_targets:
                    continue
                coords = (state.get("toggle_xy") or {}).get(opt)
                # bed_leveling is mandatory on every Send dialog; optional calibration toggles are
                # applied whenever present in the printer's Send dialog.
                if opt != "bed_leveling" and not coords:
                    continue
                v = cal_targets[opt]
                # If caller asked for "auto" on a 2-state [On | Off] dialog, degrade cleanly to "on"
                if v == "auto" and coords and "auto" not in coords:
                    v = "on"
                want[opt] = v
            for opt, v in want.items():
                if state.get(opt) != v:
                    coords = (state.get("toggle_xy") or {}).get(opt)
                    if not coords or v not in coords:
                        shot = bsapp.save_shot(bsapp.capture(w["id"]), "send-toggle")
                        bsapp.key("escape")
                        raise bsapp.GuiError(
                            "could not locate %s toggle (%s) by OCR in Send dialog" % (opt, v),
                            exit_code=3,
                            shot=shot,
                        )
                    bsapp.click(*coords[v], origin=(w["x"], w["y"]))
                    time.sleep(0.5)
            state = read_send_dialog(w, catalog=cat)
            out["dialog"] = {k: v for k, v in state.items() if k not in ("chip_xy", "toggle_xy", "printer_xy")}
            bad = [o for o, v in want.items() if state.get(o) != v]
            eff_plate = cli_info["plate"] if cli_info else plate
            want_name = names.get(eff_plate or 1) if names else None
            if plate is not None and want_name:
                dlg_im = bsapp.capture(w["id"])
                if not evidence.expect(_send_dialog_matches_plate(state["job"], want_name, all_names=names),
                                       "send dialog title names plate %d (OCR may append the pencil icon as junk)" % plate,
                                       expected=want_name, observed=state["job"], im=dlg_im, box=(200, 95, 520, 125),
                                       soft=True):
                    bad.append("plate")
            evidence.shot("send dialog", bsapp.capture(w["id"]))
            is_vortek = _is_vortek_printer(printer_name, printer_model, state.get("printer"))
            mapping_bare = state.get("mapping_bare") or []
            if norm_mapping and (
                len(state["mapping"]) < len(norm_mapping)
                or any(
                    not _slot_labels_match(
                        w_slot,
                        o_slot,
                        vortek=is_vortek,
                        observed_bare=bool(mapping_bare[idx]) if idx < len(mapping_bare) else False,
                    )
                    for idx, (w_slot, o_slot) in enumerate(zip(norm_mapping, state["mapping"]))
                )
            ):
                bad.append("mapping")
            if bad:
                shot = bsapp.save_shot(bsapp.capture(w["id"]), "senddlg")
                bsapp.key("escape")
                raise bsapp.GuiError("send dialog did not take %s (screenshot %s)" % (bad, shot), exit_code=6, shot=shot)
            if cloud.is_printer_explicitly_offline(printer_name, printer_model):
                shot = bsapp.save_shot(bsapp.capture(w["id"]), "send-offline")
                bsapp.key("escape")
                raise bsapp.GuiError(
                    "Target printer %r went offline before Send" % (printer_name or printer_model),
                    exit_code=4,
                    shot=shot,
                )
            if state.get("error_banner"):
                shot = bsapp.save_shot(bsapp.capture(w["id"]), "send-error")
                bsapp.key("escape")
                raise bsapp.GuiError(
                    "Send dialog reported error: %s" % state["error_banner"],
                    exit_code=4,
                    shot=shot,
                )
            evidence.claim(("send dialog filled and read back" if dry_run else "send dialog filled, read back and sent")
                           + (" for plate %d (%s)" % (plate, names.get(plate)) if plate else ""),
                           dialog_job=state["job"], timelapse=state["timelapse"], bed_leveling=state["bed_leveling"],
                           mapping=state["mapping"], print_time=state["time"],
                           send_enabled=state.get("send_enabled"),
                           sliced_via="bambustudio-cli" if cli_info else "pre-sliced-min-save")
            if dry_run:
                bsapp.key("escape")
                time.sleep(0.8)
                if d.dialog(send_arg, 1):
                    raise bsapp.GuiError("could not close the send dialog after dry run", exit_code=6)
                out["dry_run"] = True
                return out
            if state.get("send_enabled") is False:
                shot = bsapp.save_shot(bsapp.capture(w["id"]), "send-disabled")
                bsapp.key("escape")
                raise bsapp.GuiError(
                    "Send button is disabled in Send print job dialog (printer offline, nozzle info, or filament mapping issue)",
                    exit_code=4,
                    shot=shot,
                )
            send_xy = d._find_in_window(w, cat.exact_re("Send"), None,
                                        region=(w["w"] * 0.5, w["h"] * 0.8, w["w"], w["h"]),
                                        what="Send print job Send", allow_fallback=False)
            bsapp.click(*send_xy, origin=(w["x"], w["y"]))
        pname = names.get(plate) if plate is not None else (list(names.values())[0] if len(names) == 1 else "")
        r = confirm_sent(
            d, w, open_path, cli_info["plate"] if cli_info else plate, pname, out.get("before"),
            use_cloud=use_cloud, printer_name=printer_name, printer_model=printer_model,
        )
        out.update({"sent": True, "state": r["state"], "job": r["subtask_name"], "layers": r.get("total_layers"),
                    "cloud_verified": r.get("cloud_verified")})
        return out
    finally:
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)
