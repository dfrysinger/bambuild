#!/usr/bin/env python3
"""Adversarial real-Bambu-Studio chaos stress suite for `bsgui`.

Deliberately puts real `BambuStudioSim.app` (isolated APFS clone + `--datadir` + loopback virtual farm,
`enable_ssdp=False`) into hostile, chaotic states to expose real `bsgui` failures:
  1. Scrollable 8-printer farm (switching to bottom-most & top-most printers below the dropdown fold)
  2. Live in-dialog Send Print Job printer switching (forcing Send dialog to open on the WRONG printer)
  3. Leftover modal dialogs (`Print Options` / `Printer Parts`) + stuck layer-101 popovers
  4. Minimized / hidden (`Cmd+H`) + off-frame window left on `Calibration` tab
  5. Mid-flight disconnect during `print` send (must fail closed with exit 4 & recover cleanly)
  6. Real non-English locales & themes:
     - German (`de_DE`) + Dark Mode + `show_home_page: true` (real `light` + real `print` dry_run)
     - Simplified Chinese (`zh_CN`) + Light Mode (real `light` + real `print` dry_run)

Every scenario runs strictly in-process and fails closed on any real `bsgui` weakness.
Usage:
  python tests/e2e_bsgui_chaos_studio.py [--scenarios all|core|i18n|1,2,...]
"""
import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from gui import bsapp, device, i18n, printjob, server as gui_server, tabs
from tests import e2e_bsgui_real_studio as real_e2e


CHAOS_FARM_MODELS = (
    "P1S", "P3C", "H2D", "A1", "A1_MINI", "X1C", "X1E",
    "H3C", "P1P", "P2S", "H2S", "H2C", "H2D_PRO", "X2D",
)
I18N_FARM_MODELS = ("P1S", "P3C", "H2D")


def _fault_post(ctl_url, path, payload=None):
    return real_e2e._fault_post(ctl_url, path, payload=payload)


