#!/usr/bin/env python3
"""Offline OCR, anchor-relative geometry, display framing, and screen-lock regression tests."""
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from PIL import Image, ImageDraw, ImageFont

REPO = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from gui import bambu_connect, bsapp, device, ocr_ui, screen_status, server as gui_server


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
):
    """Render a clean synthetic Bambu Connect dark-mode 'Send to print' UI for offline Vision OCR tests."""
    W, H = win_size
    mw, mh = 800, 400
    mx0 = modal_origin[0] if modal_origin else (W - mw) // 2
    my0 = modal_origin[1] if modal_origin else (H - mh) // 2
    im = Image.new("RGB", (W, H), (22, 25, 31))
    dr = ImageDraw.Draw(im)

    f_title = _load_font(20)
    f_med = _load_font(15)
    f_sm = _load_font(13)

    # Top preview toolbar + right metadata card
    dr.text((W // 2 - 90, int(H * 0.17)), "TestPart.3mf", fill=(210, 215, 222), font=f_med)
    meta_x = W - 360
    meta_y = int(H * 0.25)
    dr.rectangle((meta_x - 10, meta_y - 10, W - 20, meta_y + 170), fill=(18, 20, 25))
    dr.text((meta_x, meta_y), "Bed type: High Temp Plate", fill=(200, 205, 212), font=f_sm)
    dr.text((meta_x, meta_y + 30), f"Time: {time_str}", fill=(200, 205, 212), font=f_sm)
    dr.text((meta_x, meta_y + 60), f"Weight: {weight_str}", fill=(200, 205, 212), font=f_sm)

    # Modal card
    dr.rounded_rectangle((mx0, my0, mx0 + mw, my0 + mh), radius=10, fill=(42, 44, 49))
    dr.text((mx0 + 24, my0 + 24), "Send to print", fill=(238, 240, 244), font=f_title)

    # Printer selector box
    dr.rounded_rectangle((mx0 + 24, my0 + 72, mx0 + 340, my0 + 126), radius=6, fill=(10, 12, 15))
    dr.text((mx0 + 54, my0 + 90), printer_label, fill=(235, 238, 242), font=f_med)

    # Filament slot chips
    for idx, slot in enumerate(slots):
        cx = mx0 + 24 + idx * 110
        cy = my0 + 146
        dr.rounded_rectangle((cx, cy, cx + 92, cy + 78), radius=6, fill=(52, 55, 62), outline=(80, 84, 92))
        dr.rectangle((cx, cy, cx + 92, cy + 20), fill=(120, 124, 130))
        dr.text((cx + 30, cy + 3), "PLA", fill=(245, 245, 245), font=f_sm)
        dr.text((cx + 48, cy + 32), slot, fill=(235, 238, 242), font=f_sm)
        dr.text((cx + 48, cy + 52), "PLA", fill=(195, 200, 208), font=f_sm)

    # Print Options row
    dr.text((mx0 + 24, my0 + 246), "Print Options", fill=(230, 234, 240), font=f_med)
    opt_y = my0 + 282
    dr.text((mx0 + 24, opt_y), "Timelapse", fill=(230, 234, 240), font=f_med)
    green = (51, 184, 100)
    muted = (210, 214, 220)
    dr.rounded_rectangle((mx0 + 318, opt_y - 4, mx0 + 402, opt_y + 24), radius=4, fill=(58, 61, 68))
    dr.text((mx0 + 328, opt_y), "On", fill=green if timelapse_on else muted, font=f_sm)
    dr.text((mx0 + 368, opt_y), "Off", fill=muted if timelapse_on else green, font=f_sm)

    dr.text((mx0 + 422, opt_y), "Bed leveling", fill=(230, 234, 240), font=f_med)
    dr.rounded_rectangle((mx0 + 694, opt_y - 4, mx0 + 778, opt_y + 24), radius=4, fill=(58, 61, 68))
    dr.text((mx0 + 704, opt_y), "On", fill=green if bed_level_on else muted, font=f_sm)
    dr.text((mx0 + 744, opt_y), "Off", fill=muted if bed_level_on else green, font=f_sm)

    # Footer buttons
    fy = my0 + mh - 52
    dr.rounded_rectangle((mx0 + mw - 186, fy, mx0 + mw - 110, fy + 32), radius=6, fill=(72, 75, 82))
    dr.text((mx0 + mw - 170, fy + 8), "Cancel", fill=(235, 238, 242), font=f_sm)
    dr.rounded_rectangle((mx0 + mw - 96, fy, mx0 + mw - 24, fy + 32), radius=6, fill=(51, 184, 100))
    dr.text((mx0 + mw - 78, fy + 8), "Send", fill=(250, 252, 250), font=f_sm)

    # Optional in-DOM AMS popover
    if show_ams_popup:
        px0, py0 = mx0 - 60, my0 + 228
        dr.rounded_rectangle((px0, py0, px0 + 370, py0 + 260), radius=8, fill=(52, 54, 60), outline=(85, 88, 96))
        dr.text((px0 + 16, py0 + 14), "AMS", fill=(230, 234, 240), font=f_sm)
        dr.text((px0 + 20, py0 + 42), "AMS-A", fill=(215, 220, 226), font=f_sm)
        for i, (sl, bg, fg) in enumerate([
            ("A1", (130, 134, 138), (245, 245, 245)),
            ("A2", (240, 242, 245), (25, 28, 32)),
            ("A3", (20, 175, 182), (20, 24, 28)),
            ("A4", (26, 28, 32), (235, 238, 242)),
        ]):
            tx = px0 + 20 + i * 82
            ty = py0 + 68
            dr.rounded_rectangle((tx, ty, tx + 64, ty + 68), radius=6, fill=bg)
            dr.text((tx + 22, ty + 16), sl, fill=fg, font=f_sm)
            dr.text((tx + 18, ty + 38), "PLA", fill=fg, font=f_sm)
        dr.text((px0 + 16, py0 + 154), "External", fill=(230, 234, 240), font=f_sm)
        dr.rounded_rectangle((px0 + 20, py0 + 178, px0 + 84, py0 + 242), radius=6, fill=(242, 136, 24))
        dr.text((px0 + 38, py0 + 194), "Ext", fill=(250, 250, 250), font=f_sm)
        dr.text((px0 + 34, py0 + 216), "TPU", fill=(250, 250, 250), font=f_sm)

    return im, (mx0, my0, mx0 + mw, my0 + mh)


class TestOcrUiRobustness(unittest.TestCase):
    def test_hsv_green_accent_works_in_light_and_dark_themes(self):
        # Light-theme Bambu Studio green border/tab fill & dark-theme Bambu Connect green text/buttons
        for rgb in ((57, 150, 60), (51, 184, 100), (46, 168, 96), (0, 174, 66)):
            self.assertTrue(ocr_ui.is_green_accent(rgb), f"expected green accent for {rgb}")
        # Neutrals and non-green accents must never match
        for rgb in ((255, 255, 255), (0, 0, 0), (140, 145, 142), (220, 60, 50), (40, 110, 220), (242, 160, 24)):
            self.assertFalse(ocr_ui.is_green_accent(rgb), f"unexpected green accent for {rgb}")

    def test_printjob_ellipsis_matches_trailing_pencil_icon_ocr_junk(self):
        from gui import printjob
        self.assertTrue(
            printjob._send_dialog_matches_plate(
                "8497b04e451c87dc6aaf35bc.gcode_Full arm a... 4",
                "Full arm and head",
            )
        )
        self.assertTrue(
            printjob._send_dialog_matches_plate(
                "8497b04e451c87dc6aaf35bc.gcode_Full arm a… 2",
                "Full arm and head",
            )
        )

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

    def test_bsapp_target_frame_clamps_to_display_and_screen_locked_fast_fails(self):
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
            self.assertTrue(bsapp.screen_locked())
            code, res = gui_server._run_action("light", {"on": True}, dry=True)
            self.assertEqual(code, 8)
            self.assertFalse(res["ok"])
            self.assertIn("locked", res["error"].lower())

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
        # 1. Standard 1920x964 desktop window, Timelapse=off, Bed leveling=on, single slot A1
        im1, _ = _render_connect_send_modal(
            win_size=(1920, 964), slots=("A1",), timelapse_on=False, bed_level_on=True,
        )
        st1 = bambu_connect.read_send_modal(im1)
        self.assertEqual(st1["printer"], "Bambu Labs P1S")
        self.assertEqual(st1["mapping"], ["A1"])
        self.assertEqual(st1["timelapse"], "off")
        self.assertEqual(st1["bed_leveling"], "on")
        self.assertEqual(st1["time"], "32m")
        self.assertAlmostEqual(st1["weight_g"], 5.43, places=2)
        self.assertIsNotNone(st1["cancel_xy"])
        self.assertIsNotNone(st1["send_xy"])
        self.assertIsNotNone(st1["printer_xy"])

        # 2. Smaller 1360x820 laptop window with modal shifted off-center, flipped toggles, 2 slots!
        im2, _ = _render_connect_send_modal(
            win_size=(1360, 820), modal_origin=(120, 190),
            slots=("A2", "A4"), timelapse_on=True, bed_level_on=False,
            time_str="1h12m", weight_str="18.25g",
        )
        st2 = bambu_connect.read_send_modal(im2)
        self.assertEqual(st2["printer"], "Bambu Labs P1S")
        self.assertEqual(st2["mapping"], ["A2", "A4"])
        self.assertEqual(st2["timelapse"], "on")
        self.assertEqual(st2["bed_leveling"], "off")
        self.assertEqual(st2["time"], "1h12m")
        self.assertAlmostEqual(st2["weight_g"], 18.25, places=2)

    @unittest.skipIf(screen_status.Vision is None, "macOS Vision framework not available")
    def test_connect_ams_popover_ocr_finds_all_slots(self):
        im, mbox = _render_connect_send_modal(win_size=(1440, 860), modal_origin=(240, 180), show_ams_popup=True)
        for slot in ("A1", "A2", "A3", "A4", "Ext"):
            xy = bambu_connect._find_connect_popup_slot(im, slot, modal_box=mbox)
            self.assertIsNotNone(xy, f"failed to locate slot {slot} in AMS popover")


if __name__ == "__main__":
    unittest.main(verbosity=2)
