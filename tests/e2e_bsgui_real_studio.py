#!/usr/bin/env python3
"""Tier 2 / Tier 3 Real Bambu Studio + Multi-Virtual-Printer E2E Verification Harness.

Drives the REAL `gui/server.py` -> `device.py` / `printjob.py` / `cloud.py` / `bsapp.py` stack
strictly in-process against an isolated APFS CoW test clone of BambuStudio.app (`BambuStudioSim.app`)
connected to N simultaneous `VirtualBambuPrinter` instances on loopback aliases `127.0.0.2..(1+N)`.

Safety & isolation invariants:
  - Holds an exclusive non-blocking `fcntl.flock` lock (`~/.bambuild/sim-studio-app/.lock`) for the
    entire clone run so no concurrent merge/nightly run can spawn a sibling from the same bundle.
  - NEVER touches `/Applications/BambuStudio.app` or `~/Library/Application Support/BambuStudio`
    (APFS CoW copies in temp `--datadir`, verified zero symlinks into live profile).
  - Isolates `BAMBUILD_HOME` and `BAMBU_CLOUD_STATUS` in temp directories and refuses to seed if
    either resolves to any live default path.
  - Disables SSDP (`enable_ssdp=False`) and privileged ports (`ftps_port=None, camera_rtsps_port=None`).
  - Runs an explicit macOS TCC Screen Recording + Accessibility preflight before any GUI click.

Usage:
  python tests/e2e_bsgui_real_studio.py --mode merge     # 3 contrasting models: P1S, P3C, H2D
  python tests/e2e_bsgui_real_studio.py --mode nightly   # all 16 MODEL_SPECS linear rotation chain
"""
import argparse
import asyncio
import contextlib
import importlib.machinery
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from bambu_core import platform_paths
from cloud import status_store
from gui import bsapp, cloud as gui_cloud, device, server as gui_server
from sim.virtual_printer import MODEL_SPECS

MERGE_MODELS = ("P1S", "P3C", "H2D")
RUNNER_LABEL = "com.bambuild.real-studio-test"
_JOB_ID_RE = re.compile(r"^[a-f0-9]{16,64}$")


def _runner_dir() -> Path:
    return Path.home() / ".bambuild" / "real-studio-runner"


def _has_screen_recording_access() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        import Quartz
        if hasattr(Quartz, "CGPreflightScreenCaptureAccess"):
            return bool(Quartz.CGPreflightScreenCaptureAccess())
    except Exception:
        pass
    return True


def _aqua_runner_loaded() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        r = subprocess.run(
            ["/bin/launchctl", "print", f"gui/{os.getuid()}/{RUNNER_LABEL}"],
            capture_output=True,
            timeout=5,
        )
        return r.returncode == 0
    except Exception:
        return False


