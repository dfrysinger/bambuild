"""Behavioral tests for cross-platform paths, slicer roots/shell blocking, and remote path containment (T1)."""
import http.client
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from unittest import mock

from bambu_core import platform_paths, slicer_engines
from workspace import http_routes, server as ws_server


class TestPlatformPaths(unittest.TestCase):
    def test_darwin_preserves_legacy_paths(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            for key in ("PRINTER_GATEWAY_DATA_DIR", "PRINTER_GATEWAY_CAMERA_DIR", "BAMBU_STUDIO_DATA_DIR"):
                os.environ.pop(key, None)
            gw = platform_paths.gateway_data_dir("darwin")
            self.assertTrue(gw.endswith(os.path.join("Library", "Application Support", "printer-gateway")))
            self.assertTrue(platform_paths.default_cloud_status_file("darwin").endswith("cloud-status.json"))
            self.assertTrue(platform_paths.default_camera_dir("darwin").endswith("camera"))
            self.assertTrue(platform_paths.bambu_studio_user_data_dir("darwin").endswith(
                os.path.join("Library", "Application Support", "BambuStudio")
            ))
            self.assertEqual(platform_paths.default_slicer_app_path("bambu", "darwin"), "/Applications/BambuStudio.app")
            self.assertEqual(platform_paths.default_slicer_app_path("orca", "darwin"), "/Applications/OrcaSlicer.app")

    def test_windows_paths_resolve_without_darwin_hardcoding(self):
        with tempfile.TemporaryDirectory() as td:
            env = {
                "LOCALAPPDATA": os.path.join(td, "LocalAppData"),
                "APPDATA": os.path.join(td, "RoamingAppData"),
                "ProgramFiles": os.path.join(td, "ProgramFiles"),
            }
            with mock.patch.dict(os.environ, env, clear=False):
                os.environ.pop("PRINTER_GATEWAY_DATA_DIR", None)
                os.environ.pop("BAMBU_STUDIO_DATA_DIR", None)
                gw = platform_paths.gateway_data_dir("win32")
                self.assertIn("LocalAppData", gw)
                self.assertNotIn("Library", gw)
                bs_user = platform_paths.bambu_studio_user_data_dir("win32")
                self.assertIn("RoamingAppData", bs_user)
                self.assertTrue(bs_user.endswith("BambuStudio"))
                self.assertTrue(platform_paths.default_slicer_app_path("bambu", "win32").endswith("bambu-studio.exe"))
                self.assertTrue(platform_paths.default_slicer_app_path("orca", "win32").endswith("orca-slicer.exe"))

    def test_linux_paths_respect_xdg_and_state_dir(self):
        with tempfile.TemporaryDirectory() as td:
            env = {
                "BAM_STATE_DIR": os.path.join(td, "state"),
                "XDG_CONFIG_HOME": os.path.join(td, "xdg"),
            }
            with mock.patch.dict(os.environ, env, clear=False):
                os.environ.pop("PRINTER_GATEWAY_DATA_DIR", None)
                os.environ.pop("BAMBU_STUDIO_DATA_DIR", None)
                self.assertEqual(platform_paths.bambuild_state_dir(), os.path.abspath(env["BAM_STATE_DIR"]))
                self.assertEqual(
                    platform_paths.bambuild_handoff_dir(),
                    os.path.join(os.path.abspath(env["BAM_STATE_DIR"]), "handoff"),
                )
                self.assertEqual(
                    platform_paths.gateway_data_dir("linux"),
                    os.path.join(os.path.abspath(env["BAM_STATE_DIR"]), "gateway"),
                )
                self.assertEqual(
                    platform_paths.bambu_studio_user_data_dir("linux"),
                    os.path.join(os.path.abspath(env["XDG_CONFIG_HOME"]), "BambuStudio"),
                )

    def test_find_ffmpeg_prefers_env_and_state_bin(self):
        with tempfile.TemporaryDirectory() as td:
            fake_ff = os.path.join(td, "ffmpeg")
            with open(fake_ff, "wb") as fh:
                fh.write(b"#!/bin/sh\n")
            os.chmod(fake_ff, stat.S_IRWXU)
            with mock.patch.dict(os.environ, {"BAMBUILD_FFMPEG": fake_ff}, clear=False):
                self.assertEqual(platform_paths.find_ffmpeg("linux"), os.path.abspath(fake_ff))

    def test_find_ffmpeg_windows_winget_packages_and_macos_no_brew_hint(self):
        with tempfile.TemporaryDirectory() as td:
            local_app = os.path.join(td, "LocalAppData")
            winget_ff = os.path.join(
                local_app, "Microsoft", "WinGet", "Packages",
                "Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe",
                "ffmpeg-7.1-full_build", "bin", "ffmpeg.exe",
            )
            os.makedirs(os.path.dirname(winget_ff), exist_ok=True)
            with open(winget_ff, "wb") as fh:
                fh.write(b"MZ")
            env = {
                "BAM_STATE_DIR": os.path.join(td, "state"),
                "LOCALAPPDATA": local_app,
                "ProgramFiles": os.path.join(td, "ProgramFiles"),
            }
            with mock.patch.dict(os.environ, env, clear=False), \
                 mock.patch.object(platform_paths.shutil, "which", return_value=None):
                os.environ.pop("BAMBUILD_FFMPEG", None)
                self.assertEqual(platform_paths.find_ffmpeg("win32"), winget_ff)

            # macOS hint when Homebrew is missing mentions both brew and standalone option
            with mock.patch.object(platform_paths.shutil, "which", return_value=None), \
                 mock.patch.object(platform_paths.os.path, "isfile", return_value=False):
                hint = platform_paths.ffmpeg_manual_install_hint("darwin")
                self.assertIn("brew install ffmpeg", hint)
                self.assertIn("standalone", hint.lower())

    def test_linux_flatpak_profile_dirs_detected(self):
        from bambu_core import bambu_profiles

        with tempfile.TemporaryDirectory() as td:
            fake_home = os.path.join(td, "home")
            bs_fp_bbl = os.path.join(fake_home, ".var", "app", "com.bambulab.BambuStudio", "config", "BambuStudio", "system", "BBL")
            orca_fp_bbl = os.path.join(fake_home, ".var", "app", "io.github.softfever.OrcaSlicer", "config", "OrcaSlicer", "system", "BBL")
            os.makedirs(os.path.join(bs_fp_bbl, "filament"), exist_ok=True)
            os.makedirs(orca_fp_bbl, exist_ok=True)

            env = {
                "HOME": fake_home,
                "USERPROFILE": fake_home,
                "XDG_CONFIG_HOME": os.path.join(fake_home, ".config"),
                "BSGUI_APP": os.path.join(td, "nonexistent_app"),
            }
            with mock.patch.dict(os.environ, env, clear=False), \
                 mock.patch.object(sys, "platform", "linux"):
                os.environ.pop("BAMBU_STUDIO_DATA_DIR", None)
                self.assertEqual(
                    platform_paths.bambu_studio_user_data_dir("linux"),
                    os.path.join(fake_home, ".var", "app", "com.bambulab.BambuStudio", "config", "BambuStudio"),
                )
                self.assertEqual(
                    bambu_profiles.bambu_system_profile_dir(),
                    bs_fp_bbl,
                )
                self.assertEqual(
                    slicer_engines._infer_profiles_dir(family="orca"),
                    orca_fp_bbl,
                )

    def test_desktop_settings_fail_closed(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "desktop_settings.json")
            # Missing file -> loopback
            cfg = platform_paths.load_desktop_settings(p)
            self.assertEqual(cfg["bind_host"], "127.0.0.1")
            self.assertEqual(cfg["port"], 8012)
            self.assertFalse(cfg["lan_warning_acknowledged"])

            # Corrupt JSON -> loopback
            with open(p, "w", encoding="utf-8") as fh:
                fh.write("{corrupt json")
            self.assertEqual(platform_paths.load_desktop_settings(p)["bind_host"], "127.0.0.1")

            # 0.0.0.0 without acknowledgement -> loopback
            with open(p, "w", encoding="utf-8") as fh:
                json.dump({"bind_host": "0.0.0.0", "port": 8012, "lan_warning_acknowledged": False}, fh)
            self.assertEqual(platform_paths.load_desktop_settings(p)["bind_host"], "127.0.0.1")

            # save_desktop_settings rejects unacked 0.0.0.0
            with self.assertRaises(ValueError):
                platform_paths.save_desktop_settings(
                    {"bind_host": "0.0.0.0", "lan_warning_acknowledged": False}, path=p
                )

            # Valid acknowledged 0.0.0.0 persists and reloads
            saved = platform_paths.save_desktop_settings(
                {"bind_host": "0.0.0.0", "port": 8012, "lan_warning_acknowledged": True}, path=p
            )
            self.assertEqual(saved["bind_host"], "0.0.0.0")
            self.assertTrue(saved["lan_warning_acknowledged"])
            self.assertEqual(platform_paths.load_desktop_settings(p)["bind_host"], "0.0.0.0")

            # Malformed ports (Infinity, float, bool, string) fail closed to 8012 without OverflowError
            for bad_raw in (
                '{"bind_host":"127.0.0.1","port":1e999,"lan_warning_acknowledged":false}',
                '{"bind_host":"127.0.0.1","port":8012.5,"lan_warning_acknowledged":false}',
                '{"bind_host":"127.0.0.1","port":true,"lan_warning_acknowledged":false}',
                '{"bind_host":"127.0.0.1","port":"8012","lan_warning_acknowledged":false}',
            ):
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write(bad_raw)
                self.assertEqual(platform_paths.load_desktop_settings(p)["port"], 8012)

    def test_atomic_replace_retries_transient_permission_error_and_succeeds(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "src.tmp")
            dst = os.path.join(td, "dst.json")
            with open(src, "w", encoding="utf-8") as fh:
                fh.write('{"v": 2}\n')
            with open(dst, "w", encoding="utf-8") as fh:
                fh.write('{"v": 1}\n')

            real_replace = os.replace
            calls = {"n": 0}

            def flaky_replace(s, d):
                calls["n"] += 1
                if calls["n"] < 3:
                    raise PermissionError(13, "transient sharing lock")
                return real_replace(s, d)

            with mock.patch.object(platform_paths.os, "replace", side_effect=flaky_replace), \
                 mock.patch.object(platform_paths.time, "sleep") as m_sleep:
                platform_paths.atomic_replace(src, dst, retries=4, delay_s=0.001)

            self.assertEqual(calls["n"], 3)
            self.assertEqual(m_sleep.call_count, 2)
            with open(dst, "r", encoding="utf-8") as fh:
                self.assertEqual(json.load(fh), {"v": 2})

            # Exhausted retries re-raise PermissionError
            with mock.patch.object(platform_paths.os, "replace", side_effect=PermissionError("locked")), \
                 mock.patch.object(platform_paths.time, "sleep"):
                with self.assertRaises(PermissionError):
                    platform_paths.atomic_replace(src, dst, retries=2, delay_s=0.001)

    def test_popen_hidden_kwargs_windows_and_posix(self):
        self.assertEqual(platform_paths.popen_hidden_kwargs("win32"), {"creationflags": 0x08000000})
        self.assertEqual(platform_paths.popen_hidden_kwargs("darwin"), {})
        self.assertEqual(platform_paths.popen_hidden_kwargs("linux"), {})

    def test_slicer_tooltip_images_dir_across_platforms(self):
        # macOS bundle layout
        self.assertEqual(
            platform_paths.slicer_tooltip_images_dir("/Applications/BambuStudio.app", platform="darwin"),
            os.path.join("/Applications/BambuStudio.app", "Contents", "Resources", "tooltip"),
        )
        # Windows executable layout (backslash string and POSIX-style temp path)
        self.assertEqual(
            platform_paths.slicer_tooltip_images_dir(r"C:\Program Files\Bambu Studio\bambu-studio.exe", platform="win32"),
            r"C:\Program Files\Bambu Studio\resources\tooltip",
        )
        with tempfile.TemporaryDirectory() as td:
            win_exe = os.path.join(td, "Bambu Studio", "bambu-studio.exe")
            os.makedirs(os.path.dirname(win_exe), exist_ok=True)
            with open(win_exe, "wb") as fh:
                fh.write(b"MZ")
            self.assertEqual(
                platform_paths.slicer_tooltip_images_dir(win_exe, platform="win32"),
                os.path.join(td, "Bambu Studio", "resources", "tooltip"),
            )

            # Linux side-by-side resources/tooltip
            lin_dir = os.path.join(td, "opt-bambu")
            lin_tt = os.path.join(lin_dir, "resources", "tooltip")
            os.makedirs(lin_tt, exist_ok=True)
            lin_bin = os.path.join(lin_dir, "bambu-studio")
            with open(lin_bin, "wb") as fh:
                fh.write(b"#!/bin/sh\n")
            self.assertEqual(
                platform_paths.slicer_tooltip_images_dir(lin_bin, platform="linux"),
                lin_tt,
            )

            # Linux /usr/bin -> ../share/BambuStudio/resources/tooltip
            usr_bin = os.path.join(td, "usr", "bin", "bambu-studio")
            share_tt = os.path.join(td, "usr", "share", "BambuStudio", "resources", "tooltip")
            os.makedirs(os.path.dirname(usr_bin), exist_ok=True)
            os.makedirs(share_tt, exist_ok=True)
            with open(usr_bin, "wb") as fh:
                fh.write(b"#!/bin/sh\n")
            self.assertEqual(
                platform_paths.slicer_tooltip_images_dir(usr_bin, platform="linux"),
                share_tt,
            )

    def test_config_cache_work_and_cloud_token_paths(self):
        with tempfile.TemporaryDirectory() as td:
            env = {
                "HOME": td,
                "USERPROFILE": td,
                "APPDATA": os.path.join(td, "Roaming"),
                "LOCALAPPDATA": os.path.join(td, "Local"),
                "BAM_STATE_DIR": os.path.join(td, "state"),
            }
            with mock.patch.dict(os.environ, env, clear=False):
                for k in ("BAM_CONFIG_DIR", "BAM_CACHE_DIR", "BAM_WORK_DIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "BAMBU_CLOUD_TOKEN_FILE", "BAMBU_CLOUD_TOKEN"):
                    os.environ.pop(k, None)
                self.assertEqual(
                    platform_paths.bambuild_config_dir("darwin"),
                    os.path.join(td, ".config", "bambuild"),
                )
                self.assertEqual(
                    platform_paths.bambuild_config_dir("win32"),
                    os.path.join(td, "Roaming", "BamBuild"),
                )
                self.assertEqual(
                    platform_paths.bambuild_cache_dir("linux"),
                    os.path.join(td, ".cache", "bambuild"),
                )
                self.assertEqual(
                    platform_paths.bambuild_cache_dir("win32"),
                    os.path.join(td, "Local", "BamBuild", "cache"),
                )
                self.assertEqual(
                    platform_paths.bambuild_work_dir(),
                    os.path.join(td, "state", "work"),
                )
                self.assertEqual(
                    platform_paths.bambu_cloud_token_path("darwin"),
                    os.path.join(td, ".config", "bambu-printer", "cloud-token.json"),
                )
                self.assertEqual(
                    platform_paths.bambu_cloud_token_path("win32"),
                    os.path.join(td, "Roaming", "BamBuild", "cloud-token.json"),
                )
                # Windows falls back to legacy POSIX token path if present and Roaming token missing
                legacy_tok = os.path.join(td, ".config", "bambu-printer", "cloud-token.json")
                os.makedirs(os.path.dirname(legacy_tok), exist_ok=True)
                with open(legacy_tok, "w", encoding="utf-8") as fh:
                    fh.write("{}")
                self.assertEqual(platform_paths.bambu_cloud_token_path("win32"), legacy_tok)


class TestSlicerEngineSecurity(unittest.TestCase):
    def _touch_exec(self, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(b"#!/bin/sh\n")
        os.chmod(path, stat.S_IRWXU)
        return path

    def test_linux_allows_slicer_and_rejects_shells_and_outside_roots(self):
        with tempfile.TemporaryDirectory() as td:
            root = os.path.join(td, "opt")
            outside = os.path.join(td, "untrusted")
            good_orca = self._touch_exec(os.path.join(root, "orca-slicer"))
            good_appimg = self._touch_exec(os.path.join(root, "OrcaSlicer_Linux_V2.3.AppImage"))
            bad_sh = self._touch_exec(os.path.join(root, "sh"))
            bad_py = self._touch_exec(os.path.join(root, "python3"))
            bad_outside = self._touch_exec(os.path.join(outside, "orca-slicer"))

            with mock.patch.dict(os.environ, {"BAMBUILD_ALLOWED_SLICER_ROOTS": root}, clear=False):
                with mock.patch.object(sys, "platform", "linux"):
                    self.assertTrue(slicer_engines.is_allowed_slicer_app_path(good_orca))
                    self.assertTrue(slicer_engines.is_allowed_slicer_app_path(good_appimg))
                    self.assertFalse(slicer_engines.is_allowed_slicer_app_path(bad_sh))
                    self.assertFalse(slicer_engines.is_allowed_slicer_app_path(bad_py))
                    self.assertFalse(slicer_engines.is_allowed_slicer_app_path(bad_outside))

    def test_windows_allows_slicer_exe_and_rejects_shells_case_insensitive(self):
        with tempfile.TemporaryDirectory() as td:
            prog = os.path.join(td, "ProgramFiles")
            good_bs = self._touch_exec(os.path.join(prog, "Bambu Studio", "bambu-studio.exe"))
            bad_cmd = self._touch_exec(os.path.join(prog, "cmd.exe"))
            bad_ps = self._touch_exec(os.path.join(prog, "powershell.exe"))
            bad_pwsh = self._touch_exec(os.path.join(prog, "pwsh.exe"))

            with mock.patch.dict(os.environ, {"BAMBUILD_ALLOWED_SLICER_ROOTS": prog}, clear=False):
                with mock.patch.object(sys, "platform", "win32"):
                    self.assertTrue(slicer_engines.is_allowed_slicer_app_path(good_bs))
                    self.assertFalse(slicer_engines.is_allowed_slicer_app_path(bad_cmd))
                    self.assertFalse(slicer_engines.is_allowed_slicer_app_path(bad_ps))
                    self.assertFalse(slicer_engines.is_allowed_slicer_app_path(bad_pwsh))

    def test_darwin_rejects_shell_or_interpreter_inside_app_bundle(self):
        with tempfile.TemporaryDirectory() as td:
            apps = os.path.join(td, "Applications")
            good_app = os.path.join(apps, "OrcaSlicer.app")
            good_bin = self._touch_exec(os.path.join(good_app, "Contents", "MacOS", "OrcaSlicer"))
            bad_app = os.path.join(apps, "FakeSlicer.app")
            bad_sh = self._touch_exec(os.path.join(bad_app, "Contents", "MacOS", "sh"))
            bad_py = self._touch_exec(os.path.join(bad_app, "Contents", "MacOS", "python3"))

            with mock.patch.dict(os.environ, {"BAMBUILD_ALLOWED_SLICER_ROOTS": apps}, clear=False):
                with mock.patch.object(sys, "platform", "darwin"):
                    self.assertTrue(slicer_engines.is_allowed_slicer_binary(good_bin, platform="darwin"))
                    self.assertTrue(slicer_engines._is_valid_custom_bundle_binary(good_app, good_bin, platform="darwin"))
                    self.assertFalse(slicer_engines.is_allowed_slicer_binary(bad_sh, platform="darwin"))
                    self.assertFalse(slicer_engines._is_valid_custom_bundle_binary(bad_app, bad_sh, platform="darwin"))
                    self.assertFalse(slicer_engines.is_allowed_slicer_binary(bad_py, platform="darwin"))
                    self.assertFalse(slicer_engines._is_valid_custom_bundle_binary(bad_app, bad_py, platform="darwin"))


class TestHostPathAndRemoteContainment(unittest.TestCase):
    def test_sensitive_credentials_and_windows_dirs_denied(self):
        with tempfile.TemporaryDirectory() as td:
            fake_home = os.path.join(td, "home")
            appdata = os.path.join(td, "AppData", "Roaming")
            local_app = os.path.join(td, "AppData", "Local")
            os.makedirs(os.path.join(fake_home, ".ssh"), exist_ok=True)
            os.makedirs(os.path.join(fake_home, ".kube"), exist_ok=True)
            os.makedirs(os.path.join(fake_home, ".docker"), exist_ok=True)
            os.makedirs(os.path.join(appdata, "Microsoft", "Credentials"), exist_ok=True)
            os.makedirs(os.path.join(local_app, "Microsoft", "Vault"), exist_ok=True)
            os.makedirs(os.path.join(fake_home, ".bambuild", "handoff"), exist_ok=True)
            for rel in (".netrc", ".git-credentials", os.path.join(".bambuild", "printers.json"), os.path.join(".bambuild", "desktop_settings.json")):
                p = os.path.join(fake_home, rel)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write("secret")

            env = {
                "HOME": fake_home,
                "USERPROFILE": fake_home,
                "APPDATA": appdata,
                "LOCALAPPDATA": local_app,
                "BAM_STATE_DIR": os.path.join(fake_home, ".bambuild"),
            }
            with mock.patch.dict(os.environ, env, clear=False):
                for blocked in (
                    os.path.join(fake_home, ".netrc"),
                    os.path.join(fake_home, ".git-credentials"),
                    os.path.join(fake_home, ".kube", "config"),
                    os.path.join(fake_home, ".docker", "config.json"),
                    os.path.join(appdata, "Microsoft", "Credentials", "cred"),
                    os.path.join(local_app, "Microsoft", "Vault", "v"),
                    os.path.join(fake_home, ".bambuild", "printers.json"),
                    os.path.join(fake_home, ".bambuild", "desktop_settings.json"),
                    "/etc/passwd",
                    "/proc/self/environ",
                ):
                    with self.assertRaises(http_routes.HostPathDeniedError, msg=f"expected denial for {blocked}"):
                        http_routes.validate_host_path(blocked, purpose="read")

                # ~/.bambuild/handoff is readable
                handoff_f = os.path.join(fake_home, ".bambuild", "handoff", "plate1.gcode.3mf")
                with open(handoff_f, "wb") as fh:
                    fh.write(b"PK")
                self.assertEqual(
                    http_routes.validate_host_path(handoff_f, purpose="read"),
                    os.path.realpath(handoff_f),
                )

    def test_remote_caller_blocked_from_home_and_sibling_files_when_project_in_home(self):
        with tempfile.TemporaryDirectory() as td:
            fake_home = os.path.join(td, "home")
            proj_sub = os.path.join(fake_home, "prints", "rocket")
            os.makedirs(proj_sub, exist_ok=True)
            home_proj = os.path.join(fake_home, "part.3mf")
            home_notes = os.path.join(fake_home, "notes.txt")
            sub_proj = os.path.join(proj_sub, "body.3mf")
            sub_guide = os.path.join(proj_sub, "guide.md")
            for p in (home_proj, home_notes, sub_proj, sub_guide):
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write("data")

            state_dir = os.path.join(fake_home, ".bambuild")
            env = {"HOME": fake_home, "USERPROFILE": fake_home, "BAM_STATE_DIR": state_dir}
            with mock.patch.dict(os.environ, env, clear=False):
                os.environ.pop("BAM_ALLOWED_ROOTS", None)
                hub = ws_server.WorkspaceHub(persist_path=None)
                with hub.lock:
                    hub.state["file"] = home_proj
                    hub.plates = [{"id": "p1", "file": home_proj, "source_file": home_proj, "plate_num": 1}]

                # Exact loaded project file in $HOME is readable remotely...
                self.assertEqual(hub.validate_host_path(home_proj, purpose="read", remote=True), os.path.realpath(home_proj))
                # ...but sibling file in $HOME is DENIED remotely!
                with self.assertRaises(http_routes.HostPathDeniedError):
                    hub.validate_host_path(home_notes, purpose="read", remote=True)
                # ...while local caller can still read ~/notes.txt
                self.assertEqual(hub.validate_host_path(home_notes, purpose="read", remote=False), os.path.realpath(home_notes))

                # Project in a subdirectory deeper than $HOME admits ONLY the exact loaded file remotely,
                # NEVER its parent directory (so opening ~/Documents/bracket.3mf cannot expose ~/Documents/taxes.pdf!)
                with hub.lock:
                    hub.plates.append({"id": "p2", "file": sub_proj, "source_file": sub_proj, "plate_num": 1})
                self.assertEqual(hub.validate_host_path(sub_proj, purpose="read", remote=True), os.path.realpath(sub_proj))
                with self.assertRaises(http_routes.HostPathDeniedError):
                    hub.validate_host_path(sub_guide, purpose="read", remote=True)
                with self.assertRaises(http_routes.HostPathDeniedError):
                    hub.validate_host_path(sub_proj, purpose="write", remote=True)

                # Project in an ancestor of $HOME admits exact file only, NEVER the ancestor directory (which contains $HOME!)
                anc_proj = os.path.join(td, "ancestor_part.3mf")
                with open(anc_proj, "w", encoding="utf-8") as fh:
                    fh.write("anc")
                with hub.lock:
                    hub.plates.append({"id": "p3", "file": anc_proj, "source_file": anc_proj, "plate_num": 1})
                self.assertEqual(hub.validate_host_path(anc_proj, purpose="read", remote=True), os.path.realpath(anc_proj))
                with self.assertRaises(http_routes.HostPathDeniedError):
                    hub.validate_host_path(home_notes, purpose="read", remote=True)

                # Remote fs_list with no path defaults to ~/.bambuild/uploads, NOT $HOME, and omits $HOME presets
                res = hub.fs_list(None, remote=True)
                self.assertEqual(res["path"], os.path.realpath(os.path.join(state_dir, "uploads")))
                self.assertNotEqual(res["home"], os.path.realpath(fake_home))
                preset_paths = [os.path.realpath(p["path"]) for p in res["presets"]]
                self.assertNotIn(os.path.realpath(fake_home), preset_paths)
                self.assertIsNone(res["parent"])

    def test_forwarded_header_classifies_loopback_request_as_remote(self):
        with tempfile.TemporaryDirectory() as td:
            fake_home = os.path.join(td, "home")
            state_dir = os.path.join(fake_home, ".bambuild")
            os.makedirs(fake_home, exist_ok=True)
            secret_note = os.path.join(fake_home, "notes.txt")
            with open(secret_note, "w", encoding="utf-8") as fh:
                fh.write("private")

            env = {"HOME": fake_home, "USERPROFILE": fake_home, "BAM_STATE_DIR": state_dir}
            with mock.patch.dict(os.environ, env, clear=False):
                os.environ.pop("BAM_ALLOWED_ROOTS", None)
                hub = ws_server.WorkspaceHub(persist_path=None)
                handler_cls = http_routes.make_handler(hub=hub)
                srv = ws_server.WorkspaceHTTPServer(("127.0.0.1", 0), handler_cls)
                port = srv.server_address[1]
                th = threading.Thread(target=srv.serve_forever, daemon=True)
                th.start()
                try:
                    # Proxied GET /api/fs/list with no path -> defaults to uploads, not $HOME
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request("GET", "/api/fs/list", headers={"X-Forwarded-For": "100.64.0.9"})
                    resp = conn.getresponse()
                    data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(data["path"], os.path.realpath(os.path.join(state_dir, "uploads")))
                    conn.close()

                    # Proxied GET /api/fs/list?path=$HOME -> 403
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request(
                        "GET",
                        "/api/fs/list?path=" + fake_home,
                        headers={"X-Forwarded-For": "100.64.0.9"},
                    )
                    resp = conn.getresponse()
                    resp.read()
                    self.assertEqual(resp.status, 403)
                    conn.close()
                finally:
                    srv.shutdown()
                    srv.server_close()


if __name__ == "__main__":
    unittest.main()
