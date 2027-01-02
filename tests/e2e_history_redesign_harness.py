#!/usr/bin/env python3
"""Isolated Playwright E2E harness for Recent Recordings, Print History & Reload Navigation State.

Starts an ephemeral localhost WorkspaceHub HTTP+SSE server with:
  - 100% isolated temp storage (never touches ~/.bambuild)
  - 2 stub printers (p3c, p1s) with synthetic status & camera snapshots
  - 4 seeded print history entries covering all happy & edge states:
      1. print_001 (p3c): Ultra-long .gcode_ filename + MP4 + real packed .slice3d.gz + 60 telemetry samples
      2. failure_002 (p1s): Failed print + MP4 + .slice3d.gz + telemetry with HMS alert event
      3. print_003 (p1s): Legacy clip (MP4 + telemetry, NO .slice3d.gz)
      4. print_004 (p1s): Telemetry + .slice3d.gz ONLY (NO video)
"""
import gzip
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from PIL import Image, ImageDraw  # noqa: E402
from bambu_core import platform_paths  # noqa: E402
from gcode_inspect import parser as gc_parser  # noqa: E402
from workspace import auto_power, http_routes, server as ws_server, slice_stream, video_recorder  # noqa: E402


def _make_sample_gcode(path, num_layers=24):
    lines = [
        "; HEADER_BLOCK_START",
        "; BambuStudio 02.00.00.00",
        "; filament_colour = #D8E0EA;#38BDF8",
        "; curr_bed_type = Textured PEI Plate",
        "; HEADER_BLOCK_END",
        "G90",
        "M83",
    ]
    for lay in range(1, num_layers + 1):
        z = round(0.2 * lay, 2)
        lines.append(f"; CHANGE_LAYER")
        lines.append(f"; Z_HEIGHT: {z}")
        lines.append(f"; LAYER_HEIGHT: 0.2")
        lines.append(f"; FEATURE: Outer wall")
        r = 26.0 + 2.0 * math.sin(lay * 0.4)
        cx, cy = 128.0, 128.0
        pts = 16
        for k in range(pts + 1):
            ang = (k / pts) * math.tau
            x = round(cx + math.cos(ang) * r, 3)
            y = round(cy + math.sin(ang) * r * 0.72, 3)
            if k == 0:
                lines.append(f"G0 X{x} Y{y} Z{z} F9000")
            else:
                lines.append(f"G1 X{x} Y{y} E0.85 F2400")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def _make_poster_jpg(path, accent=(56, 189, 248)):
    img = Image.new("RGB", (320, 200), (14, 19, 28))
    draw = ImageDraw.Draw(img)
    draw.polygon([(45, 118), (275, 118), (298, 178), (22, 178)], fill=(30, 38, 52), outline=(80, 96, 122))
    draw.rectangle([105, 62, 215, 146], fill=accent, outline=(226, 232, 240), width=2)
    img.save(path, format="JPEG", quality=85)


def _make_tiny_mp4(ffmpeg_bin, poster_jpg, out_mp4):
    if not ffmpeg_bin:
        return False
    proc = subprocess.run(
        [
            ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
            "-loop", "1", "-framerate", "12", "-i", poster_jpg,
            "-t", "2.5",
            "-vf", "scale=320:200,format=yuv420p",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            out_mp4,
        ],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
    )
    return proc.returncode == 0 and os.path.isfile(out_mp4) and os.path.getsize(out_mp4) > 0


