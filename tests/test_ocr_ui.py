#!/usr/bin/env python3
"""Offline OCR, anchor-relative geometry, perturbation fuzzing, framing, and occlusion QA suite."""
import io
import json
import os
import struct
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

REPO = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from gui import bambu_connect, bsapp, device, i18n, ocr_ui, printjob, screen_status, server as gui_server, tabs


def _load_font(size, cjk=False):
    paths = (
        (
            "/System/Library/Fonts/Hiragino Sans GB.ttc",
            "/System/Library/Fonts/STHeiti Medium.ttc",
            "/System/Library/Fonts/AppleSDGothicNeo.ttc",
        )
        if cjk else ()
    ) + (
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/SFNS.ttf",
        "/Library/Fonts/Arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    )
    for p in paths:
        if os.path.isfile(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                pass
    return ImageFont.load_default()


def _build_mo_bytes(entries):
    """Build a valid binary GNU gettext `.mo` catalog in pure Python (no msgfmt dependency)."""
    items = sorted(("", "Content-Type: text/plain; charset=UTF-8\n") if "" not in entries else ())
    pairs = [("", "Content-Type: text/plain; charset=UTF-8\n")] + sorted(entries.items())
    ids_b = [k.encode("utf-8") for k, _ in pairs]
    strs_b = [v.encode("utf-8") for _, v in pairs]
    n = len(pairs)
    orig_tbl_off = 28
    trans_tbl_off = orig_tbl_off + n * 8
    str_start = trans_tbl_off + n * 8
    orig_meta, trans_meta = [], []
    blob = bytearray()
    for b in ids_b:
        orig_meta.append((len(b), str_start + len(blob)))
        blob.extend(b + b"\x00")
    for b in strs_b:
        trans_meta.append((len(b), str_start + len(blob)))
        blob.extend(b + b"\x00")
    out = bytearray(struct.pack("<Iiiiiii", 0x950412DE, 0, n, orig_tbl_off, trans_tbl_off, 0, 0))
    for length, off in orig_meta:
        out.extend(struct.pack("<ii", length, off))
    for length, off in trans_meta:
        out.extend(struct.pack("<ii", length, off))
    out.extend(blob)
    return bytes(out)


def _apply_night_shift(im):
    """Simulate macOS Night Shift / True Tone warm color temperature shift."""
    r, g, b = im.split()
    r = r.point(lambda v: min(255, int(v * 1.08)))
    g = g.point(lambda v: min(255, int(v * 0.98)))
    b = b.point(lambda v: min(255, int(v * 0.80)))
    return Image.merge("RGB", (r, g, b))


def _apply_jpeg(im, quality=70):
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=quality)
    buf.seek(0)
    return Image.open(buf).convert("RGB")


def _render_connect_send_modal(
    win_size=(1920, 964),
    modal_origin=None,
    printer_label="Bambu Labs P1S",
    slots=("A1",),
    timelapse_on=False,
    bed_level_on=True,
    time_str="32m",
    weight_str="5.43g",
    show_ams_popup=False,
    popup_tile_pitch=82,
    obscure_a1=False,
    labels=None,
    cjk=False,
):
    """Render a clean synthetic Bambu Connect dark-mode 'Send to print' UI for offline Vision OCR tests."""
    lbl = {
        "title": "Send to print",
        "timelapse": "Timelapse",
        "bed_level": "Bed leveling",
        "on": "On",
        "off": "Off",
        "cancel": "Cancel",
        "send": "Send",
        "bed_type": "Bed type",
        "time": "Time",
        "weight": "Weight",
    }
    if labels:
        lbl.update(labels)
    W, H = win_size
    mw = min(840 if labels else 800, W - 80)
    mh = min(420 if len(slots) > 4 else 400, H - 120)
    mx0 = modal_origin[0] if modal_origin else (W - mw) // 2
    my0 = modal_origin[1] if modal_origin else (H - mh) // 2
    im = Image.new("RGB", (W, H), (22, 25, 31))
    dr = ImageDraw.Draw(im)

    f_title = _load_font(20, cjk=cjk)
    f_med = _load_font(15, cjk=cjk)
    f_sm = _load_font(13, cjk=cjk)

    # Top preview toolbar + right metadata card
    dr.text((W // 2 - 90, int(H * 0.17)), "TestPart.3mf", fill=(210, 215, 222), font=f_med)
    meta_x = max(mx0 + mw + 16, W - 320)
    meta_y = int(H * 0.25)
    if meta_x + 180 < W:
        dr.rectangle((meta_x - 10, meta_y - 10, W - 16, meta_y + 150), fill=(18, 20, 25))
        dr.text((meta_x, meta_y), f"{lbl['bed_type']}: High Temp Plate", fill=(200, 205, 212), font=f_sm)
        dr.text((meta_x, meta_y + 30), f"{lbl['time']}: {time_str}", fill=(200, 205, 212), font=f_sm)
        dr.text((meta_x, meta_y + 60), f"{lbl['weight']}: {weight_str}", fill=(200, 205, 212), font=f_sm)

    # Modal card
    dr.rounded_rectangle((mx0, my0, mx0 + mw, my0 + mh), radius=10, fill=(42, 44, 49))
    dr.text((mx0 + 24, my0 + 24), lbl["title"], fill=(238, 240, 244), font=f_title)

    # Printer selector box
    dr.rounded_rectangle((mx0 + 24, my0 + 70, mx0 + min(340, int(mw * 0.48)), my0 + 122), radius=6, fill=(10, 12, 15))
    dr.text((mx0 + 50, my0 + 88), printer_label, fill=(235, 238, 242), font=f_med)

    # Filament slot chips (supports wrapped 2-row strips for 5-8 colors)
    chip_w = 88 if len(slots) <= 4 else 82
    chip_h = 74 if len(slots) <= 4 else 52
    step_x = 104 if len(slots) <= 4 else 94
    for idx, slot in enumerate(slots):
        row = idx // 4
        col = idx % 4
        cx = mx0 + 24 + col * step_x
        cy = my0 + 138 + row * (chip_h + 6)
        dr.rounded_rectangle((cx, cy, cx + chip_w, cy + chip_h), radius=6, fill=(52, 55, 62), outline=(80, 84, 92))
        dr.rectangle((cx, cy, cx + chip_w, cy + 18), fill=(120, 124, 130))
        dr.text((cx + 26, cy + 2), "PLA", fill=(245, 245, 245), font=f_sm)
        dr.text((cx + 38, cy + 24), slot, fill=(235, 238, 242), font=f_sm)

    # Print Options row (proportional to modal height, sized so verbose locales never collide)
    opt_y = my0 + int(mh * 0.70)
    dr.text((mx0 + 24, opt_y - 34), "Print Options", fill=(230, 234, 240), font=f_med)
    dr.text((mx0 + 24, opt_y), lbl["timelapse"], fill=(230, 234, 240), font=f_med)
    green = (51, 184, 100)
    muted = (210, 214, 220)
    half_w = max(44, int(max(len(lbl["on"]), len(lbl["off"])) * (13 if cjk else 8.5)) + 16)
    pill_w = half_w * 2
    tl_x = mx0 + int(mw * 0.48) - pill_w - 14
    dr.rounded_rectangle((tl_x, opt_y - 4, tl_x + pill_w, opt_y + 24), radius=4, fill=(58, 61, 68))
    dr.text((tl_x + 8, opt_y), lbl["on"], fill=green if timelapse_on else muted, font=f_sm)
    dr.text((tl_x + half_w + 6, opt_y), lbl["off"], fill=muted if timelapse_on else green, font=f_sm)

    bl_lbl_x = mx0 + int(mw * 0.50)
    bl_x = mx0 + mw - pill_w - 16
    dr.text((bl_lbl_x, opt_y), lbl["bed_level"], fill=(230, 234, 240), font=f_med)
    dr.rounded_rectangle((bl_x, opt_y - 4, bl_x + pill_w, opt_y + 24), radius=4, fill=(58, 61, 68))
    dr.text((bl_x + 8, opt_y), lbl["on"], fill=green if bed_level_on else muted, font=f_sm)
    dr.text((bl_x + half_w + 6, opt_y), lbl["off"], fill=muted if bed_level_on else green, font=f_sm)

    # Footer buttons
    fy = my0 + mh - 50
    c_w = max(86, len(lbl["cancel"]) * 10 + 26)
    s_w = max(78, len(lbl["send"]) * 10 + 26)
    sx0 = mx0 + mw - s_w - 20
    cx0 = sx0 - c_w - 14
    dr.rounded_rectangle((cx0, fy, cx0 + c_w, fy + 32), radius=6, fill=(72, 75, 82))
    dr.text((cx0 + 14, fy + 8), lbl["cancel"], fill=(235, 238, 242), font=f_sm)
    dr.rounded_rectangle((sx0, fy, sx0 + s_w, fy + 32), radius=6, fill=(51, 184, 100))
    dr.text((sx0 + 14, fy + 8), lbl["send"], fill=(250, 252, 250), font=f_sm)

    # Optional in-DOM AMS popover
    if show_ams_popup:
        px0 = max(16, mx0 - 40)
        py0 = my0 + int(mh * 0.56)
        pop_w = max(360, 40 + 4 * popup_tile_pitch)
        dr.rounded_rectangle((px0, py0, px0 + pop_w, py0 + 250), radius=8, fill=(52, 54, 60), outline=(85, 88, 96))
        dr.text((px0 + 16, py0 + 12), "AMS", fill=(230, 234, 240), font=f_sm)
        dr.text((px0 + 20, py0 + 38), "AMS-A", fill=(215, 220, 226), font=f_sm)
        for i, (sl, bg, fg) in enumerate([
            ("A1", (130, 134, 138), (245, 245, 245)),
            ("A2", (240, 242, 245), (25, 28, 32)),
            ("A3", (20, 175, 182), (20, 24, 28)),
            ("A4", (26, 28, 32), (235, 238, 242)),
        ]):
            tx = px0 + 20 + i * popup_tile_pitch
            ty = py0 + 62
            tw = min(64, popup_tile_pitch - 12)
            dr.rounded_rectangle((tx, ty, tx + tw, ty + 66), radius=6, fill=bg)
            if not (obscure_a1 and sl == "A1"):
                dr.text((tx + 18, ty + 16), sl, fill=fg, font=f_sm)
            else:
                # Draw a green active checkmark covering A1 label to test dynamic A3-A2 pitch inference
                dr.ellipse((tx + 10, ty + 8, tx + 44, ty + 42), fill=(51, 184, 100))
            dr.text((tx + 16, ty + 38), "PLA", fill=fg, font=f_sm)
        dr.text((px0 + 16, py0 + 148), "External", fill=(230, 234, 240), font=f_sm)
        dr.rounded_rectangle((px0 + 20, py0 + 172, px0 + 84, py0 + 236), radius=6, fill=(242, 136, 24))
        dr.text((px0 + 38, py0 + 188), "Ext", fill=(250, 250, 250), font=f_sm)
        dr.text((px0 + 34, py0 + 210), "TPU", fill=(250, 250, 250), font=f_sm)

    return im, (mx0, my0, mx0 + mw, my0 + mh)


class TestOcrUiRobustness(unittest.TestCase):
    def test_hsv_green_accent_works_in_light_dark_and_night_shift(self):
        # Light-theme Bambu Studio, dark-theme Bambu Connect, and warm Night-Shift shifted green
        for rgb in ((57, 150, 60), (51, 184, 100), (46, 168, 96), (0, 174, 66), (62, 147, 48), (55, 180, 80)):
            self.assertTrue(ocr_ui.is_green_accent(rgb), f"expected green accent for {rgb}")
        for rgb in ((255, 255, 255), (0, 0, 0), (140, 145, 142), (220, 60, 50), (40, 110, 220), (242, 160, 24)):
            self.assertFalse(ocr_ui.is_green_accent(rgb), f"unexpected green accent for {rgb}")

    def test_printjob_ellipsis_matches_trailing_pencil_icon_ocr_junk(self):
        for title in (
            "8497b04e451c87dc6aaf35bc.gcode_Full arm a... 4",
            "8497b04e451c87dc6aaf35bc.gcode_Full arm a… 2",
            "8497b04e451c87dc6aaf35bc.gcode_Full arm a... /1",
        ):
            self.assertTrue(printjob._send_dialog_matches_plate(title, "Full arm and head"), title)

    def test_slot_chip_parser_handles_chevron_glyph_glue_and_rejects_prose(self):
        # Real Vision OCR outputs observed on Bambu Studio dark-mode Send print job chips:
        # dropdown chevron '∨' frequently reads as V, Y, v, ~, or \; spool icon as leading punctuation.
        words = [
            ("PLA", (67.0, 382.0, 91.0, 394.0)),
            ("A4Y", (75.0, 405.0, 103.0, 418.0)),
            ("• A3V", (153.0, 405.0, 181.0, 418.0)),
            ("] A1\\", (232.0, 405.0, 260.0, 418.0)),
            ("Extv", (310.0, 405.0, 342.0, 418.0)),
            ("Multi-color with external", (534.0, 461.0, 684.0, 474.0)),
            ("external", (534.0, 480.0, 600.0, 492.0)),
        ]
        chips = ocr_ui._chips_from_words(words, (20, 340, 690, 510), row_bucket_px=36.0, dedup_px=28.0)
        self.assertEqual([lbl for lbl, _ in chips], ["A4", "A3", "A1", "Ext"])

    def test_screen_status_cache_retains_ref_and_snapshot_avoids_global_cache(self):
        im = Image.new("RGB", (100, 50), (0, 0, 0))
        words = [("Hello", (10.0, 10.0, 50.0, 30.0))]
        snap = screen_status.OcrSnapshot(im, words=words)
        self.assertEqual(snap.text_in((0, 0, 60, 40)), "Hello")
        self.assertEqual(snap.text_in((60, 0, 100, 40)), "")

        screen_status.cache_set(im, words)
        try:
            self.assertIn(id(im), screen_status._CACHE_REFS)
            self.assertIs(screen_status._CACHE_REFS[id(im)], im)
            self.assertEqual(screen_status.text_in(im, (0, 0, 60, 40)), "Hello")
        finally:
            screen_status.cache_clear()
            self.assertEqual(screen_status._CACHE_REFS, {})

    def test_bsapp_frame_override_clamping_and_screen_locked_fast_fail(self):
        self.assertEqual(bsapp.parse_frame_override("1280,800"), (0, 30, 1280, 800))
        self.assertEqual(bsapp.parse_frame_override([10, 40, 1440, 860]), (10, 40, 1440, 860))
        with self.assertRaises(bsapp.GuiError):
            bsapp.parse_frame_override([0, 30, 300, 200])

        fake_bounds = SimpleNamespace(
            origin=SimpleNamespace(x=0.0, y=0.0),
            size=SimpleNamespace(width=1440.0, height=900.0),
        )
        fake_quartz = SimpleNamespace(
            CGMainDisplayID=lambda: 1,
            CGDisplayBounds=lambda _did: fake_bounds,
            CGSessionCopyCurrentDictionary=lambda: {"CGSSessionScreenIsLocked": True},
        )
        with mock.patch.object(bsapp, "Quartz", fake_quartz):
            self.assertEqual(bsapp.target_frame(), (0, 30, 1440, 800))
            with bsapp.FrameOverride([0, 30, 1280, 760]):
                self.assertEqual(bsapp.target_frame(), (0, 30, 1280, 760))
            # Clamps oversized override cleanly to display bounds
            with bsapp.FrameOverride([0, 30, 2560, 1400]):
                self.assertEqual(bsapp.target_frame(), (0, 30, 1440, 800))
            self.assertTrue(bsapp.screen_locked())
            code, res = gui_server._run_action("light", {"on": True}, dry=True)
            self.assertEqual(code, 8)
            self.assertFalse(res["ok"])
            self.assertIn("locked", res["error"].lower())

    def test_bsapp_visible_frame_respects_dock_on_any_side_and_notch_menubar(self):
        def _rect(x, y, w, h):
            return SimpleNamespace(origin=SimpleNamespace(x=float(x), y=float(y)),
                                   size=SimpleNamespace(width=float(w), height=float(h)))

        # 1) 1920x1080 with 30px menu bar + 86px bottom Dock -> visible (0, 30, 1920, 964)
        fake_q = SimpleNamespace(CGMainDisplayID=lambda: 1, CGDisplayBounds=lambda _d: _rect(0, 0, 1920, 1080))
        fake_ns = SimpleNamespace(mainScreen=lambda: SimpleNamespace(
            frame=lambda: _rect(0, 0, 1920, 1080),
            visibleFrame=lambda: _rect(0, 86, 1920, 964),
        ))
        with mock.patch.object(bsapp, "Quartz", fake_q), mock.patch.object(bsapp, "NSScreen", fake_ns):
            with bsapp.FrameOverride([0, 30, 1512, 982]):
                self.assertEqual(bsapp.target_frame(), (0, 30, 1512, 964))

        # 2) 1512x982 MacBook Pro notch (38px menu bar) + 72px left Dock -> visible (72, 38, 1440, 944)
        fake_q2 = SimpleNamespace(CGMainDisplayID=lambda: 1, CGDisplayBounds=lambda _d: _rect(0, 0, 1512, 982))
        fake_ns2 = SimpleNamespace(mainScreen=lambda: SimpleNamespace(
            frame=lambda: _rect(0, 0, 1512, 982),
            visibleFrame=lambda: _rect(72, 0, 1440, 944),
        ))
        with mock.patch.object(bsapp, "Quartz", fake_q2), mock.patch.object(bsapp, "NSScreen", fake_ns2):
            self.assertEqual(bsapp.target_frame(), (72, 38, 1440, 944))

    def test_device_control_header_proportional_across_window_widths(self):
        for w, h, ctl_x in ((1280, 800, 850), (1440, 900, 870), (1920, 964, 1351)):
            d = object.__new__(device.Device)
            d.im = Image.new("RGB", (w, h), (30, 30, 30))
            d.words = [
                ("Camera", (240.0, 88.0, 310.0, 106.0)),
                ("Control", (float(ctl_x - 28), 88.0, float(ctl_x + 28), 106.0)),
            ]
            hdr = d.control_header()
            self.assertIsNotNone(hdr, f"Control header missed at {w}x{h}")
            self.assertAlmostEqual(hdr["x"], float(ctl_x), delta=1.0)

    def test_bsapp_occlusion_offsets_escape_all_screen_quadrants(self):
        # Verify _offsets() always generates legal in-screen shifts even at screen corners/edges
        with mock.patch.object(bsapp, "_screen", return_value=(0, 0, 1440, 900)):
            for sx, sy in ((80, 120), (720, 450), (1360, 120), (1360, 760), (80, 760)):
                offs = bsapp._offsets(sx, sy, cover_pid=None)
                self.assertGreater(len(offs), 5, f"too few escape offsets for ({sx},{sy})")
                for dx, dy in offs:
                    nx, ny = sx + dx, sy + dy
                    self.assertTrue(10 <= nx < 1430 and 40 <= ny < 810, f"out-of-bounds shift {(nx, ny)}")

    def test_server_cleanup_skips_bambu_studio_popovers_on_connect_failure(self):
        with mock.patch.object(bsapp, "screen_locked", return_value=False), \
             mock.patch.object(bambu_connect, "is_orca_artifact", return_value=True), \
             mock.patch.object(bambu_connect, "send", side_effect=bsapp.GuiError("boom", exit_code=6)), \
             mock.patch.object(device.Device, "close_popovers") as m_close:
            code, res = gui_server._run_action(
                "print",
                {"file": "/tmp/fake_orca.gcode.3mf", "plate": 1, "slicer_engine": "orca_slicer"},
                dry=False,
            )
            self.assertEqual(code, 6)
            self.assertFalse(res["ok"])
            m_close.assert_not_called()

    @unittest.skipIf(screen_status.Vision is None, "macOS Vision framework not available")
    def test_connect_send_modal_ocr_across_resolutions_and_shifted_modal(self):
        cases = [
            ((1280, 800), None, ("A1",), False, True),
            ((1440, 900), (160, 200), ("A2", "A4"), True, False),
            ((1512, 982), None, ("A1", "A2", "A3", "Ext"), True, True),
            ((1920, 964), None, ("A1",), False, True),
            ((2560, 1340), (1100, 520), ("A3", "B2"), False, False),
        ]
        for win_size, origin, slots, tl_on, bl_on in cases:
            with self.subTest(win_size=win_size, origin=origin, slots=slots):
                im, _ = _render_connect_send_modal(
                    win_size=win_size, modal_origin=origin,
                    slots=slots, timelapse_on=tl_on, bed_level_on=bl_on,
                )
                st = bambu_connect.read_send_modal(im)
                self.assertEqual(st["printer"], "Bambu Labs P1S")
                self.assertEqual(st["mapping"], list(slots))
                self.assertEqual(st["timelapse"], "on" if tl_on else "off")
                self.assertEqual(st["bed_leveling"], "on" if bl_on else "off")
                self.assertIsNotNone(st["cancel_xy"])
                self.assertIsNotNone(st["send_xy"])
                self.assertIsNotNone(st["printer_xy"])

    @unittest.skipIf(screen_status.Vision is None, "macOS Vision framework not available")
    def test_connect_send_modal_survives_display_perturbations(self):
        base_im, _ = _render_connect_send_modal(
            win_size=(1440, 900), slots=("A1", "A3"), timelapse_on=True, bed_level_on=False,
        )
        perturbations = {
            "night_shift_warm": _apply_night_shift(base_im),
            "dim_brightness": ImageEnhance.Brightness(base_im).enhance(0.82),
            "high_brightness": ImageEnhance.Brightness(base_im).enhance(1.18),
            "low_contrast": ImageEnhance.Contrast(base_im).enhance(0.85),
            "mild_blur_hidpi": base_im.filter(ImageFilter.GaussianBlur(radius=0.6)),
            "jpeg_q70": _apply_jpeg(base_im, quality=70),
        }
        for name, pim in perturbations.items():
            with self.subTest(perturbation=name):
                st = bambu_connect.read_send_modal(pim)
                self.assertEqual(st["printer"], "Bambu Labs P1S")
                self.assertEqual(st["mapping"], ["A1", "A3"])
                self.assertEqual(st["timelapse"], "on")
                self.assertEqual(st["bed_leveling"], "off")

    @unittest.skipIf(screen_status.Vision is None, "macOS Vision framework not available")
    def test_connect_send_modal_wrapped_eight_slot_strip(self):
        slots = ("A1", "A2", "A3", "A4", "B1", "B2", "HT1", "Ext")
        im, _ = _render_connect_send_modal(win_size=(1920, 964), slots=slots, timelapse_on=False, bed_level_on=True)
        st = bambu_connect.read_send_modal(im)
        self.assertEqual(st["mapping"], list(slots))

    @unittest.skipIf(screen_status.Vision is None, "macOS Vision framework not available")
    def test_connect_ams_popover_ocr_and_dynamic_pitch_inference(self):
        # Standard popover: all 5 tiles legible
        im, mbox = _render_connect_send_modal(win_size=(1440, 860), modal_origin=(240, 180), show_ams_popup=True)
        for slot in ("A1", "A2", "A3", "A4", "Ext"):
            xy = bambu_connect._find_connect_popup_slot(im, slot, modal_box=mbox)
            self.assertIsNotNone(xy, f"failed to locate slot {slot} in AMS popover")

        # Obscured A1 checkmark tile at non-default pitches (68px and 96px): dynamic A3-A2 pitch must beat static 82px
        for pitch in (68, 96):
            with self.subTest(pitch=pitch):
                im_p, mbox_p = _render_connect_send_modal(
                    win_size=(1440, 860), modal_origin=(240, 180),
                    show_ams_popup=True, popup_tile_pitch=pitch, obscure_a1=True,
                )
                a1 = bambu_connect._find_connect_popup_slot(im_p, "A1", modal_box=mbox_p)
                a2 = bambu_connect._find_connect_popup_slot(im_p, "A2", modal_box=mbox_p)
                self.assertIsNotNone(a1)
                self.assertIsNotNone(a2)
                self.assertAlmostEqual(a2[0] - a1[0], float(pitch), delta=6.0)

    def test_i18n_discovers_all_installed_studio_catalogs_and_auto_supports_future_languages(self):
        # 1) All bundled Bambu Studio .mo catalogs load dynamically with non-empty core UI strings
        avail = i18n.studio_available_languages()
        if os.path.isdir(i18n.studio_i18n_dir()):
            self.assertGreaterEqual(len(avail), 20, f"expected >=20 Studio .mo catalogs, got {avail}")
            core_keys = (
                "Prepare", "Preview", "Device", "Project", "Calibration",
                "Control", "Lamp", "Printing Progress", "Print plate",
                "Send print job", "Send", "Cancel", "Timelapse", "Auto Bed Leveling", "On", "Off",
            )
            for lang in avail:
                cat = i18n.studio(lang=lang)
                for k in core_keys:
                    self.assertTrue(cat.text(k).strip(), f"empty translation for {k!r} in {lang}")

        # 2) Future language dropped into a new i18n/<lang>/BambuStudio.mo works with zero code changes
        with tempfile.TemporaryDirectory() as td:
            mo_dir = os.path.join(td, "BambuStudio.app", "Contents", "Resources", "i18n", "eo_FUTURE")
            os.makedirs(mo_dir)
            with open(os.path.join(mo_dir, "BambuStudio.mo"), "wb") as fh:
                fh.write(_build_mo_bytes({
                    "Device": "Aparato",
                    "Control": "Regilo",
                    "Send": "Sendi",
                    "On": "En",
                    "Off": "El",
                    "Save": "Konservi",
                }))
            conf = os.path.join(td, "BambuStudio.conf")
            with open(conf, "w", encoding="utf-8") as fh:
                json.dump({"app": {"language": "eo_FUTURE"}}, fh)
            fake_app = os.path.join(td, "BambuStudio.app")
            self.assertIn("eo_FUTURE", i18n.studio_available_languages(app_path=fake_app))
            cat = i18n.studio(app_path=fake_app, conf_path=conf)
            self.assertEqual(cat.lang, "eo_FUTURE")
            self.assertEqual(cat.text("Device"), "Aparato")
            self.assertEqual(cat.text("Control"), "Regilo")
            self.assertEqual(cat.dialog_titles("Save", prefix="Bambu Studio - "),
                             ["Bambu Studio - Konservi", "Bambu Studio - Save"])
            # Latin-script future language automatically gets Latin Vision fallback
            self.assertTrue(cat.vision_info["supported"])

    def test_i18n_discovers_bambu_connect_asar_bundles(self):
        if not bambu_connect.is_available():
            self.skipTest("Bambu Connect.app not installed")
        langs = i18n.connect_available_languages()
        self.assertIn("en", langs)
        self.assertIn("zh", langs)
        cat_zh = i18n.connect(lang="zh")
        for k in ("Send to print", "Import file", "Import Gcode 3MF", "Print", "Send", "Cancel",
                  "Timelapse", "Bed leveling", "Bed type", "Time", "Weight", "On", "Off"):
            self.assertNotEqual(cat_zh.text(k), k, f"Connect zh key {k!r} failed to extract from app.asar")

    def test_i18n_vision_language_resolution_and_fail_closed_unsupported_script(self):
        sample_vision = ("en-US", "de-DE", "zh-Hans", "zh-Hant", "ja-JP", "ru-RU", "pt-BR", "fr-FR", "es-ES")
        self.assertEqual(i18n.resolve_vision_support("en_GB", vision_supported=sample_vision)["vision_langs"], ("en-US",))
        self.assertEqual(i18n.resolve_vision_support("de", vision_supported=sample_vision)["vision_langs"], ("de-DE", "en-US"))
        self.assertEqual(i18n.resolve_vision_support("zh_CN", vision_supported=sample_vision)["vision_langs"], ("zh-Hans", "en-US"))
        self.assertEqual(i18n.resolve_vision_support("zh_TW", vision_supported=sample_vision)["vision_langs"], ("zh-Hant", "en-US"))
        self.assertEqual(i18n.resolve_vision_support("ja", vision_supported=sample_vision)["vision_langs"], ("ja-JP", "en-US"))
        self.assertEqual(i18n.resolve_vision_support("pt_BR", vision_supported=sample_vision)["vision_langs"], ("pt-BR", "en-US"))

        # Hungarian (Latin script not listed by Vision) -> supported via Latin fallback
        hu = i18n.resolve_vision_support("hu", sample_strings=("Eszköz", "Vezérlés", "Küldés"), vision_supported=sample_vision)
        self.assertTrue(hu["supported"])
        self.assertTrue(hu["script_fallback"])

        # Greek (non-Latin not in Vision) -> fails closed cleanly today, auto-enables if future macOS adds el-GR
        el = i18n.resolve_vision_support("el", sample_strings=("Συσκευή", "Έλεγχος", "Αποστολή"), vision_supported=sample_vision)
        self.assertFalse(el["supported"])
        with self.assertRaises(bsapp.GuiError):
            i18n.Catalog("Bambu Studio", "el", {"Device": "Συσκευή"}, vision_info=el).require_vision_support()
        el_future = i18n.resolve_vision_support("el", sample_strings=("Συσκευή",), vision_supported=sample_vision + ("el-GR",))
        self.assertTrue(el_future["supported"])
        self.assertEqual(el_future["vision_langs"], ("el-GR", "en-US"))

    @unittest.skipIf(screen_status.Vision is None or not os.path.isdir(i18n.studio_i18n_dir()),
                     "macOS Vision or Bambu Studio .mo catalogs unavailable")
    def test_real_vision_ocr_multilingual_studio_tabs_and_device_control(self):
        for lang, cjk in (("de", False), ("zh_CN", True), ("ja", True), ("fr", False), ("es", False)):
            with self.subTest(lang=lang):
                cat = i18n.studio(lang=lang)
                im = Image.new("RGB", (1440, 600), (36, 38, 42))
                dr = ImageDraw.Draw(im)
                f = _load_font(16, cjk=cjk)
                # Top tab bar with Device selected (green fill)
                dr.rectangle((0, 28, 1440, 74), fill=(26, 28, 32))
                x = 40
                for name in tabs.NAMES:
                    txt = cat.text(name)
                    tw = max(72, len(txt) * (18 if cjk else 10) + 28)
                    if name == "Device":
                        dr.rectangle((x - 8, 32, x + tw, 70), fill=(57, 150, 60))
                    dr.text((x + 12, 42), txt, fill=(242, 244, 248), font=f)
                    x += tw + 18
                # Control header left-aligned at x=880, Lamp centered at 880 + 105 = 985, y = 96 + 293 = 389
                dr.text((880, 88), cat.text("Control"), fill=(225, 228, 232), font=f)
                lamp_txt = cat.text("Lamp")
                lamp_w = len(lamp_txt) * (15 if cjk else 8)
                dr.text((int(880 + 105 - lamp_w / 2), 381), lamp_txt, fill=(225, 228, 232), font=f)

                words = screen_status.ocr(im, languages=cat.vision_languages)
                st = tabs.read(im, words, catalog=cat)
                self.assertEqual(st["selected"], "Device", f"failed to detect Device tab in {lang}: {st}")
                d = object.__new__(device.Device)
                d._catalog = cat
                d.im = im
                d.words = words
                ctl = d.control_header()
                self.assertIsNotNone(ctl, f"Control header missed in {lang}: {words}")
                lamp = d.lamp_label()
                self.assertIsNotNone(lamp)
                self.assertAlmostEqual(lamp["x"], 985.0, delta=14.0)

    @unittest.skipIf(screen_status.Vision is None or not os.path.isdir(i18n.studio_i18n_dir()),
                     "macOS Vision or Bambu Studio .mo catalogs unavailable")
    def test_real_vision_ocr_multilingual_send_modals_across_languages(self):
        # 1) Bambu Connect's own live zh bundle from app.asar
        if bambu_connect.is_available():
            cat_zh = i18n.connect(lang="zh")
            im_zh, _ = _render_connect_send_modal(
                win_size=(1440, 900), slots=("A2", "A4"), timelapse_on=True, bed_level_on=False, cjk=True,
                labels={
                    "title": cat_zh.text("Send to print"),
                    "timelapse": cat_zh.text("Timelapse"),
                    "bed_level": cat_zh.text("Bed leveling"),
                    "on": cat_zh.text("On"),
                    "off": cat_zh.text("Off"),
                    "cancel": cat_zh.text("Cancel"),
                    "send": cat_zh.text("Send"),
                    "bed_type": cat_zh.text("Bed type"),
                    "time": cat_zh.text("Time"),
                    "weight": cat_zh.text("Weight"),
                },
            )
            st_zh = bambu_connect.read_send_modal(im_zh, catalog=cat_zh)
            self.assertEqual(st_zh["printer"], "Bambu Labs P1S")
            self.assertEqual(st_zh["mapping"], ["A2", "A4"])
            self.assertEqual(st_zh["timelapse"], "on")
            self.assertEqual(st_zh["bed_leveling"], "off")
            self.assertIsNotNone(st_zh["cancel_xy"])
            self.assertIsNotNone(st_zh["send_xy"])

        # 2) Bambu Studio .mo catalogs for German, Japanese, French, and Spanish (including verbose German labels!)
        for lang, cjk in (("de", False), ("ja", True), ("fr", False), ("es", False)):
            with self.subTest(lang=lang):
                cat = i18n.studio(lang=lang)
                # Build a Connect-shaped catalog backed by Studio's .mo strings to test real Vision OCR end-to-end
                modal_cat = i18n.Catalog("Bambu Connect", lang, {
                    "Send to print": cat.text("Send print job"),
                    "Timelapse": cat.text("Timelapse"),
                    "Bed leveling": cat.text("Auto Bed Leveling"),
                    "On": cat.text("On"),
                    "Off": cat.text("Off"),
                    "Cancel": cat.text("Cancel"),
                    "Send": cat.text("Send"),
                    "Time": cat.text("Total time"),
                    "Weight": "Weight",
                    "Bed type": "Bed type",
                }, vision_info=cat.vision_info)
                im, _ = _render_connect_send_modal(
                    win_size=(1440, 900), slots=("A1", "A3"), timelapse_on=False, bed_level_on=True, cjk=cjk,
                    labels={
                        "title": modal_cat.text("Send to print"),
                        "timelapse": modal_cat.text("Timelapse"),
                        "bed_level": modal_cat.text("Bed leveling"),
                        "on": modal_cat.text("On"),
                        "off": modal_cat.text("Off"),
                        "cancel": modal_cat.text("Cancel"),
                        "send": modal_cat.text("Send"),
                    },
                )
                st = bambu_connect.read_send_modal(im, catalog=modal_cat)
                self.assertEqual(st["printer"], "Bambu Labs P1S")
                self.assertEqual(st["mapping"], ["A1", "A3"])
                self.assertEqual(st["timelapse"], "off")
                self.assertEqual(st["bed_leveling"], "on")
                self.assertIsNotNone(st["cancel_xy"])
                self.assertIsNotNone(st["send_xy"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
