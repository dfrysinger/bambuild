"""Unit tests for bin/daily-selftest (repair prompt, version tracking, notify payload). No app or network."""
import importlib.machinery
import importlib.util
import os
import plistlib

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "bin", "daily-selftest")

_loader = importlib.machinery.SourceFileLoader("daily_selftest", SCRIPT)
_spec = importlib.util.spec_from_loader("daily_selftest", _loader)
ds = importlib.util.module_from_spec(_spec)
_loader.exec_module(ds)


def test_studio_version_reads_plist_and_handles_missing(tmp_path):
    p = tmp_path / "Info.plist"
    with open(p, "wb") as f:
        plistlib.dump({"CFBundleShortVersionString": "02.09.02.65"}, f)
    assert ds.studio_version(str(p)) == "02.09.02.65"
    assert ds.studio_version(str(tmp_path / "nope.plist")) == "missing"


def test_build_repair_prompt_includes_version_evidence_and_instructions():
    rep = {
        "timestamp": "2026-12-18T09:00:00-0700",
        "studio_version": "02.10.00.01",
        "previous_studio_version": "02.09.02.65",
        "version_changed": True,
        "theme": "light",
        "token_days_left": 82.4,
        "failures": [
            {"name": "selftest:light (dry)", "detail": "exit 3: Lamp not found",
             "evidence": "/tmp/ev/20261218-light-dry", "report": "/tmp/ev/selftest.json"},
        ],
    }
    md = ds.build_repair_prompt(rep)
    assert "02.10.00.01" in md and "02.09.02.65" in md and "changed: `True`" in md
    assert "/tmp/ev/20261218-light-dry/SUMMARY.md" in md
    assert "selftest:light (dry)" in md
    assert "tests/screens/" in md


def test_notify_failure_calls_persistent_and_mobile(monkeypatch):
    calls = []
    monkeypatch.setattr(ds, "ha_call", lambda svc, payload, **kw: calls.append((svc, payload)) or (True, "HTTP 200"))
    rep = {
        "studio_version": "02.10.00.01",
        "previous_studio_version": "02.09.02.65",
        "version_changed": True,
        "theme": "dark",
        "failures": [{"name": "test_screens", "detail": "1 failed"}],
    }
    res = ds.notify_failure(rep, "/tmp/repair-prompt.md", notify_service="mobile_app_phone")
    assert set(res) == {"persistent_notification", "notify/mobile_app_phone"}
    assert calls[0][0] == "persistent_notification/create"
    assert calls[0][1]["notification_id"] == ds.NOTIF_ID
    assert "02.09.02.65 -> 02.10.00.01" in calls[0][1]["title"]
    assert calls[1][0] == "notify/mobile_app_phone"


def test_run_all_wires_cloud_e2e_and_live_cli_slice_matrix(tmp_path, monkeypatch):
    import json
    from gui import cloud as gui_cloud

    invocations = []

    def fake_run_cmd(argv, timeout=180, env=None):
        invocations.append((list(argv), timeout, dict(env or {})))
        return {"ok": True, "exit_code": 0, "seconds": 0.4, "stdout": "ok", "stderr": ""}

    monkeypatch.setenv("BAM_SKIP_LIVE_CLI", "1")
    monkeypatch.setattr(ds, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(ds, "GATEWAY", "")
    monkeypatch.setattr(ds, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(ds, "http_json", lambda url, timeout=8: (200, {"ok": True, "pid": 1, "app_pid": 2}))
    monkeypatch.setattr(ds, "studio_version", lambda *a, **kw: "02.09.02.65")
    monkeypatch.setattr(ds, "mac_theme", lambda: "light")
    monkeypatch.setattr(gui_cloud, "read", lambda: {"state": "IDLE", "age_s": 1.0, "token_days_left": 45.0})

    rc = ds.run_all(skip_gui=True, no_notify=True)
    assert rc == 0

    latest = json.loads((tmp_path / "selftest-latest.json").read_text())
    check_names = [c["name"] for c in latest["checks"]]
    assert "offline_tests" in check_names
    assert "cloud_multi_model_e2e" in check_names
    assert "bambu_cli_slice_matrix" in check_names
    assert latest["ok"] is True

    by_script = {os.path.basename(argv[1]): (argv, env) for argv, _, env in invocations}
    assert "run-tests" in by_script
    assert by_script["run-tests"][1].get("BAM_SKIP_LIVE_CLI") == "1"
    assert "BAM_REQUIRE_LIVE_CLI" not in by_script["run-tests"][1]
    assert "test_cloud_multi_model_e2e.py" in by_script
    assert ds.REPO in by_script["test_cloud_multi_model_e2e.py"][1].get("PYTHONPATH", "")
    assert "test_filament_profiles.py" in by_script
    assert "BAM_SKIP_LIVE_CLI" not in by_script["test_filament_profiles.py"][1]
    assert by_script["test_filament_profiles.py"][1].get("BAM_REQUIRE_LIVE_CLI") == "1"
    assert ds.REPO in by_script["test_filament_profiles.py"][1].get("PYTHONPATH", "")


def test_run_all_reports_cli_slice_matrix_failure_in_repair_brief(tmp_path, monkeypatch):
    import json
    from gui import cloud as gui_cloud

    def fake_run_cmd(argv, timeout=180, env=None):
        if os.path.basename(argv[1]) == "test_filament_profiles.py":
            return {"ok": False, "exit_code": 1, "seconds": 1.2, "stdout": "", "stderr": "H2D profile renamed"}
        return {"ok": True, "exit_code": 0, "seconds": 0.2, "stdout": "ok", "stderr": ""}

    monkeypatch.setattr(ds, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(ds, "GATEWAY", "")
    monkeypatch.setattr(ds, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(ds, "http_json", lambda url, timeout=8: (200, {"ok": True, "pid": 1, "app_pid": 2}))
    monkeypatch.setattr(ds, "studio_version", lambda *a, **kw: "02.10.00.01")
    monkeypatch.setattr(ds, "mac_theme", lambda: "dark")
    monkeypatch.setattr(gui_cloud, "read", lambda: {"state": "IDLE", "age_s": 1.0, "token_days_left": 45.0})

    rc = ds.run_all(skip_gui=True, no_notify=True)
    assert rc == 1
    latest = json.loads((tmp_path / "selftest-latest.json").read_text())
    assert [f["name"] for f in latest["failures"]] == ["bambu_cli_slice_matrix"]
    repair_md = (tmp_path / "repair-prompt.md").read_text()
    assert "bambu_cli_slice_matrix" in repair_md
    assert "H2D profile renamed" in repair_md
