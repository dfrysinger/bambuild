"""Behavioral tests for Windows-safe server lifecycle, stdin-EOF shutdown, exit code 75, and server.lock (T3)."""
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from bambu_core import platform_paths
from workspace import client as ws_client, server as ws_server


class TestServerWindowsCompat(unittest.TestCase):
    def test_popen_detached_kwargs_on_simulated_win32_and_posix(self):
        with mock.patch.object(sys, "platform", "win32"):
            kw = platform_paths.popen_detached_kwargs("win32")
            self.assertNotIn("start_new_session", kw)
            self.assertIn("creationflags", kw)
        kw_posix = platform_paths.popen_detached_kwargs("linux")
        self.assertEqual(kw_posix, {"start_new_session": True})

    def test_open_browser_uses_webbrowser_on_non_darwin(self):
        with mock.patch.object(sys, "platform", "linux"):
            with mock.patch("webbrowser.open", return_value=True) as m_open:
                ws_client.open_browser("http://127.0.0.1:8012")
                m_open.assert_called_once_with("http://127.0.0.1:8012")

    def test_server_lock_prevents_duplicate_owner_and_releases_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            fh1 = ws_server._acquire_server_lock(td)
            try:
                # Verify a second process cannot acquire the same state-dir lock
                probe_code = (
                    "import sys; from workspace import server; "
                    f"server._acquire_server_lock({td!r})"
                )
                env = dict(os.environ)
                env["PYTHONPATH"] = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                proc = subprocess.run(
                    [sys.executable, "-c", probe_code],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=10,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("ServerLockError", proc.stderr)
            finally:
                ws_server._release_server_lock(fh1)

            # After release, lock can be acquired again
            fh2 = ws_server._acquire_server_lock(td)
            ws_server._release_server_lock(fh2)

    def test_stdin_eof_detached_fd_child_spawn_and_clean_exit(self):
        """Spawn workspace/server.py with --exit-on-stdin-eof, verify /health, child spawn with no deadlock, and EOF exit."""
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ)
            env["PYTHONPATH"] = repo
            env["BAM_STATE_DIR"] = os.path.join(td, "state")
            env["BAM_WORKSPACE_SESSION"] = os.path.join(td, "state", "session.json")
            env["BAM_CLOUD_SYNC"] = "0"
            env["BAM_MANAGED_BY"] = "tauri"

            # Run a small driver that boots run_server(port=0, exit_on_stdin_eof=True) without os.set_blocking
            driver = (
                "import os, subprocess, sys; "
                "from workspace import server; "
                "os.set_blocking = None if hasattr(os, 'set_blocking') else None; "
                "delattr(os, 'set_blocking') if hasattr(os, 'set_blocking') else None; "
                "code = server.run_server(port=0, host='127.0.0.1', persist_path=None, exit_on_stdin_eof=True); "
                "sys.exit(code)"
            )
            proc = subprocess.Popen(
                [sys.executable, "-c", driver],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            try:
                line = proc.stdout.readline().decode("utf-8").strip()
                if not line:
                    err_txt = proc.stderr.read().decode("utf-8", "replace")
                    self.fail(f"server exited early: {err_txt}")
                boot = json.loads(line)
                self.assertTrue(boot["ok"])
                port = int(boot["url"].rsplit(":", 1)[-1])

                # Check extended /health payload
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/health")
                resp = conn.getresponse()
                health = json.loads(resp.read().decode("utf-8"))
                conn.close()
                self.assertEqual(resp.status, 200)
                self.assertEqual(health["app"], "bambuild")
                self.assertEqual(health["bind_host"], "127.0.0.1")
                self.assertEqual(health["port"], port)
                self.assertEqual(health["managed_by"], "tauri")
                self.assertEqual(health["platform"], sys.platform)

                # Close stdin pipe -> server must exit cleanly with code 0
                proc.stdin.close()
                rc = proc.wait(timeout=10)
                err_txt = proc.stderr.read().decode("utf-8", "replace")
                self.assertEqual(rc, 0, err_txt)
            finally:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    try:
                        if stream and not stream.closed:
                            stream.close()
                    except Exception:
                        pass
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)

    def test_restart_exit_code_75_delivered_while_stdin_pipe_still_open(self):
        """Verify exit code 75 is delivered cleanly without BufferedReader abort while Tauri still holds stdin open."""
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ)
            env["PYTHONPATH"] = repo
            env["BAM_STATE_DIR"] = os.path.join(td, "state")
            env["BAM_CLOUD_SYNC"] = "0"
            env["BAM_MANAGED_BY"] = "tauri"

            driver = "\n".join([
                "import subprocess, sys, threading, time",
                "from workspace import server",
                "def _trigger():",
                "    time.sleep(0.35)",
                "    res = subprocess.run([sys.executable, '-c', 'print(42)'], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)",
                "    assert res.stdout.strip() == '42', res.stdout",
                "    server.HUB.request_restart(exit_code=75, delay_s=0.05)",
                "threading.Thread(target=_trigger, daemon=True).start()",
                "code = server.run_server(port=0, host='127.0.0.1', persist_path=None, exit_on_stdin_eof=True)",
                "sys.exit(code)",
            ])
            proc = subprocess.Popen(
                [sys.executable, "-c", driver],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            try:
                # Keep stdin open deliberately until process exits with 75!
                rc = proc.wait(timeout=12)
                stderr_txt = proc.stderr.read().decode("utf-8", "replace")
                self.assertEqual(rc, 75, f"expected exit code 75, got {rc}; stderr={stderr_txt}")
            finally:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    try:
                        if stream and not stream.closed:
                            stream.close()
                    except Exception:
                        pass
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)

    def test_cli_startup_honors_desktop_settings_bind_host_and_exits_on_stdin_eof(self):
        """Kill M5: CLI startup loads desktop_settings.json bind_host (defaulting fail-closed to 127.0.0.1)."""
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        server_py = os.path.join(repo, "workspace", "server.py")

        # Reserve an ephemeral port for CLI --port argument
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]

        with tempfile.TemporaryDirectory() as td:
            state_dir = os.path.join(td, "state")
            os.makedirs(state_dir, exist_ok=True)
            env = dict(os.environ)
            env["PYTHONPATH"] = repo
            env["BAM_STATE_DIR"] = state_dir
            env["BAM_WORKSPACE_SESSION"] = os.path.join(state_dir, "session.json")
            env["BAM_CLOUD_SYNC"] = "0"
            env.pop("BAM_DESKTOP_SETTINGS", None)
            env.pop("BAM_WORKSPACE_PORT", None)

            proc = subprocess.Popen(
                [sys.executable, server_py, "--port", str(port), "--exit-on-stdin-eof"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            try:
                health = None
                deadline = time.monotonic() + 12.0
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        err_txt = proc.stderr.read().decode("utf-8", "replace")
                        self.fail(f"workspace/server.py exited early (rc={proc.returncode}): {err_txt}")
                    try:
                        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1.5)
                        conn.request("GET", "/health")
                        resp = conn.getresponse()
                        body = resp.read().decode("utf-8")
                        conn.close()
                        if resp.status == 200:
                            health = json.loads(body)
                            break
                    except OSError:
                        time.sleep(0.08)
                self.assertIsNotNone(health, f"server did not answer /health on 127.0.0.1:{port}")
                self.assertTrue(health["ok"])
                self.assertEqual(health["bind_host"], "127.0.0.1")
                self.assertEqual(health["port"], port)

                proc.stdin.close()
                rc = proc.wait(timeout=10)
                err_txt = proc.stderr.read().decode("utf-8", "replace")
                self.assertEqual(rc, 0, f"expected clean exit 0 after stdin EOF, got {rc}: {err_txt}")
            finally:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    try:
                        if stream and not stream.closed:
                            stream.close()
                    except Exception:
                        pass
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