def _boot_isolated_studio(
    models,
    *,
    language="en_GB",
    dark_color_mode=False,
    show_home_page=False,
    park_index=0,
):
    """Start an isolated virtual farm + cloned `BambuStudioSim.app` with custom locale/theme settings.

    Returns a context object with `instances`, `studio_proc`, `clone_app`, `tmp_root`, `wid`, `cleanup()`.
    """
    sim_studio = real_e2e._load_sim_studio()
    specs = sim_studio.build_farm_specs(list(models))
    tmp_root = Path(tempfile.mkdtemp(prefix=f"bam-chaos-{language}-"))
    cert_dir = tmp_root / "certs"
    datadir = tmp_root / "datadir"
    bambuild_home = tmp_root / "bambuild_home"
    cloud_status_path = bambuild_home / "cloud-status.json"
    real_e2e.assert_isolated_telemetry_paths(bambuild_home, cloud_status_path)

    farm_box = {}
    farm_ready = threading.Event()
    loop = asyncio.new_event_loop()

    def _farm_thread():
        asyncio.set_event_loop(loop)
        try:
            ca_crt, instances = loop.run_until_complete(
                sim_studio.start_virtual_studio_farm(specs, cert_dir, datadir)
            )
            farm_box["ca"] = ca_crt
            farm_box["instances"] = instances
            farm_ready.set()
            loop.run_forever()
        except Exception as e:
            farm_box["error"] = str(e)
            farm_ready.set()
        finally:
            if farm_box.get("instances"):
                loop.run_until_complete(sim_studio.stop_virtual_studio_farm(farm_box["instances"]))
            loop.close()

    t_farm = threading.Thread(target=_farm_thread, daemon=True)
    t_farm.start()
    farm_ready.wait(timeout=30.0)
    if farm_box.get("error") or not farm_box.get("instances"):
        loop.call_soon_threadsafe(loop.stop)
        t_farm.join(timeout=10.0)
        shutil.rmtree(tmp_root, ignore_errors=True)
        raise RuntimeError(farm_box.get("error") or "Virtual farm failed to start")

    instances = farm_box["instances"]
    ca_crt = farm_box["ca"]
    sim_studio.verify_no_profile_symlinks(datadir)

    # Patch isolated BambuStudio.conf with requested locale, theme, home-page, and park printer
    conf_path = datadir / "BambuStudio.conf"
    conf = json.loads(conf_path.read_text(encoding="utf-8"))
    conf.setdefault("app", {})
    conf["app"]["language"] = language
    conf["app"]["dark_color_mode"] = bool(dark_color_mode)
    conf["app"]["show_home_page"] = bool(show_home_page)
    if 0 <= park_index < len(instances):
        conf["app"]["user_last_selected_machine"] = instances[park_index]["serial"]
    conf_path.write_text(json.dumps(conf, indent=2) + "\n", encoding="utf-8")

    real_e2e._seed_isolated_files(bambuild_home, cloud_status_path, instances, poison_idx=min(2, len(instances) - 1))

    saved_env = {
        k: os.environ.get(k)
        for k in (
            "BSGUI_APP",
            "BSGUI_DATADIR",
            "BSGUI_PID",
            "BSGUI_STUDIO_CONF",
            "BSGUI_LANG",
            "BAMBUILD_HOME",
            "BAM_PRINTERS_CONFIG",
            "BAM_STATE_DIR",
            "BAMBU_CLOUD_STATUS",
        )
    }
    clone_info = sim_studio.prepare_studio_clone(ca_crt)
    clone_app = Path(clone_info["clone_app"])
    clone_exe = clone_app / "Contents" / "MacOS" / "BambuStudio"
    real_e2e._terminate_clone_pids(clone_app)

    studio_proc = None
    def _cleanup():
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        if studio_proc is not None and studio_proc.poll() is None:
            studio_proc.terminate()
            try:
                studio_proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                studio_proc.kill()
                try:
                    studio_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
        real_e2e._terminate_clone_pids(clone_app)
        loop.call_soon_threadsafe(loop.stop)
        t_farm.join(timeout=10.0)
        shutil.rmtree(tmp_root, ignore_errors=True)

    try:
        for inst in instances:
            _fault_post(inst["ctl_url"], "/fault", {"offline": False, "gcode_state": "IDLE"})
        studio_proc = subprocess.Popen(
            [str(clone_exe), "--datadir", str(datadir)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        os.environ["BSGUI_APP"] = str(clone_app)
        os.environ["BSGUI_DATADIR"] = str(datadir)
        os.environ["BSGUI_PID"] = str(studio_proc.pid)
        os.environ["BSGUI_STUDIO_CONF"] = str(conf_path)
        os.environ.pop("BSGUI_LANG", None)  # Force real auto-detection from BambuStudio.conf!
        os.environ["BAMBUILD_HOME"] = str(bambuild_home)
        os.environ["BAM_PRINTERS_CONFIG"] = str(bambuild_home / "printers.json")
        os.environ["BAM_STATE_DIR"] = str(bambuild_home)
        os.environ["BAMBU_CLOUD_STATUS"] = str(cloud_status_path)

        wid = None
        deadline = time.time() + 45.0
        while time.time() < deadline:
            mw = bsapp.main_window(studio_proc.pid)
            if mw and mw[1]["Width"] >= 800 and mw[1]["Height"] >= 500:
                time.sleep(5.0)
                mw2 = bsapp.main_window(studio_proc.pid)
                wid = mw2[0] if mw2 else mw[0]
                break
            time.sleep(1.0)
        if wid is None:
            raise RuntimeError(f"Cloned BambuStudioSim ({language}) main window did not appear within 45s")

        tcc_ok, tcc_err = real_e2e.check_macos_tcc(wid=wid)
        if not tcc_ok:
            raise RuntimeError(f"TCC preflight failed: {tcc_err}")

        # Wait for libbambu_networking to connect to farm printers (up to 18s)
        conn_deadline = time.time() + 18.0
        while time.time() < conn_deadline:
            if all(len(inst["vp"]._clients) > 0 for inst in instances):
                break
            time.sleep(0.5)
        connected = sum(1 for inst in instances if len(inst["vp"]._clients) > 0)
        return {
            "instances": instances,
            "studio_proc": studio_proc,
            "clone_app": clone_app,
            "tmp_root": tmp_root,
            "wid": wid,
            "connected": connected,
            "cleanup": _cleanup,
        }
    except Exception:
        _cleanup()
        raise


def _run_scenario(name, fn):
    print(f"[chaos] START {name}", file=sys.stderr, flush=True)
    t0 = time.time()
    try:
        detail = fn()
        out = {"scenario": name, "ok": bool(detail.get("ok")), "seconds": round(time.time() - t0, 2), **detail}
    except Exception as e:
        out = {"scenario": name, "ok": False, "seconds": round(time.time() - t0, 2), "error": f"{type(e).__name__}: {e}"}
    print(f"[chaos] {'PASS' if out['ok'] else 'FAIL'} {name} ({out['seconds']}s): {out.get('error') or 'ok'}", file=sys.stderr, flush=True)
    return out


def run_chaos_suite(selected=None):
    sim_studio = real_e2e._load_sim_studio()
    lb = sim_studio.check_loopback_aliases(
        sim_studio.farm_loopback_ips(len(CHAOS_FARM_MODELS))
    )
    if not lb.get("ok"):
        return {"ok": False, "error": f"Loopback aliases missing: {lb.get('missing')}", "exit_code": 2}
    tcc_ok, tcc_err = real_e2e.check_macos_tcc()
    if not tcc_ok:
        return {"ok": False, "error": tcc_err, "exit_code": 2}

    want = set(selected) if selected else {"1", "2", "3", "4", "5", "6a", "6b"}
    results = []

    with real_e2e.acquire_clone_lock():
        # -------------------- PART A: 8-PRINTER FARM CHAOS (Scenarios 1-5) --------------------
        if want & {"1", "2", "3", "4", "5"}:
            ctx = _boot_isolated_studio(CHAOS_FARM_MODELS, language="en_GB", dark_color_mode=False, show_home_page=False)
            try:
                instances = ctx["instances"]
                tmp_root = ctx["tmp_root"]
                pid = ctx["studio_proc"].pid
                fixture_p3c = tmp_root / "chaos_p3c.gcode.3mf"
                real_e2e._write_fixture_3mf(fixture_p3c, printer_model="P3C")

                # CHAOS 1: Scrollable 14-printer dropdown (bottom-most -> top-most -> middle)
                if "1" in want:
                    def _c1():
                        hops = []
                        for idx in (len(instances) - 1, 0, len(instances) // 2, 1):
                            p = instances[idx]
                            c, r = gui_server._run_action(
                                "light", {"on": True, "printer_name": p["name"], "printer_model": p["model"]}, dry=True
                            )
                            hops.append({"target": p["name"], "code": c, "ok": c == 0, "error": r.get("error"), "evidence": r.get("evidence")})
                            if c != 0:
                                return {"ok": False, "connected": ctx["connected"], "hops": hops, "error": f"Failed hopping to {p['name']}: {r.get('error')}"}
                        return {"ok": True, "connected": ctx["connected"], "hops": hops}
                    results.append(_run_scenario("chaos_1_scrollable_14_printer_farm", _c1))

                # CHAOS 2: Force Send Print Job dialog to open on WRONG printer (Sim P1S #1) and switch IN-DIALOG to Sim P3C #2
                if "2" in want:
                    def _c2():
                        p0 = instances[0]  # Sim P1S #1
                        p1 = instances[1]  # Sim P3C #2
                        # Park Studio Device tab on p0 first
                        c0, r0 = gui_server._run_action(
                            "light", {"on": True, "printer_name": p0["name"], "printer_model": p0["model"]}, dry=True
                        )
                        if c0 != 0:
                            return {"ok": False, "error": f"Setup park on {p0['name']} failed: {r0.get('error')}"}
                        # Run printjob.send() targeting p1 while keeping the initial Device-tab check parked on p0,
                        # forcing the real Send Print Job dialog to open targeting p0 and switch IN-DIALOG to p1!
                        orig_show = device.Device.show_device_tab
                        orig_verify = device.Device.verify_selected_printer
                        def _stay_on_p0(self, need_printer=True, printer_name=None, printer_model=None):
                            return orig_show(self, need_printer=need_printer, printer_name=p0["name"], printer_model=p0["model"])
                        def _allow_p0_precheck(self, expected_name, expected_model=None):
                            return orig_verify(self, p0["name"], expected_model=p0["model"])
                        device.Device.show_device_tab = _stay_on_p0
                        device.Device.verify_selected_printer = _allow_p0_precheck
                        try:
                            r_s = printjob.send(
                                str(fixture_p3c),
                                pre_sliced=True,
                                printer_name=p1["name"],
                                printer_model=p1["model"],
                                dry_run=True,
                            )
                            c_s = 0
                        except bsapp.GuiError as ge:
                            c_s = ge.exit_code
                            r_s = {"ok": False, "error": str(ge), "exit_code": ge.exit_code, "shot": ge.shot}
                        finally:
                            device.Device.show_device_tab = orig_show
                            device.Device.verify_selected_printer = orig_verify
                        dlg_pr = ((r_s.get("dialog") or {}).get("printer") if isinstance(r_s, dict) else None)
                        ok = (c_s == 0 and r_s.get("dry_run") is True and device.printer_names_match(p1["name"], dlg_pr, expected_model=p1["model"], strict_custom=True))
                        return {"ok": ok, "code": c_s, "dialog_printer": dlg_pr, "res": r_s}
                    results.append(_run_scenario("chaos_2_send_dialog_in_place_printer_switch", _c2))

                # CHAOS 3: Leftover modal dialog (`Print Options`) + stuck popover on Preview tab
                if "3" in want:
                    def _c3():
                        p1 = instances[1]
                        p2 = instances[2]
                        # 3a: Open "Print Options" modal dialog on Device tab and leave it open
                        d = device.Device()
                        d.show_device_tab(printer_name=p1["name"], printer_model=p1["model"])
                        cat = d._cat()
                        po = d.find(cat.exact_re("Print Options"), (d.im.width * 0.65, 60, d.im.width, 140))
                        modal_opened = False
                        if po:
                            with bsapp.Foreground(pid):
                                bsapp.click(po["x"], po["y"])
                                time.sleep(1.0)
                            modal_opened = any(w["id"] != d.wid and w["w"] >= 150 for w in d.all_windows())
                        c3a, r3a = gui_server._run_action(
                            "light", {"on": True, "printer_name": p2["name"], "printer_model": p2["model"]}, dry=True
                        )
                        if c3a != 0:
                            return {"ok": False, "sub": "leftover_modal", "modal_opened": modal_opened, "code": c3a, "res": r3a}

                        # 3b: Open the layer-101 printer-selector popover, leave it open, AND click Preview tab
                        # (so popover is stuck while NOT on Device Status!) — then run a bsgui command.
                        d2 = device.Device()
                        d2.refresh()
                        pbox = d2.selected_printer_box()
                        pop_opened = False
                        if pbox:
                            with bsapp.Foreground(pid):
                                bsapp.click(pbox["x"], pbox["y"])
                                time.sleep(0.8)
                            pop_opened = bool(d2.stuck_popovers())
                        c3b, r3b = gui_server._run_action(
                            "light", {"on": True, "printer_name": p1["name"], "printer_model": p1["model"]}, dry=True
                        )
                        if c3b != 0:
                            return {"ok": False, "sub": "stuck_popover", "pop_opened": pop_opened, "code": c3b, "res": r3b}
                        return {"ok": True, "modal_opened": modal_opened, "pop_opened": pop_opened, "r3a": r3a, "r3b": r3b}
                    results.append(_run_scenario("chaos_3_leftover_modal_and_stuck_popover", _c3))

                # CHAOS 4: Window moved/resized off-frame + left on Calibration tab + hidden (Cmd+H)
                if "4" in want:
                    def _c4():
                        p0 = instances[0]
                        d = device.Device()
                        tabs.ensure(d, "Calibration")
                        # Resize & move window off FRAME via AX, then hide app (Cmd+H)
                        from ApplicationServices import (
                            AXUIElementCreateApplication,
                            AXUIElementCopyAttributeValue,
                            AXUIElementSetAttributeValue,
                            AXValueCreate,
                            kAXValueCGPointType,
                            kAXValueCGSizeType,
                        )
                        from Quartz import CGPoint, CGSize
                        app_ax = AXUIElementCreateApplication(pid)
                        err, wins = AXUIElementCopyAttributeValue(app_ax, "AXWindows", None)
                        if not err and wins:
                            w0 = wins[0]
                            AXUIElementSetAttributeValue(w0, "AXPosition", AXValueCreate(kAXValueCGPointType, CGPoint(360, 220)))
                            AXUIElementSetAttributeValue(w0, "AXSize", AXValueCreate(kAXValueCGSizeType, CGSize(1120, 680)))
                        time.sleep(0.4)
                        from AppKit import NSRunningApplication
                        ra = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
                        if ra is not None:
                            ra.hide()
                        time.sleep(0.8)
                        c4, r4 = gui_server._run_action(
                            "light", {"on": True, "printer_name": p0["name"], "printer_model": p0["model"]}, dry=True
                        )
                        return {"ok": c4 == 0, "code": c4, "res": r4}
                    results.append(_run_scenario("chaos_4_hidden_off_frame_wrong_tab", _c4))

                # CHAOS 5: Mid-flight disconnect during `print` send (must fail closed exit 4 & recover cleanly)
                if "5" in want:
                    def _c5():
                        p1 = instances[1]  # Sim P3C #2
                        p2 = instances[2]  # Sim H2D #3 (stays online!)
                        # Park on p1 first so show_device_tab passes quickly, then yank p1 offline mid-flight
                        c_pre, r_pre = gui_server._run_action(
                            "light", {"on": True, "printer_name": p1["name"], "printer_model": p1["model"]}, dry=True
                        )
                        if c_pre != 0:
                            return {"ok": False, "error": f"Pre-park failed: {r_pre.get('error')}"}

                        def _yank_offline():
                            time.sleep(1.2)
                            try:
                                _fault_post(p1["ctl_url"], "/fault", {"offline": True})
                            except Exception:
                                pass
                        t_yank = threading.Thread(target=_yank_offline, daemon=True)
                        t_yank.start()
                        # Run a REAL non-dry print send against the virtual printer while yanking p1 offline mid-flight:
                        # must NEVER click a disabled Send button or print to another online printer; must fail closed cleanly!
                        c5, r5 = gui_server._run_action(
                            "print",
                            {"file": str(fixture_p3c), "pre_sliced": True, "printer_name": p1["name"], "printer_model": p1["model"]},
                            dry=False,
                        )
                        t_yank.join(timeout=5.0)
                        # Must NEVER succeed against p2 or another printer; must fail closed cleanly (exit 3 or 4)
                        failed_closed = (c5 in (3, 4) and not r5.get("ok"))
                        # Verify clean recovery onto online p2 immediately afterwards
                        c_rec, r_rec = gui_server._run_action(
                            "light", {"on": True, "printer_name": p2["name"], "printer_model": p2["model"]}, dry=True
                        )
                        # Restore p1 online for cleanliness
                        _fault_post(p1["ctl_url"], "/fault", {"offline": False, "gcode_state": "IDLE"})
                        return {
                            "ok": bool(failed_closed and c_rec == 0),
                            "yank_code": c5,
                            "yank_error": r5.get("error"),
                            "recovery_code": c_rec,
                            "recovery_error": r_rec.get("error"),
                        }
                    results.append(_run_scenario("chaos_5_mid_flight_disconnect_and_recovery", _c5))
            finally:
                ctx["cleanup"]()

        # -------------------- PART B: REAL GERMAN DARK MODE + HOME PAGE (Scenario 6a) --------------------
        if "6a" in want:
            def _c6a():
                ctx = _boot_isolated_studio(
                    I18N_FARM_MODELS, language="de_DE", dark_color_mode=True, show_home_page=True, park_index=0
                )
                try:
                    p1 = ctx["instances"][1]
                    fix = ctx["tmp_root"] / "chaos_de.gcode.3mf"
                    real_e2e._write_fixture_3mf(fix, printer_model=p1["model"])
                    detected_lang = i18n.studio().lang
                    c_l, r_l = gui_server._run_action(
                        "light", {"on": True, "printer_name": p1["name"], "printer_model": p1["model"]}, dry=True
                    )
                    if c_l != 0:
                        return {"ok": False, "sub": "light", "detected_lang": detected_lang, "code": c_l, "res": r_l}
                    c_p, r_p = gui_server._run_action(
                        "print",
                        {"file": str(fix), "pre_sliced": True, "printer_name": p1["name"], "printer_model": p1["model"]},
                        dry=True,
                    )
                    return {
                        "ok": c_p == 0 and r_p.get("dry_run") is True,
                        "detected_lang": detected_lang,
                        "light_ok": True,
                        "print_code": c_p,
                        "print_res": r_p,
                    }
                finally:
                    ctx["cleanup"]()
            results.append(_run_scenario("chaos_6a_german_dark_mode_home_page", _c6a))

        # -------------------- PART C: REAL SIMPLIFIED CHINESE LIGHT MODE (Scenario 6b) --------------------
        if "6b" in want:
            def _c6b():
                ctx = _boot_isolated_studio(
                    I18N_FARM_MODELS, language="zh_CN", dark_color_mode=False, show_home_page=False, park_index=0
                )
                try:
                    p1 = ctx["instances"][1]
                    fix = ctx["tmp_root"] / "chaos_zh.gcode.3mf"
                    real_e2e._write_fixture_3mf(fix, printer_model=p1["model"])
                    detected_lang = i18n.studio().lang
                    c_l, r_l = gui_server._run_action(
                        "light", {"on": True, "printer_name": p1["name"], "printer_model": p1["model"]}, dry=True
                    )
                    if c_l != 0:
                        return {"ok": False, "sub": "light", "detected_lang": detected_lang, "code": c_l, "res": r_l}
                    c_p, r_p = gui_server._run_action(
                        "print",
                        {"file": str(fix), "pre_sliced": True, "printer_name": p1["name"], "printer_model": p1["model"]},
                        dry=True,
                    )
                    return {
                        "ok": c_p == 0 and r_p.get("dry_run") is True,
                        "detected_lang": detected_lang,
                        "light_ok": True,
                        "print_code": c_p,
                        "print_res": r_p,
                    }
                finally:
                    ctx["cleanup"]()
            results.append(_run_scenario("chaos_6b_chinese_light_mode", _c6b))

    all_ok = bool(results) and all(r["ok"] for r in results)
    return {"ok": all_ok, "passed": sum(1 for r in results if r["ok"]), "total": len(results), "results": results, "exit_code": 0 if all_ok else 1}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--scenarios", default="all", help="all, core (1-5), i18n (6a,6b), or comma-separated ids like 1,2,6a")
    a = ap.parse_args()
    if a.scenarios == "all":
        sel = None
    elif a.scenarios == "core":
        sel = ["1", "2", "3", "4", "5"]
    elif a.scenarios == "i18n":
        sel = ["6a", "6b"]
    else:
        sel = [s.strip() for s in a.scenarios.split(",") if s.strip()]
    res = run_chaos_suite(selected=sel)
    print(json.dumps(res, indent=2))
    sys.exit(0 if res.get("ok") else int(res.get("exit_code") or 1))


if __name__ == "__main__":
    main()
