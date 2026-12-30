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
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

REPO = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from gui import bambu_connect, bsapp, i18n

DEFAULT_BSGUI_URL = os.environ.get("BSGUI_URL") or "http://127.0.0.1:8011"
RESOLUTION_MATRIX = (
    (0, 30, 1280, 800),
    (0, 30, 1440, 900),
    (0, 30, 1512, 982),
    (0, 30, 1920, 964),
)
# Representative set hitting every distinct writing system & locale behavior in Bambu Studio
SCRIPT_FAMILY_LANGS = ("de", "fr", "es", "hu", "ru", "zh_CN", "zh_TW", "ja", "ko", "th", "vi", "el")
_CONF_LOCALE_MAP = {
    "cs": "cs_CZ", "de": "de_DE", "el": "el_GR", "en": "en_US", "es": "es_ES",
    "fr": "fr_FR", "hu": "hu_HU", "id": "id_ID", "it": "it_IT", "ja": "ja_JP",
    "ko": "ko_KR", "nl": "nl_NL", "pl": "pl_PL", "pt_BR": "pt_BR", "ro": "ro_RO",
    "ru": "ru_RU", "sv": "sv_SE", "th": "th_TH", "tr": "tr_TR", "uk": "uk_UA",
    "vi": "vi_VN", "zh_CN": "zh_CN", "zh_TW": "zh_TW",
}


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


def _parse_frame_list(spec):
    if not spec:
        return [(0, 30, 1280, 800), (0, 30, 1920, 964)]
    out = []
    for part in str(spec).split(","):
        p = part.strip().lower()
        if not p:
            continue
        if "x" in p:
            w, h = p.split("x", 1)
            out.append((0, 30, int(w), int(h)))
        else:
            raise ValueError(f"invalid frame spec {p!r}; expected WxH (e.g. 1280x800)")
    return out or [(0, 30, 1280, 800), (0, 30, 1920, 964)]


