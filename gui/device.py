"""The official app's Device tab: locate controls from on-screen text, read state, act, verify.

All positions come from text anchors found by Vision OCR on a fresh capture, because the layout moves (the
camera panel widens while printing and pushes the control column right). Anchors:
  "Lamp"              -> control column (temperature targets, lamp, speed)
  "Control"           -> right edge of the progress panel (pause/resume and stop buttons)
  "Printing Progress" -> vertical position of the progress row
  "Unload"/"Load", "A1".."A4" -> AMS controls
Every action reads the state first and verifies the effect from the printer's own reporting (icons,
temperatures, readouts), never from a label that only reflects the click.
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

from bambu_core import printer_specs

if __package__:
    from . import bsapp, cloud, evidence, i18n, ocr_ui, printer_picker, screen_status, tabs
else:
    import bsapp
    import cloud
    if not hasattr(cloud, "read"):
        from gui import cloud
    import evidence
    import i18n
    import ocr_ui
    import printer_picker
    import tabs
    import screen_status

# SSOT re-exports from `gui/printer_picker.py` (kept here for callers & tests)
_DEVICE_CHROME_BASE = printer_picker._DEVICE_CHROME_BASE
_SIDEBAR_CHEVRON_PREFIX_RE = printer_picker._SIDEBAR_CHEVRON_PREFIX_RE
_device_chrome_re = printer_picker._device_chrome_re
_strip_sidebar_printer_prefix = printer_picker._strip_sidebar_printer_prefix
_selected_printer_box = printer_picker._selected_printer_box
_canonical_bambu_model = printer_picker._canonical_bambu_model
_norm_printer_label = printer_picker._norm_printer_label
printer_names_match = printer_picker.printer_names_match
_strip_row_status = printer_picker._strip_row_status
_printer_row_matches = printer_picker._printer_row_matches
_group_ocr_rows = printer_picker._group_ocr_rows
_pick_printer_row = printer_picker._pick_printer_row
_find_printer_in_popup = printer_picker._find_printer_in_popup


class Device:
    def __init__(self, printer_name=None, printer_model=None):
        self.printer_name = printer_name
        self.printer_model = printer_model
        self._catalog = i18n.studio()
        self._catalog.require_vision_support()
        self.pid = bsapp.ensure_running()
        self.wid = bsapp.check_frame(self.pid)
        self.dismiss_startup_dialogs()
        self.close_strays()
        self.im = None
        self.words = []

    def _cloud_read(self):
        return cloud.read_for_printer(
            printer_name=getattr(self, "printer_name", None),
            printer_model=getattr(self, "printer_model", None),
        )

    def _cloud_wait(self, pred, timeout, every=0.5):
        return cloud.wait_for_printer(
            pred, timeout,
            printer_name=getattr(self, "printer_name", None),
            printer_model=getattr(self, "printer_model", None),
            every=every,
        )

    def _cat(self):
        cat = getattr(self, "_catalog", None)
        return cat if cat is not None else i18n.studio()

    def close_strays(self):
        """Close leftover modal dialogs. wx hides some dialogs when the app loses focus, but they stay modal and
        silently swallow every click on the main window (seen 2026-12-17 with the AMS humidity dialog)."""
        if __package__:
            from . import ax
        else:
            import ax
        from ApplicationServices import AXUIElementCreateApplication
        closed = []
        for w in ax.attr(AXUIElementCreateApplication(self.pid), "AXWindows") or []:
            if ax.attr(w, "AXSubrole") == "AXDialog" or ax.attr(w, "AXModal"):
                title = ax.attr(w, "AXTitle") or ""
                btn = (
                    ax.attr(w, "AXCloseButton")
                    or ax.attr(w, "AXCancelButton")
                    or ax.attr(w, "AXDefaultButton")
                )
                if btn is not None and ax.press(btn):
                    closed.append(title)
        if closed:
            evidence.step("closed leftover dialogs with their close button", titles=closed)
            print(time.strftime("%Y-%m-%d %H:%M:%S"), "closed leftover dialogs:", closed, file=sys.stderr, flush=True)   # bsgui.log
            time.sleep(0.8)
        return closed

    def stuck_popovers(self):
        return [w for w in self.all_windows() if w["layer"] >= 100 and w["w"] > 100]

    def dismiss_popover(self):
        """Close a live popover the way a person does: a click on empty panel space (the Control header row, left
        of the header — or neutral top chrome when on a non-Device tab). Escape and a title-bar click do not
        always close them. Call while the app is in front."""
        ctl = self.find(self._cat().exact_re("Control"), self.control_region())
        if ctl:
            bsapp.click(ctl["x"] - 200, ctl["y"])
        else:
            w = self.im.width if self.im is not None else bsapp.target_frame()[2]
            bsapp.click(max(80.0, w * 0.55), 16.0)
        time.sleep(0.8)

    def close_popovers(self, restart=True, opener=None):
        """Popovers (window layer >= 100: the speed slider and the like) left open when the app loses focus become
        zombies: hidden while the app is in the background, back on screen (across tabs) whenever it is in front,
        invisible to Accessibility, and no click closes them (2026-12-17, reproduced). Only a restart clears one --
        the printer is not affected. The owner's fix, verified: click the control that opened it (`opener`, a
        geom() key such as "speed"). So: with the app in front, click the opener; else a click on empty panel
        space; restart if it survives.
        Returns what it did, or None when nothing was up."""
        if not getattr(self, "wid", None):
            self.wid = bsapp.check_frame(self.pid)
        with bsapp.Foreground(self.pid):
            time.sleep(0.8)
            if not self.stuck_popovers():
                return None
            did = None
            try:
                self.refresh()
                if opener:
                    bsapp.click(*self.geom()[opener])
                    time.sleep(1.0)
                    did = "clicked its opener (%s)" % opener
                if self.stuck_popovers():
                    self.dismiss_popover()
                    did = "dismissed with an empty-space click"
            except (bsapp.GuiError, KeyError):
                pass
            left = len(self.stuck_popovers())
        if left:
            if not restart:
                return "still up (zombie)"
            bsapp.quit_app()
            self.pid = bsapp.ensure_running()
            self.wid = bsapp.check_frame(self.pid)
            self.dismiss_startup_dialogs()
            did = "restarted the app (zombie popover)"
        evidence.step("closed a stuck popover", how=did)
        print(time.strftime("%Y-%m-%d %H:%M:%S"), "stuck popover:", did, file=sys.stderr, flush=True)   # bsgui.log
        return did

    # ------------------------------------------------------------- capture and anchors
    def refresh(self):
        cat = self._cat()
        self.im = bsapp.capture(self.wid)
        self.words = ocr_ui.call_ocr(self.im, scale=2, languages=cat.vision_languages)
        screen_status.cache_set(self.im, self.words, scale=2, languages=cat.vision_languages)
        return self.im

    def find(self, pattern, region=None, exact=False):
        """Centre of the first OCR text matching pattern (regex, or exact text) inside region."""
        hits = []
        for t, (x0, y0, x1, y1) in self.words:
            cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
            if region and not (region[0] <= cx <= region[2] and region[1] <= cy <= region[3]):
                continue
            if exact:
                matched = t.strip() == pattern
            else:
                matched = bool(re.search(pattern, t, re.I))
                if not matched:
                    matched = bool(re.search(pattern, i18n._strip_accents(t), re.I))
            if matched:
                hits.append((cy, cx, t, (x0, y0, x1, y1)))
        if not hits:
            return None
        hits.sort()
        cy, cx, t, box = hits[0]
        return {"x": cx, "y": cy, "text": t, "box": box}

    def need(self, pattern, region=None, exact=False, what=None):
        a = self.find(pattern, region, exact)
        if not a:
            if self.printer_offline():
                raise bsapp.GuiError("printer offline: the app shows 'Failed to connect to the printer'",
                                     exit_code=4)
            p = bsapp.save_shot(self.im, "missing")
            raise bsapp.GuiError("could not find %s on the Device tab (screenshot %s)" % (what or pattern, p),
                                 exit_code=3, shot=p)
        return a

    def text(self, region):
        words = getattr(self, "words", None)
        if words is not None:
            return screen_status.OcrSnapshot(self.im, words=words).text_in(region)
        return screen_status.text_in(self.im, region, catalog=self._cat())

    # ------------------------------------------------------------- navigation
    def dismiss_startup_dialogs(self):
        cat = self._cat()
        cfg_titles = set(cat.dialog_titles("Configuration update"))
        rst_titles = set(cat.dialog_titles("Restore", prefix="Bambu Studio - "))
        names = {w["name"]: w for w in self.all_windows()}
        targets = [t for group in (cfg_titles, rst_titles) for t in group if t in names]
        if not targets:
            return
        with bsapp.Foreground(self.pid):
            for n in targets:   # top one first
                w = next((x for x in self.all_windows() if x["name"] == n), None)
                if not w:
                    continue
                if n in cfg_titles:                 # OK: install Bambu's preset update so it stops asking
                    xy = self._find_in_window(w, cat.exact_re("OK"), (w["w"] - 123, w["h"] - 47),
                                              region=(0, w["h"] * 0.6, w["w"], w["h"]),
                                              what="Configuration update OK", allow_fallback=True)
                    bsapp.click(*xy, origin=(w["x"], w["y"]))
                else:                               # Cancel: do not replace the open project
                    xy = self._find_in_window(w, cat.exact_re("Cancel"), (w["w"] - 62, w["h"] - 22),
                                              region=(0, w["h"] * 0.6, w["w"], w["h"]),
                                              what="Restore Cancel", allow_fallback=True)
                    bsapp.click(*xy, origin=(w["x"], w["y"]))
                time.sleep(0.8)

    def all_windows(self):
        if Quartz is None:
            return []
        out = []
        for w in Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID):
            if w.get("kCGWindowOwnerPID") == self.pid:
                b = w["kCGWindowBounds"]
                out.append({"id": w["kCGWindowNumber"], "layer": w["kCGWindowLayer"], "name": w.get("kCGWindowName") or "",
                            "x": int(b["X"]), "y": int(b["Y"]), "w": int(b["Width"]), "h": int(b["Height"])})
        return out

    def dialog(self, name, timeout=5.0):
        want = {name} if isinstance(name, str) else set(name or ())
        end = time.time() + timeout
        while time.time() < end:
            for w in self.all_windows():
                if w["name"] in want:
                    return w
            time.sleep(0.15)
        return None

    def popup(self, timeout=3.0, min_layer=100):
        end = time.time() + timeout
        while time.time() < end:
            for w in self.all_windows():
                if w["layer"] >= min_layer and w["w"] > 100:
                    return w
            time.sleep(0.1)
        return None

    def show_device_tab(self, need_printer=True, printer_name=None, printer_model=None):
        """Device tab, Status page, control panel located. Idempotent. Grounds on the tab bar (tabs.ensure), then on
        the Status page's own section header; a human may have left the app anywhere.
        When `printer_name` is provided, switches Bambu Studio's Device tab to that printer BEFORE checking
        online status so an offline previously-selected printer never blocks sending to an online target printer.
        need_printer (default): refuse with exit 4 while the app shows the printer offline. With the printer off
        the whole panel still renders, so without this every action "worked" against nothing (13:31, 2026-12-17:
        light/temp/unload/load dry runs passed, ams-get returned data, camera saved a stale frame). Only pure
        observers (the status poller, camera-stop) pass need_printer=False."""
        if printer_name is None:
            printer_name = getattr(self, "printer_name", None)
        else:
            self.printer_name = printer_name
        if printer_model is None:
            printer_model = getattr(self, "printer_model", None)
        else:
            self.printer_model = printer_model
        cat = self._cat()
        cat.require_vision_support()
        tabs.ensure(self, "Device")
        if printer_name:
            self.select_printer(printer_name, expected_model=printer_model)
        if not self.control_header():
            status = self.find(cat.exact_re("Status"), (0, 100, 220, 300))
            evidence.expect(status is not None, "the Device tab's left menu shows Status", expected=cat.text("Status"),
                            observed=status["text"] if status else "not found", im=self.im, box=(0, 100, 220, 300), exit_code=3)
            with bsapp.Foreground(self.pid):
                time.sleep(0.2)
                bsapp.click(status["x"], status["y"])
            time.sleep(1.5)
            self.refresh()
        if self.printer_offline():
            c_live = cloud.read_for_printer(printer_name=printer_name, printer_model=printer_model)
            if need_printer and c_live is not None and c_live["age_s"] < 30 and str(c_live.get("state") or "").upper() != "OFFLINE":
                evidence.step("app showed offline while cloud report is fresh; re-checking once",
                              cloud_age_s=c_live["age_s"])
                time.sleep(3.0)
                self.refresh()
        if self.printer_offline():
            icon = self.connection_icon() or {}
            evidence.expect(not need_printer, "printer must be online",
                            expected="online", observed="offline: 'Failed to connect' banner or connection icon not "
                            "green (green px %s, orange px %s)"
                            % (icon.get("green_px"), icon.get("orange_px")), im=self.im,
                            box=icon.get("box") or (0, 60, 240, 110), exit_code=4)
            return self
        hdr = self.control_header()
        ctl_box = self.control_region()
        evidence.expect(hdr is not None, "Device > Status shows its Control panel header",
                        expected=cat.text("Control"), observed="%s at (%d, %d)" % (hdr["text"], hdr["x"], hdr["y"]) if hdr
                        else "not found", im=self.im, box=ctl_box, exit_code=3,
                        consts={"Device.control_region": ctl_box, "lang": cat.lang})
        return self

    # ------------------------------------------------------------- geometry
    # Anchors, chosen to belong to what they locate (2026-12-17, both themes, ±2 px across captures):
    #   "Control" header left edge   -> the control column; Lamp label = left_edge + LAMP_FROM_CONTROL_LEFT
    #                                   (left-edge anchoring is invariant to header width across languages!)
    #   "Lamp" label itself          -> cross-check when OCR reads it (it often doesn't in light mode)
    #   "Printing Progress" header   -> the job panel
    CONTROL_REGION = (1300, 75, 1500, 120)
    LAMP_FROM_CONTROL_LEFT = (105, 293)
    ANCHOR_AGREE_PX = 12
    # Vortek/Swaptek printers (P3C/H2D/H3C) insert an "Unclamped" toolhead row above the
    # Nozzle/Bed rows, shifting Lamp ~25-45px lower than classic P1S/X1/A1 (+293px).
    LAMP_DY_RANGE = (180, 390)
    LAMP_DX_RANGE = (45, 175)

    @staticmethod
    def _ui_scale(ctl):
        """Estimate screenshot downscale factor (1.0 for native 1:1 Studio windows of ANY size,
        ~0.73 for evidence.shot() captures resized to 1400px wide) from Control header text height."""
        if not ctl or "box" not in ctl:
            return 1.0
        h = max(1.0, float(ctl["box"][3] - ctl["box"][1]))
        # Native Studio Control header is ~13.5-16px tall; 1400px downscaled evidence is ~10px.
        return 1.0 if h >= 12.2 else max(0.60, min(1.0, h / 14.0))

    def control_region(self):
        """Window-width proportional search band for the Device > Status 'Control' panel header."""
        if self.im is None:
            return self.CONTROL_REGION
        return (int(self.im.width * 0.40), 50, int(self.im.width * 0.92), 140)

    def control_header(self):
        cat = self._cat()
        pat = cat.exact_re("Control")
        reg = self.control_region()
        hit = self.find(pat, reg)
        if hit or self.im is None:
            return hit
        # Full-window Vision occasionally drops isolated headers on large frames; cropped fallback recovers cleanly.
        cw = ocr_ui.ocr_crop(self.im, reg, scale=2, languages=cat.vision_languages)
        return ocr_ui.find_word(cw, pat, region=reg)

    def lamp_label(self):
        """The Lamp label's centre: dynamically located by OCR in the Control column across all
        printer layouts (P1S/X1/A1 as well as P3C/H2D/H3C with extra toolhead rows), falling back
        to Control-header offset only when Lamp OCR is unreadable (e.g. faint light-mode captures)."""
        cat = self._cat()
        ctl = self.control_header()
        if not ctl:
            return None
        sc = self._ui_scale(ctl)
        exp_x = ctl["box"][0] + self.LAMP_FROM_CONTROL_LEFT[0] * sc
        exp_y = ctl["y"] + self.LAMP_FROM_CONTROL_LEFT[1] * sc
        search_reg = (
            max(0, ctl["box"][0] + 20 * sc),
            ctl["y"] + self.LAMP_DY_RANGE[0] * sc,
            min(self.im.width, ctl["box"][0] + 200 * sc) if self.im is not None else ctl["box"][0] + 200,
            min(self.im.height, ctl["y"] + self.LAMP_DY_RANGE[1] * sc) if self.im is not None else ctl["y"] + self.LAMP_DY_RANGE[1],
        )
        pat = cat.suffix_re("Lamp")
        seen = self.find(pat, search_reg)
        if not seen and self.im is not None:
            cw = ocr_ui.ocr_crop(self.im, search_reg, scale=2, languages=cat.vision_languages)
            seen = ocr_ui.find_word(cw, pat, region=search_reg)
        if seen:
            dx = seen["x"] - ctl["box"][0]
            dy = seen["y"] - ctl["y"]
            in_bounds = (
                self.LAMP_DX_RANGE[0] * sc <= dx <= self.LAMP_DX_RANGE[1] * sc
                and self.LAMP_DY_RANGE[0] * sc <= dy <= self.LAMP_DY_RANGE[1] * sc
            )
            evidence.expect(in_bounds, "Lamp label sits inside the Control column",
                            expected=(round(exp_x), round(exp_y)), observed=(round(seen["x"]), round(seen["y"])),
                            im=self.im, box=seen["box"], exit_code=3,
                            consts={"Device.LAMP_FROM_CONTROL_LEFT": self.LAMP_FROM_CONTROL_LEFT})
            return seen
        evidence.step("Lamp label not read; placed from the Control header", control=(ctl["box"][0], ctl["y"]))
        return {"x": exp_x, "y": exp_y, "text": "Lamp (from Control)",
                "box": (exp_x - 20, exp_y - 8, exp_x + 20, exp_y + 8)}

    def _discover_temp_rows(self, ctl, ly):
        """Locate Nozzle and Bed temperature row Y centres dynamically inside the Control column.

        P3C/H2D/H3C shift the Nozzle/Bed rows lower than P1S because of the toolhead clamp status
        row above them. Scanning for degree units (°C/°F) or `N / M` temp pairs avoids clicking
        Unclamped/Nozzle by mistake on non-P1S models."""
        if ctl is None or self.im is None:
            return None, None
        sc = self._ui_scale(ctl)
        x0 = max(0, ctl["box"][0] - 10 * sc)
        x1 = min(self.im.width, ctl["box"][0] + 190 * sc)
        y0 = ctl["y"] + 20 * sc
        y1 = ly - 35 * sc
        temp_re = re.compile(r"(?:°\s*[CF]|\b\d{1,3}\s*(?:/\s*(?:\d{1,3}|[-_])|-\s*$))", re.I)
        ys = []
        for t, b in self.words:
            cx, cy = (b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0
            if x0 <= cx <= x1 and y0 <= cy <= y1 and temp_re.search(t):
                ys.append(cy)
        if not ys:
            return None, None
        ys.sort()
        clusters = []
        for cy in ys:
            if not clusters or cy - clusters[-1][-1] > 18 * sc:
                clusters.append([cy])
            else:
                clusters[-1].append(cy)
        centers = [sum(c) / len(c) for c in clusters]
        nozzle_count = int(
            printer_specs.printer_capabilities_for_model(getattr(self, "_printer_model", None)).get("nozzle_count", 1)
            or 1
        )
        if len(centers) >= 3 and nozzle_count >= 2:
            # Dual-nozzle models (H2D/H2C) show top nozzle, second nozzle, then Bed below both.
            return centers[0], centers[2]
        if len(centers) >= 2:
            # Confirm top row sits in upper nozzle band and Bed spacing is realistic before trusting.
            if (ctl["y"] + 20 * sc <= centers[0] <= ly - 95 * sc
                    and 25 * sc <= (centers[1] - centers[0]) <= 95 * sc):
                return centers[0], centers[1]
        return None, None

    def geom(self):
        cat = self._cat()
        ctl = self.control_header()
        lamp = self.lamp_label()
        if not lamp:
            lamp = self.need(cat.exact_re("Control"), self.control_region(), what="the Control panel header")
        prog = self.find(cat.pattern("Printing Progress"))
        if not prog and self.im is not None:
            # Small/low-contrast CJK & localized headers (e.g. zh_CN '打印进度' in light mode) can be
            # missed on a full-window Retina pass; recover with a tight 3x crop of the progress band.
            preg = (
                self.im.width * 0.08,
                self.im.height * 0.62,
                self.im.width * 0.48,
                self.im.height * 0.88,
            )
            p_re = cat.pattern("Printing Progress")
            for t, b in ocr_ui.ocr_crop(self.im, preg, scale=3, languages=cat.vision_languages):
                if re.search(p_re, t, re.I) or re.search(p_re, i18n._strip_accents(t), re.I):
                    prog = {"x": (b[0] + b[2]) / 2.0, "y": (b[1] + b[3]) / 2.0, "text": t, "box": b}
                    break
        if not prog:
            prog = self.need(cat.pattern("Printing Progress"), what="the Printing Progress header")
        lx, ly = lamp["x"], lamp["y"]
        sc = self._ui_scale(ctl)
        bar_y = min(self.im.height - 10, int(prog["y"] + 99 * sc))
        # Theme-independent (light mode broke "max(p) > 150" at 11:41 on 2026-12-17: the whole light panel is
        # bright, so the bar "ended" at the panel edge and pause/stop were looked for in empty space).
        # Clamp x_hi strictly left of the Control/Filament panel border so P3C/Vortek rack icons
        # can NEVER pollute the Printing Progress bar scan.
        panel_left = int(ctl["box"][0] - 35 * sc) if ctl is not None else int(lx - 140 * sc)
        x_lo = int(prog["x"] + 100 * sc)
        x_hi = min(self.im.width - 1, max(x_lo + 40, panel_left))
        reds = [x for x in range(x_lo, x_hi) for y in range(max(0, bar_y - 10), min(self.im.height, bar_y + 6), 2)
                if (lambda q: q[0] > 170 and q[1] < 90 and q[2] < 90)(self.im.getpixel((x, y)))]
        if reds:
            stop_x = (min(reds) + max(reds)) / 2
            bar_end = stop_x - 79 * sc
            evidence.step("progress anchors from the red stop square", stop_x=round(stop_x))
        else:
            # Sample median panel background across the row below the bar so status text like
            # "Downloading...(87%)" at x_lo never corrupts the background luminance baseline.
            bg_y = min(self.im.height - 1, int(bar_y + 25 * sc))
            sample_xs = [x_lo + int((x_hi - x_lo) * f) for f in (0.35, 0.45, 0.55, 0.65, 0.75, 0.85, 0.92)]
            lums = sorted(sum(self.im.getpixel((sx, bg_y))[:3]) / 3.0 for sx in sample_xs if 0 <= sx < self.im.width)
            bg = lums[len(lums) // 2] if lums else sum(self.im.getpixel((x_lo, bg_y))[:3]) / 3.0
            ends = [x for x in range(x_lo, x_hi) if abs(sum(self.im.getpixel((x, bar_y))[:3]) / 3.0 - bg) > 12]
            bar_end = max(ends) if ends else None
            evidence.step("progress bar end by contrast", background=round(bg), bar_end=bar_end)
        if bar_end is None:
            raise bsapp.GuiError("could not find the progress bar", exit_code=3, shot=bsapp.save_shot(self.im, "bar"))
        noz_y, bed_y = self._discover_temp_rows(ctl, ly)
        if noz_y is None or bed_y is None:
            noz_y = ly - 232 * sc
            bed_y = ly - 177 * sc
        g = {
            "lamp": (lx, ly - 17 * sc),
            "nozzle_target": (lx - 33 * sc, noz_y),
            "bed_target": (lx - 33 * sc, bed_y),
            "speed": (lx - 68 * sc, ly - 12 * sc),
            "pause": (bar_end + 44 * sc, prog["y"] + 97 * sc),
            "stop": (bar_end + 79 * sc, prog["y"] + 97 * sc),
            "temps_region": (lx - 110 * sc, min(noz_y, bed_y) - 28 * sc, lx + 60 * sc, max(noz_y, bed_y) + 28 * sc),
            "nozzle_region": (lx - 110 * sc, noz_y - 18 * sc, lx + 60 * sc, noz_y + 18 * sc),
            "bed_region": (lx - 110 * sc, bed_y - 18 * sc, lx + 60 * sc, bed_y + 18 * sc),
            "speed_region": (lx - 110 * sc, ly - 10 * sc, lx - 30 * sc, ly + 12 * sc),
            "progress_region": (prog["x"] - 80 * sc, prog["y"] + 20 * sc,
                                min(panel_left, bar_end + 20 * sc), prog["y"] + 160 * sc),
        }
        return g

    # ------------------------------------------------------------- reading
    def icon_state(self, g=None):
        """'running' (orange pause icon), 'paused' (green play icon) or 'idle' (no icon)."""
        g = g or self.geom()
        x, y = int(g["pause"][0]), int(g["pause"][1])
        px = [self.im.getpixel((i, j)) for i in range(x - 7, x + 7) for j in range(y - 7, y + 7)]
        orange = sum(1 for p in px if p[0] > 200 and 60 < p[1] < 160 and p[2] < 80)
        green = sum(1 for p in px if ocr_ui.is_green_accent(p[:3]))
        if orange > green and orange > 5:
            return "running"
        if green > 5:
            return "paused"
        return "idle"

    def lamp_on(self, g=None):
        g = g or self.geom()
        x, y = int(g["lamp"][0]), int(g["lamp"][1]) - 8
        px = [self.im.getpixel((i, j)) for i in range(x - 8, x + 8) for j in range(y - 8, y + 8)]
        return sum(1 for p in px if ocr_ui.is_green_accent(p[:3])) > 6

    @staticmethod
    def _pair(s):
        m = re.search(r"(-?\d+)\s*/\s*(-?\d+)", s)
        if m:
            return (int(m.group(1)), int(m.group(2)))
        # P3C/H2D/H3C display `25 /_` (OCR'd as `25 - °C` or `25 /_`) when target temp is unset (0°C).
        m2 = re.search(r"(-?\d+)\s*(?:/\s*[-_—]+|[-_—]+(?=\s*(?:°|$)))", s)
        return (int(m2.group(1)), 0) if m2 else (None, None)

    def _read_temp_pair(self, region):
        """Read `current / target` temperature pair, falling back to a 3x crop on low-contrast light-mode misses."""
        cur, tgt = self._pair(self.text(region))
        if cur is None and tgt is None and self.im is not None:
            cw = ocr_ui.ocr_crop(self.im, region, scale=3, languages=("en-US",))
            cur, tgt = self._pair(" ".join(t for t, _ in sorted(cw, key=lambda e: (e[1][1], e[1][0]))))
        return cur, tgt

    def printer_offline(self):
        """True when the app does not have a live printer connection. Two signs, either is enough:
          - the orange "Failed to connect to the printer" banner above the device list;
          - the connection icon right of the printer's name is not green (orange when lost).
        The icon matters because in cloud mode the app flips back to a stale "connected" view of a powered-off
        printer with no banner (13:33 on 2026-12-17: plug off 3.5 min, panel showed 27 C and Finished)."""
        if self.find(self._cat().pattern("Failed to connect to the printer"), (0, 60, 260, 120)) is not None:
            return True
        icon = self.connection_icon()
        return icon is not None and not icon["green"]

    def selected_printer_box(self):
        """Locate the currently selected printer's header OCR hit in the Device tab sidebar, or None."""
        cat = self._cat() if hasattr(self, "_cat") else i18n.studio()
        return _selected_printer_box(self.words, cat=cat)

    def selected_printer_name(self):
        """Read the currently selected printer's name from the Device tab sidebar, or None if unreadable."""
        cat = self._cat() if hasattr(self, "_cat") else i18n.studio()
        hit = _selected_printer_box(self.words, cat=cat)
        return hit["text"] if hit else None

    def _find_printer_in_list(self, expected_name, expected_model=None, anchor_box=None):
        """Search popup windows first (scrolling when overflowing), then the main window's left dropdown
        area, for a printer matching `(expected_name, expected_model)`. Returns `(click_xy, origin_xy)`
        or `(None, None)`."""
        return printer_picker.find_printer_in_list(
            self.all_windows, self.wid, expected_name,
            expected_model=expected_model, anchor_box=anchor_box, cat=self._cat(),
        )

    def select_printer(self, expected_name, expected_model=None, settle_s=8.0):
        """Ensure Bambu Studio's Device tab has `(expected_name, expected_model)` selected.

        If already selected, returns immediately with no clicks. Otherwise clicks the Device sidebar's
        printer selector, chooses the matching printer from the popup/dropdown, waits for the new
        printer selection and online state to settle, and verifies fail-closed.
        """
        if not expected_name:
            return None
        try:
            if self.close_strays():
                self.refresh()
        except Exception:
            pass
        observed = self.selected_printer_name()
        if printer_names_match(expected_name, observed, expected_model=expected_model, strict_custom=True):
            return observed
        box = self.selected_printer_box()
        if not box:
            return self.verify_selected_printer(expected_name, expected_model=expected_model)
        evidence.step("switching Bambu Studio Device tab printer", want=expected_name, observed=observed, box=box["box"])
        switched_click = False
        click_pts = [
            (box["x"], box["y"]),
            (max(16.0, float(box["box"][0]) + 18.0), box["y"]),
        ]
        with bsapp.Foreground(self.pid):
            time.sleep(0.2)
            xy, origin = None, None
            for attempt, (cx, cy) in enumerate(click_pts):
                if attempt > 0 and not bsapp.is_front(self.pid):
                    bsapp.activate(self.pid)
                    time.sleep(0.2)
                bsapp.click(cx, cy)
                # Poll for Bambu Studio's layer-101 printer-list popup (cold Device tab can take 2–3s to paint it).
                had_popup = False
                for _ in range(15):
                    time.sleep(0.2)
                    if any(w["id"] != self.wid and w["w"] >= 120 and w["h"] >= 40 for w in self.all_windows()):
                        had_popup = True
                        time.sleep(0.2)
                        break
                xy, origin = self._find_printer_in_list(
                    expected_name, expected_model=expected_model, anchor_box=box["box"],
                )
                if xy is not None:
                    break
                # If a popup finished painting while OCRing the main window, scan it once before bailing!
                if any(w["id"] != self.wid and w["w"] >= 120 and w["h"] >= 40 for w in self.all_windows()):
                    if not had_popup:
                        xy, origin = self._find_printer_in_list(
                            expected_name, expected_model=expected_model, anchor_box=box["box"],
                        )
                    break
                evidence.step(
                    "printer selector click produced no popup",
                    attempt=attempt,
                    click=(round(cx, 1), round(cy, 1)),
                    front_pid=bsapp.front_pid(),
                    self_pid=self.pid,
                )
            if xy is not None:
                bsapp.click(xy[0], xy[1], origin=origin)
                switched_click = True
            else:
                bsapp.key("escape")
                time.sleep(0.2)
                if self.stuck_popovers():
                    try:
                        self.dismiss_popover()
                    except (bsapp.GuiError, KeyError):
                        pass
        if switched_click:
            end = time.time() + max(1.0, float(settle_s))
            while True:
                time.sleep(1.0)
                self.refresh()
                now_obs = self.selected_printer_name()
                if printer_names_match(expected_name, now_obs, expected_model=expected_model, strict_custom=True) and not self.printer_offline():
                    break
                if time.time() >= end:
                    break
        return self.verify_selected_printer(expected_name, expected_model=expected_model)

    def verify_selected_printer(self, expected_name, expected_model=None):
        """Fail closed if `expected_name` is given and Bambu Studio's selected printer is unreadable or mismatches."""
        if not expected_name:
            return None
        try:
            if self.close_strays():
                self.refresh()
        except Exception:
            pass
        observed = self.selected_printer_name()
        if not printer_names_match(expected_name, observed, expected_model=expected_model, strict_custom=True):
            raise bsapp.GuiError(
                "selected printer mismatch: expected %r but Bambu Studio has %r selected"
                % (expected_name, observed),
                exit_code=4,
            )
        return observed

    def connection_icon(self):
        """{"green": bool, "orange": bool, "box"} for the icon right of the printer name in the device list,
        or None when the name isn't visible. Anchored to `selected_printer_box()` so custom-named printers
        (e.g. 'Workshop P1S', '客厅P1S') run the offline-icon check identically to default Bambu Lab names."""
        name = self.selected_printer_box()
        if not name or self.im is None:
            return None
        x0, y0, x1, y1 = [int(v) for v in name["box"]]
        y = (y0 + y1) // 2
        # The Wi-Fi status icon is right-aligned in the Device sidebar (~x=195..225 at 1x) regardless of
        # printer name length, so short names like "P3C" or "A1" end far left of the icon. Extend bx1 across
        # the sidebar up to just left of the Camera panel header (or 235px fallback) so short names still hit it.
        sidebar_right = 235
        cat = self._cat() if hasattr(self, "_cat") else i18n.studio()
        cam = self.find(cat.exact_re("Camera"), (140, max(0, y - 40), min(self.im.width, 400), min(self.im.height, y + 40)))
        if cam and cam["box"][0] > x1 + 20:
            sidebar_right = int(cam["box"][0]) - 8
        bx0 = max(0, min(self.im.width, x1 + 5))
        bx1 = max(bx0, min(self.im.width, max(x1 + 45, sidebar_right)))
        by0 = max(0, min(self.im.height, y - 8))
        by1 = max(by0, min(self.im.height, y + 8))
        box = (bx0, by0, bx1, by1)
        px = [self.im.getpixel((x, yy))[:3] for x in range(box[0], box[2]) for yy in range(box[1], box[3])]
        g = sum(1 for p in px if ocr_ui.is_green_accent(p))
        o = sum(1 for p in px if p[0] > 180 and p[0] > p[1] + 50 and p[2] < 120)
        # 1-bar weak Wi-Fi lights only the tiny base dot of the icon (~2-4 green px at 1x) while upper arcs
        # stay gray; offline icons are either orange/red (>=5 orange px) or all-gray (0 green px). Requiring
        # `not is_orange` instead of `o == 0` stays tolerant of a stray warm anti-aliasing pixel next to a
        # green icon while failing closed on any genuine orange warning icon even with green fringe pixels.
        is_orange = o >= 5
        is_green = g >= 2 and not is_orange
        return {"green": is_green, "orange": is_orange, "box": box, "green_px": g, "orange_px": o}

    def read(self):
        """Full readable state of the Device tab."""
        if self.printer_offline():
            return {"state": "OFFLINE", "connected": False, "subtask_name": "", "layer_num": 0, "total_layers": 0,
                    "progress": 0, "remaining_time": 0, "finish_time": None,
                    "temperatures": {"nozzle": None, "nozzle_target": None, "bed": None, "bed_target": None},
                    "speed_pct": None, "chamber_light": None, "ams": None,
                    "note": "the app shows 'Failed to connect to the printer'"}
        cat = self._cat()
        g = self.geom()
        noz, noz_t = self._read_temp_pair(g["nozzle_region"])
        bed, bed_t = self._read_temp_pair(g["bed_region"])
        prog = self.text(g["progress_region"])
        layer_lbl = cat.pattern("Layer")
        layer = re.search(r"(?:%s)\s*[:：]?\s*(\d+)\s*/\s*(\d+)" % layer_lbl, prog, re.I)
        pct = re.search(r"(\d+)\s*%", prog)
        remain = re.search(r"-\s*(?:(\d+)\s*h)?\s*(\d+)\s*min", prog)
        fin_lbl = cat.pattern("Estimated finish time: ", "Estimated finish time")
        finish = re.search(r"(?:%s)\s*[:：]?\s*([\d:]+)" % fin_lbl, prog, re.I)
        sp = re.search(r"(\d+)\s*%", self.text(g["speed_region"]))
        x0, y0, x1, y1 = g["progress_region"]
        job_skip = re.compile(
            r"(?:%s)\s*[:：]?\s*(?:\d+\s*/|N/A)|^(?:%s)\s*[:：]?$|%%|\d+\s*min\b|(?:%s)|\d+\.\d+\s*g$|^\d+$|N/A|^(?:%s)$|^(?:%s)|^(?:%s)" % (
                layer_lbl,
                layer_lbl,
                cat.pattern("Estimated finish time: ", "Estimated finish time", "Estimated"),
                cat.pattern("Printing"),
                cat.pattern("Paused", "Pause"),
                cat.pattern("Preparing", "Prepare", "Prepar"),
            ),
            re.I,
        )
        job = ""
        job_box = None
        for t, b in sorted(self.words, key=lambda e: (e[1][1], e[1][0])):
            cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
            if x0 <= cx <= x1 and y0 <= cy <= y1 and not (
                job_skip.search(t) or job_skip.search(i18n._strip_accents(t))
            ):
                job = t
                job_box = b
                break
        icon = self.icon_state(g)
        state = {"running": "RUNNING", "paused": "PAUSE"}.get(icon, "IDLE")
        if icon == "running" and not layer:
            state = "PREPARE"
        # During job download / initial prep (e.g. "Downloading...(87%)" on P3C/H2D/P1S),
        # Bambu Studio renders the job name and progress text while pause/stop buttons are still
        # grayed out (icon == "idle"). Match preparing/downloading keywords ONLY against status lines
        # inside progress_region (excluding the matched job title line) and never on finished N/N layers.
        prep_re = i18n.preparing_status_re(cat=cat)
        status_txt = " ".join(
            t for t, b in sorted(self.words, key=lambda e: (e[1][1], e[1][0]))
            if x0 <= (b[0] + b[2]) / 2 <= x1
            and y0 <= (b[1] + b[3]) / 2 <= y1
            and b != job_box
            and t != job
        )
        is_finished_layers = bool(layer and int(layer.group(1)) == int(layer.group(2)) > 0)
        is_downloading = bool(
            icon == "idle"
            and job
            and not is_finished_layers
            and (prep_re.search(status_txt) or prep_re.search(i18n._strip_accents(status_txt)))
        )
        if is_downloading:
            state = "PREPARE"
        # The app has no "finished" display: at the end the pause/stop icons vanish, as when idle, but the layer
        # count stays at N/N (seen 11:55 on 2026-12-17, 28/28). A stopped print shows N/A instead (00:35).
        if icon == "idle" and not is_downloading and is_finished_layers:
            state = "FINISH"
        active_job = (icon != "idle") or is_downloading
        return {
            "source": "official-app-screen", "state": state,
            "subtask_name": job if active_job else "",
            "layer_num": int(layer.group(1)) if layer else 0,
            "total_layers": int(layer.group(2)) if layer else 0,
            "progress": int(pct.group(1)) if pct and active_job else 0,
            "remaining_time": (int(remain.group(1) or 0) * 60 + int(remain.group(2))) if remain and active_job else 0,
            "finish_time": finish.group(1) if finish and active_job else None,
            "temperatures": {"nozzle": noz, "nozzle_target": noz_t, "bed": bed, "bed_target": bed_t},
            "speed_pct": int(sp.group(1)) if sp else None,
            "chamber_light": self.lamp_on(g),
            "ams": self.read_ams(),
        }

    _AMS_BADGE_RE = re.compile(r"^(HT[\s-]?[1-8]|R[1-9]|A[1-9]|[B-D][1-4])$")

    def _discover_ams_badges(self, ar):
        """Discover visible AMS slot badges dynamically above Auto-refill (supports A1..D4, A1..A9, HT1..HT8)."""
        region = (ar["x"] - 80, max(0, ar["y"] - 260), min(self.im.width, ar["x"] + 560), ar["y"] - 50)
        found = {}
        for t, b in self.words:
            cx, cy = (b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0
            if not (region[0] <= cx <= region[2] and region[1] <= cy <= region[3]):
                continue
            tok = re.sub(r"[\s-]+", "", t.strip().upper())
            if self._AMS_BADGE_RE.fullmatch(tok) and tok not in found:
                found[tok] = (cx, cy)
        # Sort by row (rounded ~40px bands) then x so multi-row 7/9-slot racks keep natural order
        ordered = sorted(found.items(), key=lambda kv: (round(kv[1][1] / 40.0), kv[1][0]))
        return ordered

    def _read_vortek_ams(self, cat):
        """Read P3C/H3C Vortek Filament-tab rack slots (circled bare digits `1..9`, no Auto-refill row)."""
        if self.im is None:
            return {"humidity_pct": None, "slots": []}
        ctl = self.control_header()
        lamp = self.lamp_label()
        if not ctl or not lamp:
            return {"humidity_pct": None, "slots": []}
        sc = self._ui_scale(ctl)
        scale_x = sc
        scale_y = sc
        tab_reg = (
            max(0, ctl["box"][0] - 10 * scale_x),
            lamp["y"] + 10 * scale_y,
            min(self.im.width, ctl["box"][0] + 220 * scale_x),
            min(self.im.height, lamp["y"] + 110 * scale_y),
        )
        fil_tab = self.find(cat.exact_re("Filament"), tab_reg)
        if not fil_tab:
            cw = ocr_ui.ocr_crop(self.im, tab_reg, scale=2, languages=cat.vision_languages)
            fil_tab = ocr_ui.find_word(cw, cat.exact_re("Filament"), region=tab_reg)
        if not fil_tab:
            return {"humidity_pct": None, "slots": []}

        rack_y0 = fil_tab["y"] + 18 * scale_y
        # Stop above the bottom nozzle-size/cutter row (~82% down the window).
        rack_y1 = min(self.im.height - 10, max(rack_y0 + 100 * scale_y, self.im.height * 0.84))
        rack_reg = (max(0, ctl["box"][0] - 15 * scale_x), rack_y0, self.im.width - 8, rack_y1)
        rack_words = ocr_ui.ocr_crop(self.im, rack_reg, scale=2, languages=cat.vision_languages)
        all_rack = list(rack_words)
        for t, b in self.words:
            cx, cy = (b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0
            if rack_reg[0] <= cx <= rack_reg[2] and rack_reg[1] <= cy <= rack_reg[3]:
                all_rack.append((t, b))

        badges = {}
        for t, b in all_rack:
            if "%" in t or "°" in t:
                continue
            tok = re.sub(r"[^A-Za-z0-9]", "", t.strip().upper())
            m = re.fullmatch(r"R?([1-9])", tok)
            if not m:
                continue
            cx, cy = (b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0
            # Skip digits in the upper-right humidity/temp readout strip without clipping R7 on 1400px captures
            if cx >= self.im.width * 0.88 and cy < rack_y0 + 180 * scale_y:
                continue
            num = int(m.group(1))
            lbl = "R%d" % num
            if lbl not in badges:
                badges[lbl] = (cx, cy)

        # Always run bottom hotend-column discovery so partial OCR'd badge subsets (e.g. 1..4 of 7)
        # still keep the complete slot roster while merging any explicitly OCR'd badge coordinates.
        hotend_xs = []
        for t, b in self.words:
            cx, cy = (b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0
            if cx >= rack_reg[0] and rack_y1 <= cy <= self.im.height - 20:
                hotend_xs.append(cx)
        hotend_xs.sort()
        col_clusters = []
        for cx in hotend_xs:
            if not col_clusters or cx - col_clusters[-1][-1] > 28 * scale_x:
                col_clusters.append([cx])
            else:
                col_clusters[-1].append(cx)
        col_xs = [sum(c) / len(c) for c in col_clusters]
        # Discover staggered top-row (even slots) and bottom-row (odd slots) material label Y centers
        mat_ys = []
        for t, b in all_rack:
            cx, cy = (b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0
            if cx < self.im.width * 0.90 and not re.search(r"%|°", t):
                mat_ys.append(cy)
        mat_ys.sort()
        y_clusters = []
        for cy in mat_ys:
            if not y_clusters or cy - y_clusters[-1][-1] > 40 * scale_y:
                y_clusters.append([cy])
            else:
                y_clusters[-1].append(cy)
        row_ys = [sum(c) / len(c) for c in y_clusters]
        if len(row_ys) >= 2:
            top_lbl_y, bot_lbl_y = row_ys[0], row_ys[-1]
        else:
            top_lbl_y = fil_tab["y"] + 128 * scale_y
            bot_lbl_y = fil_tab["y"] + 266 * scale_y
        # Infer any missing middle columns if OCR dropped one hotend label (e.g. uniform step)
        if len(col_xs) >= 3:
            diffs = sorted(col_xs[i + 1] - col_xs[i] for i in range(len(col_xs) - 1))
            step = diffs[len(diffs) // 2]
            if step >= 35 * scale_x:
                filled = [col_xs[0]]
                for cx in col_xs[1:]:
                    while cx - filled[-1] > step * 1.55:
                        filled.append(filled[-1] + step)
                    filled.append(cx)
                col_xs = filled

        # Merge full hotend column roster with any OCR'd circled badge coordinates
        merged_targets = {}  # slot_num -> (slot_lbl, spool_cx, spool_cy, label_cy)
        for idx, cx in enumerate(col_xs[:9]):
            slot_num = idx + 1
            lbl_y = bot_lbl_y if (slot_num % 2 == 1) else top_lbl_y
            sy = max(rack_y0 + 12, lbl_y - 44 * scale_y)
            merged_targets[slot_num] = ("R%d" % slot_num, cx, sy, lbl_y)
        for lbl, (bx, by) in badges.items():
            slot_num = int(lbl[1:])
            sx = min(self.im.width - 15, bx + 26 * scale_x)
            sy = min(self.im.height - 15, by + 32 * scale_y)
            merged_targets[slot_num] = (lbl, sx, sy, sy + 35 * scale_y)
        slot_targets = [merged_targets[k] for k in sorted(merged_targets)]

        slots = []
        for idx, (lbl, sx, sy, lbl_y) in enumerate(slot_targets):
            lbl_reg = (
                max(0, sx - 42 * scale_x),
                max(0, lbl_y - 16 * scale_y),
                min(self.im.width, sx + 42 * scale_x),
                min(self.im.height, lbl_y + 18 * scale_y),
            )
            body_parts = [
                t.strip() for t, b in sorted(all_rack, key=lambda e: (e[1][1], e[1][0]))
                if lbl_reg[0] <= (b[0] + b[2]) / 2.0 <= lbl_reg[2]
                and lbl_reg[1] <= (b[1] + b[3]) / 2.0 <= lbl_reg[3]
                and not re.fullmatch(r"R?[1-9]", re.sub(r"[^A-Za-z0-9]", "", t.strip().upper()))
                and not re.search(r"%|°", t)
            ]
            label = body_parts[0] if body_parts else ""
            sx_i = max(10, min(self.im.width - 11, int(sx)))
            sy_i = max(10, min(self.im.height - 11, int(sy)))
            # Sample the filament ring slightly right of the center hole for accurate spool color.
            ring_x = min(self.im.width - 1, int(sx + 16 * scale_x))
            col = self.im.getpixel((ring_x, sy_i))
            is_empty = (label.strip() in ("", "?")) or bool(re.fullmatch(cat.exact_re("Empty"), label.strip(), re.I))
            edge = [
                self.im.getpixel((max(0, sx_i - int(26 * scale_x)), y))[:3]
                for y in range(max(0, sy_i - int(24 * scale_y)), min(self.im.height, sy_i + int(24 * scale_y)), 2)
            ]
            active = sum(1 for p in edge if ocr_ui.is_green_accent(p)) >= 6
            slots.append({
                "id": idx, "slot": lbl, "label": label, "exists": not is_empty,
                "colour": "%02X%02X%02X" % col[:3], "xy": (sx, sy), "active": active,
            })

        hum_txt = " ".join(
            t for t, b in all_rack
            if (b[0] + b[2]) / 2.0 >= self.im.width * 0.88
            and rack_y0 <= (b[1] + b[3]) / 2.0 <= rack_y0 + 180 * scale_y
        )
        hum = re.search(r"(\d+)\s*%", hum_txt)
        return {"humidity_pct": int(hum.group(1)) if hum else None, "slots": slots}

    def read_ams(self):
        cat = self._cat()
        slots = []
        ar = self.find(cat.pattern("Auto-refill"))
        if not ar:
            return self._read_vortek_ams(cat)
        discovered = self._discover_ams_badges(ar)
        discovered_map = dict(discovered)
        # Keep deterministic 4-slot fallback for classic P1S/X1/A1 captures where one badge OCR is missed,
        # while seamlessly supporting 5-9 slot racks (P3C/H3C), multi-AMS (B1..D4), and AMS-HT (HT1..HT8).
        use_dynamic = any(lbl not in ("A1", "A2", "A3", "A4") for lbl, _ in discovered)
        if use_dynamic:
            targets = [(i, lbl, (bx, by + 62)) for i, (lbl, (bx, by)) in enumerate(discovered)]
        else:
            targets = []
            for i, dx in enumerate(self.SLOT_DX):
                lbl = "A%d" % (i + 1)
                if lbl in discovered_map:
                    bx, by = discovered_map[lbl]
                    targets.append((i, lbl, (bx, by + 62)))
                else:
                    targets.append((i, lbl, (ar["x"] + dx, ar["y"] - 99)))

        for i, slot_lbl, (sx, sy) in targets:
            sx_i = max(30, min(self.im.width - 31, int(sx)))
            sy_i = max(30, min(self.im.height - 31, int(sy)))
            body = self.text((sx - 28, sy - 15, sx + 28, sy + 15))
            if not body:
                # white text on a light/saturated spool (teal A3, 2026-12-17) is missed by the full-window pass;
                # single-pass cropped OCR at 3x reads it cleanly without double-upscaling
                cw = ocr_ui.ocr_crop(self.im, (sx_i - 30, sy_i - 20, sx_i + 30, sy_i + 20),
                                     scale=3, languages=("en-US",))
                body = " ".join(t for t, _ in sorted(cw, key=lambda e: (e[1][1], e[1][0])))
            label = body.split(" ")[0] if body else ""
            col = self.im.getpixel((sx_i, sy_i - 22))     # spool colour above the label
            # Non-OCR existence signal: loaded spools draw a bottom edit-pencil or RFID icon inside
            # the lower strip (sy+12..sy+24) contrasting against the spool fill, whereas empty slots
            # have 0 contrasting icon pixels. Keeps `exists` accurate even when a mid-tone filament
            # colour obscures the material label from Vision OCR.
            top_px = [self.im.getpixel((sx_i + ox, sy_i - 22))[:3] for ox in range(-18, 19, 3)]
            avg_top = tuple(sum(p[c] for p in top_px) / len(top_px) for c in range(3))
            icon_px = sum(
                1
                for ox in range(-10, 11, 2)
                for oy in range(12, 24, 2)
                if max(abs(self.im.getpixel((sx_i + ox, sy_i + oy))[c] - avg_top[c]) for c in range(3)) > 25
            )
            # the feeding slot has a green outline: ~30 green px on its left edge (x = centre-27), others 0
            edge = [self.im.getpixel((sx_i - 27, y))[:3] for y in range(sy_i - 30, sy_i + 30, 2)]
            active = sum(1 for p in edge if ocr_ui.is_green_accent(p)) >= 10
            is_empty_ocr = bool(re.fullmatch(cat.exact_re("Empty"), label.strip(), re.I))
            exists = (not is_empty_ocr) and (label not in ("", "?") or icon_px >= 6)
            slots.append({"id": i, "slot": slot_lbl, "label": label, "exists": exists,
                          "colour": "%02X%02X%02X" % col[:3], "xy": (sx, sy), "active": active})
        hum = re.search(r"(\d+)\s*%", self.text((ar["x"] + 20, ar["y"] - 205, ar["x"] + 150, ar["y"] - 170)))
        return {"humidity_pct": int(hum.group(1)) if hum else None, "slots": slots}

    SLOT_DX = (-4, 58, 122, 185)

    # ------------------------------------------------------------- actions
    def _click(self, xy, settle=0.4):
        with bsapp.Foreground(self.pid):
            time.sleep(0.3)
            bsapp.click(xy[0], xy[1])
            time.sleep(settle)

    def _wait_both(self, screen_pred, cloud_pred, timeout, every=1.5, use_cloud=None):
        """Wait for verification: when a cloud report is live, cloud_pred(c) is authoritative (and we refresh
        the screen once it confirms to record a soft diagnostic check); without a cloud feed, screen_pred() is
        authoritative. Returns (screen_ok, cloud_ok, last_cloud)."""
        if use_cloud is None:
            use_cloud = self._cloud_read() is not None
        end = time.time() + timeout
        s_ok, c_ok, c_last = False, not use_cloud, self._cloud_read()
        last_req = 0.0
        while time.time() < end:
            if use_cloud and not c_ok and time.time() - last_req >= 4.0:
                cloud.request_refresh()
                last_req = time.time()
            time.sleep(every)
            c_last = self._cloud_read()
            c_ok = (c_last is not None and bool(cloud_pred(c_last))) if use_cloud else True
            if use_cloud and c_ok:
                self.refresh()
                try:
                    s_ok = bool(screen_pred())
                except bsapp.GuiError:
                    s_ok = False
                return s_ok, True, c_last
            if not use_cloud:
                self.refresh()
                try:
                    s_ok = bool(screen_pred())
                except bsapp.GuiError:
                    s_ok = False
                if s_ok:
                    return True, True, c_last
        self.refresh()
        try:
            s_ok = bool(screen_pred())
        except bsapp.GuiError:
            s_ok = False
        return s_ok, c_ok, c_last

    def _expect_cloud(self, use_cloud, c_ok, assumption, expected, observed):
        if not use_cloud:
            evidence.step("cloud report unavailable; verified on screen only", check=assumption)
            return
        evidence.expect(c_ok, assumption, expected=expected, observed=observed, exit_code=6)

    def _in_start_sequence(self, c=None):
        """True while a print is in its start sequence (layer 0), when P1S ignores pause and speed."""
        if c is not None:
            return cloud.in_start_sequence(c)
        r = self.read()
        return r.get("state") in ("PREPARE", "RUNNING") and (r.get("layer_num") or 0) == 0

    @staticmethod
    def _around(pt, r=40):
        return (pt[0] - r, pt[1] - r, pt[0] + r, pt[1] + r)

    def _claim_state(self, text, box=None, **readback):
        """Success statement for the evidence bundle, with the screen region the reading came from."""
        if box is not None:
            evidence.shot("read back: " + text, self.im, boxes=[box])
        evidence.claim(text, **readback)

    def set_light(self, on, dry_run=False):
        self.show_device_tab()
        g = self.geom()
        c = self._cloud_read()
        use_cloud = c is not None
        lamp_box = self._around(g["lamp"])
        already = (c["chamber_light"] is on) if (use_cloud and c["chamber_light"] is not None) else (self.lamp_on(g) == on)
        if already:
            self._claim_state("lamp was already %s" % ("on" if on else "off"), lamp_box, light=on,
                              cloud_verified=use_cloud)
            return {"changed": False, "light": on, "cloud_verified": use_cloud}
        if dry_run:
            evidence.shot("would click lamp", self.im, boxes=[lamp_box], points=[g["lamp"]])
            return {"dry_run": True, "light_now": not on, "would_click": g["lamp"]}
        self._click(g["lamp"])
        evidence.step("clicked lamp", at=g["lamp"])
        s_ok, c_ok, c_after = self._wait_both(lambda: self.lamp_on() == on, lambda r: r["chamber_light"] is on,
                                              15, use_cloud=use_cloud)
        evidence.expect(s_ok, "lamp icon shows the new state within 15 s", expected="on" if on else "off",
                        observed="on" if self.lamp_on() else "off", im=self.im, box=lamp_box, click=g["lamp"],
                        consts={"lamp_point": g["lamp"]}, soft=use_cloud)
        self._expect_cloud(use_cloud, c_ok, "cloud report confirms chamber light is %s within 15 s"
                           % ("on" if on else "off"), expected=on,
                           observed=c_after.get("chamber_light") if c_after else None)
        self._claim_state("lamp is %s" % ("on" if on else "off"), lamp_box, light=on, cloud_verified=use_cloud)
        return {"changed": True, "light": on, "cloud_verified": use_cloud}

    TEMP_BOUNDS = {"bed": (0, 120), "nozzle": (0, 350), "chamber": (0, 65)}

    def set_temp(self, which, target, dry_run=False):
        if which not in self.TEMP_BOUNDS:
            raise bsapp.GuiError("heater must be one of %s, got %r" % (", ".join(self.TEMP_BOUNDS), which), exit_code=64)
        if isinstance(target, bool):
            raise bsapp.GuiError("temperature target must be an integer", exit_code=64)
        try:
            target = int(target)
        except (TypeError, ValueError):
            raise bsapp.GuiError("temperature target must be an integer", exit_code=64)
        lo, hi = self.TEMP_BOUNDS[which]
        if not (lo <= target <= hi):
            raise bsapp.GuiError(
                "%s temperature %d °C is outside safe range %d..%d °C" % (which, target, lo, hi),
                exit_code=64,
            )
        self.show_device_tab()
        g = self.geom()
        c = self._cloud_read()
        use_cloud = c is not None
        key = "%s_target" % which
        region = "%s_region" % which
        if key not in g or region not in g:
            raise bsapp.GuiError("%s temperature control is not available on this printer" % (which,), exit_code=64)
        if dry_run:
            return {"dry_run": True, "which": which, "now": self._pair(self.text(g[region])),
                    "would_type": target, "field": g[key]}
        with bsapp.Foreground(self.pid):
            time.sleep(0.3)
            bsapp.replace_field(g[key][0], g[key][1], str(target))
        evidence.step("typed target", which=which, target=target, field=g[key])
        s_ok, c_ok, c_after = self._wait_both(lambda: self._pair(self.text(self.geom()[region]))[1] == target,
                                              lambda r: r[key] == target, 20, use_cloud=use_cloud)
        g = self.geom()
        evidence.expect(s_ok, "%s readout shows target %d within 20 s" % (which, target), expected=target,
                        observed=self.text(g[region]), im=self.im, box=g[region], click=g[key],
                        consts={"field": g[key], "region": g[region]}, soft=use_cloud)
        self._expect_cloud(use_cloud, c_ok, "cloud report confirms %s target is %d within 20 s" % (which, target),
                           expected=target, observed=c_after.get(key) if c_after else None)
        self._claim_state("%s target is %d °C" % (which, target), g[region], which=which, target=target,
                          readout=self.text(g[region]), cloud_verified=use_cloud)
        return {"which": which, "target": target, "cloud_verified": use_cloud}

    SPEEDS = {"silent": (45, 50), "standard": (135, 100), "sport": (225, 124), "ludicrous": (315, 166)}
    SPEED_LEVELS = {"silent": 1, "standard": 2, "sport": 3, "ludicrous": 4}

    def set_speed(self, level, dry_run=False):
        level = level.lower()
        if level not in self.SPEEDS:
            raise bsapp.GuiError("speed must be one of %s" % ", ".join(self.SPEEDS), exit_code=64)
        self.show_device_tab()
        g = self.geom()
        c = self._cloud_read()
        use_cloud = c is not None
        if self._in_start_sequence(c):
            raise bsapp.GuiError("not yet, start sequence (layer 0; speed changes work from layer 1)", exit_code=4)
        if (use_cloud and c["state"] in cloud.IDLE_STATES) or (not use_cloud and self.icon_state(g) == "idle"):
            raise bsapp.GuiError("speed only applies during a print (printer is idle)", exit_code=4)
        px, pct = self.SPEEDS[level]
        lvl = self.SPEED_LEVELS[level]
        if dry_run:
            return {"dry_run": True, "speed_now": self.text(g["speed_region"]), "would_pick": level, "pct": pct}
        with bsapp.Foreground(self.pid):
            time.sleep(0.3)
            bsapp.click(*g["speed"])
            pop = self.popup()
            if not pop:
                raise bsapp.GuiError("speed slider did not open", exit_code=3)
            sp_lbl = self._cat().pattern(level.capitalize())
            sp_xy = self._find_in_window(pop, r"(^|\b)(%s|%d%%)(\b|$)" % (sp_lbl, pct), (px, 40),
                                         what="speed %s" % level, allow_fallback=True)
            bsapp.click(*sp_xy, origin=(pop["x"], pop["y"]))
            time.sleep(0.4)
            if self.stuck_popovers():          # close it before focus leaves, or it becomes a zombie
                self.dismiss_popover()
        evidence.step("picked speed", level=level, popup_x=px)
        s_ok, c_ok, c_after = self._wait_both(
            lambda: str(pct) in self.text(self.geom()["speed_region"]),
            lambda r: r["speed_level"] == lvl and r["speed_pct"] == pct,
            25, use_cloud=use_cloud,
        )
        g = self.geom()
        evidence.expect(s_ok, "speed readout shows %d%% within 25 s" % pct, expected="%d%%" % pct,
                        observed=self.text(g["speed_region"]), im=self.im, box=g["speed_region"],
                        consts={"popup_offsets": self.SPEEDS}, soft=use_cloud)
        self._expect_cloud(
            use_cloud, c_ok, "cloud report confirms speed %s (level %d, %d%%) within 25 s" % (level, lvl, pct),
            expected={"speed_level": lvl, "speed_pct": pct},
            observed={"speed_level": c_after.get("speed_level"), "speed_pct": c_after.get("speed_pct")} if c_after
            else None,
        )
        self._claim_state("print speed is %s (%d%%)" % (level, pct), g["speed_region"], speed=level, pct=pct,
                          cloud_verified=use_cloud)
        return {"speed": level, "pct": pct, "cloud_verified": use_cloud}

    def pause(self, dry_run=False):
        return self._toggle("running", "paused", dry_run)

    def resume(self, dry_run=False):
        return self._toggle("paused", "running", dry_run)

    def _toggle(self, want_before, want_after, dry_run=False):
        self.show_device_tab()
        g = self.geom()
        c = self._cloud_read()
        use_cloud = c is not None
        want_cloud = "PAUSE" if want_after == "paused" else "RUNNING"
        want_before_cloud = "RUNNING" if want_before == "running" else "PAUSE"
        st = self.icon_state(g)
        if (use_cloud and c["state"] == want_cloud) or (not use_cloud and st == want_after):
            self._claim_state("print was already %s" % want_after, self._around(g["pause"], 30), state=want_after,
                              cloud_verified=use_cloud)
            return {"changed": False, "state": want_after, "cloud_verified": use_cloud}
        if want_after == "paused" and self._in_start_sequence(c):
            raise bsapp.GuiError("not yet, start sequence (layer 0; pause works from layer 1; use stop to cancel)",
                                 exit_code=4)
        if (use_cloud and c["state"] != want_before_cloud) or (not use_cloud and st != want_before):
            cur = c["state"] if use_cloud else st
            raise bsapp.GuiError("cannot %s: print is %s" % ("pause" if want_after == "paused" else "resume", cur),
                                 exit_code=4)
        if dry_run:
            return {"dry_run": True, "state": st, "would_click": g["pause"]}
        self._click(g["pause"])
        evidence.step("clicked pause/resume", at=g["pause"], before=st)
        s_ok, c_ok, c_after = self._wait_both(lambda: self.icon_state() == want_after,
                                              lambda r: r["state"] == want_cloud, 30, use_cloud=use_cloud)
        evidence.expect(s_ok, "pause/resume icon shows %s within 30 s (orange bars = running, green triangle = "
                        "paused)" % want_after, expected=want_after, observed=self.icon_state(),
                        im=self.im, box=self._around(g["pause"], 30), click=g["pause"], soft=use_cloud)
        self._expect_cloud(use_cloud, c_ok, "cloud report confirms gcode_state is %s within 30 s" % want_cloud,
                           expected=want_cloud, observed=c_after.get("state") if c_after else None)
        self._claim_state("print is %s" % want_after, self._around(g["pause"], 30), state=want_after,
                          cloud_verified=use_cloud)
        return {"changed": True, "state": want_after, "cloud_verified": use_cloud}

    def stop(self, dry_run=False):
        self.show_device_tab()
        g = self.geom()
        c = self._cloud_read()
        use_cloud = c is not None
        st = self.icon_state(g)
        if (use_cloud and c["state"] in cloud.IDLE_STATES) or (not use_cloud and st == "idle"):
            self._claim_state("no print was running", self._around(g["pause"], 30), state="idle",
                              cloud_verified=use_cloud)
            return {"changed": False, "state": "idle", "cloud_verified": use_cloud}
        if dry_run:
            return {"dry_run": True, "state": st, "would_click": g["stop"], "then": "Cancel print > Yes"}
        cat = self._cat()
        stop_titles = cat.dialog_titles("Cancel print")
        with bsapp.Foreground(self.pid):
            time.sleep(0.3)
            bsapp.click(*g["stop"])
            d = self.dialog(stop_titles[0] if len(stop_titles) == 1 else stop_titles)
            if not d:
                raise bsapp.GuiError("stop confirmation did not appear", exit_code=3)
            yes_xy = self._find_in_window(d, cat.exact_re("Yes"), (d["w"] - 92, d["h"] - 32),
                                          what="Cancel print Yes", allow_fallback=False)
            bsapp.click(*yes_xy, origin=(d["x"], d["y"]))
            time.sleep(0.5)
        evidence.step("clicked stop, confirmed Cancel print")
        s_ok, c_ok, c_after = self._wait_both(lambda: self.icon_state() == "idle",
                                              lambda r: r["state"] in cloud.IDLE_STATES, 40, use_cloud=use_cloud)
        evidence.expect(s_ok, "no pause/resume icon within 40 s (job gone)", expected="idle",
                        observed=self.icon_state(), im=self.im, box=self._around(g["pause"], 30), soft=use_cloud)
        self._expect_cloud(use_cloud, c_ok, "cloud report confirms print stopped within 40 s",
                           expected=list(cloud.IDLE_STATES), observed=c_after.get("state") if c_after else None)
        self._claim_state("print stopped; no job shown", self._around(g["pause"], 30), state="idle",
                          cloud_verified=use_cloud)
        return {"changed": True, "state": "idle", "cloud_verified": use_cloud}

    # ------------------------------------------------------------- filament
    # Verified 2026-12-17: selecting a slot enables Unload (filament in the hotend) or Load (hotend empty).
    # A press heats the nozzle (target 250), moves filament, then the target returns to 0. OCR can read the
    # "Load" label only while that button is enabled, so "Load readable" == "hotend empty".
    def _select_slot(self, slot):
        ams = self.read_ams()
        if not ams["slots"]:
            raise bsapp.GuiError("AMS slots not visible", exit_code=3, shot=bsapp.save_shot(self.im, "ams"))
        s, _idx, _lbl = self._resolve_slot_entry(slot, slots=ams["slots"])
        with bsapp.Foreground(self.pid):
            time.sleep(0.3)
            bsapp.click(s["xy"][0], s["xy"][1] - 20)
            time.sleep(1.0)
        self.refresh()
        return s

    def _filament_cycle(self, button, done, timeout, cloud_done=None, cloud_desc=None):
        use_cloud = self._cloud_read() is not None
        b = self.need(self._cat().exact_re(button), what="the %s button" % button)
        with bsapp.Foreground(self.pid):
            time.sleep(0.3)
            bsapp.click(b["x"], b["y"])
            time.sleep(1.0)
        evidence.step("clicked %s" % button, at=(b["x"], b["y"]))
        s_ok, c_ok, c_after = self._wait_both(
            lambda: (self._pair(self.text(self.geom()["nozzle_region"]))[1] or 0) > 0,
            lambda r: (r["nozzle_target"] or 0) > 0, 30, use_cloud=use_cloud,
        )
        nz = self.geom()["nozzle_region"]
        evidence.expect(s_ok, "%s started: nozzle target rose above 0 within 30 s" % button, expected="> 0",
                        observed=self.text(nz), im=self.im, box=nz, click=(b["x"], b["y"]), soft=use_cloud)
        self._expect_cloud(use_cloud, c_ok, "cloud report confirms %s started (nozzle target > 0) within 30 s" % button,
                           expected="> 0", observed=c_after.get("nozzle_target") if c_after else None)
        s_ok, c_ok, c_after = self._wait_both(
            lambda: self._pair(self.text(self.geom()["nozzle_region"]))[1] == 0 and done(),
            lambda r: r["nozzle_target"] == 0 and (cloud_done(r) if cloud_done else True),
            timeout, every=5, use_cloud=use_cloud,
        )
        evidence.expect(s_ok, "%s finished within %d s: nozzle target back to 0 and the %s button disabled"
                        % (button, timeout, button), expected="target 0, button disabled",
                        observed="%s, button %s" % (self.text(nz), "enabled" if self._button_enabled(button)
                                                     else "disabled"), im=self.im, box=b["box"], soft=use_cloud)
        self._expect_cloud(
            use_cloud, c_ok, "cloud report confirms %s finished (%s) within %d s"
            % (button, cloud_desc or "nozzle target 0", timeout),
            expected=cloud_desc or "nozzle_target == 0",
            observed={"nozzle_target": c_after.get("nozzle_target"), "tray_now": c_after.get("tray_now")}
            if c_after else None,
        )
        return use_cloud

    def unload(self, slot=None, dry_run=False):
        self.show_device_tab()
        c = self._cloud_read()
        use_cloud = c is not None
        if (use_cloud and c["state"] in cloud.BUSY_STATES) or (not use_cloud and self.icon_state() != "idle"):
            raise bsapp.GuiError("cannot unload during a print", exit_code=4)
        # Cloud-first: when no slot was specified, cloud tray_now already tells us which slot (if any) is loaded.
        tn = None
        if slot is None and use_cloud:
            tn = c.get("tray_now")
            if tn is None:
                evidence.claim("nothing to unload: cloud report shows no AMS slot in the hotend",
                               tray_now=None, cloud_verified=True)
                return {"changed": False, "loaded": False, "note": "hotend empty (cloud tray_now is unloaded)",
                        "cloud_verified": True}
        ams = self.read_ams()
        ams_slots = ams.get("slots") or []
        if not ams_slots:
            raise bsapp.GuiError("AMS slots not visible", exit_code=3, shot=bsapp.save_shot(self.im, "ams"))
        candidates = []
        if slot is not None:
            entry, _idx, lbl = self._resolve_slot_entry(slot, slots=ams_slots)
            candidates.append((entry, slot, lbl))
        else:
            first_idx = None
            if tn is not None:
                try:
                    entry, idx, lbl = self._resolve_slot_entry(tn, slots=ams_slots)
                    first_idx = idx
                    candidates.append((entry, entry.get("slot") or idx, lbl))
                except bsapp.GuiError:
                    pass
            for i, entry in enumerate(ams_slots):
                if i == first_idx:
                    continue
                lbl = str(entry.get("slot") or ("A%d" % (i + 1))).upper()
                candidates.append((entry, entry.get("slot") or i, lbl))
        tried_labels = []
        for entry, sl_arg, sl_lbl in candidates:
            if not entry.get("exists"):
                continue
            tried_labels.append(sl_lbl)
            self._select_slot(sl_arg)
            if self._button_enabled("Unload"):
                if dry_run:
                    return {"dry_run": True, "slot": sl_lbl, "would_click": "Unload"}
                cv = self._filament_cycle("Unload", lambda: not self._button_enabled("Unload"), 240,
                                          cloud_done=lambda r: r["tray_now"] is None,
                                          cloud_desc="nozzle target 0, tray_now unloaded")
                evidence.claim("filament from %s unloaded (Unload button now disabled)" % sl_lbl, slot=sl_lbl,
                               cloud_verified=cv)
                return {"changed": True, "loaded": False, "slot": sl_lbl, "cloud_verified": cv}
        evidence.claim("nothing to unload: no slot had Unload enabled", slots_tried=tried_labels)
        return {"changed": False, "loaded": False, "note": "no slot had Unload enabled (hotend empty?)"}

    def _button_enabled(self, label):
        b = self.find(self._cat().exact_re(label))
        if not b:
            return False
        # Theme-independent (the app follows macOS light/dark, which switches at sunrise/sunset): an enabled
        # button's label contrasts strongly with its fill (black on white, white on dark grey, white on green);
        # a disabled one is grey on grey. Dark-mode-only rule before 2026-12-17 read light-mode Unload as disabled.
        x0, y0, x1, y1 = [int(v) for v in b["box"]]
        fill = sum(self.im.getpixel((x0 - 6, (y0 + y1) // 2))[:3]) / 3
        lum = [sum(self.im.getpixel((x, y))[:3]) / 3 for x in range(x0, x1, 2) for y in range(y0, y1, 2)]
        contrast = max(abs(v - fill) for v in lum) if lum else 0
        evidence.step("button state", label=label, fill=round(fill), contrast=round(contrast),
                      enabled=contrast > 110)
        return contrast > 110

    def load(self, slot, dry_run=False):
        self.show_device_tab()
        c = self._cloud_read()
        use_cloud = c is not None
        if (use_cloud and c["state"] in cloud.BUSY_STATES) or (not use_cloud and self.icon_state() != "idle"):
            raise bsapp.GuiError("cannot load during a print", exit_code=4)
        s = self._select_slot(slot)
        slot_idx = (
            s.get("id")
            if isinstance(s.get("id"), int) and not isinstance(s.get("id"), bool)
            else (slot if isinstance(slot, int) and not isinstance(slot, bool) else None)
        )
        if s.get("slot"):
            slot_label = str(s["slot"]).strip().upper()
        elif isinstance(slot, int) and not isinstance(slot, bool):
            slot_label = "A%d" % (slot + 1)
        else:
            slot_label = str(slot).strip().upper()
        if not s["exists"]:
            raise bsapp.GuiError("slot %s is empty" % slot_label, exit_code=4)
        if not self._button_enabled("Load"):
            raise bsapp.GuiError("Load is not available (filament already in the hotend? unload first)", exit_code=4)
        if dry_run:
            return {"dry_run": True, "slot": slot_label, "would_click": "Load"}
        cv = self._filament_cycle(
            "Load",
            lambda: not self._button_enabled("Load"),
            300,
            cloud_done=lambda r: self._cloud_tray_now_matches(r, slot_idx, slot_label),
            cloud_desc="nozzle target 0, tray_now matches %s" % slot_label,
        )
        evidence.claim("%s loaded (Load button now disabled for it)" % slot_label, slot=slot_label, cloud_verified=cv)
        return {"changed": True, "loaded": True, "slot": slot_label, "cloud_verified": cv}

    # ------------------------------------------------------------- AMS slot settings
    # "Materials Setting" dialog (437x484, opened by the slot's pencil). Positions are dialog-relative.
    # Note: the custom-colour "+" button shifts right as more AMS quick-swatches appear on row 1,
    # so we locate it dynamically inside `swatch_box` instead of relying on fixed coordinates.
    MAT = {"filament_field": (20, 70, 390, 102), "arrow": (403, 86), "hex_label": (100, 155, 300, 185),
           "swatch_box": (25, 193, 412, 302), "plus": (292, 276),
           "k_field": (100, 380, 416, 410), "confirm": (261, 456), "close": (371, 456)}

    @classmethod
    def _find_plus_button(cls, im):
        """Locate the custom-colour '+' button dynamically in the Materials Setting swatch grid.

        Bambu Studio prepends one 'AMS' quick-swatch circle per loaded spool, shifting the '+' button
        across columns (and potentially rows) whenever spool count changes. Swatches are filled ~25x25
        circles (~500 px); the '+' button is a thin ~13x13 crosshair (~30-70 px, fill ratio <= 0.45)
        rendered against the swatch card background, so this works identically in light and dark mode.
        """
        rgb = im.convert("RGB")
        w, h = rgb.size
        x0, y0, x1, y1 = cls.MAT["swatch_box"]
        x0, y0 = max(0, x0), max(0, y0)
        x1, y1 = min(w, x1), min(h, y1)
        if x1 <= x0 + 20 or y1 <= y0 + 20:
            return None
        # Sample swatch card interior background as the modal colour (4-unit bins) across the box:
        # the uniform card fill dominates the area regardless of spool count or light/dark theme.
        bins = {}
        for y in range(y0 + 2, y1 - 2, 4):
            for x in range(x0 + 2, x1 - 2, 4):
                p = rgb.getpixel((x, y))
                key = (p[0] >> 2, p[1] >> 2, p[2] >> 2)
                bins.setdefault(key, []).append(p)
        dom = max(bins.values(), key=len)
        bg = tuple(sorted(p[c] for p in dom)[len(dom) // 2] for c in range(3))

        def _fg(x, y):
            p = rgb.getpixel((x, y))
            return max(abs(p[0] - bg[0]), abs(p[1] - bg[1]), abs(p[2] - bg[2])) > 18

        seen = set()
        candidates = []
        for y in range(y0, y1):
            for x in range(x0, x1):
                if (x, y) in seen or not _fg(x, y):
                    continue
                stack = [(x, y)]
                seen.add((x, y))
                bx0 = bx1 = x
                by0 = by1 = y
                px = 0
                while stack:
                    cx, cy = stack.pop()
                    px += 1
                    if cx < bx0:
                        bx0 = cx
                    if cx > bx1:
                        bx1 = cx
                    if cy < by0:
                        by0 = cy
                    if cy > by1:
                        by1 = cy
                    for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
                        if x0 <= nx < x1 and y0 <= ny < y1 and (nx, ny) not in seen and _fg(nx, ny):
                            seen.add((nx, ny))
                            stack.append((nx, ny))
                bw = bx1 - bx0 + 1
                bh = by1 - by0 + 1
                if not (8 <= bw <= 20 and 8 <= bh <= 20 and abs(bw - bh) <= 3):
                    continue
                if not (16 <= px <= 115 and (px / float(bw * bh)) <= 0.45):
                    continue
                mx = (bx0 + bx1) // 2
                my = (by0 + by1) // 2
                # Verify crosshair shape: center + arms are foreground, outer corners are background
                if not _fg(mx, my):
                    continue
                corners_bg = sum(
                    1 for cx, cy in ((bx0, by0), (bx1, by0), (bx0, by1), (bx1, by1)) if not _fg(cx, cy)
                )
                if corners_bg < 3:
                    continue
                candidates.append((round((by0 + by1) / 2.0, 1), round((bx0 + bx1) / 2.0, 1)))
        if not candidates:
            return None
        candidates.sort()
        cy, cx = candidates[-1]
        return (cx, cy)

    def _resolve_slot_entry(self, slot, slots=None):
        """Resolve an AMS slot spec (canonical label like 'A1'/'B2'/'HT1'/'R5' OR legacy 0-based / cloud tray_now int) -> (entry, idx, label)."""
        if slots is None:
            slots = self.read_ams()["slots"]
        if isinstance(slot, int) and not isinstance(slot, bool):
            idx = slot
            if 0 <= idx < len(slots):
                entry = slots[idx]
                lbl = str(entry.get("slot") or ("A%d" % (idx + 1))).upper()
                return entry, idx, lbl
            for i, entry in enumerate(slots):
                if entry.get("id") == idx:
                    lbl = str(entry.get("slot") or ("A%d" % (i + 1))).upper()
                    return entry, i, lbl
            # Cloud tray_now encoding (e.g. 128..135 -> HT1..HT8, (32<<8)|tid -> R<n>/A<n>, 4..15 -> B1..D4)
            from bambu_core import printer_specs as _ps
            cands = []
            if idx >= 256:
                uid, tid = idx >> 8, idx & 0xFF
                cands.append(_ps.format_ams_slot(uid, tid, has_regular_unit0=True))
                cands.append(_ps.format_ams_slot(uid, tid, has_regular_unit0=False))
            else:
                fmt = _ps.format_tray_now(idx)
                if fmt:
                    cands.append(fmt)
            for cand_lbl in cands:
                cu = str(cand_lbl).strip().upper()
                for i, entry in enumerate(slots):
                    lbl = str(entry.get("slot") or ("A%d" % (i + 1))).upper()
                    if lbl == cu:
                        return entry, i, lbl
            raise bsapp.GuiError("AMS slot index %r not found (have %d slots)" % (slot, len(slots)), exit_code=4)

        raw = str(slot or "").strip().upper()
        if raw.isdigit():
            return self._resolve_slot_entry(int(raw), slots=slots)
        for i, entry in enumerate(slots):
            lbl = str(entry.get("slot") or ("A%d" % (i + 1))).upper()
            if lbl == raw:
                return entry, i, lbl
        # Vortek standalone rack fallback: R1..R9 matches A1..A9 when the visible rack has >=5 A-slots
        m_rack = re.fullmatch(r"R([1-9])", raw)
        if m_rack and any(str(e.get("slot") or "").upper() in ("A5", "A6", "A7", "A8", "A9") for e in slots):
            alt = "A" + m_rack.group(1)
            for i, entry in enumerate(slots):
                lbl = str(entry.get("slot") or ("A%d" % (i + 1))).upper()
                if lbl == alt:
                    return entry, i, lbl
        visible = [str(s.get("slot") or ("A%d" % (i + 1))) for i, s in enumerate(slots)]
        raise bsapp.GuiError("AMS slot %r not found on screen (visible: %s)" % (slot, visible), exit_code=4)

    @staticmethod
    def _cloud_tray_now_matches(report, slot_idx, slot_label):
        """True when cloud `report['tray_now']` refers to `(slot_idx, slot_label)` across 4-slot, multi-AMS, Vortek, and AMS-HT."""
        if not isinstance(report, dict):
            return False
        tn = report.get("tray_now")
        if tn is None:
            return False
        lbl = str(slot_label or "").strip().upper()
        if isinstance(tn, str) and tn.strip().upper() == lbl:
            return True
        try:
            tn_int = int(tn)
        except (TypeError, ValueError):
            return False
        from bambu_core import printer_specs as _ps
        if tn_int >= 256:
            uid, tid = tn_int >> 8, tn_int & 0xFF
            cand_r = _ps.format_ams_slot(uid, tid, has_regular_unit0=True)
            cand_a = _ps.format_ams_slot(uid, tid, has_regular_unit0=False)
            return lbl in (cand_r, cand_a)
        fmt = _ps.format_tray_now(tn_int)
        if fmt and fmt.upper() == lbl:
            return True
        trays = report.get("ams_trays") or {}
        m_rack = re.fullmatch(r"[AR]([1-9])", lbl)
        if m_rack:
            rack_tid = int(m_rack.group(1)) - 1
            has_b_d = any(isinstance(k, str) and re.fullmatch(r"[B-D][1-4]", k) for k in trays)
            if not has_b_d and tn_int == rack_tid:
                return True
        if slot_idx is not None and not lbl and tn_int == slot_idx:
            return True
        return False

    @staticmethod
    def _cloud_tray_for_slot(report, slot_idx, slot_label):
        if not isinstance(report, dict):
            return None
        trays = report.get("ams_trays") or {}
        if slot_label in trays:
            return trays.get(slot_label)
        if slot_idx in trays:
            return trays.get(slot_idx)
        return None

    def _open_slot_dialog(self, slot):
        self.show_device_tab()
        s, slot_idx, slot_label = self._resolve_slot_entry(slot)
        with bsapp.Foreground(self.pid):
            time.sleep(0.3)
            bsapp.click(s["xy"][0], s["xy"][1] + 21)
        titles = self._cat().dialog_titles("AMS Materials Setting", "", "Materials Setting")
        w = self.dialog(titles[0] if len(titles) == 1 else titles)
        if not w:
            raise bsapp.GuiError("Materials Setting did not open for %s" % slot_label, exit_code=3,
                                 shot=bsapp.save_shot(bsapp.capture(self.wid), "matdlg"))
        time.sleep(0.8)
        return w, slot_idx, slot_label

    def _read_slot_dialog(self, w):
        im = bsapp.capture(w["id"])
        words = ocr_ui.call_ocr(im, scale=2, languages=self._cat().vision_languages)

        def within(box):
            return " ".join(t for t, b in sorted(words, key=lambda e: e[1][0])
                            if box[0] <= (b[0] + b[2]) / 2 <= box[2] and box[1] <= (b[1] + b[3]) / 2 <= box[3])
        hx = re.search(r"#([0-9A-Fa-f]{6})", within(self.MAT["hex_label"]))
        k = re.search(r"(\d+\.\d+)", within(self.MAT["k_field"]))
        return {"filament": within(self.MAT["filament_field"]), "colour": hx.group(1).upper() if hx else None,
                "k": float(k.group(1)) if k else None}

    def _find_in_window(self, w, pattern, fallback=None, region=None, what=None, allow_fallback=False):
        """Find a button/label inside a dialog window by OCR. Fails closed unless allow_fallback=True."""
        im = None
        try:
            im = bsapp.capture(w["id"])
            if im is not None:
                hits = []
                for t, (x0, y0, x1, y1) in ocr_ui.call_ocr(im, scale=2, languages=self._cat().vision_languages):
                    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
                    if region and not (region[0] <= cx <= region[2] and region[1] <= cy <= region[3]):
                        continue
                    ts = t.strip()
                    if re.search(pattern, ts, re.I) or re.search(pattern, i18n._strip_accents(ts), re.I):
                        hits.append((cy, cx, t))
                if hits:
                    hits.sort(reverse=True)     # prefer bottom-most button row in dialogs
                    cy, cx, t = hits[0]
                    evidence.step("dialog button by OCR", button=what or pattern, text=t, at=(round(cx), round(cy)))
                    return (cx, cy)
        except Exception:                       # noqa: BLE001
            pass
        if not allow_fallback or fallback is None:
            shot = bsapp.save_shot(im, "missing-btn") if im is not None else None
            raise bsapp.GuiError(
                "could not find %s by OCR (refusing blind fallback click)" % (what or pattern),
                exit_code=3,
                shot=shot,
            )
        evidence.step("dialog button by fallback coords", button=what or pattern, at=fallback)
        return fallback

    def _close_dialog(self, w, button="close"):
        cat = self._cat()
        pat = cat.exact_re("Confirm") if button == "confirm" else cat.exact_re("Close")
        xy = self._find_in_window(w, pat, self.MAT[button], region=(0, w["h"] * 0.75, w["w"], w["h"]),
                                  what="Materials Setting %s" % button, allow_fallback=(button != "confirm"))
        with bsapp.Foreground(self.pid):
            time.sleep(0.2)
            bsapp.click(*xy, origin=(w["x"], w["y"]))
        titles = cat.dialog_titles("AMS Materials Setting", "", "Materials Setting")
        dlg_arg = titles[0] if len(titles) == 1 else titles
        end = time.time() + 6
        while time.time() < end and self.dialog(dlg_arg, 0.2):
            time.sleep(0.3)

    def ams_get(self, slot):
        w, _, slot_label = self._open_slot_dialog(slot)
        try:
            r = self._read_slot_dialog(w)
        finally:
            self._close_dialog(w)
        r["slot"] = slot
        evidence.claim("read slot %s from its Materials Setting dialog" % slot_label, **r)
        return r

    def _pick_filament(self, w, vendor, preset):
        if __package__:
            from . import ax
        else:
            import ax
        cat = self._cat()
        with bsapp.Foreground(self.pid):
            time.sleep(0.2)
            bsapp.click(*self.MAT["arrow"], origin=(w["x"], w["y"]))
            sf_titles = cat.dialog_titles("Select Filament")
            pk = self.dialog(sf_titles[0] if len(sf_titles) == 1 else sf_titles)
            if not pk:
                raise bsapp.GuiError("filament picker did not open", exit_code=3)
            time.sleep(0.6)
            ax.raise_window(self.pid, pk["name"])            # it opens behind Materials Setting
            time.sleep(0.4)
            bsapp.click(241, 50, origin=(pk["x"], pk["y"]))     # System presets tab
            time.sleep(0.8)

            def locate(pattern, x0, x1):
                im = bsapp.capture(pk["id"])
                for t, b in ocr_ui.call_ocr(im, scale=2, languages=cat.vision_languages):
                    cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
                    if x0 <= cx <= x1 and t.strip().lower() == pattern.lower():
                        return cx, cy
                return None
            v = locate(vendor, 20, 200)
            if not v:
                raise bsapp.GuiError("vendor %r not in the filament picker" % vendor, exit_code=4,
                                     shot=bsapp.save_shot(bsapp.capture(pk["id"]), "picker"))
            bsapp.click(v[0], v[1], origin=(pk["x"], pk["y"]))
            time.sleep(0.8)
            p = None
            for _ in range(12):
                p = locate(preset, 200, 480)
                if p:
                    break
                ev = Quartz.CGEventCreateScrollWheelEvent(None, Quartz.kCGScrollEventUnitLine, 1, -5)
                Quartz.CGEventSetLocation(ev, (pk["x"] + 330, pk["y"] + 300))
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
                time.sleep(0.4)
            if not p:
                cancel_xy = self._find_in_window(pk, cat.exact_re("Cancel"), (436, 532),
                                                 region=(0, pk["h"] * 0.75, pk["w"], pk["h"]),
                                                 what="Select Filament Cancel", allow_fallback=True)
                bsapp.click(*cancel_xy, origin=(pk["x"], pk["y"]))
                raise bsapp.GuiError("preset %r not found under %s" % (preset, vendor), exit_code=4)
            bsapp.click(p[0], p[1], origin=(pk["x"], pk["y"]))
            time.sleep(0.4)
            ok_xy = self._find_in_window(pk, cat.exact_re("Confirm"), (326, 532),
                                         region=(0, pk["h"] * 0.75, pk["w"], pk["h"]),
                                         what="Select Filament Confirm", allow_fallback=False)
            bsapp.click(*ok_xy, origin=(pk["x"], pk["y"]))
            time.sleep(1.0)

    def ams_set(self, slot, colour=None, vendor=None, preset=None, dry_run=False):
        """Set an AMS slot's filament preset and/or colour (RRGGBB). Verified by re-opening the slot dialog."""
        if __package__:
            from . import ax
        else:
            import ax
        if colour:
            colour = colour.lstrip("#").upper()[:6]
            if not re.fullmatch(r"[0-9A-F]{6}", colour):
                raise bsapp.GuiError("colour must be RRGGBB", exit_code=64)
        if bool(vendor) != bool(preset):
            raise bsapp.GuiError("give both --vendor and --preset", exit_code=64)
        c = self._cloud_read()
        if c is not None and str(c.get("state") or "").upper() in cloud.BUSY_STATES:
            raise bsapp.GuiError("cannot edit AMS slot during a print (%s)" % c.get("state"), exit_code=4)
        if c is None:
            self.show_device_tab()
            if getattr(self, "im", None) is not None or "icon_state" in getattr(self, "__dict__", {}):
                st_icon = self.icon_state()
                if st_icon != "idle":
                    raise bsapp.GuiError("cannot edit AMS slot during a print (%s)" % st_icon, exit_code=4)
        w, slot_idx, slot_label = self._open_slot_dialog(slot)
        before = self._read_slot_dialog(w)
        dlg_open = bsapp.capture(w["id"])
        plus_xy = self._find_plus_button(dlg_open) if colour else None
        evidence.shot("Materials Setting opened", dlg_open,
                      boxes=[self.MAT["filament_field"], self.MAT["hex_label"], self.MAT["k_field"],
                             self.MAT["swatch_box"]],
                      points=[plus_xy] if plus_xy else ())
        evidence.step("Materials Setting geom", geom=w, before=before, plus_xy=plus_xy)
        try:
            if preset:
                self._pick_filament(w, vendor, preset)
            if colour:
                if not plus_xy:
                    raise bsapp.GuiError("could not locate custom colour '+' button in Materials Setting",
                                         exit_code=3, shot=bsapp.save_shot(dlg_open, "mat-plus"))
                with bsapp.Foreground(self.pid):
                    time.sleep(0.2)
                    bsapp.click(*plus_xy, origin=(w["x"], w["y"]))
                    ax.set_colour_panel_hex(self.pid, colour)
            staged = self._read_slot_dialog(w)
            dlg = bsapp.capture(w["id"])
            if preset:
                evidence.expect(staged["filament"].strip().lower() == preset.lower(),
                                "Materials Setting shows the picked preset before Confirm", expected=preset,
                                observed=staged["filament"], im=dlg, box=self.MAT["filament_field"],
                                consts={"MAT": self.MAT})
            if colour:
                evidence.expect(staged["colour"] == colour, "Materials Setting hex label shows the new colour",
                                expected=colour, observed=staged["colour"], im=dlg, box=self.MAT["hex_label"],
                                consts={"MAT": self.MAT})
        except Exception:
            self._close_dialog(w)
            raise
        if dry_run:
            self._close_dialog(w)
            return {"dry_run": True, "slot": slot, "slot_label": slot_label, "before": before, "would_set": staged}
        self._close_dialog(w, "confirm")
        use_cloud = self._cloud_read() is not None
        c_after = None
        if use_cloud:
            if colour:
                c_ok, c_after = self._cloud_wait(
                    lambda r: (self._cloud_tray_for_slot(r, slot_idx, slot_label) or {}).get("colour") == colour, 15
                )
                self._expect_cloud(
                    True, c_ok, "cloud report confirms slot %s colour %s within 15 s" % (slot_label, colour),
                    expected=colour,
                    observed=(self._cloud_tray_for_slot(c_after, slot_idx, slot_label) or {}).get("colour"),
                )
            else:
                c_ok, c_after = self._cloud_wait(
                    lambda r: (self._cloud_tray_for_slot(r, slot_idx, slot_label) or {}).get("exists"), 10
                )
                self._expect_cloud(
                    True, c_ok, "cloud report confirms slot %s populated after preset change" % slot_label,
                    expected="exists",
                    observed=self._cloud_tray_for_slot(c_after, slot_idx, slot_label),
                )
        else:
            evidence.step("cloud report unavailable; verifying ams-set via slot dialog only")
            time.sleep(3)
        after = self.ams_get(slot)
        ok = (not colour or after["colour"] == colour) and (not preset or after["filament"].lower() == preset.lower())
        evidence.expect(ok, "re-opened slot dialog reads back the new settings",
                        expected={"colour": colour, "filament": preset}, observed=after)
        evidence.claim("slot %s set%s%s (re-read after Confirm)" % (slot_label, " colour " + colour if colour else "",
                                                                    " preset " + preset if preset else ""),
                       before=before, after=after, cloud_verified=use_cloud,
                       cloud_tray=self._cloud_tray_for_slot(c_after, slot_idx, slot_label))
        return {"changed": True, "slot": slot, "slot_label": slot_label, "before": before, "after": after,
                "cloud_verified": use_cloud}

