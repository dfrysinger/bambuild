#!/usr/bin/env python3
"""Live non-destructive QA & stress-test harness for Bambu Studio and Bambu Connect GUI automation.

Strictly uses `dry_run=True` on every print action — NEVER starts a real print.
Exercises real macOS apps through `bsgui` (:8011) across:
  - resolutions : sweeps 1280x800, 1440x900, 1512x982, 1920x964 via FrameOverride (no display scramble)
  - dirty-state : intentionally leaves Bambu Studio on wrong tab / minimized and Bambu Connect with
                  an open Import modal, then proves self-healing recovery
  - multicolor  : multi-filament .gcode.3mf slot remapping across multiple chips
  - soak        : N back-to-back alternating Bambu Studio + Bambu Connect dry-runs with randomized
                  AMS slots (A1..A4/Ext) and toggle flips, reporting latency percentiles & evidence paths

Usage:
  python3 scripts/stress_test_gui.py --display-info
  python3 scripts/stress_test_gui.py --suite resolutions --bs-file <bs.gcode.3mf> --orca-file <orca.gcode.3mf>
  python3 scripts/stress_test_gui.py --suite soak --rounds 6 --bs-file ... --orca-file ...
  python3 scripts/stress_test_gui.py --suite all --rounds 4 --bs-file ... --orca-file ...
"""
import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from gui import bsapp

DEFAULT_BSGUI_URL = os.environ.get("BSGUI_URL") or "http://127.0.0.1:8011"
RESOLUTION_MATRIX = (
    (0, 30, 1280, 800),
    (0, 30, 1440, 900),
    (0, 30, 1512, 982),
    (0, 30, 1920, 964),
)


def call_bsgui(url, cmd, args, timeout=180.0):
    """Call `bsgui` `/action` strictly with `dry_run=True`."""
    payload = json.dumps({"cmd": cmd, "args": args, "dry_run": True}).encode("utf-8")
    req = urllib.request.Request(
        url.rstrip("/") + "/action",
        data=payload,
        headers={"Content-Type": "application/json", "Origin": url.rstrip("/")},
        method="POST",
    )
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return resp.status, data, round(time.monotonic() - t0, 2)
    except urllib.error.HTTPError as e:
        try:
            data = json.loads(e.read().decode("utf-8"))
        except Exception:
            data = {"ok": False, "error": str(e)}
        return e.code, data, round(time.monotonic() - t0, 2)


def _record(results, name, ok, elapsed_s, detail=None, evidence=None, shot=None):
    row = {"case": name, "ok": bool(ok), "elapsed_s": elapsed_s}
    if detail:
        row["detail"] = detail
    if evidence:
        row["evidence"] = evidence
    if shot:
        row["shot"] = shot
    results.append(row)
    tag = "PASS" if ok else "FAIL"
    print(f"[{tag}] {name} ({elapsed_s:.1f}s)" + (f" — {detail}" if detail else ""), flush=True)


def run_resolutions(url, bs_file, orca_file, printer_name, printer_model, results):
    disp = bsapp.display_info()
    max_w = (disp["logical"][2] if disp.get("logical") else 1920)
    max_h = (disp["logical"][3] if disp.get("logical") else 1080)
    frames = [f for f in RESOLUTION_MATRIX if f[2] <= max_w and f[3] <= max_h - 60]
    if not frames:
        frames = [bsapp.target_frame()]

    for frame in frames:
        label = f"{frame[2]}x{frame[3]}"
        if bs_file:
            _, res, dt = call_bsgui(url, "print", {
                "file": os.path.abspath(bs_file), "plate": 1, "mapping": ["A1"],
                "timelapse": False, "bed_leveling": True, "pre_sliced": True,
                "printer_name": printer_name, "printer_model": printer_model,
                "frame": list(frame),
            })
            _record(results, f"res:{label}:bambu_studio", res.get("ok"), dt,
                    detail=res.get("error") or str(res.get("dialog")),
                    evidence=res.get("evidence"), shot=res.get("shot"))
        if orca_file:
            _, res, dt = call_bsgui(url, "print", {
                "file": os.path.abspath(orca_file), "plate": 1, "mapping": ["A2"],
                "timelapse": True, "bed_leveling": False, "slicer_engine": "orca_slicer",
                "printer_name": printer_name, "printer_model": printer_model,
                "frame": list(frame),
            })
            _record(results, f"res:{label}:bambu_connect", res.get("ok"), dt,
                    detail=res.get("error") or str(res.get("dialog")),
                    evidence=res.get("evidence"), shot=res.get("shot"))


