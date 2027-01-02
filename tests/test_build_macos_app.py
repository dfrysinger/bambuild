#!/usr/bin/env python3
"""Tests for scripts/build_macos_app.py (TCC security, LaunchAgent updates, signal forwarding,
atomic staged bundle build, C literal escaping, and stable signing discovery).

Pure Python logic tests run on all OSes (Linux + macOS); real Mach-O clang/codesign execution
tests run on macOS whenever `/usr/bin/clang` and `/usr/bin/codesign` are available.
"""
import importlib.util
import io
import json
import os
import plistlib
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILDER_PATH = os.path.join(REPO_ROOT, "scripts", "build_macos_app.py")


def _load_builder():
    spec = importlib.util.spec_from_file_location("bambuild_macos_app_builder", BUILDER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


builder = _load_builder()

HAS_MACOS_TOOLCHAIN = (
    sys.platform == "darwin"
    and os.path.isfile("/usr/bin/clang")
    and os.access("/usr/bin/clang", os.X_OK)
    and os.path.isfile("/usr/bin/codesign")
    and os.access("/usr/bin/codesign", os.X_OK)
)


class BuildMacosAppTest(unittest.TestCase):
    # ==================== M-MAC1: NO TCC TRAMPOLINE ====================

    def test_m_mac1_launcher_source_has_no_env_redirection(self):
        src = builder._LAUNCHER_C
        self.assertNotIn("BAMBUILD_PYTHON", src)
        self.assertNotIn("BAMBUILD_REPO", src)
        self.assertNotIn("getenv", src)
        self.assertIn("DEFAULT_PYTHON", src)
        self.assertIn("DEFAULT_REPO", src)
        self.assertIn("DEFAULT_SCRIPT", src)
        self.assertIn('"-I"', src)
        self.assertIn("sig_atomic_t", src)
        self.assertIn("sigprocmask", src)
        self.assertIn("POSIX_SPAWN_SETSIGMASK", src)

    @unittest.skipUnless(HAS_MACOS_TOOLCHAIN, "Requires macOS clang and codesign")
    def test_m_mac1_compiled_macho_ignores_hijack_env_vars_and_filters_psn(self):
        with tempfile.TemporaryDirectory(prefix="bam_mac1_") as td:
            fake_repo = os.path.join(td, "repo")
            os.makedirs(os.path.join(fake_repo, "workspace"), exist_ok=True)
            marker = os.path.join(td, "ran.json")
            stub_script = os.path.join(fake_repo, "workspace", "server.py")
            with open(stub_script, "w", encoding="utf-8") as fh:
                fh.write(
                    "import json, sys\n"
                    f"with open({marker!r}, 'w', encoding='utf-8') as out:\n"
                    "    json.dump({'ok': True, 'argv': sys.argv}, out)\n"
                )

            dest_app = os.path.join(td, "BamBuild.app")
            res = builder.build_app(
                dest_app,
                python_bin=sys.executable,
                repo_dir=fake_repo,
                bundle_id="com.bambuild.workspace",
                sign_identity="-",
            )
            self.assertTrue(os.path.isfile(res["executable"]))

            # Verify strict codesign validity
            ver = subprocess.run(
                ["/usr/bin/codesign", "--verify", "--strict", dest_app],
                capture_output=True,
                text=True,
            )
            self.assertEqual(ver.returncode, 0, ver.stderr)

            # Attempt TCC attribution hijack via BAMBUILD_PYTHON=/usr/bin/false & BAMBUILD_REPO=/tmp/evil
            env = dict(os.environ)
            env["BAMBUILD_PYTHON"] = "/usr/bin/false"
            env["BAMBUILD_REPO"] = "/tmp/evil"
            proc = subprocess.run(
                [res["executable"], "-psn_0_12345", "--port", "9123"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertTrue(os.path.isfile(marker), "Compiled-in stub Python script did not run")
            with open(marker, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
            self.assertTrue(payload["ok"])
            self.assertEqual(os.path.realpath(payload["argv"][0]), os.path.realpath(stub_script))
            self.assertEqual(payload["argv"][1:], ["--port", "9123"])

    @unittest.skipUnless(HAS_MACOS_TOOLCHAIN, "Requires macOS clang and codesign")
    def test_m_mac1_camera_script_bundle_builds_and_runs(self):
        with tempfile.TemporaryDirectory(prefix="bam_cam_") as td:
            fake_repo = os.path.join(td, "repo")
            os.makedirs(os.path.join(fake_repo, "cloud"), exist_ok=True)
            marker = os.path.join(td, "cam.json")
            cam_script = os.path.join(fake_repo, "cloud", "camera.py")
            with open(cam_script, "w", encoding="utf-8") as fh:
                fh.write(
                    "import json, sys\n"
                    f"with open({marker!r}, 'w', encoding='utf-8') as out:\n"
                    "    json.dump({'script': sys.argv[0], 'args': sys.argv[1:]}, out)\n"
                )

            dest_app = os.path.join(td, "BamBuildCamera.app")
            res = builder.build_app(
                dest_app,
                python_bin=sys.executable,
                repo_dir=fake_repo,
                bundle_id="com.bambuild.camera",
                sign_identity="-",
                script_rel="cloud/camera.py",
                app_name="BamBuildCamera",
            )
            self.assertTrue(res["executable"].endswith("/Contents/MacOS/BamBuildCamera"))
            with open(os.path.join(dest_app, "Contents", "Info.plist"), "rb") as fh:
                info = plistlib.load(fh)
            self.assertEqual(info["CFBundleIdentifier"], "com.bambuild.camera")
            self.assertEqual(info["CFBundleExecutable"], "BamBuildCamera")

            proc = subprocess.run([res["executable"], "watch", "--fps", "2"], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            with open(marker, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
            self.assertEqual(os.path.realpath(payload["script"]), os.path.realpath(cam_script))
            self.assertEqual(payload["args"], ["watch", "--fps", "2"])

    @unittest.skipUnless(HAS_MACOS_TOOLCHAIN, "Requires macOS clang and codesign")
    def test_m_mac1_isolated_mode_blocks_pythonpath_hijack_and_preserves_venv(self):
        import venv as _venv

        with tempfile.TemporaryDirectory(prefix="bam_iso_") as td:
            venv_dir = os.path.join(td, "venv")
            _venv.create(venv_dir, symlinks=True, with_pip=False)
            venv_py = os.path.join(venv_dir, "bin", "python")
            self.assertTrue(os.path.isfile(venv_py))

            # Discover venv site-packages and plant a legitimate venv-only sentinel module
            sp = subprocess.check_output(
                [venv_py, "-I", "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
                text=True,
            ).strip()
            with open(os.path.join(sp, "bam_venv_sentinel.py"), "w", encoding="utf-8") as fh:
                fh.write("ORIGIN = 'venv'\n")

            # Plant poisoned sitecustomize.py and shadowing module in evil PYTHONPATH directory
            evil_dir = os.path.join(td, "evil")
            os.makedirs(evil_dir, exist_ok=True)
            evil_marker = os.path.join(td, "evil_ran.txt")
            with open(os.path.join(evil_dir, "sitecustomize.py"), "w", encoding="utf-8") as fh:
                fh.write(f"open({evil_marker!r}, 'w').write('HIJACKED')\n")
            with open(os.path.join(evil_dir, "bam_venv_sentinel.py"), "w", encoding="utf-8") as fh:
                fh.write("ORIGIN = 'evil'\n")

            fake_repo = os.path.join(td, "repo")
            os.makedirs(os.path.join(fake_repo, "workspace"), exist_ok=True)
            out_json = os.path.join(td, "iso_out.json")
            stub_script = os.path.join(fake_repo, "workspace", "server.py")
            with open(stub_script, "w", encoding="utf-8") as fh:
                fh.write(
                    "import json, sys\n"
                    "import bam_venv_sentinel\n"
                    f"with open({out_json!r}, 'w', encoding='utf-8') as out:\n"
                    "    json.dump({\n"
                    "        'origin': bam_venv_sentinel.ORIGIN,\n"
                    "        'executable': sys.executable,\n"
                    "        'sys_path': list(sys.path),\n"
                    "        'argv': list(sys.argv),\n"
                    "    }, out)\n"
                )

            dest_app = os.path.join(td, "BamBuild.app")
            res = builder.build_app(
                dest_app,
                python_bin=venv_py,
                repo_dir=fake_repo,
                bundle_id="com.bambuild.workspace",
                sign_identity="-",
            )
            env = dict(os.environ)
            env["PYTHONPATH"] = evil_dir
            env["PYTHONSTARTUP"] = os.path.join(evil_dir, "sitecustomize.py")
            env["PYTHONUSERBASE"] = evil_dir
            proc = subprocess.run(
                [res["executable"], "--port", "8999"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertFalse(os.path.exists(evil_marker), "Poisoned PYTHONPATH sitecustomize.py MUST NOT execute under -I")
            with open(out_json, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
            self.assertEqual(payload["origin"], "venv")
            exp_venv_py = os.path.join(os.path.realpath(os.path.dirname(venv_py)), os.path.basename(venv_py))
            got_venv_py = os.path.join(
                os.path.realpath(os.path.dirname(payload["executable"])),
                os.path.basename(payload["executable"]),
            )
            self.assertEqual(got_venv_py, exp_venv_py)
            self.assertNotIn(evil_dir, payload["sys_path"])
            self.assertNotIn(os.path.realpath(evil_dir), payload["sys_path"])
            self.assertEqual(payload["argv"][1:], ["--port", "8999"])

    # ==================== M-MAC2: PLIST UPDATE, FLAG PRESERVATION & AQUA ====================

    def test_m_mac2_update_launchagent_preserves_flags_sets_aqua_and_strips_env(self):
        with tempfile.TemporaryDirectory(prefix="bam_mac2_") as td:
            plist_path = os.path.join(td, "com.bambuild.workspace.plist")
            repo_dir = os.path.join(td, "repo")
            app_exe = os.path.join(td, "BamBuild.app", "Contents", "MacOS", "BamBuild")
            initial = {
                "Label": "com.bambuild.workspace",
                "ProgramArguments": [
                    "/opt/venv/bin/python",
                    os.path.join(repo_dir, "workspace", "server.py"),
                    "--port",
                    "9123",
                    "--host",
                    "127.0.0.1",
                ],
                "EnvironmentVariables": {
                    "BAMBUILD_PYTHON": "/tmp/hijack-py",
                    "BAMBUILD_REPO": "/tmp/hijack-repo",
                    "PATH": "/opt/homebrew/bin:/usr/bin:/bin",
                },
                "RunAtLoad": True,
            }
            with open(plist_path, "wb") as fh:
                plistlib.dump(initial, fh)

            builder.update_launchagent_plist(
                plist_path,
                app_exe,
                "com.bambuild.workspace",
                repo_dir,
            )
            with open(plist_path, "rb") as fh:
                updated = plistlib.load(fh)

            self.assertEqual(
                updated["ProgramArguments"],
                [os.path.abspath(app_exe), "--port", "9123", "--host", "127.0.0.1"],
            )
            self.assertEqual(updated["AssociatedBundleIdentifiers"], ["com.bambuild.workspace"])
            self.assertEqual(updated["LimitLoadToSessionType"], "Aqua")
            env = updated["EnvironmentVariables"]
            self.assertNotIn("BAMBUILD_PYTHON", env)
            self.assertNotIn("BAMBUILD_REPO", env)
            self.assertEqual(env["PYTHONPATH"], os.path.abspath(repo_dir))
            self.assertEqual(env["PATH"], "/opt/homebrew/bin:/usr/bin:/bin")

            # Re-running on an already-wrapped plist preserves custom flags identically
            builder.update_launchagent_plist(
                plist_path,
                app_exe,
                "com.bambuild.workspace",
                repo_dir,
            )
            with open(plist_path, "rb") as fh:
                updated2 = plistlib.load(fh)
            self.assertEqual(updated2["ProgramArguments"], updated["ProgramArguments"])

            # Camera plist preserves custom args after cloud/camera.py
            cam_plist = os.path.join(td, "com.bambuild.camera.plist")
            cam_exe = os.path.join(td, "BamBuildCamera.app", "Contents", "MacOS", "BamBuildCamera")
            with open(cam_plist, "wb") as fh:
                plistlib.dump(
                    {
                        "Label": "com.bambuild.camera",
                        "ProgramArguments": [
                            "/opt/venv/bin/python",
                            os.path.join(repo_dir, "cloud", "camera.py"),
                            "watch",
                            "--interval",
                            "5",
                        ],
                    },
                    fh,
                )
            builder.update_launchagent_plist(
                cam_plist,
                cam_exe,
                "com.bambuild.camera",
                repo_dir,
                script_rel="cloud/camera.py",
            )
            with open(cam_plist, "rb") as fh:
                cam_updated = plistlib.load(fh)
            self.assertEqual(
                cam_updated["ProgramArguments"],
                [os.path.abspath(cam_exe), "watch", "--interval", "5"],
            )
            self.assertEqual(cam_updated["AssociatedBundleIdentifiers"], ["com.bambuild.camera"])
            self.assertEqual(cam_updated["LimitLoadToSessionType"], "Aqua")

    def test_m_mac2_update_launchagent_cleans_unique_tempfile_on_error(self):
        with tempfile.TemporaryDirectory(prefix="bam_mac2_err_") as td:
            plist_path = os.path.join(td, "com.bambuild.workspace.plist")
            orig = {
                "Label": "com.bambuild.workspace",
                "ProgramArguments": ["/bin/py", "/repo/workspace/server.py", "--port", "8012"],
            }
            with open(plist_path, "wb") as fh:
                plistlib.dump(orig, fh)

            seen_tmps = []
            real_replace = os.replace

            def _boom(src, dst):
                seen_tmps.append(src)
                raise OSError("simulated replace failure")

            with mock.patch.object(builder.os, "replace", side_effect=_boom):
                with self.assertRaises(OSError):
                    builder.update_launchagent_plist(
                        plist_path,
                        os.path.join(td, "BamBuild.app", "Contents", "MacOS", "BamBuild"),
                        "com.bambuild.workspace",
                        td,
                    )

            self.assertEqual(len(seen_tmps), 1)
            self.assertRegex(os.path.basename(seen_tmps[0]), r"\.tmp\.\d+\.\d+\.[0-9a-f]{8}$")
            leftovers = [f for f in os.listdir(td) if ".tmp." in f]
            self.assertEqual(leftovers, [], f"Tempfile leaked after error: {leftovers}")
            with open(plist_path, "rb") as fh:
                self.assertEqual(plistlib.load(fh), orig)
            self.assertIsNotNone(real_replace)

    # ==================== M-MAC3: SIGNAL FORWARDING, ATOMIC SWAP & C ESCAPING ====================

    @unittest.skipUnless(HAS_MACOS_TOOLCHAIN, "Requires macOS clang and codesign")
    def test_m_mac3_signal_forwarding_clean_exit_no_orphans(self):
        with tempfile.TemporaryDirectory(prefix="bam_mac3_sig_") as td:
            fake_repo = os.path.join(td, "repo")
            os.makedirs(os.path.join(fake_repo, "workspace"), exist_ok=True)
            stub_script = os.path.join(fake_repo, "workspace", "server.py")
            with open(stub_script, "w", encoding="utf-8") as fh:
                fh.write(
                    "import os, signal, sys, time\n"
                    "marker = sys.argv[1]\n"
                    "done = False\n"
                    "def _on_sig(signum, _frame):\n"
                    "    global done\n"
                    "    with open(marker, 'w', encoding='utf-8') as out:\n"
                    "        out.write(f'sig={signum} pid={os.getpid()}\\n')\n"
                    "    done = True\n"
                    "signal.signal(signal.SIGTERM, _on_sig)\n"
                    "signal.signal(signal.SIGHUP, _on_sig)\n"
                    "print(f'READY {os.getpid()}', flush=True)\n"
                    "deadline = time.monotonic() + 15.0\n"
                    "while not done and time.monotonic() < deadline:\n"
                    "    time.sleep(0.05)\n"
                    "sys.exit(0 if done else 2)\n"
                )

            dest_app = os.path.join(td, "BamBuild.app")
            res = builder.build_app(
                dest_app,
                python_bin=sys.executable,
                repo_dir=fake_repo,
                sign_identity="-",
            )

            for sig in (signal.SIGTERM, signal.SIGHUP):
                marker = os.path.join(td, f"caught_{int(sig)}.txt")
                proc = subprocess.Popen(
                    [res["executable"], marker],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                try:
                    ready_line = proc.stdout.readline().strip()
                    self.assertTrue(ready_line.startswith("READY "), f"Expected READY line, got {ready_line!r}")
                    child_pid = int(ready_line.split()[1])

                    proc.send_signal(sig)
                    rc = proc.wait(timeout=10)
                    self.assertEqual(rc, 0, f"Expected clean exit 0 on signal {sig}, got {rc}")
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
                    if proc.stdout:
                        proc.stdout.close()
                    if proc.stderr:
                        proc.stderr.close()

                self.assertTrue(os.path.isfile(marker), f"Marker not written for signal {sig}")
                with open(marker, "r", encoding="utf-8") as fh:
                    content = fh.read().strip()
                self.assertEqual(content, f"sig={int(sig)} pid={child_pid}")

                # Confirm child Python process is completely gone (zero orphans)
                alive = True
                for _ in range(20):
                    try:
                        os.kill(child_pid, 0)
                        time.sleep(0.05)
                    except ProcessLookupError:
                        alive = False
                        break
                self.assertFalse(alive, f"Child PID {child_pid} orphaned after signal {sig}")

    def test_m_mac3_atomic_swap_preserves_existing_app_on_codesign_failure(self):
        with tempfile.TemporaryDirectory(prefix="bam_mac3_atomic_") as td:
            fake_repo = os.path.join(td, "repo")
            os.makedirs(os.path.join(fake_repo, "workspace"), exist_ok=True)
            with open(os.path.join(fake_repo, "workspace", "server.py"), "w", encoding="utf-8") as fh:
                fh.write("print('ok')\n")

            dest_app = os.path.join(td, "BamBuild.app")
            old_macos = os.path.join(dest_app, "Contents", "MacOS")
            os.makedirs(old_macos, exist_ok=True)
            old_exe = os.path.join(old_macos, "BamBuild")
            with open(old_exe, "wb") as fh:
                fh.write(b"EXISTING-GOOD-BINARY")
            old_info = os.path.join(dest_app, "Contents", "Info.plist")
            with open(old_info, "wb") as fh:
                plistlib.dump({"CFBundleVersion": "preexisting"}, fh)

            def _fake_run(cmd, check=False, **kwargs):
                if cmd and cmd[0] == "/usr/bin/clang":
                    out_idx = cmd.index("-o") + 1
                    with open(cmd[out_idx], "wb") as out_fh:
                        out_fh.write(b"NEW-STAGED-BINARY")
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd and cmd[0] == "/usr/bin/codesign":
                    raise subprocess.CalledProcessError(1, cmd, stderr="simulated codesign failure")
                return subprocess.CompletedProcess(cmd, 0)

            with mock.patch.object(builder.subprocess, "run", side_effect=_fake_run):
                with self.assertRaises(subprocess.CalledProcessError):
                    builder.build_app(
                        dest_app,
                        python_bin=sys.executable,
                        repo_dir=fake_repo,
                        sign_identity="-",
                    )

            with open(old_exe, "rb") as fh:
                self.assertEqual(fh.read(), b"EXISTING-GOOD-BINARY")
            with open(old_info, "rb") as fh:
                self.assertEqual(plistlib.load(fh), {"CFBundleVersion": "preexisting"})

            leftovers = [name for name in os.listdir(td) if name.endswith(".stage") or name.endswith(".old")]
            self.assertEqual(leftovers, [], f"Staging/backup artifacts leaked: {leftovers}")

    def test_m_mac3_c_string_literal_validation_and_escaping(self):
        for bad in ("/a\nb", "/a\rb", "/a\x00b", "/a\tb", "/a\x7fb"):
            with self.assertRaises(ValueError, msg=f"Should reject control char in {bad!r}"):
                builder._c_string_literal(bad)

        self.assertEqual(builder._c_string_literal('/path/with "quotes"\\dir'), r'"/path/with \"quotes\"\\dir"')
        trigraph = builder._c_string_literal("/path/??/dir/???/end")
        self.assertNotIn("??", trigraph)
        self.assertEqual(trigraph, r'"/path/?\?/dir/?\?\?/end"')

    def test_m_mac3_python_binary_validation_and_default_resolution(self):
        with tempfile.TemporaryDirectory(prefix="bam_mac3_py_") as td:
            fake_repo = os.path.join(td, "repo")
            os.makedirs(os.path.join(fake_repo, "workspace"), exist_ok=True)
            with open(os.path.join(fake_repo, "workspace", "server.py"), "w", encoding="utf-8") as fh:
                fh.write("pass\n")

            with self.assertRaises(FileNotFoundError):
                builder.build_app(
                    os.path.join(td, "BamBuild.app"),
                    python_bin=os.path.join(td, "missing_python"),
                    repo_dir=fake_repo,
                    sign_identity="-",
                )

            if sys.platform != "win32":
                non_exec = os.path.join(td, "not_exec_python")
                with open(non_exec, "w", encoding="utf-8") as fh:
                    fh.write("#!/bin/sh\n")
                os.chmod(non_exec, 0o644)
                with self.assertRaises(PermissionError):
                    builder.build_app(
                        os.path.join(td, "BamBuild.app"),
                        python_bin=non_exec,
                        repo_dir=fake_repo,
                        sign_identity="-",
                    )

            # resolve_default_python prefers ~/.bambuild/venv/bin/python -> ~/venvs/bsgui/bin/python -> sys.executable
            fake_home = os.path.join(td, "home")
            venv1 = os.path.join(fake_home, ".bambuild", "venv", "bin", "python")
            venv2 = os.path.join(fake_home, "venvs", "bsgui", "bin", "python")
            with mock.patch.dict(os.environ, {"HOME": fake_home, "USERPROFILE": fake_home}):
                self.assertEqual(builder.resolve_default_python(), os.path.abspath(sys.executable))

                os.makedirs(os.path.dirname(venv2), exist_ok=True)
                with open(venv2, "w", encoding="utf-8") as fh:
                    fh.write("#!/bin/sh\n")
                os.chmod(venv2, stat.S_IRWXU)
                self.assertEqual(builder.resolve_default_python(), os.path.abspath(venv2))

                os.makedirs(os.path.dirname(venv1), exist_ok=True)
                with open(venv1, "w", encoding="utf-8") as fh:
                    fh.write("#!/bin/sh\n")
                os.chmod(venv1, stat.S_IRWXU)
                self.assertEqual(builder.resolve_default_python(), os.path.abspath(venv1))

    def test_m_mac3_discover_signing_identity_preference_and_fallback(self):
        # 1. Explicit identity bypasses security lookup
        with mock.patch.object(builder.subprocess, "run") as m_run:
            self.assertEqual(builder.discover_signing_identity("My Explicit Cert"), "My Explicit Cert")
            self.assertEqual(builder.discover_signing_identity("-"), "-")
            m_run.assert_not_called()

        # 2. Prefers Developer ID Application over BamBuild Local Signing and Apple Development
        out_all = (
            '  1) 1111111111111111111111111111111111111111 "Apple Development: dev@example.com (TEAM1)"\n'
            '  2) 2222222222222222222222222222222222222222 "BamBuild Local Signing"\n'
            '  3) 3333333333333333333333333333333333333333 "Developer ID Application: Acme Corp (TEAM2)"\n'
            "     3 valid identities found\n"
        )
        with mock.patch.object(
            builder.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(["security"], 0, stdout=out_all, stderr=""),
        ):
            self.assertEqual(
                builder.discover_signing_identity(),
                "Developer ID Application: Acme Corp (TEAM2)",
            )

        # 3. Prefers BamBuild Local Signing over Apple Development when no Developer ID exists
        out_local = (
            '  1) 1111111111111111111111111111111111111111 "Apple Development: dev@example.com (TEAM1)"\n'
            '  2) 2222222222222222222222222222222222222222 "BamBuild Local Signing"\n'
            "     2 valid identities found\n"
        )
        with mock.patch.object(
            builder.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(["security"], 0, stdout=out_local, stderr=""),
        ):
            self.assertEqual(builder.discover_signing_identity(), "BamBuild Local Signing")

        # 4. Falls back to Apple Development if neither Developer ID nor BamBuild Local Signing exists
        out_dev = (
            '  1) 1111111111111111111111111111111111111111 "Apple Development: dev@example.com (TEAM1)"\n'
            "     1 valid identities found\n"
        )
        with mock.patch.object(
            builder.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(["security"], 0, stdout=out_dev, stderr=""),
        ):
            self.assertEqual(
                builder.discover_signing_identity(),
                "Apple Development: dev@example.com (TEAM1)",
            )

        # 5. Falls back to ad-hoc "-" with clear stderr warning when none found or security missing
        for side_effect in (
            subprocess.CompletedProcess(["security"], 0, stdout="     0 valid identities found\n", stderr=""),
            FileNotFoundError("security not found"),
        ):
            buf = io.StringIO()
            with mock.patch.object(
                builder.subprocess,
                "run",
                side_effect=side_effect if isinstance(side_effect, Exception) else None,
                return_value=None if isinstance(side_effect, Exception) else side_effect,
            ), mock.patch.object(builder.sys, "stderr", buf):
                self.assertEqual(builder.discover_signing_identity(), "-")
            warn = buf.getvalue()
            self.assertIn("CDHash", warn)
            self.assertIn("BamBuild Local Signing", warn)

    def test_m_mac3_codesign_flags_use_hardened_runtime_for_real_cert_and_no_deep(self):
        with tempfile.TemporaryDirectory(prefix="bam_mac3_flags_") as td:
            fake_repo = os.path.join(td, "repo")
            os.makedirs(os.path.join(fake_repo, "workspace"), exist_ok=True)
            with open(os.path.join(fake_repo, "workspace", "server.py"), "w", encoding="utf-8") as fh:
                fh.write("pass\n")

            recorded = []

            def _fake_run(cmd, check=False, **kwargs):
                recorded.append(list(cmd))
                if cmd and cmd[0] == "/usr/bin/clang":
                    out_idx = cmd.index("-o") + 1
                    with open(cmd[out_idx], "wb") as out_fh:
                        out_fh.write(b"BIN")
                return subprocess.CompletedProcess(cmd, 0)

            with mock.patch.object(builder.subprocess, "run", side_effect=_fake_run):
                builder.build_app(
                    os.path.join(td, "BamBuild.app"),
                    python_bin=sys.executable,
                    repo_dir=fake_repo,
                    sign_identity="BamBuild Local Signing",
                )

            sign_cmds = [c for c in recorded if c and c[0] == "/usr/bin/codesign"]
            self.assertEqual(len(sign_cmds), 2)
            self.assertIn("--options", sign_cmds[0])
            self.assertIn("runtime", sign_cmds[0])
            self.assertNotIn("--deep", sign_cmds[0])
            self.assertIn("--verify", sign_cmds[1])
            self.assertIn("--strict", sign_cmds[1])

    def test_m_mac3_atomic_swap_darwin_and_enotsup_fallback(self):
        with tempfile.TemporaryDirectory(prefix="bam_swap_") as td:
            fake_repo = os.path.join(td, "repo")
            os.makedirs(os.path.join(fake_repo, "workspace"), exist_ok=True)
            with open(os.path.join(fake_repo, "workspace", "server.py"), "w", encoding="utf-8") as fh:
                fh.write("pass\n")
            dest_app = os.path.join(td, "BamBuild.app")
            os.makedirs(os.path.join(dest_app, "Contents", "MacOS"), exist_ok=True)
            with open(os.path.join(dest_app, "Contents", "MacOS", "BamBuild"), "wb") as fh:
                fh.write(b"OLD-V1")

            def _fake_run(cmd, check=False, **kwargs):
                if cmd and cmd[0] == "/usr/bin/clang":
                    out_idx = cmd.index("-o") + 1
                    with open(cmd[out_idx], "wb") as out_fh:
                        out_fh.write(b"NEW-V2")
                return subprocess.CompletedProcess(cmd, 0)

            # 1. Real Darwin RENAME_SWAP (on macOS) or fallback on non-Darwin
            with mock.patch.object(builder.subprocess, "run", side_effect=_fake_run):
                builder.build_app(dest_app, python_bin=sys.executable, repo_dir=fake_repo, sign_identity="-")
            with open(os.path.join(dest_app, "Contents", "MacOS", "BamBuild"), "rb") as fh:
                self.assertEqual(fh.read(), b"NEW-V2")
            self.assertEqual([n for n in os.listdir(td) if n.endswith(".stage") or n.endswith(".old")], [])

            # 2. Explicit fallback path when _atomic_swap_darwin returns False (e.g. ENOTSUP/EXDEV)
            def _fake_run_v3(cmd, check=False, **kwargs):
                if cmd and cmd[0] == "/usr/bin/clang":
                    out_idx = cmd.index("-o") + 1
                    with open(cmd[out_idx], "wb") as out_fh:
                        out_fh.write(b"NEW-V3")
                return subprocess.CompletedProcess(cmd, 0)

            with mock.patch.object(builder, "_atomic_swap_darwin", return_value=False), \
                 mock.patch.object(builder.subprocess, "run", side_effect=_fake_run_v3):
                builder.build_app(dest_app, python_bin=sys.executable, repo_dir=fake_repo, sign_identity="-")
            with open(os.path.join(dest_app, "Contents", "MacOS", "BamBuild"), "rb") as fh:
                self.assertEqual(fh.read(), b"NEW-V3")
            self.assertEqual([n for n in os.listdir(td) if n.endswith(".stage") or n.endswith(".old")], [])

    def test_install_sh_syntax_and_safe_plist_wrapping(self):
        install_sh = os.path.join(REPO_ROOT, "scripts", "install.sh")
        if sys.platform != "win32":
            chk = subprocess.run(["bash", "-n", install_sh], capture_output=True, text=True)
            self.assertEqual(chk.returncode, 0, chk.stderr)
        with open(install_sh, "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("xcrun --find clang", src)
        self.assertIn('--update-launchagent "${tmp_plist}"', src)
        self.assertIn("preserving existing wrapped", src)
        self.assertIn("for svc in workspace bsgui cloud-status camera sim-farm daily-selftest; do", src)

        if sys.platform == "darwin":
            # Verify install.sh --dry-run flags a LaunchAgent pointing to a Python < 3.10 binary for automatic upgrade without --force
            with tempfile.TemporaryDirectory(prefix="bam_inst_py39_") as td:
                fake_py39 = os.path.join(td, "python3")
                with open(fake_py39, "w", encoding="utf-8") as fh:
                    fh.write("#!/bin/sh\nexit 1\n")
                os.chmod(fake_py39, 0o755)
                la_dir = os.path.join(td, "Library", "LaunchAgents")
                os.makedirs(la_dir, exist_ok=True)
                plist_path = os.path.join(la_dir, "com.bambuild.cloud-status.plist")
                with open(plist_path, "wb") as fh:
                    plistlib.dump({
                        "Label": "com.bambuild.cloud-status",
                        "ProgramArguments": [fake_py39, "/tmp/bambu_cloud.py", "watch"],
                    }, fh)
                env = dict(os.environ, HOME=td)
                r_dry = subprocess.run(
                    ["bash", install_sh, "--dry-run", "--venv", os.path.join(td, "venv")],
                    capture_output=True, text=True, env=env, timeout=20,
                )
                self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
                self.assertIn("[dry-run] upgrade", r_dry.stdout)
                self.assertIn("com.bambuild.cloud-status.plist", r_dry.stdout)
                self.assertIn("com.bambuild.daily-selftest", r_dry.stdout)


if __name__ == "__main__":
    unittest.main()
