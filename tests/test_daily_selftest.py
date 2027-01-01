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


def test_ac8_run_tests_merge_plan_stamp_eligibility_and_pre_push_hook(tmp_path):
    """AC-8: --merge plan includes real Studio gate, skipped runs write no stamp, pre-push guards main/v*."""
    import json
    import subprocess
    import sys

    repo = os.path.dirname(HERE)
    run_tests = os.path.join(repo, "bin", "run-tests")
    install_hooks = os.path.join(repo, "bin", "install-hooks")

    # 1. --plan-only for --merge with BAM_SKIP_REAL_STUDIO=1 must mark stamp_eligible=False
    env_skip = dict(os.environ, BAM_SKIP_REAL_STUDIO="1")
    r_skip = subprocess.run([sys.executable, run_tests, "--merge", "--plan-only"], capture_output=True, text=True, env=env_skip, check=True)
    plan_skip = json.loads(r_skip.stdout)
    assert plan_skip["tier"] == "merge"
    assert plan_skip["stamp_eligible"] is False
    assert any("BAM_SKIP_REAL_STUDIO=1" in s for s in plan_skip["skipped"])

    # 2. On macOS without skip, --merge --plan-only includes e2e_bsgui_real_studio.py --mode merge
    env_full = dict(os.environ)
    env_full.pop("BAM_SKIP_REAL_STUDIO", None)
    r_full = subprocess.run([sys.executable, run_tests, "--merge", "--plan-only"], capture_output=True, text=True, env=env_full, check=True)
    plan_full = json.loads(r_full.stdout)
    if sys.platform == "darwin":
        assert any("e2e_bsgui_real_studio.py --mode merge" in s for s in plan_full["steps"])

    # 3. Verify _write_merge_stamp refuses to write when any step was skipped
    loader = importlib.machinery.SourceFileLoader("bam_run_tests", run_tests)
    rt = loader.load_module()
    assert rt._write_merge_stamp(repo, skipped=["tests/e2e_bsgui_real_studio.py (BAM_SKIP_REAL_STUDIO=1)"]) is None

    # 4. Test installed pre-push hook in an isolated temp git repo (POSIX hosts)
    if sys.platform == "win32":
        return
    gdir = tmp_path / "repo"
    gdir.mkdir()
    subprocess.run(["git", "-C", str(gdir), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(gdir), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(gdir), "config", "user.name", "Test"], check=True)
    # Create a fake bin/run-tests inside temp repo that records whether BAM_SKIP_REAL_STUDIO was unset
    (gdir / "bin").mkdir()
    marker = tmp_path / "hook_env.txt"
    (gdir / "bin" / "run-tests").write_text(
        f"#!/usr/bin/env python3\nimport os, sys\nopen({str(marker)!r}, 'w').write('skip=' + repr(os.environ.get('BAM_SKIP_REAL_STUDIO')) + ' args=' + repr(sys.argv[1:]))\nsys.exit(1)\n",
        encoding="utf-8",
    )
    os.chmod(gdir / "bin" / "run-tests", 0o755)
    (gdir / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(gdir), "add", "."], check=True)
    subprocess.run(["git", "-C", str(gdir), "commit", "-q", "-m", "init"], check=True)
    head_sha = subprocess.run(["git", "-C", str(gdir), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()

    subprocess.run(["bash", install_hooks, str(gdir)], check=True)
    hook = gdir / ".git" / "hooks" / "pre-push"
    assert hook.is_file()

    # (a) Feature branch push passes immediately without running --merge
    r_feat = subprocess.run(
        [str(hook)], cwd=str(gdir),
        input=f"refs/heads/feat {head_sha} refs/heads/feat 0000000000000000000000000000000000000000\n",
        capture_output=True, text=True,
    )
    assert r_feat.returncode == 0 and not marker.exists()

    # (b) Push to main with inherited BAM_SKIP_REAL_STUDIO=1 MUST unset BAM_SKIP_REAL_STUDIO and run --merge (failing here because fake runner returns 1)
    r_main_fail = subprocess.run(
        [str(hook)], cwd=str(gdir),
        input=f"refs/heads/main {head_sha} refs/heads/main 0000000000000000000000000000000000000000\n",
        capture_output=True, text=True,
        env=dict(os.environ, BAM_SKIP_REAL_STUDIO="1"),
    )
    assert r_main_fail.returncode != 0
    assert marker.read_text() == "skip=None args=['--merge']"

    # (c) Skipped --merge exiting 0 WITHOUT writing a stamp MUST still fail closed in pre-push!
    (gdir / "bin" / "run-tests").write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n", encoding="utf-8")
    os.chmod(gdir / "bin" / "run-tests", 0o755)
    subprocess.run(["git", "-C", str(gdir), "add", "bin/run-tests"], check=True)
    subprocess.run(["git", "-C", str(gdir), "commit", "--no-verify", "-q", "-m", "runner exits 0 without stamp"], check=True)
    sha2 = subprocess.run(["git", "-C", str(gdir), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    r_no_stamp = subprocess.run(
        [str(hook)], cwd=str(gdir),
        input=f"refs/heads/main {sha2} refs/heads/main 0000000000000000000000000000000000000000\n",
        capture_output=True, text=True,
    )
    assert r_no_stamp.returncode != 0, "pre-push must reject push if --merge exited 0 without producing a stamp"

    # (d) Two-ref push (unstamped main + stamped v1.0.0 tag listed LAST) MUST still reject!
    (gdir / ".git" / "bambuild-merge-gate.json").write_text(
        json.dumps({"commit": head_sha, "tier": "merge", "real_studio_passed": True}),
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(gdir), "tag", "-a", "v1.0.0", "-m", "rel", head_sha], check=True)
    tag_obj_sha = subprocess.run(["git", "-C", str(gdir), "rev-parse", "v1.0.0"], capture_output=True, text=True, check=True).stdout.strip()
    assert tag_obj_sha != head_sha  # confirm annotated tag object SHA differs from commit SHA
    r_two_refs = subprocess.run(
        [str(hook)], cwd=str(gdir),
        input=(
            f"refs/heads/main {sha2} refs/heads/main 0000000000000000000000000000000000000000\n"
            f"refs/tags/v1.0.0 {tag_obj_sha} refs/tags/v1.0.0 0000000000000000000000000000000000000000\n"
        ),
        capture_output=True, text=True,
    )
    assert r_two_refs.returncode != 0, "Two-ref push with unstamped main + stamped tag last MUST fail"

    # (e) Annotated tag peeled to stamped commit SHA passes cleanly!
    r_ann_ok = subprocess.run(
        [str(hook)], cwd=str(gdir),
        input=f"refs/tags/v1.0.0 {tag_obj_sha} refs/tags/v1.0.0 0000000000000000000000000000000000000000\n",
        capture_output=True, text=True,
    )
    assert r_ann_ok.returncode == 0, f"Annotated tag peeling to stamped commit must pass: {r_ann_ok.stderr}"


def test_ac9_daily_selftest_multi_printer_dry_run_canary_never_sends_live(monkeypatch):
    """AC-9: Multi-printer canary sends valid gui/server.py {cmd, args, dry_run: True} payloads and skips offline/empty."""
    from gui import server as gui_server

    posted = []

    def _fake_post(url, payload, timeout=90):
        # Verify exact gui/server.py Handler.do_POST contract: cmd, nested args dict, top-level dry_run=True!
        assert payload.get("cmd") == "print"
        assert isinstance(payload.get("args"), dict)
        assert payload.get("dry_run") is True
        assert "dry" not in payload
        assert os.path.isfile(payload["args"]["file"])
        assert payload["args"].get("printer_name")
        posted.append((url, dict(payload)))
        return 200, {"ok": True, "dry_run": True}

    monkeypatch.setattr(ds, "http_post_json", _fake_post)
    printers = [
        {"id": "p1", "name": "Desk H2D", "model": "H2D", "serial": "SER_H2D"},
        {"id": "p2", "name": "Studio P3C", "model": "P3C", "serial": "SER_P3C"},
        {"id": "p3", "name": "Offline A1", "model": "A1", "serial": "SER_A1"},
    ]
    # 1. Empty fresh_devices={} (all printers powered off overnight) MUST skip every printer (zero false failures!)
    res_empty = ds.run_multi_printer_dry_run_canary(
        bsgui_url="http://127.0.0.1:8011", printers=printers, fresh_devices={}, include_connect=True
    )
    assert res_empty == [] and posted == []

    # 2. Two online printers + one OFFLINE -> exercises Studio + Connect with dry_run=True only on online printers
    fresh = {
        "SER_H2D": {"connected": True, "print": {"gcode_state": "IDLE"}},
        "SER_P3C": {"connected": True, "print": {"gcode_state": "FINISH"}},
        "SER_A1": {"connected": True, "print": {"gcode_state": "OFFLINE"}},
    }
    res = ds.run_multi_printer_dry_run_canary(
        bsgui_url="http://127.0.0.1:8011", printers=printers, fresh_devices=fresh, include_connect=True
    )
    assert [(r["printer"], r["transport"]) for r in res] == [
        ("Desk H2D", "bambu_studio"),
        ("Desk H2D", "bambu_connect"),
        ("Studio P3C", "bambu_studio"),
        ("Studio P3C", "bambu_connect"),
    ]
    assert all(r["ok"] for r in res)
    assert all(p["dry_run"] is True for _, p in posted)
    assert hasattr(gui_server, "Handler")


def test_run_all_gui_invokes_multi_printer_canary_and_nightly_real_studio_matrix(tmp_path, monkeypatch):
    """M11 killer: run_all(skip_gui=False) invokes BOTH run_multi_printer_dry_run_canary() and nightly 16-model real-Studio matrix."""
    import json
    import sys
    from cloud import status_store
    from gui import cloud as gui_cloud

    invocations = []
    canary_calls = []
    fresh_devs = {"SER_H2D": {"connected": True, "print": {"gcode_state": "IDLE"}}}

    def fake_run_cmd(argv, timeout=180, env=None):
        invocations.append(list(argv))
        if len(argv) >= 3 and os.path.basename(argv[1]) == "agentctl" and argv[2] == "selftest":
            return {
                "ok": True,
                "exit_code": 0,
                "seconds": 0.5,
                "stdout": json.dumps({"ok": True, "passed": 5, "failed": 0, "theme": "light"}),
                "stderr": "",
            }
        if len(argv) >= 4 and os.path.basename(argv[1]) == "agentctl" and argv[2] == "camera":
            with open(argv[3], "wb") as fh:
                fh.write(b"\xff\xd8" + b"\x00" * 2048)
            return {"ok": True, "exit_code": 0, "seconds": 0.2, "stdout": "ok", "stderr": ""}
        return {"ok": True, "exit_code": 0, "seconds": 0.4, "stdout": "ok", "stderr": ""}

    def fake_canary(bsgui_url=None, fresh_devices=None, **kw):
        canary_calls.append({"bsgui_url": bsgui_url, "fresh_devices": fresh_devices})
        return [
            {"printer": "Desk H2D", "model": "H2D", "transport": "bambu_studio", "ok": True, "code": 200, "detail": "dry_run ok"},
        ]

    monkeypatch.setattr(ds, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(ds, "GATEWAY", "")
    monkeypatch.setattr(ds, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(ds, "http_json", lambda url, timeout=8: (200, {"ok": True, "pid": 1, "app_pid": 2}))
    monkeypatch.setattr(ds, "studio_version", lambda *a, **kw: "02.09.02.65")
    monkeypatch.setattr(ds, "mac_theme", lambda: "light")
    monkeypatch.setattr(ds, "hid_idle_seconds", lambda: 120.0)
    monkeypatch.setattr(ds, "run_multi_printer_dry_run_canary", fake_canary)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(gui_cloud, "read", lambda: {"state": "IDLE", "age_s": 1.0, "token_days_left": 45.0})
    monkeypatch.setattr(status_store, "list_fresh_devices", lambda *a, **kw: fresh_devs)

    rc = ds.run_all(skip_gui=False, no_notify=True)
    assert rc == 0

    latest = json.loads((tmp_path / "selftest-latest.json").read_text())
    assert latest["ok"] is True
    assert latest["gui_ran"] is True
    check_names = [c["name"] for c in latest["checks"]]
    assert "agentctl_selftest" in check_names
    assert "canary:Desk H2D" in check_names
    assert "real_studio_nightly_matrix" in check_names

    # Assert multi-printer dry_run canary was actually invoked with fresh_devices
    assert len(canary_calls) == 1
    assert canary_calls[0]["fresh_devices"] == fresh_devs

    # Assert both nightly preflight and full nightly real-Studio 16-model matrix commands were invoked
    nightly_cmds = [a for a in invocations if len(a) >= 2 and os.path.basename(a[1]) == "e2e_bsgui_real_studio.py"]
    assert any("--mode" in a and "nightly" in a and "--preflight-only" in a for a in nightly_cmds), f"missing preflight in {nightly_cmds!r}"
    assert any("--mode" in a and "nightly" in a and "--preflight-only" not in a for a in nightly_cmds), f"missing nightly run in {nightly_cmds!r}"
