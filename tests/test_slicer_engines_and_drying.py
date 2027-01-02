"""Tests for pluggable slicer engines (Bambu Studio, OrcaSlicer, custom forks) and G-code drying."""
import hashlib
import json
import os
import plistlib
import tempfile
import unittest
import zipfile

from bambu_core import drying_gcode, slicer_engines
from gui import slicer as gui_slicer
from workspace import print_pipeline, printers, slicer_catalog


class SlicerEnginesRegistryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bam-eng-test-")
        self._orig_reg = os.environ.get("BAMBUILD_SLICERS_FILE")
        self._orig_autodisc = os.environ.get("BAMBUILD_DISABLE_APP_AUTODISCOVERY")
        self._orig_roots = os.environ.get("BAMBUILD_ALLOWED_SLICER_ROOTS")
        os.environ["BAMBUILD_SLICERS_FILE"] = os.path.join(self._tmp.name, "slicers.json")
        os.environ["BAMBUILD_DISABLE_APP_AUTODISCOVERY"] = "1"
        os.environ["BAMBUILD_ALLOWED_SLICER_ROOTS"] = self._tmp.name

    def tearDown(self):
        if self._orig_reg is None:
            os.environ.pop("BAMBUILD_SLICERS_FILE", None)
        else:
            os.environ["BAMBUILD_SLICERS_FILE"] = self._orig_reg
        if self._orig_autodisc is None:
            os.environ.pop("BAMBUILD_DISABLE_APP_AUTODISCOVERY", None)
        else:
            os.environ["BAMBUILD_DISABLE_APP_AUTODISCOVERY"] = self._orig_autodisc
        if self._orig_roots is None:
            os.environ.pop("BAMBUILD_ALLOWED_SLICER_ROOTS", None)
        else:
            os.environ["BAMBUILD_ALLOWED_SLICER_ROOTS"] = self._orig_roots
        self._tmp.cleanup()

    def _make_fake_app(self, name, exe_name="OrcaSlicer", version="2.4.2-fine", bundle_id="com.orcaslicer.FineLayers"):
        app = os.path.join(self._tmp.name, "%s.app" % name)
        mac = os.path.join(app, "Contents", "MacOS")
        prof = os.path.join(app, "Contents", "Resources", "profiles", "BBL", "process")
        os.makedirs(mac, exist_ok=True)
        os.makedirs(prof, exist_ok=True)
        bin_p = os.path.join(mac, exe_name)
        with open(bin_p, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\nexit 0\n")
        os.chmod(bin_p, 0o755)
        with open(os.path.join(app, "Contents", "Info.plist"), "wb") as fh:
            plistlib.dump({
                "CFBundleName": name,
                "CFBundleExecutable": exe_name,
                "CFBundleShortVersionString": version,
                "CFBundleIdentifier": bundle_id,
            }, fh)
        with open(os.path.join(prof, "fine_layers_common.json"), "w", encoding="utf-8") as fh:
            json.dump({"name": "fine_layers_common", "fine_layer_height": "0.05", "fine_layer_flow_ratio": "1.05"}, fh)
        return app, bin_p

    def test_custom_fork_upsert_inference_and_remove(self):
        app, bin_p = self._make_fake_app("OrcaSlicer-FineLayers")
        added = slicer_engines.upsert_slicer_engine({
            "id": "orca-fine-layers",
            "name": "OrcaSlicer (Fine Layers)",
            "app_path": app,
            "notes": "Two layer heights per layer",
        })
        self.assertEqual(added["id"], "orca-fine-layers")
        self.assertEqual(added["family"], "orca")
        self.assertEqual(added["binary"], os.path.realpath(bin_p))
        self.assertEqual(added["version"], "2.4.2-fine")
        self.assertTrue(added["available"])
        self.assertTrue(added["custom"])
        self.assertTrue(os.path.isdir(added["profiles_dir"]))

        listed = slicer_engines.list_slicer_engines(include_unavailable=True)
        ids = [e["id"] for e in listed]
        self.assertIn("bambu_studio", ids)
        self.assertIn("orca-fine-layers", ids)

        # Schema reconciliation automatically surfaces fork-only keys (fine_layer_height!)
        schema = slicer_catalog.reconcile_schema(printer_model="P1S", slicer_engine="orca-fine-layers")
        self.assertEqual(schema["slicer_engine"]["id"], "orca-fine-layers")
        field_keys = {f["key"] for f in schema["fields"]}
        self.assertIn("fine_layer_height", field_keys)
        self.assertIn("fine_layer_flow_ratio", field_keys)

        # Built-in IDs cannot be overwritten or removed
        with self.assertRaises(ValueError):
            slicer_engines.upsert_slicer_engine({"id": "bambu_studio", "name": "Hack", "app_path": app})
        with self.assertRaises(ValueError):
            slicer_engines.remove_slicer_engine("orca_slicer")

        # Missing binary fails closed
        with self.assertRaises(ValueError):
            slicer_engines.upsert_slicer_engine({"id": "missing-fork", "name": "Missing", "binary": "/no/such/slicer"})

        # Non-.app shell binaries, sensitive files, invalid bundle_id, non-executable, and plist traversal fail closed
        for bad_spec in (
            {"id": "evil-sh", "name": "EvilSh", "binary": "/bin/sh"},
            {"id": "evil-sh-app", "name": "EvilShApp", "app_path": "/bin/sh"},
            {"id": "evil-passwd", "name": "EvilPasswd", "binary": "/etc/passwd"},
            {"id": "evil-bid", "name": "EvilBid", "app_path": app, "bundle_id": "-globalDomain"},
            {"id": "evil-bid-space", "name": "EvilBidSp", "app_path": app, "bundle_id": "com.evil bad"},
        ):
            with self.assertRaises(ValueError, msg=f"expected ValueError for {bad_spec!r}"):
                slicer_engines.upsert_slicer_engine(bad_spec)

        # Traversal CFBundleExecutable inside a .app bundle must be rejected
        trav_app = os.path.join(self._tmp.name, "TravSlicer.app")
        os.makedirs(os.path.join(trav_app, "Contents", "MacOS"), exist_ok=True)
        with open(os.path.join(trav_app, "Contents", "Info.plist"), "wb") as fh:
            plistlib.dump({
                "CFBundleName": "TravSlicer",
                "CFBundleExecutable": "../../../../bin/sh",
                "CFBundleIdentifier": "com.test.trav",
            }, fh)
        with self.assertRaises(ValueError):
            slicer_engines.upsert_slicer_engine({"id": "trav-slicer", "name": "Trav", "app_path": trav_app})

        # Clean removal
        rem = slicer_engines.remove_slicer_engine("orca-fine-layers")
        self.assertEqual(rem["removed"], "orca-fine-layers")
        with self.assertRaises(ValueError):
            slicer_engines.get_slicer_engine("orca-fine-layers")

    def test_slice_key_distinguishes_slicer_engines(self):
        k_default = print_pipeline.build_slice_key("sig", 1, "Textured PEI Plate", False, [], [], printer_model="P1S")
        k_bambu = print_pipeline.build_slice_key("sig", 1, "Textured PEI Plate", False, [], [], printer_model="P1S", slicer_engine="bambu_studio")
        k_orca = print_pipeline.build_slice_key("sig", 1, "Textured PEI Plate", False, [], [], printer_model="P1S", slicer_engine="orca_slicer")
        self.assertEqual(k_default, k_bambu)
        self.assertNotEqual(k_default, k_orca)

    def test_orca_config_sanitizer_normalizes_bambu_sentinels(self):
        cfg = {
            "tree_support_wall_count": "-1",
            "raft_first_layer_expansion": "-1",
            "layer_height": "0.2",
            "fine_layer_height": "0.05",
        }
        fixed = gui_slicer._sanitize_config_for_orca(cfg)
        self.assertEqual(fixed["tree_support_wall_count"], "0")
        self.assertEqual(fixed["raft_first_layer_expansion"], "0")
        self.assertEqual(fixed["fine_layer_height"], "0.05")
        self.assertEqual(cfg["tree_support_wall_count"], "-1")  # original not mutated
        self.assertEqual(cfg["raft_first_layer_expansion"], "-1")

    def test_orca_cloud_print_routes_to_bambu_connect_and_append_opens_print_world(self):
        import shutil
        from unittest import mock
        from gui import bambu_connect, server as gui_server
        from workspace import assembly, printers as ws_printers, server as ws_server

        with tempfile.TemporaryDirectory(prefix="bam-bc-test-") as td:
            orca_3mf = os.path.join(td, "crane_orca.gcode.3mf")
            gcode_bytes = b"; HEADER_BLOCK_START\n; generated by OrcaSlicer 2.4.2\n; total layer number: 5\n; HEADER_BLOCK_END\n"
            md5_bytes = b"DEADBEEF00112233445566778899AABB"
            with zipfile.ZipFile(orca_3mf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("Metadata/plate_1.gcode", gcode_bytes)
                zf.writestr("Metadata/plate_1.gcode.md5", md5_bytes)
                zf.writestr("Metadata/slice_info.config", '<config><header><header_item key="OrcaSlicer-Version" value="2.4.2"/></header></config>')
                zf.writestr("Metadata/model_settings.config", '<config>\n  <plate>\n    <metadata key="plater_id" value="1"/>\n  </plate>\n</config>\n')
                zf.writestr("Metadata/plate_no_light_1.png", b"\x89PNG\r\n\x1a\nFAKEPNG")

            self.assertTrue(bambu_connect.is_orca_artifact(orca_3mf))
            self.assertTrue(bambu_connect.is_orca_artifact("/nonexistent", slicer_engine="orca_slicer"))
            self.assertFalse(bambu_connect.is_orca_artifact("/nonexistent", slicer_engine="bambu_studio"))

            # stage_with_thumbnail synthesizes Metadata/plate_1.png without modifying G-code or MD5
            staged, sdir, disp = bambu_connect.stage_with_thumbnail(orca_3mf, plate_num=1)
            try:
                self.assertEqual(disp, "crane_orca")
                with zipfile.ZipFile(staged, "r") as zf:
                    self.assertIn("Metadata/plate_1.png", zf.namelist())
                    self.assertEqual(zf.read("Metadata/plate_1.png"), b"\x89PNG\r\n\x1a\nFAKEPNG")
                    self.assertEqual(zf.read("Metadata/plate_1.gcode"), gcode_bytes)
                    self.assertEqual(zf.read("Metadata/plate_1.gcode.md5"), md5_bytes)
                    self.assertIn('key="thumbnail_file" value="Metadata/plate_1.png"', zf.read("Metadata/model_settings.config").decode())
            finally:
                shutil.rmtree(sdir, ignore_errors=True)

            # bsgui /action routes OrcaSlicer artifacts to bambu_connect.send() and forwards slicer_engine from PrinterManager
            with mock.patch.object(bambu_connect, "send", return_value={"transport": "bambu_connect", "dry_run": True}) as m_bc:
                code, res = gui_server._run_action(
                    "print",
                    {"file": orca_3mf, "plate": 1, "mapping": ["A1"], "slicer_engine": "orca_slicer"},
                    dry=True,
                )
                self.assertEqual(code, 0)
                self.assertTrue(res["ok"])
                self.assertEqual(res["transport"], "bambu_connect")
                m_bc.assert_called_once()

            # Missing Bambu Connect fails closed with actionable error
            old_bc = os.environ.get("BAM_BAMBU_CONNECT_APP")
            os.environ["BAM_BAMBU_CONNECT_APP"] = os.path.join(td, "MissingConnect.app")
            try:
                with self.assertRaises(bambu_connect.bsapp.GuiError) as ctx:
                    bambu_connect.send(orca_3mf, dry_run=True)
                self.assertIn("Bambu Connect", str(ctx.exception))
            finally:
                if old_bc is None:
                    os.environ.pop("BAM_BAMBU_CONNECT_APP", None)
                else:
                    os.environ["BAM_BAMBU_CONNECT_APP"] = old_bc

            # PrinterManager forwards slicer_engine into bsgui print request
            sent_bodies = []

            class _FakeHttp:
                def request_json(self, method, url, body=None, timeout=None):
                    sent_bodies.append((method, url, body))
                    return 200, {"ok": True, "transport": "bambu_connect", "dry_run": True}

            pm = ws_printers.PrinterManager(
                printers=[{"id": "p1s-cloud", "name": "P1S", "model": "P1S", "bsgui_url": "http://127.0.0.1:8765"}],
                config_path=os.path.join(td, "printers.json"),
                ams_cache_path=os.path.join(td, "ams.json"),
                http_client=_FakeHttp(),
            )
            pm_res = pm.send_print(
                pm.printers[0], orca_3mf, plate_num=1, mapping_slots=["A1"], dry_run=True, slicer_engine="orca_slicer",
            )
            self.assertEqual(pm_res["transport"], "bambu_connect")
            self.assertEqual(sent_bodies[0][2]["args"]["slicer_engine"], "orca_slicer")

            # Single-plate unsliced 3MF opened with append_plate=True must land in Print world & append
            old_env = {k: os.environ.get(k) for k in ("BAM_WORK_DIR", "BAM_STATE_DIR", "BAM_PRINTERS_CONFIG")}
            printers_cfg = os.path.join(td, "ws_printers.json")
            with open(printers_cfg, "w", encoding="utf-8") as fh:
                json.dump({"printers": [{"id": "p1s-test", "name": "P1S", "model": "P1S", "bed_mm": [256, 256]}]}, fh)
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            os.environ["BAM_STATE_DIR"] = os.path.join(td, "state")
            os.environ["BAM_PRINTERS_CONFIG"] = printers_cfg
            try:
                hub = ws_server.WorkspaceHub(persist_path=os.path.join(td, "sess.json"))
                verts = [
                    (110, 110, 0), (130, 110, 0), (130, 130, 0), (110, 130, 0),
                    (110, 110, 10), (130, 110, 10), (130, 130, 10), (110, 130, 10),
                ]
                tris = [
                    (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
                    (0, 1, 5), (0, 5, 4), (2, 3, 7), (2, 7, 6),
                    (0, 4, 7), (0, 7, 3), (1, 2, 6), (1, 6, 5),
                ]
                src1 = os.path.join(td, "part1.3mf")
                src2 = os.path.join(td, "part2.3mf")
                assembly.write_assembly_3mf([{"name": "P1", "vertices": verts, "triangles": tris, "color_hex": "#8E9089"}], src1)
                assembly.write_assembly_3mf([{"name": "P2", "vertices": verts, "triangles": tris, "color_hex": "#8E9089"}], src2)
                hub.open_file(src1, world="print")
                st2 = hub.open_file(src2, append_plate=True)
                self.assertEqual(st2["world"], "print")
                self.assertEqual(len(hub.plates), 2)
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    @unittest.skipUnless(
        os.path.isfile("/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer"),
        "OrcaSlicer not installed at /Applications/OrcaSlicer.app",
    )
    def test_real_orcaslicer_cli_slice_end_to_end(self):
        stl = os.path.join(self._tmp.name, "cube.stl")
        with open(stl, "w", encoding="utf-8") as fh:
            fh.write(
                "solid c\n"
                "facet normal 0 0 -1\nouter loop\nvertex 0 0 0\nvertex 10 0 0\nvertex 10 10 0\nendloop\nendfacet\n"
                "facet normal 0 0 -1\nouter loop\nvertex 0 0 0\nvertex 10 10 0\nvertex 0 10 0\nendloop\nendfacet\n"
                "facet normal 0 0 1\nouter loop\nvertex 0 0 10\nvertex 10 10 10\nvertex 10 0 10\nendloop\nendfacet\n"
                "facet normal 0 0 1\nouter loop\nvertex 0 0 10\nvertex 0 10 10\nvertex 10 10 10\nendloop\nendfacet\n"
                "facet normal 0 -1 0\nouter loop\nvertex 0 0 0\nvertex 10 0 10\nvertex 10 0 0\nendloop\nendfacet\n"
                "facet normal 0 -1 0\nouter loop\nvertex 0 0 0\nvertex 0 0 10\nvertex 10 0 10\nendloop\nendfacet\n"
                "facet normal 0 1 0\nouter loop\nvertex 0 10 0\nvertex 10 10 0\nvertex 10 10 10\nendloop\nendfacet\n"
                "facet normal 0 1 0\nouter loop\nvertex 0 10 0\nvertex 10 10 10\nvertex 0 10 10\nendloop\nendfacet\n"
                "facet normal -1 0 0\nouter loop\nvertex 0 0 0\nvertex 0 10 0\nvertex 0 10 10\nendloop\nendfacet\n"
                "facet normal -1 0 0\nouter loop\nvertex 0 0 0\nvertex 0 10 10\nvertex 0 0 10\nendloop\nendfacet\n"
                "facet normal 1 0 0\nouter loop\nvertex 10 0 0\nvertex 10 0 10\nvertex 10 10 10\nendloop\nendfacet\n"
                "facet normal 1 0 0\nouter loop\nvertex 10 0 0\nvertex 10 10 10\nvertex 10 10 0\nendloop\nendfacet\n"
                "endsolid c\n"
            )
        out_path = os.path.join(self._tmp.name, "orca_cube.gcode.3mf")
        res = gui_slicer.slice_file(
            stl,
            plate=1,
            out_path=out_path,
            expected_bed_type="Textured PEI Plate",
            printer_model="P1S",
            slicer_engine="orca_slicer",
            timeout=90,
        )
        self.assertTrue(os.path.isfile(out_path))
        self.assertEqual(res["slicer_engine"], "orca_slicer")
        self.assertEqual(res["slicer_family"], "orca")
        self.assertGreater(res["layers"] or 0, 10)
        with zipfile.ZipFile(out_path) as zf:
            names = set(zf.namelist())
            self.assertIn("Metadata/plate_1.gcode", names)
            self.assertIn("Metadata/slice_info.config", names)

        # OrcaSlicer 2.4+ schema must auto-probe and expose Z contouring (zaa_enabled + sub-settings)
        orca_schema = slicer_catalog.reconcile_schema(printer_model="P1S", slicer_engine="orca_slicer")
        orca_by_key = {f["key"]: f for f in orca_schema["fields"]}
        self.assertIn("zaa_enabled", orca_by_key)
        self.assertEqual(orca_by_key["zaa_enabled"]["label"], "Z contouring")
        self.assertEqual(orca_by_key["zaa_enabled"]["tab"], "quality")
        self.assertIn("zaa_min_z", orca_by_key)
        self.assertIn("zaa_minimize_perimeter_height", orca_by_key)
        self.assertIn("zaa_dont_alternate_fill_direction", orca_by_key)

        bs_schema = slicer_catalog.reconcile_schema(printer_model="P1S", slicer_engine="bambu_studio")
        bs_by_key = {f["key"]: f for f in bs_schema["fields"]}
        self.assertNotIn("zaa_enabled", bs_by_key)
        # Unified Bambu Studio C++ probe must surface C++-only settings with tooltips, diagrams, and developer tier
        self.assertIn("conformal_infill", bs_by_key)
        self.assertTrue(bs_by_key["conformal_infill"].get("tooltip"))
        self.assertIn("alternate_extra_wall", bs_by_key)
        self.assertTrue(bs_by_key["alternate_extra_wall"].get("help_media"))
        self.assertIn("precise_outer_wall", bs_by_key)
        self.assertTrue(any(f.get("tier") == "developer" for f in bs_schema["fields"]))
        self.assertNotIn("conformal_infill", orca_by_key)
        self.assertTrue(any(f.get("tier") == "developer" for f in orca_schema["fields"]))

    def test_session_roundtrip_preserves_slicer_engine_and_fallback_and_invalidation(self):
        from unittest import mock
        from workspace import assembly, server as ws_server

        app, _ = self._make_fake_app("OrcaSlicer-SessionFork")
        slicer_engines.upsert_slicer_engine({
            "id": "orca-session-fork",
            "name": "OrcaSlicer Session Fork",
            "app_path": app,
        })

        with tempfile.TemporaryDirectory(prefix="bam-eng-sess-") as td:
            old_env = {k: os.environ.get(k) for k in ("BAM_WORK_DIR", "BAM_STATE_DIR", "BAM_PRINTERS_CONFIG")}
            printers_cfg = os.path.join(td, "printers.json")
            with open(printers_cfg, "w", encoding="utf-8") as fh:
                json.dump({"printers": [{"id": "p1s-eng", "name": "P1S", "model": "P1S", "bed_mm": [256, 256]}]}, fh)
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            os.environ["BAM_STATE_DIR"] = os.path.join(td, "state")
            os.environ["BAM_PRINTERS_CONFIG"] = printers_cfg
            persist_path = os.path.join(td, "session.json")
            try:
                hub = ws_server.WorkspaceHub(persist_path=persist_path)
                src = os.path.join(td, "box.3mf")
                verts = [
                    (110, 110, 0), (130, 110, 0), (130, 130, 0), (110, 130, 0),
                    (110, 110, 10), (130, 110, 10), (130, 130, 10), (110, 130, 10),
                ]
                tris = [
                    (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
                    (0, 1, 5), (0, 5, 4), (2, 3, 7), (2, 7, 6),
                    (0, 4, 7), (0, 7, 3), (1, 2, 6), (1, 6, 5),
                ]
                assembly.write_assembly_3mf(
                    [{"name": "Box", "vertices": verts, "triangles": tris, "color_hex": "#3DA5FF"}],
                    src, title="EngSess",
                )
                hub.open_file(src, world="print")
                pl = hub.plates[0]
                pl["_lint_report"] = {"findings": ["stale"]}
                pl["_layer_cache"] = {1: "stale"}
                pl["_slice_3d_cache"] = {"mesh": "stale"}
                pl["has_gcode"] = True
                hub.slice_summaries[(pl["file"], pl["plate_num"])] = {"time_s": 99}

                # Verify _lookup_disk_slice_cache is NOT called while holding hub.lock (another thread can acquire lock)
                lock_free_observed = []

                def _check_unlocked(skey):
                    import threading
                    acquired = [False]

                    def _probe():
                        if hub.lock.acquire(blocking=False):
                            acquired[0] = True
                            hub.lock.release()

                    t = threading.Thread(target=_probe)
                    t.start()
                    t.join(timeout=2.0)
                    lock_free_observed.append(acquired[0])
                    return None

                with mock.patch.object(hub, "_lookup_disk_slice_cache", side_effect=_check_unlocked), \
                     mock.patch.object(hub.orchestrator, "cancel_slice", wraps=hub.orchestrator.cancel_slice) as m_cancel:
                    hub.set_slicer_engine("orca-session-fork")
                    m_cancel.assert_called_with(cancel_all=True, preserve_print_jobs=True)

                self.assertTrue(lock_free_observed and all(lock_free_observed), "disk cache lookup must run outside hub.lock")
                self.assertIsNone(pl["_lint_report"])
                self.assertEqual(pl["_layer_cache"], {})
                self.assertIsNone(pl["_slice_3d_cache"])
                self.assertNotIn((pl["file"], pl["plate_num"]), hub.slice_summaries)
                self.assertEqual(hub.state["slicer_engine"], "orca-session-fork")

                # Save and restore into a fresh hub -> preserves custom engine
                hub.save_session(strict=True)
                hub2 = ws_server.WorkspaceHub(persist_path=persist_path)
                self.assertTrue(hub2.restore_session())
                self.assertEqual(hub2.state["slicer_engine"], "orca-session-fork")

                # Removing active engine clears caches, cancels slices, and falls back to bambu_studio
                pl2 = hub2.plates[0]
                pl2["_lint_report"] = {"findings": ["stale2"]}
                pl2["_layer_cache"] = {2: "stale2"}
                pl2["_slice_3d_cache"] = {"mesh": "stale2"}
                hub2.slice_summaries[(pl2["file"], pl2["plate_num"])] = {"time_s": 55}
                with mock.patch.object(hub2.orchestrator, "cancel_slice", wraps=hub2.orchestrator.cancel_slice) as m_cancel2:
                    rem = hub2.remove_slicer_engine("orca-session-fork")
                    m_cancel2.assert_called_with(cancel_all=True, preserve_print_jobs=True)
                self.assertEqual(rem["active_engine_id"], slicer_engines.DEFAULT_ENGINE_ID)
                self.assertIsNone(pl2["_lint_report"])
                self.assertEqual(pl2["_layer_cache"], {})
                self.assertIsNone(pl2["_slice_3d_cache"])
                self.assertNotIn((pl2["file"], pl2["plate_num"]), hub2.slice_summaries)

                # Restoring an older session pointing at a removed engine falls back cleanly to bambu_studio
                hub3 = ws_server.WorkspaceHub(persist_path=persist_path)
                self.assertTrue(hub3.restore_session())
                self.assertEqual(hub3.state["slicer_engine"], slicer_engines.DEFAULT_ENGINE_ID)
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_recover_orphaned_jobs_preserves_slicer_engine_in_pinned_key(self):
        import time
        from unittest import mock

        src_3mf = os.path.join(self._tmp.name, "recover.3mf")
        with open(src_3mf, "wb") as fh:
            fh.write(b"PK\x05\x06" + b"\x00" * 18)

        class _FakePM:
            printers = [{"id": "p1s-1", "name": "P1S", "model": "P1S", "bed_mm": [256.0, 256.0]}]
            by_id = {"p1s-1": printers[0]}

            def get(self, pid):
                return self.printers[0]

            def get_status(self, pr, include_plug=False):
                return {"connected": True, "busy": False, "state": "IDLE"}

            def delete_preheat_hold(self, pr, hold_id):
                pass

        orch = print_pipeline.PrintOrchestrator(_FakePM(), slice_runner=lambda req, cb: {})
        pinned = print_pipeline.build_slice_key(
            "sig-orca", 1, "Textured PEI Plate", False, [], [],
            printer_model="P1S", slicer_engine="orca_slicer",
        )
        self.assertEqual(len(pinned), 8)
        self.assertEqual(pinned[7], "eng:orca_slicer")

        saved_state = {
            "selected_printer_id": "p1s-1",
            "owned_wake_printers": [],
            "jobs": {
                "p1s-1": {
                    "job_id": "job_orca_rec",
                    "state": "slicing",
                    "updated_at": time.time(),
                    "recovery_attempts": 0,
                    "resume_req": {
                        "source_3mf": src_3mf,
                        "live_source_3mf": src_3mf,
                        "slice_req": {
                            "plate_id": "pl1",
                            "slice_key": [
                                pinned[0], pinned[1], pinned[2], pinned[3],
                                list(pinned[4]), list(pinned[5]),
                            ] + list(pinned[6:]),
                            "print_sig": "sig-orca",
                            "plate_num": 1,
                            "bed_type": "Textured PEI Plate",
                            "printer_model": "P1S",
                            "slicer_engine": "orca_slicer",
                            "source_3mf": src_3mf,
                            "live_source_3mf": src_3mf,
                        },
                        "mapping": [],
                    },
                }
            },
        }

        resumed_reqs = []
        started_slices = []
        with mock.patch.object(orch, "start_slice", side_effect=lambda sreq: started_slices.append(sreq)), \
             mock.patch.object(orch, "_run_job", side_effect=lambda pr, jid, sreq, *a, **kw: resumed_reqs.append(sreq)):
            recovered = orch.recover_orphaned_jobs(saved_state)
            for t in list(orch._workers.values()):
                t.join(timeout=2.0)

        self.assertEqual(len(recovered), 1)
        self.assertEqual(len(started_slices), 1)
        self.assertEqual(len(resumed_reqs), 1)
        rec_key = resumed_reqs[0]["slice_key"]
        self.assertEqual(rec_key, pinned)
        self.assertEqual(rec_key[7], "eng:orca_slicer")
        self.assertEqual(started_slices[0]["slice_key"], pinned)

        # Also verify start_print itself persists all 9 elements of pinned_key (including eng:orca_slicer and pid:p1s-1)
        orch2 = print_pipeline.PrintOrchestrator(_FakePM(), slice_runner=lambda req, cb: {})
        with mock.patch.object(orch2, "start_slice"), mock.patch.object(orch2, "_run_job"):
            orch2.start_print({
                "printer_id": "p1s-1",
                "plate_id": "pl1",
                "plate_num": 1,
                "print_sig": "sig-orca-live",
                "bed_type": "Textured PEI Plate",
                "printer_model": "P1S",
                "slicer_engine": "orca_slicer",
                "source_3mf": src_3mf,
                "mapping": [{"slot": "A1", "expected_material": "PLA"}],
                "preheat": {"enabled": False},
            })
            for t in list(orch2._workers.values()):
                t.join(timeout=2.0)
        persisted_sk = orch2.export_persisted_state()["jobs"]["p1s-1"]["resume_req"]["slice_req"]["slice_key"]
        self.assertEqual(len(persisted_sk), 9)
        self.assertEqual(persisted_sk[7], "eng:orca_slicer")
        self.assertEqual(persisted_sk[8], "pid:p1s-1")

    def test_corrupt_slicers_json_not_wiped_and_orca_tmp_cleaned_on_error(self):
        reg_p = slicer_engines.registry_path()
        corrupt_body = "{not valid json!!!"
        with open(reg_p, "w", encoding="utf-8") as fh:
            fh.write(corrupt_body)

        app, _ = self._make_fake_app("OrcaSlicer-CorruptTest")
        with self.assertRaises(ValueError):
            slicer_engines.upsert_slicer_engine({"id": "orca-corrupt", "name": "Corrupt", "app_path": app})
        with self.assertRaises(ValueError):
            slicer_engines.remove_slicer_engine("orca-corrupt")
        with open(reg_p, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), corrupt_body, "corrupt slicers.json must not be silently overwritten")

        # Verify _sanitize_3mf_project_cfg_for_orca cleans up its unique tmp on failure AND never deletes pre-existing .orca.tmp
        from unittest import mock
        bad_3mf = os.path.join(self._tmp.name, "fail_orca.3mf")
        sibling_tmp = bad_3mf + ".orca.tmp"
        with open(sibling_tmp, "w", encoding="utf-8") as fh:
            fh.write("KEEP-ME")
        with zipfile.ZipFile(bad_3mf, "w") as zf:
            zf.writestr("Metadata/project_settings.config", json.dumps({"tree_support_wall_count": "-1"}))
        with mock.patch("os.replace", side_effect=OSError("disk full")):
            gui_slicer._sanitize_3mf_project_cfg_for_orca(bad_3mf)
        self.assertTrue(os.path.exists(sibling_tmp), "pre-existing sibling .orca.tmp must never be deleted")
        # Also verify clean (no-op) 3MF leaves pre-existing sibling .orca.tmp untouched
        clean_3mf = os.path.join(self._tmp.name, "clean_orca.3mf")
        clean_sibling = clean_3mf + ".orca.tmp"
        with open(clean_sibling, "w", encoding="utf-8") as fh:
            fh.write("KEEP-CLEAN")
        with zipfile.ZipFile(clean_3mf, "w") as zf:
            zf.writestr("Metadata/project_settings.config", json.dumps({"tree_support_wall_count": "0"}))
        gui_slicer._sanitize_3mf_project_cfg_for_orca(clean_3mf)
        self.assertTrue(os.path.exists(clean_sibling))
        # No stray unique .orca.tmp files left behind
        leftovers = [f for f in os.listdir(self._tmp.name) if f.endswith(".orca.tmp") and f not in ("fail_orca.3mf.orca.tmp", "clean_orca.3mf.orca.tmp")]
        self.assertEqual(leftovers, [])

    def test_r1_orca_unconfigured_3mf_falls_back_to_bambu_dir_for_h2c(self):
        from unittest import mock

        orca_dir = os.path.join(self._tmp.name, "orca_bbl")
        bambu_dir = os.path.join(self._tmp.name, "bambu_bbl")
        for d in (orca_dir, bambu_dir):
            os.makedirs(os.path.join(d, "machine"), exist_ok=True)
            os.makedirs(os.path.join(d, "process"), exist_ok=True)
            os.makedirs(os.path.join(d, "filament"), exist_ok=True)

        src_3mf = os.path.join(self._tmp.name, "bare.3mf")
        with zipfile.ZipFile(src_3mf, "w") as zf:
            zf.writestr("3D/3dmodel.model", "<model><resources/></model>")

        out_dir = os.path.join(self._tmp.name, "out_h2c")
        os.makedirs(out_dir, exist_ok=True)

        def _fake_mach(model, sys_dir=None):
            if sys_dir == bambu_dir and model == "H2C":
                return ("Bambu Lab H2C 0.4 nozzle", os.path.join(bambu_dir, "machine", "h2c.json"))
            if model == "P1S":
                return ("Bambu Lab P1S 0.4 nozzle", os.path.join(sys_dir, "machine", "p1s.json"))
            return (None, None)

        def _fake_proc(model, sys_dir=None):
            return ("0.20mm Standard @BBL %s" % model, os.path.join(sys_dir, "process", "%s.json" % model))

        def _fake_fil(model, material="PLA", sys_dir=None):
            return ("Bambu PLA Basic @BBL %s" % model, os.path.join(sys_dir, "filament", "%s.json" % model))

        seen_sys_dirs = []

        def _fake_build(sdir, cfg, mname, pname, fname, default_bed_type=None):
            seen_sys_dirs.append((sdir, mname))
            return {"printer_settings_id": mname, "print_settings_id": pname, "filament_settings_id": [fname]}, []

        with mock.patch.object(gui_slicer, "_engine_system_profile_dir", return_value=orca_dir), \
             mock.patch.object(gui_slicer, "_bambu_system_profile_dir", return_value=bambu_dir), \
             mock.patch.object(gui_slicer, "resolve_machine_preset_for_model", side_effect=_fake_mach), \
             mock.patch.object(gui_slicer, "resolve_process_preset_for_model", side_effect=_fake_proc), \
             mock.patch.object(gui_slicer, "resolve_filament_preset_for_model", side_effect=_fake_fil), \
             mock.patch.object(gui_slicer, "_build_promoted_project_settings", side_effect=_fake_build), \
             mock.patch.object(gui_slicer, "_write_flattened_bambu_preset", return_value=None):
            gui_slicer._default_cli_presets_for_unconfigured_3mf(
                src_3mf, out_dir, printer_model="H2C", slicer_engine="orca_slicer",
            )
        self.assertEqual(seen_sys_dirs, [(bambu_dir, "Bambu Lab H2C 0.4 nozzle")])

    def test_r1_cancel_slice_preserve_print_jobs_protects_submitted_print(self):
        import threading
        from workspace import print_pipeline

        class _StubPM:
            def __init__(self):
                self.printers = [{"id": "p1", "name": "P1S", "model": "P1S", "bed_mm": [256.0, 256.0], "capabilities": {}}]
                self.by_id = {"p1": self.printers[0]}

            def get(self, pid):
                return self.by_id[pid]

            def get_status(self, pr, include_plug=True):
                return {"connected": True, "busy": False, "drying": False, "ams_online": True, "state": "IDLE",
                        "trays": [{"slot": "A1", "material": "PLA", "raw_live_material": "PLA"}]}

        started = threading.Event()
        release = threading.Event()
        slice_cancelled = {"val": False}

        def _slow_runner(req, cb):
            started.set()
            release.wait(timeout=5.0)
            if req.get("cancel_event") and req["cancel_event"].is_set():
                slice_cancelled["val"] = True
                raise RuntimeError("cancelled")
            return {"file": "", "summary": {}}

        orch = print_pipeline.PrintOrchestrator(_StubPM(), slice_runner=_slow_runner)
        pinned = print_pipeline.build_slice_key("sig-p", 1, "Textured PEI Plate", False, (), (), printer_model="P1S")
        preview_key = print_pipeline.build_slice_key("sig-prev", 2, "Textured PEI Plate", False, (), (), printer_model="P1S")
        with orch.lock:
            orch.jobs["p1"] = {"job_id": "j1", "state": "slicing"}
            orch._print_job_slice_keys["j1"] = pinned

        orch.start_slice({"plate_id": "pl1", "plate_num": 1, "slice_key": pinned}, priority=True)
        self.assertTrue(started.wait(timeout=2.0))
        orch.start_slice({"plate_id": "pl2", "plate_num": 2, "slice_key": preview_key}, priority=False)

        res = orch.cancel_slice(cancel_all=True, preserve_print_jobs=True)
        self.assertIn("pl2", res["cancelled"])
        self.assertNotIn("pl1", res["cancelled"])
        self.assertFalse(orch._slice_running["cancel_event"].is_set())
        release.set()
        if orch._slice_worker:
            orch._slice_worker.join(timeout=2.0)
        self.assertFalse(slice_cancelled["val"])


class DryingGcodeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bam-dry-test-")

    def tearDown(self):
        self._tmp.cleanup()

    def test_ams_gcode_3mf_structure_safety_and_md5(self):
        out = os.path.join(self._tmp.name, "ams_dry.gcode.3mf")
        pkg = drying_gcode.build_drying_3mf(
            out, mode="ams_gcode", printer_model="P1S", temp_c=55, duration_h=8, start=True, ams_id=0, max_temp_c=65,
        )
        self.assertEqual(pkg["printer_model_id"], "C12")
        self.assertEqual(pkg["temp_c"], 55)
        self.assertEqual(pkg["duration_h"], 8)
        with zipfile.ZipFile(out) as zf:
            gcode = zf.read("Metadata/plate_1.gcode").decode("utf-8")
            md5_file = zf.read("Metadata/plate_1.gcode.md5").decode("utf-8").strip()
            sinfo = zf.read("Metadata/slice_info.config").decode("utf-8")
        self.assertEqual(md5_file, hashlib.md5(gcode.encode("utf-8")).hexdigest())
        self.assertIn("M1002 dry_ams S55 T8", gcode)
        self.assertIn('key="printer_model_id" value="C12"', sinfo)
        # Safety: zero extrusion, zero nozzle heat in EXECUTABLE_BLOCK
        exec_block = gcode.split("; EXECUTABLE_BLOCK_START", 1)[1]
        self.assertNotIn("G1 E", exec_block)
        self.assertNotIn("M109", exec_block)

    def test_bed_dry_3mf_chunked_progress_and_fail_closed_validation(self):
        import xml.etree.ElementTree as ET
        from unittest import mock

        out = os.path.join(self._tmp.name, "bed_dry.gcode.3mf")
        # Over-max, zero, negative, bool, NaN, inf must fail closed (never silently clamp!)
        for bad_temp in (130, 91, 39, 0, -10, True, False, float("nan"), float("inf"), "hot"):
            with self.assertRaises(ValueError, msg=f"bed_dry must reject temp_c={bad_temp!r}"):
                drying_gcode.build_drying_3mf(
                    out, mode="bed_dry", printer_model="X1C", temp_c=bad_temp, duration_h=2, fan_pct=40,
                )
        for bad_dur in (0, -1, 25, True, False, float("nan"), float("inf")):
            with self.assertRaises(ValueError, msg=f"bed_dry must reject duration_h={bad_dur!r}"):
                drying_gcode.build_drying_3mf(
                    out, mode="bed_dry", printer_model="X1C", temp_c=65, duration_h=bad_dur, fan_pct=40,
                )
        for bad_temp in (86, 39, 0, -10, True, False, float("nan"), float("inf")):
            with self.assertRaises(ValueError, msg=f"ams_gcode must reject temp_c={bad_temp!r}"):
                drying_gcode.build_ams_drying_gcode(temp_c=bad_temp, duration_h=4, start=True)

        pkg = drying_gcode.build_drying_3mf(
            out, mode="bed_dry", printer_model="X1C", temp_c=90, duration_h=2, fan_pct=40,
        )
        self.assertEqual(pkg["printer_model_id"], "BL-P001")
        self.assertEqual(pkg["temp_c"], 90)
        self.assertEqual(pkg["duration_h"], 2)
        with zipfile.ZipFile(out) as zf:
            gcode = zf.read("Metadata/plate_1.gcode").decode("utf-8")
        exec_block = gcode.split("; EXECUTABLE_BLOCK_START", 1)[1]
        self.assertIn("M104 S0", exec_block)
        self.assertIn("M141 S0", exec_block)
        self.assertIn("M190 S90", exec_block)
        self.assertIn("G4 S300", exec_block)
        self.assertIn("M73 P50 R60", exec_block)
        self.assertIn("M140 S0", exec_block)
        self.assertNotIn("G1 E", exec_block)

        # Multi-nozzle H2D must emit dual-nozzle off commands, chamber off, and 350x320 bed geometry dynamically
        out_h2d = os.path.join(self._tmp.name, "bed_dry_h2d.gcode.3mf")
        pkg_h2d = drying_gcode.build_drying_3mf(out_h2d, mode="bed_dry", printer_model="H2D", temp_c=65, duration_h=4)
        self.assertEqual(pkg_h2d["printer_model_id"], "O1D")
        with zipfile.ZipFile(out_h2d) as zf:
            si_h2d = zf.read("Metadata/slice_info.config").decode("utf-8")
            pj_h2d = json.loads(zf.read("Metadata/plate_1.json").decode("utf-8"))
            gc_h2d = zf.read("Metadata/plate_1.gcode").decode("utf-8")
        exec_h2d = gc_h2d.split("; EXECUTABLE_BLOCK_START", 1)[1]
        self.assertIn("M141 S0", exec_h2d)
        self.assertIn("M104 T0 S0", exec_h2d)
        self.assertIn("M104 T1 S0", exec_h2d)
        self.assertIn('key="nozzle_diameters" value="0.4,0.4"', si_h2d)
        self.assertIn('key="extruder_type" value="0 0"', si_h2d)
        self.assertEqual(pj_h2d["bbox_all"], [174.0, 159.0, 176.0, 161.0])

        # XML-escaping: special characters in studio_ver produce well-formed XML
        out_xml = os.path.join(self._tmp.name, "bed_dry_xml.gcode.3mf")
        with mock.patch.object(drying_gcode, "_installed_studio_version", return_value='02.09" <evil>&1'):
            drying_gcode.build_drying_3mf(out_xml, mode="bed_dry", printer_model="P1S", temp_c=55, duration_h=2)
        with zipfile.ZipFile(out_xml) as zf:
            ET.fromstring(zf.read("3D/3dmodel.model"))
            ET.fromstring(zf.read("Metadata/slice_info.config"))
            ET.fromstring(zf.read("Metadata/model_settings.config"))

    def test_cloud_printer_ams_dry_and_bed_dry_fallback(self):
        sent = []

        class _StubHttp:
            def request_json(self, method, url, body=None, timeout=10.0):
                sent.append((method, url, body))
                return 200, {"ok": True, "dry_run": bool((body or {}).get("dry_run"))}

        cfg_path = os.path.join(self._tmp.name, "printers.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({
                "printers": [
                    {"id": "p1s-cloud", "name": "My P1S", "model": "P1S", "bsgui_url": "http://127.0.0.1:8765"},
                    {"id": "a1m-cloud", "name": "My A1m", "model": "A1_MINI", "bsgui_url": "http://127.0.0.1:8765"},
                ]
            }, fh)

        mgr = printers.PrinterManager(config_path=cfg_path, http_client=_StubHttp())
        mgr.get_status = lambda pr, include_plug=False: {
            "connected": True, "busy": False, "drying": False, "state": "IDLE",
            "ams_units": [{"id": 0, "ams_type_name": "ams_2_pro", "max_dry_temp_c": 65, "can_dry": True}],
        }

        p1s = mgr.get("p1s-cloud")
        # Cloud P1S fails closed on remote AMS drying (P1S firmware ignores M1002 dry_ams)
        with self.assertRaises(printers.AdapterError):
            mgr.ams_dry(p1s, 0, start=True, temp_c=55, duration_h=4, dry_run=True)

        # Enclosed heatbed drying works cleanly over Cloud/bsgui via synthetic .gcode.3mf
        bres = mgr.bed_dry(p1s, start=True, temp_c=55, duration_h=6, dry_run=True)
        self.assertTrue(bres["ok"])
        self.assertEqual(bres["method"], "bed_dry")
        self.assertTrue(os.path.isfile(bres["gcode_file"]))
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][2]["cmd"], "print")
        self.assertFalse(sent[0][2]["args"]["bed_leveling"])

        # Open-frame A1 mini must reject enclosed heatbed drying
        a1m = mgr.get("a1m-cloud")
        with self.assertRaises(ValueError):
            mgr.bed_dry(a1m, start=True, temp_c=55, duration_h=4, dry_run=True)

        # bed_dry(start=False) refuses to stop a real running print
        mgr.get_status = lambda pr, include_plug=False: {
            "connected": True, "busy": True, "drying": False, "state": "RUNNING",
            "subtask_name": "3DBenchy_PLA",
        }
        with self.assertRaises(printers.PrinterBusyError):
            mgr.bed_dry(p1s, start=False)

        # bed_dry(start=False) allows stopping an active bed drying job on a bsgui_url-only printer without KeyError
        sent.clear()
        p1s_bsgui_only = {"id": "p1s-bsgui", "name": "BSGUI P1S", "model": "P1S", "bsgui_url": "http://127.0.0.1:8765"}
        mgr.get_status = lambda pr, include_plug=False: {
            "connected": True, "busy": True, "drying": False, "state": "RUNNING",
            "subtask_name": "dry_bed_p1s-bsgui_a1b2c3d4",
        }
        stop_res = mgr.bed_dry(p1s_bsgui_only, start=False)
        self.assertTrue(stop_res["ok"])
        self.assertFalse(stop_res["drying"])
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][1], "http://127.0.0.1:8765/action")
        self.assertEqual(sent[0][2]["cmd"], "stop")

    def test_gateway_ams_enrichment_from_real_cloud_status_matches_device_id(self):
        """Unmocked PrinterManager.get_status enriches AMS 2 Pro info ONLY when cloud-status.json device_id matches."""
        import time
        from unittest import mock
        from cloud import bambu_cloud

        cloud_path = os.path.join(self._tmp.name, "cloud-status.json")
        cfg_path = os.path.join(self._tmp.name, "printers-multi.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({
                "printers": [
                    {
                        "id": "p1s-match", "name": "P1S Match", "model": "P1S",
                        "serial": "01P00A111111111", "printer_num": 1,
                        "gateway_url": "http://127.0.0.1:8010",
                    },
                    {
                        "id": "p1s-other", "name": "P1S Other", "model": "P1S",
                        "serial": "01P00A999999999", "printer_num": 2,
                        "gateway_url": "http://127.0.0.1:8010",
                    },
                    {
                        "id": "p1s-noserial", "name": "P1S NoSerial", "model": "P1S",
                        "printer_num": 1,
                        "gateway_url": "http://127.0.0.1:8010",
                    },
                ]
            }, fh)

        class _GatewayStubHttp:
            def request_json(self, method, url, body=None, timeout=10.0):
                # Real printer_gateway omits unit["info"] on AMS payloads
                return 200, {
                    "connected": True,
                    "state": "IDLE",
                    "temperatures": {"bed": 25.0, "nozzle": 28.0},
                    "ams": [
                        {
                            "id": 0,
                            "humidity_pct": 18,
                            "temp": 26.0,
                            "dry_time": 0,
                            "tray": [{"id": 0, "exists": True, "tray_type": "PLA", "tray_color": "FFFFFFFF"}],
                        }
                    ],
                }

        with mock.patch.dict(os.environ, {"BAMBU_CLOUD_STATUS": cloud_path}):
            bambu_cloud.write_status({
                "connected": True,
                "device_id": "01P00A111111111",
                "at": time.time(),
                "print": {
                    "gcode_state": "IDLE",
                    "ams": {"ams": [{"id": "0", "info": "3"}]},
                },
            })
            mgr = printers.PrinterManager(
                config_path=cfg_path,
                ams_cache_path=os.path.join(self._tmp.name, "ams-cache.json"),
                http_client=_GatewayStubHttp(),
            )
            # (a) Matching serial == device_id enriches AMS 2 Pro + can_dry=True
            st_match = mgr.get_status(mgr.get("p1s-match"), include_plug=False)
            self.assertEqual(len(st_match["ams_units"]), 1)
            self.assertEqual(st_match["ams_units"][0]["ams_type_name"], "ams_2_pro")
            self.assertTrue(st_match["ams_units"][0]["can_dry"])
            self.assertEqual(st_match["ams_units"][0]["max_dry_temp_c"], 65)

            # (b) Mismatched serial != device_id does NOT enrich
            st_other = mgr.get_status(mgr.get("p1s-other"), include_plug=False)
            self.assertEqual(st_other["ams_units"][0]["ams_type_name"], "ams")
            self.assertFalse(st_other["ams_units"][0]["can_dry"])

            # (c) Omitted serial in multi-printer config does NOT cross-contaminate
            st_noser = mgr.get_status(mgr.get("p1s-noserial"), include_plug=False)
            self.assertEqual(st_noser["ams_units"][0]["ams_type_name"], "ams")
            self.assertFalse(st_noser["ams_units"][0]["can_dry"])

    def test_r1_bed_dry_stop_refuses_to_cancel_real_print_during_ams_drying(self):
        from unittest import mock
        from workspace import printers

        pr = {
            **printers.default_printer_config(),
            "id": "p1s-dry-guard",
            "model": "P1S",
            "ip": "127.0.0.1",
            "serial": "01P00A000000002",
            "access_code": "12345678",
            "gateway_url": "",
            "bsgui_url": "",
        }
        pm = printers.PrinterManager(printers=[pr], ams_cache_path=os.path.join(self._tmp.name, "ams-dg.json"))
        stop_mock = mock.MagicMock(return_value={"ok": True})
        pm.control_print = stop_mock

        # Real print active + AMS drying active simultaneously -> MUST refuse to stop print!
        pm.get_status = lambda p, include_plug=False: {
            "connected": True,
            "busy": True,
            "state": "RUNNING",
            "drying": True,
            "subtask_name": "real_customer_print",
        }
        with self.assertRaises(printers.PrinterBusyError):
            pm.bed_dry(pr, start=False)
        stop_mock.assert_not_called()

        # Genuine bed-drying job subtask -> allowed to stop
        pm.get_status = lambda p, include_plug=False: {
            "connected": True,
            "busy": True,
            "state": "RUNNING",
            "drying": False,
            "subtask_name": "dry_bed_55C_6h",
        }
        res = pm.bed_dry(pr, start=False)
        self.assertTrue(res["ok"])
        stop_mock.assert_called_once_with(pr, "stop")


if __name__ == "__main__":
    unittest.main()