def _build_telemetry(n_samples=60, total_layers=24, failed=False):
    samples = []
    for i in range(n_samples):
        u = i / max(1, n_samples - 1)
        max_l = int(total_layers * 0.65) if failed else total_layers
        lay = max(1, min(max_l, int(round(1 + u * (max_l - 1)))))
        nozzle = 220.0 if (not failed or i < n_samples - 8) else max(45.0, 220.0 - (i - (n_samples - 8)) * 20.0)
        ev = []
        if i == int(n_samples * 0.4):
            ev.append({"kind": "swap", "label": "Swap A1→A2"})
        if failed and i == n_samples - 8:
            ev.append({"kind": "hms", "label": "HMS_0700_2000: Extruder clog"})
        pt = {
            "f": int(round(u * 29)),
            "t": round(u * (5100.0 if failed else 15600.0), 1),
            "l": lay,
            "p": round((lay / total_layers) * 100.0, 1),
            "n": round(nozzle, 1),
            "nt": 0.0 if (failed and i >= n_samples - 8) else 220.0,
            "b": 55.0,
            "bt": 0.0 if (failed and i >= n_samples - 8) else 55.0,
            "c": round(25.0 + u * 7.5, 1),
            "fp": 0.0 if (failed and i >= n_samples - 8) else 100.0,
            "fa": 40.0,
            "fc": 55.0,
            "at": 23.4,
            "ah": 16.0,
            "sp": 100.0,
            "sl": "A1" if u < 0.4 else "A2",
            "st": "HMS Paused" if (failed and i >= n_samples - 8) else "Printing",
        }
        if ev:
            pt["ev"] = ev
        samples.append(pt)
    return {"fps": 12, "samples": samples}


class _StubPrinterMgr:
    def __init__(self, snap_jpg):
        self._snap = snap_jpg
        self.printers = [
            {
                "id": "p3c",
                "name": "P3C",
                "model": "P2S",
                "bed_mm": [256, 256, 256],
                "exclude_mm": [0, 0, 0, 0],
                "plate_family": "corexy_256",
                "capabilities": {"nozzle_count": 1, "chamber_heater": False},
            },
            {
                "id": "p1s",
                "name": "P1S",
                "model": "P1S",
                "bed_mm": [256, 256, 256],
                "exclude_mm": [0, 0, 0, 0],
                "plate_family": "corexy_256",
                "capabilities": {"nozzle_count": 1, "chamber_heater": False},
            },
        ]

    def list_printers_snapshot(self):
        return list(self.printers)

    def public_printer(self, pr):
        return dict(pr)

    def list_public(self):
        return [dict(p) for p in self.printers]

    def get(self, pid):
        for p in self.printers:
            if p["id"] == pid:
                return p
        if not pid and self.printers:
            return self.printers[0]
        raise KeyError(f"unknown printer {pid!r}")

    def get_status(self, pr, include_plug=False):
        return {
            "connected": True,
            "state": "IDLE",
            "stage_label": "Idle",
            "progress": 0,
            "busy": False,
            "drying": False,
            "plug_state": "ON",
            "temperatures": {"nozzle": 26.0, "bed": 24.0, "chamber": 25.0},
            "fans": {"part": 0.0, "aux": 0.0, "chamber": 0.0},
            "ams_units": [{"id": 0, "temp": 23.0, "humidity_pct": 16.0, "trays": []}],
            "hms_errors": [],
        }

    def get_status_cached(self, pr):
        return self.get_status(pr, include_plug=False)

    def fetch_camera_snapshot(self, pr, cam=None):
        return (self._snap, "1.0")

    def resolve_camera_source(self, pr):
        return "stub"

    def get_queue(self, pr):
        return []