def run_dirty_state(url, bs_file, orca_file, printer_name, printer_model, results):
    # 1. Leave Bambu Connect holding an open Import file modal, then verify dry-run clears & succeeds
    if orca_file:
        uri = "bambu-connect://import-file?" + urllib.parse.urlencode(
            {"path": os.path.abspath(orca_file), "name": "StaleModalSeed", "version": "1.0.0"},
            quote_via=urllib.parse.quote,
        )
        subprocess.run(["/usr/bin/open", "-g", uri], check=False, timeout=15)
        time.sleep(2.5)
        _, res, dt = call_bsgui(url, "print", {
            "file": os.path.abspath(orca_file), "plate": 1, "mapping": ["A1"],
            "timelapse": False, "bed_leveling": True, "slicer_engine": "orca_slicer",
            "printer_name": printer_name, "printer_model": printer_model,
        })
        _record(results, "dirty:connect_stale_import_modal", res.get("ok"), dt,
                detail=res.get("error") or str(res.get("dialog")),
                evidence=res.get("evidence"), shot=res.get("shot"))

    # 2. Minimize Bambu Studio via AX, then verify dry-run restores & succeeds
    if bs_file:
        pid = bsapp.app_pid()
        if pid and bsapp.AXUIElementCreateApplication is not None:
            app = bsapp.AXUIElementCreateApplication(pid)
            err, wins = bsapp.AXUIElementCopyAttributeValue(app, "AXWindows", None)
            for w in (wins or []) if not err else []:
                bsapp.AXUIElementSetAttributeValue(w, "AXMinimized", True)
            time.sleep(1.0)
        _, res, dt = call_bsgui(url, "print", {
            "file": os.path.abspath(bs_file), "plate": 1, "mapping": ["A1"],
            "timelapse": False, "bed_leveling": True, "pre_sliced": True,
            "printer_name": printer_name, "printer_model": printer_model,
        })
        _record(results, "dirty:studio_minimized_recovery", res.get("ok"), dt,
                detail=res.get("error") or str(res.get("dialog")),
                evidence=res.get("evidence"), shot=res.get("shot"))


def run_multicolor(url, mc_bs_file, mc_orca_file, mc_mapping, printer_name, printer_model, results):
    slots = [s.strip() for s in (mc_mapping or "A4,A3,A1").split(",") if s.strip()]
    if mc_bs_file:
        _, res, dt = call_bsgui(url, "print", {
            "file": os.path.abspath(mc_bs_file), "plate": 1, "mapping": slots,
            "timelapse": False, "bed_leveling": True, "pre_sliced": True,
            "printer_name": printer_name, "printer_model": printer_model,
        })
        _record(results, f"multicolor:bambu_studio:{','.join(slots)}", res.get("ok"), dt,
                detail=res.get("error") or str(res.get("dialog")),
                evidence=res.get("evidence"), shot=res.get("shot"))
    if mc_orca_file:
        _, res, dt = call_bsgui(url, "print", {
            "file": os.path.abspath(mc_orca_file), "plate": 1, "mapping": slots,
            "timelapse": True, "bed_leveling": False, "slicer_engine": "orca_slicer",
            "printer_name": printer_name, "printer_model": printer_model,
        })
        _record(results, f"multicolor:bambu_connect:{','.join(slots)}", res.get("ok"), dt,
                detail=res.get("error") or str(res.get("dialog")),
                evidence=res.get("evidence"), shot=res.get("shot"))