def _atomic_write_text(path, text):
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def run_languages(url, bs_file, orca_file, langs_spec, lang_frames_spec, printer_name, printer_model, results):
    """Live non-destructive language x window-size sweep on Bambu Studio and Bambu Connect.

    Backs up `BambuStudio.conf`, switches Bambu Studio through each language and window size,
    verifies unsupported non-Latin locales (e.g. Greek `el`) fail closed cleanly, sweeps
    Bambu Connect in `zh` across the same window sizes, and restores both apps to English in `finally:`.
    """
    frames = _parse_frame_list(lang_frames_spec)
    avail_studio = i18n.studio_available_languages()
    if langs_spec == "all":
        studio_langs = [l for l in avail_studio if l != "en"]
    elif langs_spec == "scripts":
        studio_langs = [l for l in SCRIPT_FAMILY_LANGS if l in avail_studio]
    else:
        studio_langs = [s.strip() for s in str(langs_spec).split(",") if s.strip()]

    conf_p = os.path.expanduser(os.environ.get("BSGUI_STUDIO_CONF") or i18n.DEFAULT_STUDIO_CONF)
    if bs_file and studio_langs and os.path.isfile(conf_p):
        bak_p = conf_p + ".bak"
        if os.path.isfile(bak_p):
            # Preserve existing backup from an interrupted earlier run, and save current live conf too.
            try:
                with open(conf_p, "r", encoding="utf-8") as cfh:
                    live_raw = cfh.read()
                safety_p = f"{conf_p}.pre_sweep_{int(time.time())}.bak"
                _atomic_write_text(safety_p, live_raw)
                print(f"[stress_test_gui] WARNING: leftover {bak_p} found; saved current conf to {safety_p}", file=sys.stderr)
            except OSError:
                pass
            with open(bak_p, "r", encoding="utf-8") as fh:
                orig_conf_raw = fh.read()
        else:
            with open(conf_p, "r", encoding="utf-8") as fh:
                orig_conf_raw = fh.read()
            _atomic_write_text(bak_p, orig_conf_raw)
        try:
            for idx, lang in enumerate(studio_langs):
                conf_code = _CONF_LOCALE_MAP.get(lang, lang)
                cat = i18n.studio(lang=lang)
                bsapp.quit_app(timeout=30)
                time.sleep(1.5)
                cfg = json.loads(orig_conf_raw)
                cfg.setdefault("app", {})["language"] = conf_code
                _atomic_write_text(conf_p, json.dumps(cfg, indent=4))
                bsapp.ensure_running(timeout=90)
                time.sleep(3.0)

                if not cat.vision_info.get("supported"):
                    _, res, dt = call_bsgui(url, "light", {
                        "on": True, "printer_name": printer_name, "printer_model": printer_model,
                    })
                    ok_fail_closed = (not res.get("ok")) and ("not supported" in str(res.get("error") or "").lower())
                    _record(results, f"lang:{lang}:bambu_studio:fail_closed", ok_fail_closed, dt,
                            detail=res.get("error"))
                    continue

                slot = ("A1", "A2", "A3", "A4")[idx % 4]
                tl = bool(idx % 2 == 0)
                bl = not tl
                for frame in frames:
                    flabel = f"{frame[2]}x{frame[3]}"
                    _, res_l, dt_l = call_bsgui(url, "light", {
                        "on": True, "printer_name": printer_name, "printer_model": printer_model,
                        "frame": list(frame),
                    })
                    _record(results, f"lang:{lang}:{flabel}:studio:light", res_l.get("ok"), dt_l,
                            detail=res_l.get("error") or f"would_click={res_l.get('would_click')}",
                            evidence=res_l.get("evidence"), shot=res_l.get("shot"))
                    _, res_p, dt_p = call_bsgui(url, "print", {
                        "file": os.path.abspath(bs_file), "plate": 1, "mapping": [slot],
                        "timelapse": tl, "bed_leveling": bl, "pre_sliced": True,
                        "printer_name": printer_name, "printer_model": printer_model,
                        "frame": list(frame),
                    })
                    _record(results, f"lang:{lang}:{flabel}:studio:print", res_p.get("ok"), dt_p,
                            detail=res_p.get("error") or str(res_p.get("dialog")),
                            evidence=res_p.get("evidence"), shot=res_p.get("shot"))
        finally:
            try:
                bsapp.quit_app(timeout=30)
            except Exception:
                pass
            time.sleep(1.5)
            restore_raw = orig_conf_raw
            if os.path.isfile(bak_p):
                try:
                    with open(bak_p, "r", encoding="utf-8") as bfh:
                        restore_raw = bfh.read()
                except OSError:
                    pass
            restored_ok = False
            restore_err = None
            try:
                _atomic_write_text(conf_p, restore_raw)
                restored_ok = True
            except OSError as exc:
                restore_err = exc
                _record(results, "lang:restore_conf", False, 0.0,
                        detail=f"failed to restore {conf_p} (backup kept at {bak_p}): {exc}")
            if restored_ok:
                try:
                    if os.path.isfile(bak_p):
                        os.remove(bak_p)
                except OSError:
                    pass
            try:
                bsapp.ensure_running(timeout=90)
            except Exception:
                pass
            if restore_err is not None:
                raise restore_err

    # Bambu Connect live Chinese (`zh`) across all requested window sizes (then restore English)
    if orca_file and bambu_connect.is_available() and "zh" in i18n.connect_available_languages():
        app_c = bambu_connect.connect_app_path()
        try:
            bsapp.quit_app(app_path=app_c, timeout=15)
            subprocess.run(["/usr/bin/open", "-g", "-a", app_c, "--args",
                            "-AppleLanguages", "(zh-Hans)", "--lang=zh-CN"], check=True)
            for _ in range(30):
                pid_c = bsapp.app_pid(app_c)
                mw_c = bsapp.main_window(pid_c) if pid_c else None
                if mw_c and mw_c[1]["Width"] >= 800:
                    break
                time.sleep(0.5)
            time.sleep(4.0)
            for frame in frames:
                flabel = f"{frame[2]}x{frame[3]}"
                _, res_c, dt_c = call_bsgui(url, "print", {
                    "file": os.path.abspath(orca_file), "plate": 1, "mapping": ["A2"],
                    "timelapse": True, "bed_leveling": False, "slicer_engine": "orca_slicer",
                    "printer_name": printer_name, "printer_model": printer_model,
                    "frame": list(frame), "lang": "zh",
                })
                _record(results, f"lang:zh:{flabel}:connect:print", res_c.get("ok"), dt_c,
                        detail=res_c.get("error") or str(res_c.get("dialog")),
                        evidence=res_c.get("evidence"), shot=res_c.get("shot"))
        finally:
            try:
                bsapp.quit_app(app_path=app_c, timeout=15)
            except Exception:
                pass
            try:
                bsapp.ensure_running(app_path=app_c)
            except Exception:
                pass


def main():
    ap = argparse.ArgumentParser(description="Live non-destructive (--dry-run) GUI OCR QA stress harness")
    ap.add_argument("--bsgui-url", default=DEFAULT_BSGUI_URL)
    ap.add_argument("--suite", choices=("resolutions", "dirty-state", "multicolor", "soak", "languages", "all"), default="all")
    ap.add_argument("--bs-file", help="Pre-sliced Bambu Studio .gcode.3mf")
    ap.add_argument("--orca-file", help="Pre-sliced OrcaSlicer .gcode.3mf")
    ap.add_argument("--mc-bs-file", help="Multi-color pre-sliced Bambu Studio .gcode.3mf")
    ap.add_argument("--mc-orca-file", help="Multi-color pre-sliced OrcaSlicer .gcode.3mf")
    ap.add_argument("--mc-mapping", default="A4,A3,A1", help="Comma-separated slots for multicolor suite")
    ap.add_argument("--langs", default="scripts", help="Languages for --suite languages: 'scripts', 'all', or CSV (e.g. de,zh_CN,ja)")
    ap.add_argument("--lang-frames", default="1280x800,1920x964", help="Comma-separated WxH frames for --suite languages")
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
            "bambu_connect_app": bambu_connect.connect_app_path(),
            "studio_languages": i18n.studio_available_languages(),
            "connect_languages": i18n.connect_available_languages(),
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
    if a.suite == "languages":
        run_languages(a.bsgui_url, a.bs_file, a.orca_file, a.langs, a.lang_frames, a.printer_name, a.printer_model, results)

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