def main():
    td = tempfile.mkdtemp(prefix="bam_hist_e2e_")
    videos_dir = os.path.join(td, "videos")
    cfg_path = os.path.join(td, "automation.json")
    os.makedirs(videos_dir, exist_ok=True)

    # Build a real s3d_v5_i16 binary payload from synthetic G-code
    gcode_path = os.path.join(td, "sample.gcode")
    _make_sample_gcode(gcode_path, num_layers=24)
    parsed = gc_parser.parse(gcode_path)
    s3d_blob, _ranges, _simp = slice_stream.pack_slice_3d(parsed, include_seams=False, save_disk_cache=False)
    s3d_gz = gzip.compress(s3d_blob, compresslevel=6)

    snap_path = os.path.join(td, "snap.jpg")
    _make_poster_jpg(snap_path, accent=(56, 189, 248))
    with open(snap_path, "rb") as fh:
        snap_bytes = fh.read()

    ffmpeg_bin = platform_paths.find_ffmpeg()
    now = time.time()

    def seed_clip(pr_id, pr_name, clip_id, kind, name, created_offset_s, accent, with_video=True, with_s3d=True, failed=False):
        pdir = os.path.join(videos_dir, pr_id)
        os.makedirs(pdir, exist_ok=True)
        jpg_path = os.path.join(pdir, f"{clip_id}.jpg")
        mp4_path = os.path.join(pdir, f"{clip_id}.mp4")
        has_vid = False
        if with_video:
            _make_poster_jpg(jpg_path, accent=accent)
            has_vid = _make_tiny_mp4(ffmpeg_bin, jpg_path, mp4_path)
        if with_s3d:
            with open(os.path.join(pdir, f"{clip_id}.slice3d.gz"), "wb") as fh:
                fh.write(s3d_gz)
        tele = _build_telemetry(n_samples=60, total_layers=24, failed=failed)
        with open(os.path.join(pdir, f"{clip_id}.telemetry.json"), "w", encoding="utf-8") as fh:
            json.dump(tele, fh)
        meta = {
            "clip_id": clip_id,
            "printer_id": pr_id,
            "printer_name": pr_name,
            "kind": kind,
            "name": name,
            "created_at": now - created_offset_s,
            "started_at": now - created_offset_s - 3600,
            "print_duration_s": 5100.0 if failed else 15600.0,
            "has_video": has_vid,
            "fps": 12,
            "duration_s": 2.5 if has_vid else 0.0,
            "frame_count": 30 if has_vid else 0,
            "has_telemetry": True,
            "sample_count": len(tele["samples"]),
            "has_slice3d": with_s3d,
            "bed_type": "Textured PEI Plate",
            "bed_mm": [256, 256, 256],
            "plate_family": "corexy_256",
            "layer_num": 15 if failed else 24,
            "total_layers": 24,
        }
        with open(os.path.join(pdir, f"{clip_id}.json"), "w", encoding="utf-8") as fh:
            json.dump(meta, fh, indent=2)

    seed_clip(
        "p3c", "P3C", "print_20270101_052500", "print",
        "Plate 1.gcode_Fluted_Dispenser_UltraLongUnbrokenIdentifier_OptionA_FinalPrint.gcode.3mf",
        created_offset_s=1200, accent=(216, 224, 234), with_video=True, with_s3d=True, failed=False,
    )
    seed_clip(
        "p3c", "P3C", "print_20270101_031500", "print",
        "Plate 2.gcode_Lid_Ring_Set.3mf",
        created_offset_s=7200, accent=(56, 189, 248), with_video=True, with_s3d=True, failed=False,
    )
    seed_clip(
        "p1s", "P1S", "failure_20261231_221800", "failure",
        "Plate 2.gcode_Full_arm_and_head.3mf",
        created_offset_s=14400, accent=(248, 113, 113), with_video=True, with_s3d=True, failed=True,
    )
    seed_clip(
        "p1s", "P1S", "print_20261230_150600", "print",
        "Head and lids",
        created_offset_s=86400, accent=(52, 211, 153), with_video=True, with_s3d=False, failed=False,
    )
    seed_clip(
        "p1s", "P1S", "print_20261229_191400", "print",
        "Sensor Bracket v4",
        created_offset_s=172800, accent=(167, 139, 250), with_video=False, with_s3d=True, failed=False,
    )

    hub = ws_server.WorkspaceHub(persist_path=os.path.join(td, "session.json"))
    hub.printer_mgr = _StubPrinterMgr(snap_bytes)
    hub.video_mgr = video_recorder.VideoRecorderManager(hub.printer_mgr, videos_dir=videos_dir, config_path=cfg_path)
    hub.auto_power = auto_power.AutoPowerManager(hub.printer_mgr, video_mgr=hub.video_mgr, config_path=cfg_path)
    hub.orchestrator.printer_mgr = hub.printer_mgr
    hub.orchestrator.selected_printer_id = "p3c"

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), http_routes.make_handler(hub))
    port = httpd.server_address[1]
    stop_ev = threading.Event()

    def _sig(_signum, _frame):
        stop_ev.set()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)

    sys.stdout.write(json.dumps({"url": f"http://127.0.0.1:{port}", "port": port, "tmp": td}) + "\n")
    sys.stdout.flush()

    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
        shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    main()