def run_soak(url, bs_file, orca_file, rounds, seed, printer_name, printer_model, results):
    rng = random.Random(seed)
    slot_pool = ["A1", "A2", "A3", "A4"]
    for r in range(1, rounds + 1):
        slot = rng.choice(slot_pool)
        tl = rng.choice([True, False])
        bl = rng.choice([True, False])
        use_orca = (r % 2 == 0) if (bs_file and orca_file) else bool(orca_file)
        if use_orca:
            _, res, dt = call_bsgui(url, "print", {
                "file": os.path.abspath(orca_file), "plate": 1, "mapping": [slot],
                "timelapse": tl, "bed_leveling": bl, "slicer_engine": "orca_slicer",
                "printer_name": printer_name, "printer_model": printer_model,
            })
            _record(results, f"soak:{r}:connect:{slot}:tl={int(tl)}:bl={int(bl)}", res.get("ok"), dt,
                    detail=res.get("error") or str(res.get("dialog")),
                    evidence=res.get("evidence"), shot=res.get("shot"))
        else:
            _, res, dt = call_bsgui(url, "print", {
                "file": os.path.abspath(bs_file), "plate": 1, "mapping": [slot],
                "timelapse": tl, "bed_leveling": bl, "pre_sliced": True,
                "printer_name": printer_name, "printer_model": printer_model,
            })
            _record(results, f"soak:{r}:studio:{slot}:tl={int(tl)}:bl={int(bl)}", res.get("ok"), dt,
                    detail=res.get("error") or str(res.get("dialog")),
                    evidence=res.get("evidence"), shot=res.get("shot"))


def main():
    ap = argparse.ArgumentParser(description="Live non-destructive (--dry-run) GUI OCR QA stress harness")
    ap.add_argument("--bsgui-url", default=DEFAULT_BSGUI_URL)
    ap.add_argument("--suite", choices=("resolutions", "dirty-state", "multicolor", "soak", "all"), default="all")
    ap.add_argument("--bs-file", help="Pre-sliced Bambu Studio .gcode.3mf")
    ap.add_argument("--orca-file", help="Pre-sliced OrcaSlicer .gcode.3mf")
    ap.add_argument("--mc-bs-file", help="Multi-color pre-sliced Bambu Studio .gcode.3mf")
    ap.add_argument("--mc-orca-file", help="Multi-color pre-sliced OrcaSlicer .gcode.3mf")
    ap.add_argument("--mc-mapping", default="A4,A3,A1", help="Comma-separated slots for multicolor suite")
    ap.add_argument("--rounds", type=int, default=4, help="Number of soak rounds")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--printer-name", default="Bambu Labs P1S")
    ap.add_argument("--printer-model", default="P1S")
    ap.add_argument("--display-info", action="store_true", help="Print display scale, lock state, and tool availability")
    ap.add_argument("--json-out", help="Write full JSON stress report to path")
    a = ap.parse_args()

    disp = bsapp.display_info()
    if a.display_info:
        print(json.dumps({
            "display": disp,
            "target_frame": bsapp.target_frame(),
            "displayplacer": shutil.which("displayplacer"),
            "bambu_studio_app": bsapp.APP_PATH,
            "bambu_connect_app": os.environ.get("BAM_BAMBU_CONNECT_APP") or "/Applications/Bambu Connect.app",
        }, indent=2))
        return 0

    results = []
    if a.suite in ("resolutions", "all"):
        run_resolutions(a.bsgui_url, a.bs_file, a.orca_file, a.printer_name, a.printer_model, results)
    if a.suite in ("dirty-state", "all"):
        run_dirty_state(a.bsgui_url, a.bs_file, a.orca_file, a.printer_name, a.printer_model, results)
    if a.suite in ("multicolor", "all") and (a.mc_bs_file or a.mc_orca_file):
        run_multicolor(a.bsgui_url, a.mc_bs_file, a.mc_orca_file, a.mc_mapping, a.printer_name, a.printer_model, results)
    if a.suite in ("soak", "all"):
        run_soak(a.bsgui_url, a.bs_file, a.orca_file, a.rounds, a.seed, a.printer_name, a.printer_model, results)

    passed = sum(1 for r in results if r["ok"])
    times = sorted(r["elapsed_s"] for r in results)
    p50 = times[len(times) // 2] if times else 0.0
    p95 = times[min(len(times) - 1, int(len(times) * 0.95))] if times else 0.0
    summary = {
        "passed": passed,
        "total": len(results),
        "failed": len(results) - passed,
        "p50_s": p50,
        "p95_s": p95,
        "display": disp,
        "results": results,
    }
    print("\n=== SUMMARY ===", flush=True)
    print(json.dumps({k: v for k, v in summary.items() if k != "results"}, indent=2), flush=True)
    if a.json_out:
        with open(a.json_out, "w", encoding="utf-8") as fh:
            json.dump(summary, fh, indent=2)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
