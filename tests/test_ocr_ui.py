#!/usr/bin/env python3
"""Offline OCR, anchor-relative geometry, perturbation fuzzing, framing, and occlusion QA suite."""
import io
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

REPO = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from gui import bambu_connect, bsapp, device, ocr_ui, printjob, screen_status, server as gui_server


def _load_font(size):
    for p in (
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/SFNS.ttf",
        "/Library/Fonts/Arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ):
        if os.path.isfile(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                pass
    return ImageFont.load_default()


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
):
    """Render a clean synthetic Bambu Connect dark-mode 'Send to print' UI for offline Vision OCR tests."""
    W, H = win_size
    mw = min(800, W - 80)
    mh = min(420 if len(slots) > 4 else 400, H - 120)
    mx0 = modal_origin[0] if modal_origin else (W - mw) // 2
    my0 = modal_origin[1] if modal_origin else (H - mh) // 2
    im = Image.new("RGB", (W, H), (22, 25, 31))
    dr = ImageDraw.Draw(im)

    f_title = _load_font(20)
    f_med = _load_font(15)
    f_sm = _load_font(13)

    # Top preview toolbar + right metadata card
    dr.text((W // 2 - 90, int(H * 0.17)), "TestPart.3mf", fill=(210, 215, 222), font=f_med)
    meta_x = max(mx0 + mw + 16, W - 320)
    meta_y = int(H * 0.25)
    if meta_x + 180 < W:
        dr.rectangle((meta_x - 10, meta_y - 10, W - 16, meta_y + 150), fill=(18, 20, 25))
        dr.text((meta_x, meta_y), "Bed type: High Temp Plate", fill=(200, 205, 212), font=f_sm)
        dr.text((meta_x, meta_y + 30), f"Time: {time_str}", fill=(200, 205, 212), font=f_sm)
        dr.text((meta_x, meta_y + 60), f"Weight: {weight_str}", fill=(200, 205, 212), font=f_sm)

    # Modal card
    dr.rounded_rectangle((mx0, my0, mx0 + mw, my0 + mh), radius=10, fill=(42, 44, 49))
    dr.text((mx0 + 24, my0 + 24), "Send to print", fill=(238, 240, 244), font=f_title)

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

    # Print Options row (proportional to modal height)
    opt_y = my0 + int(mh * 0.70)
    dr.text((mx0 + 24, opt_y - 34), "Print Options", fill=(230, 234, 240), font=f_med)
    dr.text((mx0 + 24, opt_y), "Timelapse", fill=(230, 234, 240), font=f_med)
    green = (51, 184, 100)
    muted = (210, 214, 220)
    tl_x = mx0 + int(mw * 0.39)
    dr.rounded_rectangle((tl_x, opt_y - 4, tl_x + 84, opt_y + 24), radius=4, fill=(58, 61, 68))
    dr.text((tl_x + 10, opt_y), "On", fill=green if timelapse_on else muted, font=f_sm)
    dr.text((tl_x + 50, opt_y), "Off", fill=muted if timelapse_on else green, font=f_sm)

    bl_lbl_x = mx0 + int(mw * 0.53)
    bl_x = mx0 + int(mw * 0.85)
    dr.text((bl_lbl_x, opt_y), "Bed leveling", fill=(230, 234, 240), font=f_med)
    dr.rounded_rectangle((bl_x, opt_y - 4, bl_x + 84, opt_y + 24), radius=4, fill=(58, 61, 68))
    dr.text((bl_x + 10, opt_y), "On", fill=green if bed_level_on else muted, font=f_sm)
    dr.text((bl_x + 50, opt_y), "Off", fill=muted if bed_level_on else green, font=f_sm)

    # Footer buttons
    fy = my0 + mh - 50
    dr.rounded_rectangle((mx0 + mw - 186, fy, mx0 + mw - 110, fy + 32), radius=6, fill=(72, 75, 82))
    dr.text((mx0 + mw - 170, fy + 8), "Cancel", fill=(235, 238, 242), font=f_sm)
    dr.rounded_rectangle((mx0 + mw - 96, fy, mx0 + mw - 24, fy + 32), radius=6, fill=(51, 184, 100))
    dr.text((mx0 + mw - 78, fy + 8), "Send", fill=(250, 252, 250), font=f_sm)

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
