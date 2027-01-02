"""Tests for staged Python runtime completeness, macOS bsgui bundling, and deduplication."""
import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STAGE_SCRIPT = os.path.join(REPO_ROOT, "scripts", "stage_python_runtime.py")
BSGUI_SCRIPT = os.path.join(REPO_ROOT, "gui", "server.py")


def _load_stage_module():
    spec = importlib.util.spec_from_file_location("stage_python_runtime", STAGE_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestStagePythonRuntime(unittest.TestCase):
    def test_stage_app_code_includes_all_core_packages_and_imports_cleanly_in_isolation(self):
        stage_mod = _load_stage_module()
        with tempfile.TemporaryDirectory(prefix="bam-stage-test-") as td:
            staged_app = os.path.join(td, "app")
            out_dir = stage_mod.stage_app_code(staged_app)
            self.assertEqual(out_dir, staged_app)

            # Verify gui/slicer.py and every core package directory are staged
            self.assertTrue(os.path.isfile(os.path.join(staged_app, "gui", "__init__.py")))
            self.assertTrue(os.path.isfile(os.path.join(staged_app, "gui", "slicer.py")))
            for pkg in ("workspace", "bambu_core", "cloud", "gcode_inspect", "gui"):
                self.assertTrue(
                    os.path.isdir(os.path.join(staged_app, pkg)),
                    f"expected package directory {pkg!r} inside staged app tree",
                )

            modules = [
                "workspace.server",
                "workspace.http_routes",
                "workspace.printers",
                "bambu_core.platform_paths",
                "gui.slicer",
                "cloud.bambu_cloud",
                "gcode_inspect.parser",
            ]
            if sys.platform == "darwin":
                modules.append("gui.server")
            probe = "\n".join([
                "import importlib, json, os",
                f"mods = {modules!r}",
                "loaded = {}",
                "for m in mods:",
                "    obj = importlib.import_module(m)",
                "    loaded[m] = os.path.realpath(getattr(obj, '__file__', '') or '')",
                "print(json.dumps(loaded))",
            ])
            env = dict(os.environ)
            env["PYTHONPATH"] = staged_app
            env["PYTHONNOUSERSITE"] = "1"
            proc = subprocess.run(
                [sys.executable, "-s", "-c", probe],
                cwd=td,
                env=env,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=30,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"isolated staged runtime import failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )
            lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
            loaded = json.loads(lines[-1])
            staged_real = os.path.realpath(staged_app)
            for mod_name in modules:
                mod_file = loaded.get(mod_name, "")
                self.assertTrue(
                    mod_file and os.path.commonpath([staged_real, mod_file]) == staged_real,
                    f"module {mod_name} did not load from staged tree ({staged_real}): got {mod_file!r}",
                )

    def test_stage_app_code_stages_full_gui_on_darwin_and_minimal_gui_elsewhere(self):
        stage_mod = _load_stage_module()
        with tempfile.TemporaryDirectory(prefix="bam-stage-plat-") as td:
            mac_app = stage_mod.stage_app_code(os.path.join(td, "mac_app"), target_platform="darwin")
            for fn in ("__init__.py", "slicer.py", "server.py", "bsapp.py", "device.py", "printjob.py"):
                self.assertTrue(
                    os.path.isfile(os.path.join(mac_app, "gui", fn)),
                    f"darwin staging must include gui/{fn}",
                )

            win_app = stage_mod.stage_app_code(os.path.join(td, "win_app"), target_platform="win32")
            self.assertTrue(os.path.isfile(os.path.join(win_app, "gui", "__init__.py")))
            self.assertTrue(os.path.isfile(os.path.join(win_app, "gui", "slicer.py")))
            self.assertFalse(os.path.exists(os.path.join(win_app, "gui", "server.py")))

            lin_app = stage_mod.stage_app_code(os.path.join(td, "lin_app"), target_platform="linux")
            self.assertTrue(os.path.isfile(os.path.join(lin_app, "gui", "slicer.py")))
            self.assertFalse(os.path.exists(os.path.join(lin_app, "gui", "server.py")))

    def test_dedupe_python_binaries_leaves_single_canonical_executable(self):
        stage_mod = _load_stage_module()
        with tempfile.TemporaryDirectory(prefix="bam-dedupe-") as td:
            bin_dir = os.path.join(td, "bin")
            os.makedirs(bin_dir, exist_ok=True)
            real_py = os.path.join(bin_dir, "python3.12")
            with open(real_py, "wb") as fh:
                fh.write(b"ELF_OR_MACHO_FAKE_PYTHON_BINARY")
            os.chmod(real_py, 0o755)
            # Simulate python-build-standalone symlink aliases (or regular duplicate copies on Windows without symlink privilege)
            try:
                os.symlink("python3.12", os.path.join(bin_dir, "python3"))
                os.symlink("python3", os.path.join(bin_dir, "python"))
            except OSError:
                with open(os.path.join(bin_dir, "python3"), "wb") as fh:
                    fh.write(b"DUP_PY3")
                with open(os.path.join(bin_dir, "python"), "wb") as fh:
                    fh.write(b"DUP_PY")
            with open(os.path.join(bin_dir, "python3.12-config"), "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\n")

            canonical = stage_mod._dedupe_python_binaries(td, target_platform="darwin")
            self.assertEqual(canonical, real_py)
            remaining = sorted(os.listdir(bin_dir))
            self.assertEqual(
                remaining,
                ["python3.12"],
                f"expected zero redundant python aliases/wrappers, got {remaining!r}",
            )
            self.assertEqual(
                stage_mod._find_python_exe_in_dir(td, target_platform="darwin"),
                real_py,
            )

    def test_verify_staged_runtime_and_stage_all_manifest_bsgui_relpath(self):
        stage_mod = _load_stage_module()
        with tempfile.TemporaryDirectory(prefix="bam-stage-all-") as td:
            res_dir = os.path.join(td, "resources")
            icons_dir = os.path.join(td, "icons")
            manifest = stage_mod.stage_all(
                resources_dir=res_dir,
                icons_dir=icons_dir,
                mode="host-dev",
            )
            self.assertTrue(os.path.isfile(os.path.join(icons_dir, "tray.png")))
            self.assertTrue(os.path.isfile(os.path.join(icons_dir, "tray-template.png")))
            self.assertTrue(os.path.isfile(os.path.join(res_dir, "runtime-manifest.json")))

            info = stage_mod.verify_staged_runtime(
                os.path.join(res_dir, manifest["python_relpath"]),
                os.path.join(res_dir, manifest["app_relpath"]),
                target_platform=sys.platform,
            )
            self.assertTrue(info["python"])
            self.assertTrue(info["pillow"])

            if sys.platform == "darwin":
                self.assertEqual(manifest["bsgui_relpath"], "app/gui/server.py")
                self.assertTrue(info["bsgui"])
                self.assertTrue(os.path.isfile(os.path.join(res_dir, manifest["bsgui_relpath"])))
            else:
                self.assertIsNone(manifest["bsgui_relpath"])

            # Verify non-darwin manifest sets bsgui_relpath to None
            if sys.platform != "win32":
                res_linux = os.path.join(td, "resources_linux")
                with mock.patch.object(stage_mod.sys, "platform", "linux"):
                    linux_manifest = stage_mod.stage_all(
                        resources_dir=res_linux,
                        icons_dir=icons_dir,
                        mode="host-dev",
                    )
                self.assertIsNone(linux_manifest["bsgui_relpath"])
            else:
                # On Windows CI, native stage_all above already exercises non-darwin layout (Scripts/python.exe)
                self.assertIsNone(manifest["bsgui_relpath"])

    @unittest.skipUnless(sys.platform == "darwin", "bsgui server is macOS-only")
    def test_bsgui_no_eager_launch_and_exit_on_stdin_eof(self):
        port = _free_port()
        env = dict(os.environ)
        env["PYTHONPATH"] = REPO_ROOT
        proc = subprocess.Popen(
            [
                sys.executable,
                "-u",
                BSGUI_SCRIPT,
                "--port",
                str(port),
                "--no-eager-launch",
                "--exit-on-stdin-eof",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            text=True,
        )
        try:
            health = None
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    out, err = proc.communicate(timeout=2)
                    self.fail(f"bsgui exited prematurely ({proc.returncode}):\nSTDOUT:{out}\nSTDERR:{err}")
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as resp:
                        health = json.loads(resp.read().decode("utf-8"))
                        break
                except Exception:
                    time.sleep(0.15)
            self.assertIsNotNone(health, "bsgui /health did not respond in time")
            self.assertTrue(health["ok"])
            self.assertEqual(health["app"], "bsgui")
            self.assertEqual(health["pid"], proc.pid)

            # Closing stdin must cause clean shutdown with exit code 0
            proc.stdin.close()
            rc = proc.wait(timeout=8)
            self.assertEqual(rc, 0, f"expected clean exit 0 on stdin EOF, got {rc}")
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass


if __name__ == "__main__":
    unittest.main()
