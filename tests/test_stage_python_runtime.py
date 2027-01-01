"""Tests for staged Python app runtime completeness (kills M8)."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STAGE_SCRIPT = os.path.join(REPO_ROOT, "scripts", "stage_python_runtime.py")


def _load_stage_module():
    spec = importlib.util.spec_from_file_location("stage_python_runtime", STAGE_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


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


if __name__ == "__main__":
    unittest.main()