def _delegate_via_aqua_runner(mode: str, preflight_only: bool = False) -> dict:
    """Delegate execution to the user-installed Aqua LaunchAgent (`com.bambuild.real-studio-test`).

    Used only when the caller's shell (e.g., tmux/SSH/agent/git hook) lacks macOS Screen Recording
    TCC attribution while the user's Aqua Python.app LaunchAgent is loaded. Passes ONLY `{job_id,
    mode, preflight_only}` — never arbitrary commands or paths.
    """
    rdir = _runner_dir()
    rdir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(rdir, 0o700)
    except OSError:
        pass

    import fcntl
    lock_path = rdir / ".dispatch.lock"
    with open(lock_path, "a+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        job_id = uuid.uuid4().hex
        req_path = rdir / "request.json"
        res_path = rdir / f"result-{job_id}.json"
        if res_path.exists():
            res_path.unlink()

        req_payload = {
            "job_id": job_id,
            "mode": mode,
            "preflight_only": bool(preflight_only),
            "requested_at": time.time(),
        }
        tmp_req = rdir / f"request.{job_id}.tmp"
        tmp_req.write_text(json.dumps(req_payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_req, req_path)

        kick = subprocess.run(
            ["/bin/launchctl", "kickstart", f"gui/{os.getuid()}/{RUNNER_LABEL}"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if kick.returncode != 0:
            return {
                "ok": False,
                "error": f"Failed to kickstart {RUNNER_LABEL}: {kick.stderr.strip() or kick.stdout.strip()}",
                "delegated_via": RUNNER_LABEL,
                "exit_code": 2,
            }

        timeout_s = 30.0 if preflight_only else (300.0 if mode == "merge" else 900.0)
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if res_path.is_file():
                try:
                    data = json.loads(res_path.read_text(encoding="utf-8"))
                except ValueError:
                    time.sleep(0.2)
                    continue
                try:
                    res_path.unlink()
                except OSError:
                    pass
                if isinstance(data, dict):
                    data.setdefault("delegated_via", RUNNER_LABEL)
                    return data
                return {
                    "ok": False,
                    "error": f"{RUNNER_LABEL} returned invalid result payload",
                    "delegated_via": RUNNER_LABEL,
                    "exit_code": 2,
                }
            time.sleep(0.5)

        err_tail = ""
        err_log = Path.home() / "Library" / "Logs" / "bambuild-real-studio-test.err"
        if err_log.is_file():
            try:
                err_tail = " | stderr: " + err_log.read_text(encoding="utf-8", errors="replace").strip()[-400:]
            except OSError:
                pass
        return {
            "ok": False,
            "error": f"Timed out waiting {int(timeout_s)}s for {RUNNER_LABEL} result{err_tail}",
            "delegated_via": RUNNER_LABEL,
            "exit_code": 2,
        }


def _run_runner_job() -> int:
    """Entry point executed inside the Aqua LaunchAgent (`--runner-job`)."""
    rdir = _runner_dir()
    req_path = rdir / "request.json"
    if not req_path.is_file():
        sys.stderr.write(f"[{RUNNER_LABEL}] No request.json found in {rdir}\n")
        return 2
    try:
        req = json.loads(req_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        sys.stderr.write(f"[{RUNNER_LABEL}] Invalid request.json: {e}\n")
        return 2

    job_id = str(req.get("job_id") or "")
    mode = str(req.get("mode") or "merge")
    preflight_only = bool(req.get("preflight_only", False))
    if not _JOB_ID_RE.fullmatch(job_id) or mode not in ("merge", "nightly"):
        sys.stderr.write(f"[{RUNNER_LABEL}] Rejected invalid job parameters\n")
        return 2

    try:
        res = run_real_studio_suite(mode=mode, preflight_only=preflight_only, allow_delegate=False)
    except Exception as e:
        res = {"ok": False, "error": f"Runner exception: {e}", "exit_code": 6}

    res_path = rdir / f"result-{job_id}.json"
    tmp_res = rdir / f"result-{job_id}.tmp"
    tmp_res.write_text(json.dumps(res, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_res, res_path)
    return 0 if res.get("ok") else int(res.get("exit_code") or 1)


def _load_sim_studio():
    loader = importlib.machinery.SourceFileLoader("bam_sim_studio", str(REPO / "bin" / "sim-studio"))
    return loader.load_module()


@contextlib.contextmanager
def acquire_clone_lock(lock_path=None):
    """Acquire an exclusive non-blocking flock across clone launch, validation, delivery, and teardown."""
    sim_studio = _load_sim_studio()
    with sim_studio.acquire_clone_lock(lock_path=lock_path) as lp:
        yield lp


def assert_isolated_telemetry_paths(bambuild_home: Path, cloud_status_path: Path):
    """Fail closed if isolated test paths resolve to any live user default location."""
    live_home = Path(os.path.expanduser("~/.bambuild")).resolve()
    live_statuses = {
        Path(platform_paths.default_cloud_status_file()).resolve(),
        Path(status_store.DEFAULT_STATUS_FILE).resolve(),
    }
    if not os.environ.get("BAMBU_CLOUD_STATUS"):
        live_statuses.add(Path(status_store.STATUS_FILE).resolve())
    got_home = Path(bambuild_home).resolve()
    got_status = Path(cloud_status_path).resolve()
    if got_home == live_home or live_home in got_home.parents:
        raise RuntimeError(f"Refusing to run: BAMBUILD_HOME resolves to live directory {live_home}")
    if got_status in live_statuses:
        raise RuntimeError(f"Refusing to seed: BAMBU_CLOUD_STATUS resolves to live status file {got_status}")
    return True


def check_macos_tcc(wid=None):
    """Wake display (if asleep), verify Accessibility & Screen Recording permissions in-process; return (ok, detail)."""
    if sys.platform != "darwin":
        return False, "Real Bambu Studio GUI tests require macOS"
    problems = []
    # Wake an asleep display via BamBuild's SSOT helper (caffeinate -u) and fail clearly if password-locked.
    try:
        bsapp.wake_display(hold_s=180)
        bsapp.ensure_unlocked()
    except Exception as e:
        problems.append(f"Display wake/unlock preflight failed ({e})")

    try:
        from ApplicationServices import AXIsProcessTrusted
        if not AXIsProcessTrusted():
            problems.append(
                "Accessibility permission missing for this process "
                "(grant in System Settings -> Privacy & Security -> Accessibility)"
            )
    except Exception as e:
        problems.append(f"Accessibility check unavailable: {e}")

    try:
        import Quartz
        if hasattr(Quartz, "CGPreflightScreenCaptureAccess") and not Quartz.CGPreflightScreenCaptureAccess():
            problems.append(
                "Screen Recording permission missing for this process "
                "(CGPreflightScreenCaptureAccess=False; grant in System Settings -> Privacy & Security -> "
                "Screen & System Audio Recording, or run 'bin/install-real-studio-runner' once to delegate "
                f"via Aqua LaunchAgent {RUNNER_LABEL})"
            )
    except Exception:
        pass

    if wid is not None and not problems:
        try:
            im = bsapp.capture(wid)
            if im is None or im.width < 100 or im.height < 100:
                problems.append(
                    "Screen Recording permission missing (blank/empty window capture; "
                    "grant in System Settings -> Privacy & Security -> Screen & System Audio Recording)"
                )
        except Exception as e:
            problems.append(
                f"Screen Recording preflight failed ({e}); "
                "grant in System Settings -> Privacy & Security -> Screen & System Audio Recording"
            )
    return (len(problems) == 0), "; ".join(problems)


def _terminate_clone_pids(clone_app: Path, timeout: float = 8.0):
    """Terminate any stray/orphan processes running the isolated BambuStudioSim.app clone."""
    pids = bsapp._all_bundle_pids(str(clone_app))
    if not pids:
        return
    for pid in pids:
        try:
            os.kill(pid, 15)
        except OSError:
            pass
    deadline = time.time() + timeout
    while time.time() < deadline:
        alive = bsapp._all_bundle_pids(str(clone_app))
        if not alive:
            return
        time.sleep(0.25)
    for pid in bsapp._all_bundle_pids(str(clone_app)):
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def _fault_post(ctl_url, path, payload=None):
    body = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        ctl_url.rstrip("/") + path,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read() or b"{}")


def _write_fixture_3mf(path: Path, printer_model: str = "P3C"):
    """Build a genuine Bambu Studio CLI-sliced `.gcode.3mf` (20x20x4 mm cube) so real Bambu Studio loads it."""
    from gui import slicer
    from workspace import assembly

    raw_src = path.parent / "sim_merge_box.3mf"
    v = [
        (118, 118, 0), (138, 118, 0), (138, 138, 0), (118, 138, 0),
        (118, 118, 4), (138, 118, 4), (138, 138, 4), (118, 138, 4),
    ]
    t = [
        (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
        (2, 3, 7), (2, 7, 6), (0, 4, 7), (0, 7, 3), (1, 2, 6), (1, 6, 5),
    ]
    assembly.write_assembly_3mf(
        [{"name": "SimCube", "vertices": v, "triangles": t, "color_hex": "#E86A24"}],
        str(raw_src),
    )
    res = slicer.slice_file(
        str(raw_src),
        out_path=str(path),
        min_save=True,
        printer_model=printer_model,
        timeout=90,
    )
    if not path.is_file():
        raise RuntimeError(f"Failed slicing real fixture 3MF: {res}")


def _seed_isolated_files(bambuild_home: Path, cloud_status_path: Path, farm_instances: list, poison_idx: int = 2):
    assert_isolated_telemetry_paths(bambuild_home, cloud_status_path)
    bambuild_home.mkdir(parents=True, exist_ok=True)
    printers_list = [
        {
            "id": inst["id"],
            "name": inst["name"],
            "model": inst["model"],
            "serial": inst["serial"],
            "ip": inst["ip"],
            "access_code": inst["access_code"],
        }
        for inst in farm_instances
    ]
    (bambuild_home / "printers.json").write_text(json.dumps({"printers": printers_list}, indent=2) + "\n", encoding="utf-8")

    # Seed poisoned telemetry for non-target printer `poison_idx` (RUNNING) to prove zero cross-printer bleed
    p_inst = farm_instances[min(poison_idx, len(farm_instances) - 1)]
    now = time.time()
    poison_doc = {
        "connected": True,
        "device_id": p_inst["serial"],
        "at": now,
        "token_expires_at": now + 86400 * 30,
        "print": {
            "dev_id": p_inst["serial"],
            "gcode_state": "RUNNING",
            "subtask_name": "poison_running.gcode.3mf",
            "layer_num": 5,
            "total_layer_num": 20,
        },
        "devices": {
            p_inst["serial"]: {
                "connected": True,
                "device_id": p_inst["serial"],
                "at": now,
                "print": {
                    "dev_id": p_inst["serial"],
                    "gcode_state": "RUNNING",
                    "subtask_name": "poison_running.gcode.3mf",
                    "layer_num": 5,
                    "total_layer_num": 20,
                },
            }
        },
    }
    cloud_status_path.parent.mkdir(parents=True, exist_ok=True)
    cloud_status_path.write_text(json.dumps(poison_doc, indent=2) + "\n", encoding="utf-8")


@contextlib.contextmanager
def boot_isolated_studio(
    models,
    *,
    prefix="bam-real-studio-",
    language=None,
    dark_color_mode=None,
    show_home_page=None,
    park_index=0,
    poison_idx=2,
    running_indices=(),
    connect_count=None,
    connect_timeout_s=18.0,
):
    """Single-source-of-truth context manager that boots an isolated loopback virtual farm + cloned
    `BambuStudioSim.app` (zero live-profile symlinks, pinned env vars, TCC preflight, orphan sweep,
    and guaranteed teardown in `finally`). Caller must hold `acquire_clone_lock()`.

    Yields `{"instances", "studio_proc", "clone_app", "tmp_root", "datadir", "wid", "connected"}`.
    """
    sim_studio = _load_sim_studio()
    specs = sim_studio.build_farm_specs(list(models))
    tmp_root = Path(tempfile.mkdtemp(prefix=prefix))
    cert_dir = tmp_root / "certs"
    datadir = tmp_root / "datadir"
    bambuild_home = tmp_root / "bambuild-home"
    cloud_status_path = bambuild_home / "cloud-status.json"
    assert_isolated_telemetry_paths(bambuild_home, cloud_status_path)

    loop = asyncio.new_event_loop()
    farm_ready = threading.Event()
    farm_box = {}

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
    studio_proc = None
    clone_app = None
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
    try:
        sim_studio.verify_no_profile_symlinks(datadir)

        conf_path = datadir / "BambuStudio.conf"
        if language is not None or dark_color_mode is not None or show_home_page is not None or park_index != 0:
            conf = json.loads(conf_path.read_text(encoding="utf-8"))
            conf.setdefault("app", {})
            if language is not None:
                conf["app"]["language"] = language
            if dark_color_mode is not None:
                conf["app"]["dark_color_mode"] = bool(dark_color_mode)
            if show_home_page is not None:
                conf["app"]["show_home_page"] = bool(show_home_page)
            if 0 <= park_index < len(instances):
                conf["app"]["user_last_selected_machine"] = instances[park_index]["serial"]
            conf_path.write_text(json.dumps(conf, indent=2) + "\n", encoding="utf-8")

        _seed_isolated_files(bambuild_home, cloud_status_path, instances, poison_idx=min(poison_idx, len(instances) - 1))

        clone_info = sim_studio.prepare_studio_clone(ca_crt)
        clone_app = Path(clone_info["clone_app"])
        clone_exe = clone_app / "Contents" / "MacOS" / "BambuStudio"
        _terminate_clone_pids(clone_app)

        # Keep all farm printers ONLINE during initial Studio boot so libbambu_networking discovers and
        # registers every configured LAN printer (enable_ssdp=False has no multicast discovery).
        running_set = set(running_indices)
        for idx, inst in enumerate(instances):
            if idx in running_set:
                _fault_post(
                    inst["ctl_url"],
                    "/fault",
                    {"offline": False, "gcode_state": "RUNNING", "layer_num": 5, "total_layer_num": 20},
                )
            else:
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
        os.environ.pop("BSGUI_LANG", None)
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
            raise RuntimeError("Cloned BambuStudioSim main window did not appear within 45s")

        tcc_ok, tcc_err = check_macos_tcc(wid=wid)
        if not tcc_ok:
            raise PermissionError(tcc_err)

        check_n = min(len(instances), connect_count if connect_count is not None else len(instances))
        conn_deadline = time.time() + float(connect_timeout_s)
        while time.time() < conn_deadline:
            if all(len(inst["vp"]._clients) > 0 for inst in instances[:check_n]):
                break
            time.sleep(0.5)
        connected = sum(1 for inst in instances if len(inst["vp"]._clients) > 0)

        yield {
            "instances": instances,
            "studio_proc": studio_proc,
            "clone_app": clone_app,
            "tmp_root": tmp_root,
            "datadir": datadir,
            "wid": wid,
            "connected": connected,
        }
    finally:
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
        if clone_app is not None:
            _terminate_clone_pids(clone_app)
        loop.call_soon_threadsafe(loop.stop)
        t_farm.join(timeout=10.0)
        shutil.rmtree(tmp_root, ignore_errors=True)


def run_real_studio_suite(mode="merge", preflight_only=False, allow_delegate=True):
    if sys.platform != "darwin":
        return {"ok": False, "error": "Real Bambu Studio suite requires macOS", "exit_code": 2}

    sim_studio = _load_sim_studio()
    models = list(MERGE_MODELS) if mode == "merge" else sorted(MODEL_SPECS.keys())
    specs = sim_studio.build_farm_specs(models)

    lb = sim_studio.check_loopback_aliases([s["ip"] for s in specs])
    if not lb["ok"]:
        return {
            "ok": False,
            "error": "Loopback aliases missing for real Bambu Studio multi-virtual-printer farm",
            "missing_ips": lb["missing"],
            "setup_cmd": lb["setup_cmd"],
            "exit_code": 2,
        }

    # If invoked from tmux/SSH/agent shell lacking Screen Recording TCC, delegate cleanly to the
    # user-installed Aqua LaunchAgent (which runs Python.app directly in the Aqua GUI session).
    if allow_delegate and not _has_screen_recording_access() and _aqua_runner_loaded():
        return _delegate_via_aqua_runner(mode=mode, preflight_only=preflight_only)

    # Pre-check TCC Accessibility & Screen Recording before launching anything
    ax_ok, ax_err = check_macos_tcc(wid=None)
    if not ax_ok:
        return {"ok": False, "error": ax_err, "exit_code": 2}

    if preflight_only:
        return {"ok": True, "preflight": True, "mode": mode, "models": models}

    results = []
    with acquire_clone_lock():
        try:
            with boot_isolated_studio(
                models,
                prefix=f"bam-real-studio-{mode}-",
                poison_idx=2,
                running_indices=(2,) if len(models) > 2 else (),
                connect_count=3,
                connect_timeout_s=15.0,
            ) as ctx:
                instances = ctx["instances"]
                tmp_root = ctx["tmp_root"]
                _fault_post(instances[0]["ctl_url"], "/fault", {"offline": True})
                time.sleep(2.5)

                # Scenario 1a: Parked on offline Printer 0 -> switch to online Printer 1 -> dry_run light
                p1 = instances[1]
                c1, r1 = gui_server._run_action(
                    "light", {"on": True, "printer_name": p1["name"], "printer_model": p1["model"]}, dry=True
                )
                results.append({"scenario": "offline_0_to_online_1_light_dry", "code": c1, "ok": c1 == 0, "res": r1})
                if c1 != 0:
                    return {
                        "ok": False,
                        "error": (
                            f"Real clone failed to switch from offline {instances[0]['name']} to {p1['name']} "
                            "(check SSDP-free dropdown population / Reframe Gate): " + str(r1.get("error"))
                        ),
                        "results": results,
                        "exit_code": c1,
                    }

                # Scenario 1b: Real dry_run Studio print on Printer 1 (exercises open_studio_file + Send dialog!)
                fixture_3mf = tmp_root / "sim_merge_gate.gcode.3mf"
                _write_fixture_3mf(fixture_3mf, printer_model=p1["model"])
                c1p, r1p = gui_server._run_action(
                    "print",
                    {"file": str(fixture_3mf), "pre_sliced": True, "printer_name": p1["name"], "printer_model": p1["model"]},
                    dry=True,
                )
                results.append({"scenario": "online_1_studio_print_dry", "code": c1p, "ok": c1p == 0, "res": r1p})
                if c1p != 0:
                    return {"ok": False, "error": f"Real clone dry_run print on {p1['name']} failed: {r1p.get('error')}", "results": results, "exit_code": c1p}

                # Scenario 1c: Switch Printer 1 -> Printer 2 (RUNNING at layer 5/20) and verify busy-state readback
                if len(instances) > 2:
                    p2 = instances[2]
                    c2b, r2b = gui_server._run_action(
                        "pause", {"printer_name": p2["name"], "printer_model": p2["model"]}, dry=True
                    )
                    busy_ok = (c2b == 0 and r2b.get("dry_run") is True)
                    results.append({"scenario": "online_1_to_busy_2_readback", "code": c2b, "ok": busy_ok, "res": r2b})
                    if not busy_ok:
                        return {"ok": False, "error": f"Real clone failed switching to busy {p2['name']}: {r2b.get('error')}", "results": results, "exit_code": c2b or 6}

                # Scenario 2: Flip Printer 1 OFFLINE via /fault -> verify fail-closed exit 4 even while Printer 2 is online
                _fault_post(p1["ctl_url"], "/fault", {"offline": True})
                time.sleep(2.0)
                c2, r2 = gui_server._run_action(
                    "light", {"on": True, "printer_name": p1["name"], "printer_model": p1["model"]}, dry=True
                )
                results.append({"scenario": "flipped_offline_1_fail_closed", "code": c2, "ok": c2 == 4, "res": r2})
                if c2 != 4:
                    return {"ok": False, "error": f"Expected exit 4 for flipped-offline {p1['name']}, got {c2}", "results": results, "exit_code": 6}

                # Scenario 3: Bring Printer 0 ONLINE and switch back -> symmetric switching proof
                _fault_post(instances[0]["ctl_url"], "/fault", {"offline": False, "gcode_state": "IDLE"})
                rec_deadline = time.time() + 20.0
                while time.time() < rec_deadline:
                    if len(instances[0]["vp"]._clients) > 0:
                        time.sleep(2.0)
                        break
                    time.sleep(0.5)
                p0 = instances[0]
                c3, r3 = gui_server._run_action(
                    "light", {"on": True, "printer_name": p0["name"], "printer_model": p0["model"]}, dry=True
                )
                results.append({
                    "scenario": "recovered_online_0_switch_back",
                    "code": c3,
                    "ok": c3 == 0,
                    "reconnected_clients": len(instances[0]["vp"]._clients),
                    "res": r3,
                })
                if c3 != 0:
                    return {"ok": False, "error": f"Failed switching back to recovered {p0['name']}: {r3}", "results": results, "exit_code": c3}

                # Nightly mode: walk the remaining linear rotation chain M2 -> M3 -> ... -> M16 -> M0
                if mode == "nightly" and len(instances) > 2:
                    for inst in instances[2:] + [instances[0]]:
                        _fault_post(inst["ctl_url"], "/fault", {"offline": False, "gcode_state": "IDLE"})
                        time.sleep(0.5)
                        cn, rn = gui_server._run_action(
                            "light", {"on": True, "printer_name": inst["name"], "printer_model": inst["model"]}, dry=True
                        )
                        results.append({"scenario": f"nightly_hop_{inst['model']}", "code": cn, "ok": cn == 0})
                        if cn != 0:
                            return {"ok": False, "error": f"Nightly rotation failed on {inst['name']}: {rn}", "results": results, "exit_code": cn}

                return {"ok": True, "mode": mode, "models": models, "results": results, "exit_code": 0}
        except PermissionError as e:
            return {"ok": False, "error": str(e), "results": results, "exit_code": 2}
        except RuntimeError as e:
            return {"ok": False, "error": str(e), "results": results, "exit_code": 6}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mode", choices=["merge", "nightly"], default="merge")
    ap.add_argument("--preflight-only", action="store_true", help="Verify loopback aliases & TCC prerequisites only")
    ap.add_argument("--runner-job", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.runner_job:
        sys.exit(_run_runner_job())
    res = run_real_studio_suite(mode=a.mode, preflight_only=a.preflight_only)
    print(json.dumps(res, indent=2))
    sys.exit(0 if res.get("ok") else int(res.get("exit_code") or 1))


if __name__ == "__main__":
    main()
