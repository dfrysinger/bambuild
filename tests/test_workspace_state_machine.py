"""Unit & integration tests for the Workspace Navigation & Per-View State Machine (AC-1..AC-9)."""
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from workspace import assembly, http_routes, plate_ops, server, session_store


def _write_test_3mf(path, name="Part", offset_x=0.0, hex_col="#4A88D9"):
    assembly.write_assembly_3mf(
        [{
            "name": name,
            "vertices": [
                (offset_x, 0.0, 0.0),
                (offset_x + 20.0, 0.0, 0.0),
                (offset_x + 20.0, 20.0, 0.0),
                (offset_x, 20.0, 0.0),
                (offset_x, 0.0, 10.0),
                (offset_x + 20.0, 0.0, 10.0),
                (offset_x + 20.0, 20.0, 10.0),
                (offset_x, 20.0, 10.0),
            ],
            "triangles": [
                (0, 2, 1), (0, 3, 2),
                (4, 5, 6), (4, 6, 7),
                (0, 1, 5), (0, 5, 4),
                (2, 3, 7), (2, 7, 6),
                (1, 2, 6), (1, 6, 5),
                (3, 0, 4), (3, 4, 7),
            ],
            "color_hex": hex_col,
        }],
        path,
        title=name,
    )


def _write_test_stl(path):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(
            "solid box\n"
            "facet normal 0 0 1\n outer loop\n"
            "  vertex 0 0 0\n  vertex 10 0 0\n  vertex 0 10 0\n"
            " endloop\nendfacet\n"
            "endsolid box\n"
        )


def _make_hub():
    hub = server.WorkspaceHub()
    hub._schedule_save_session = lambda immediate=False: None
    hub.broadcast = lambda *a, **kw: None
    return hub


class WorkspaceStateMachineTests(unittest.TestCase):
    def test_1_assembly_open_preserves_projects_and_resumes_working_copy_and_switches_atomically(self):
        """AC-1, AC-3, data-integrity: open_file(world='assembly') & world=None preserve prior projects and working.3mf edits."""
        with tempfile.TemporaryDirectory() as td:
            orig_work = os.environ.get("BAM_WORK_DIR")
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            try:
                fA = os.path.join(td, "projA.3mf")
                fB = os.path.join(td, "projB.3mf")
                fStl = os.path.join(td, "loose.stl")
                _write_test_3mf(fA, "Alpha", 0.0)
                _write_test_3mf(fB, "Beta", 30.0)
                _write_test_stl(fStl)

                hub = _make_hub()
                stA = hub.open_file(fA, world="print")
                projA = stA["nav"]["project_id"]
                self.assertEqual(stA["active_project_id"], projA)
                self.assertEqual(stA["assembly_project_id"], projA)
                self.assertTrue(stA["assembly_is_project"])

                # Edit projA via working session, close projA, then reopen projA with world="assembly"
                res_edit = hub.assembly_edit("transform", {
                    "transforms": [{"part_id": hub.assembly_meta()["parts"][0]["id"], "dz_mm": 7.5}],
                })
                self.assertTrue(res_edit["ok"])
                wpA = hub.plates[0]["file"]
                sessA = hub._session_for_file_locked(wpA)
                self.assertIsNotNone(sessA)
                sessA.flush_to_disk(wait=True)
                hub.close_project(projA)

                # Reopen projA with world="assembly" MUST resume working.3mf & keep undo history!
                stA_reopen = hub.open_file(fA, world="assembly")
                self.assertEqual(stA_reopen["world"], "assembly")
                self.assertEqual(stA_reopen["active_project_id"], projA)
                self.assertEqual(os.path.basename(hub.plates[0]["file"]), "working.3mf")
                self.assertTrue(plate_ops.has_persisted_undo_history(hub.plates[0]["file"]))

                # Opening projB with world="assembly" (append_plate omitted=None) preserves projA!
                stB = hub.open_file(fB, world="assembly")
                projB = stB["nav"]["project_id"]
                self.assertNotEqual(projA, projB)
                self.assertEqual(len(stB["projects"]), 2)
                self.assertEqual(stB["assembly_project_id"], projB)

                # Opening raw .stl with world=None infers assembly, preserves prior projects, sets assembly_is_project=False!
                stStl = hub.open_file(fStl)
                projStl = stStl["nav"]["project_id"]
                self.assertEqual(stStl["world"], "assembly")
                self.assertEqual(len(stStl["projects"]), 3)
                self.assertEqual(stStl["assembly_project_id"], projStl)
                self.assertFalse(stStl["assembly_is_project"])

                # Atomic single-step switch to projA Assembly bumps state_rev exactly once
                rev_before = stStl["state_rev"]
                st_sw = hub.select_plate(project_id=projA, world="assembly")
                self.assertEqual(st_sw["state_rev"], rev_before + 1)
                self.assertEqual(st_sw["nav"]["world"], "assembly")
                self.assertEqual(st_sw["nav"]["project_id"], projA)
                self.assertEqual(st_sw["assembly_project_id"], projA)
                self.assertEqual(st_sw["assembly_file"], hub.plates[0]["file"])
            finally:
                if orig_work is None:
                    os.environ.pop("BAM_WORK_DIR", None)
                else:
                    os.environ["BAM_WORK_DIR"] = orig_work

    def test_2_legacy_select_plate_defaults_to_print_world(self):
        """AC-9: Legacy POST /api/plates/select {'plate_id': pid} from Assembly switches to Print."""
        with tempfile.TemporaryDirectory() as td:
            fA = os.path.join(td, "a.3mf")
            _write_test_3mf(fA, "Alpha")
            hub = _make_hub()
            st = hub.open_file(fA, world="assembly")
            self.assertEqual(st["world"], "assembly")
            pid = st["active_plate_id"]
            st2 = hub.select_plate(pid)
            self.assertEqual(st2["world"], "print")
            self.assertEqual(st2["active_plate_id"], pid)

    def test_3_select_seq_fences_stale_preload_and_ignores_unrelated_close(self):
        """Preload of A superseded by same-plate Assembly switch discards A; closing unrelated C still commits A."""
        with tempfile.TemporaryDirectory() as td:
            fA = os.path.join(td, "a.3mf")
            fB = os.path.join(td, "b.3mf")
            fC = os.path.join(td, "c.3mf")
            _write_test_3mf(fA, "Alpha")
            _write_test_3mf(fB, "Beta")
            _write_test_3mf(fC, "Gamma")
            hub = _make_hub()
            stA = hub.open_file(fA, world="print")
            stB = hub.open_file(fB, world="print", append_plate=True)
            stC = hub.open_file(fC, world="print", append_plate=True)
            pidA = stA["plates"][0]["id"]
            projC = stC["nav"]["project_id"]
            # Stay on B and unload A so selecting A takes the off-lock preload path
            hub.select_plate(stB["active_plate_id"])
            hub.plates[0]["_loaded_mesh"] = None

            # 3a. Same-plate switch to Assembly during A's off-lock preload supersedes A
            started = threading.Event()
            release = threading.Event()
            orig_load = assembly.load

            def _slow_load(path, *a, **kw):
                if os.path.abspath(path) == os.path.abspath(fA):
                    started.set()
                    release.wait(timeout=5.0)
                return orig_load(path, *a, **kw)

            with mock.patch("workspace.assembly.load", side_effect=_slow_load):
                t = threading.Thread(target=lambda: hub.select_plate(pidA))
                t.start()
                self.assertTrue(started.wait(timeout=5.0))
                # Same-plate world switch on B bumps _select_seq
                st_asm_b = hub.navigate(world="assembly")
                self.assertEqual(st_asm_b["world"], "assembly")
                release.set()
                t.join(timeout=5.0)

            cur = hub.snapshot_state()
            self.assertEqual(cur["active_plate_id"], stB["active_plate_id"])
            self.assertEqual(cur["world"], "assembly")

            # 3b. Closing unrelated Project C during A's preload MUST NOT cancel A!
            hub.plates[0]["_loaded_mesh"] = None
            started.clear()
            release.clear()
            with mock.patch("workspace.assembly.load", side_effect=_slow_load):
                t2 = threading.Thread(target=lambda: hub.select_plate(pidA))
                t2.start()
                self.assertTrue(started.wait(timeout=5.0))
                hub.close_project(projC)
                release.set()
                t2.join(timeout=5.0)

            cur2 = hub.snapshot_state()
            self.assertEqual(cur2["active_plate_id"], pidA)
            self.assertEqual(cur2["world"], "print")

    def test_4_per_project_assembly_isolation_for_world_guard_and_camera3d_mirror(self):
        """AC-4, AC-5: Per-project explode/hidden/camera isolation, for_world drop on same project+plate, and reverse camera_3d mirror."""
        with tempfile.TemporaryDirectory() as td:
            fA = os.path.join(td, "a.3mf")
            fB = os.path.join(td, "b.3mf")
            _write_test_3mf(fA, "Alpha")
            _write_test_3mf(fB, "Beta")
            hub = _make_hub()
            stA = hub.open_file(fA, world="assembly")
            projA = stA["nav"]["project_id"]
            plateA = stA["nav"]["plate_id"]
            hub.update_state({
                "explode": 0.45,
                "hidden_parts": ["p1_1_1"],
                "camera_assembly": {"pos": [10, 20, 30], "target": [1, 2, 3], "fov": 38},
                "for_project_id": projA,
                "for_plate_id": plateA,
                "for_world": "assembly",
            }, source="browser")

            # Reverse camera_3d mirror updated on accepted camera_assembly push
            self.assertEqual(hub.snapshot_state()["camera_3d"]["pos"], [10, 20, 30])

            # Open & switch to B Assembly: B gets clean defaults
            stB = hub.open_file(fB, world="assembly")
            projB = stB["nav"]["project_id"]
            self.assertEqual(stB["explode"], 0.0)
            self.assertEqual(stB["hidden_parts"], [])
            self.assertIsNone(stB["camera_assembly"]["pos"])

            # Stale browser push from A while on B is dropped
            hub.update_state({
                "explode": 0.9,
                "camera_assembly": {"pos": [99, 99, 99], "target": [0, 0, 0], "fov": 38},
                "camera_3d": {"pos": [99, 99, 99], "target": [0, 0, 0], "fov": 38},
                "for_project_id": projA,
                "for_plate_id": plateA,
                "for_world": "assembly",
            }, source="browser")
            self.assertEqual(hub.snapshot_state()["explode"], 0.0)
            self.assertIsNone(hub.snapshot_state()["camera_assembly"]["pos"])

            # Switch back to A Assembly: A's explode/hidden/camera are restored!
            stA2 = hub.select_plate(project_id=projA, world="assembly")
            self.assertAlmostEqual(stA2["explode"], 0.45, places=2)
            self.assertEqual(stA2["hidden_parts"], ["p1_1_1"])
            self.assertEqual(stA2["camera_assembly"]["pos"], [10, 20, 30])
            self.assertEqual(stA2["camera_3d"]["pos"], [10, 20, 30])

            # Switch to Print on the SAME project+plate (projA, plateA)
            hub.navigate(world="print")
            hub.update_state({
                "camera_print": {"pos": [50, 60, 70], "target": [5, 5, 5], "fov": 38},
                "for_project_id": projA,
                "for_plate_id": plateA,
                "for_world": "print",
            }, source="browser")
            self.assertEqual(hub.snapshot_state()["camera_3d"]["pos"], [50, 60, 70])

            # Late in-flight Assembly push (SAME projA + plateA, stale for_world="assembly") MUST be dropped!
            hub.update_state({
                "explode": 0.88,
                "camera_assembly": {"pos": [77, 77, 77], "target": [0, 0, 0], "fov": 38},
                "camera_3d": {"pos": [77, 77, 77], "target": [0, 0, 0], "fov": 38},
                "for_project_id": projA,
                "for_plate_id": plateA,
                "for_world": "assembly",
            }, source="browser")
            after = hub.snapshot_state()
            self.assertAlmostEqual(after["explode"], 0.45, places=2)
            self.assertEqual(after["camera_assembly"]["pos"], [10, 20, 30])
            self.assertEqual(after["camera_print"]["pos"], [50, 60, 70])
            self.assertEqual(after["camera_3d"]["pos"], [50, 60, 70])

    def test_5_legacy_session_ignores_ghost_assembly_file_and_view_fields(self):
        """AC-2: Restoring legacy session.json with ghost assembly_file + plates ignores both file and ghost view fields."""
        with tempfile.TemporaryDirectory() as td:
            fGhost = os.path.join(td, "crane_ghost.3mf")
            fReal = os.path.join(td, "helmet.3mf")
            _write_test_3mf(fGhost, "CraneGhost")
            _write_test_3mf(fReal, "Helmet")
            sess_file = os.path.join(td, "session.json")
            legacy_data = {
                "assembly_file": fGhost,
                "plates": [{"id": "pl_1", "file": fReal, "source_file": fReal, "plate_num": 1}],
                "active_plate_file": fReal,
                "active_plate_num": 1,
                "world": "assembly",
                "plate_view": "3d_model",
                "explode": 0.75,
                "hidden_parts": ["ghost_part_1"],
                "camera_assembly": {"pos": [1, 2, 3], "target": [0, 0, 0], "fov": 38},
                "camera_3d": {"pos": [1, 2, 3], "target": [0, 0, 0], "fov": 38},
            }
            with open(sess_file, "w", encoding="utf-8") as fh:
                json.dump(legacy_data, fh)

            hub = server.WorkspaceHub(persist_path=sess_file)
            hub._schedule_save_session = lambda immediate=False: None
            hub.broadcast = lambda *a, **kw: None
            self.assertTrue(session_store.restore_session(hub))
            st = hub.snapshot_state()
            self.assertEqual(st["assembly_file"], os.path.abspath(fReal))
            self.assertIsNotNone(st["assembly_project_id"])
            self.assertEqual(st["explode"], 0.0)
            self.assertEqual(st["hidden_parts"], [])
            self.assertIsNone(st["camera_assembly"]["pos"])
            self.assertIsNone(st["camera_3d"]["pos"])

    def test_6_http_scoped_assembly_endpoints_409_and_upload_append_default(self):
        """HTTP /api/assembly/{meta,mesh,gltf}?project_id=... return 409/no-store on mismatch; /api/upload without X-Append-Plate preserves projects."""
        with tempfile.TemporaryDirectory() as td:
            fA = os.path.join(td, "a.3mf")
            fB = os.path.join(td, "b.3mf")
            fStl = os.path.join(td, "extra.stl")
            _write_test_3mf(fA, "Alpha")
            _write_test_3mf(fB, "Beta")
            _write_test_stl(fStl)
            hub = _make_hub()
            srv = ThreadingHTTPServer(("127.0.0.1", 0), http_routes.make_handler(hub))
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"
            try:
                stA = hub.open_file(fA, world="assembly")
                projA = stA["nav"]["project_id"]
                metaA = json.loads(urllib.request.urlopen(f"{base}/api/assembly/meta?project_id={projA}").read())
                self.assertEqual(metaA["project_id"], projA)
                partA = metaA["parts"][0]["id"]

                # Switch server to B
                stB = hub.open_file(fB, world="assembly")
                projB = stB["nav"]["project_id"]
                self.assertNotEqual(projA, projB)

                # Scoped requests for A must return 409 Conflict with Cache-Control: no-store
                for path in (
                    f"/api/assembly/meta?project_id={projA}&v=1",
                    f"/api/assembly/mesh/{partA}?project_id={projA}&v=1",
                    f"/api/assembly/gltf?project_id={projA}&v=1",
                ):
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(base + path)
                    self.assertEqual(ctx.exception.code, 409)
                    self.assertEqual(ctx.exception.headers.get("Cache-Control"), "no-store")

                # Mid-lookup switch race: switch back to A, clear assembly cache so off-lock load runs,
                # switch to B during assembly.load -> scoped /api/assembly/meta?project_id=projA MUST return 409!
                hub.select_plate(project_id=projA, world="assembly")
                hub._project_assembly_cache = None
                orig_load = assembly.load
                switched = {"done": False}

                def _race_load(path, *a, **kw):
                    res = orig_load(path, *a, **kw)
                    if not switched["done"]:
                        switched["done"] = True
                        hub.select_plate(project_id=projB, world="assembly")
                    return res

                with mock.patch("workspace.assembly.load", side_effect=_race_load):
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(f"{base}/api/assembly/meta?project_id={projA}&v=race")
                    self.assertEqual(ctx.exception.code, 409)
                    self.assertEqual(ctx.exception.headers.get("Cache-Control"), "no-store")

                # Upload STL without X-Append-Plate header (inferred assembly) MUST preserve existing projects A and B!
                req = urllib.request.Request(
                    f"{base}/api/upload",
                    data=open(fStl, "rb").read(),
                    method="POST",
                    headers={"Content-Type": "application/octet-stream", "X-Filename": "extra.stl"},
                )
                up_res = json.loads(urllib.request.urlopen(req).read())
                self.assertTrue(up_res["ok"])
                self.assertEqual(up_res["state"]["world"], "assembly")
                self.assertEqual(len(up_res["state"]["projects"]), 3)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_7_background_slice_completion_never_yanks_nav(self):
        """AC-8 (server side): Finishing a slice on Plate A while viewing Project B Assembly leaves nav untouched."""
        with tempfile.TemporaryDirectory() as td:
            fA = os.path.join(td, "a.3mf")
            fB = os.path.join(td, "b.3mf")
            _write_test_3mf(fA, "Alpha")
            _write_test_3mf(fB, "Beta")
            hub = _make_hub()
            stA = hub.open_file(fA, world="print")
            pidA = stA["active_plate_id"]
            plA = hub.plates[0]
            stB = hub.open_file(fB, world="assembly")
            projB = stB["nav"]["project_id"]
            nav_before = dict(stB["nav"])

            req_key = ("test_slice_key",)
            with hub.orchestrator.lock:
                hub.orchestrator._active_slice_keys[pidA] = req_key
            fake_pkg = {
                "_parsed": {"layer_nums": [1, 2, 3], "bbox": [0, 0, 20, 20]},
                "_lint": {"findings": []},
                "summary": {"time_s": 120, "total_g": 4.2},
            }
            published = hub._publish_slice_result_if_current(
                plA["file"], plA["plate_num"], "", req_key, fake_pkg, plate_id=pidA
            )
            self.assertTrue(published)
            self.assertTrue(plA["has_gcode"])
            after = hub.snapshot_state()
            self.assertEqual(after["nav"], nav_before)
            self.assertEqual(after["world"], "assembly")
            self.assertEqual(after["assembly_project_id"], projB)

    def test_8_focus_view_and_close_active_project_invariants(self):
        """focus_view commits combined nav + focus in a single state_rev bump; closing active project preserves invariants."""
        with tempfile.TemporaryDirectory() as td:
            fA = os.path.join(td, "a.3mf")
            fB = os.path.join(td, "b.3mf")
            _write_test_3mf(fA, "Alpha")
            _write_test_3mf(fB, "Beta")
            hub = _make_hub()
            stA = hub.open_file(fA, world="print")
            pidA = stA["active_plate_id"]
            projA = stA["nav"]["project_id"]
            stB = hub.open_file(fB, world="assembly")
            projB = stB["nav"]["project_id"]

            rev_before = stB["state_rev"]
            st_f = hub.focus_view({
                "plate_id": pidA,
                "world": "print",
                "view_preset": "iso",
            })
            self.assertEqual(st_f["state_rev"], rev_before + 1)
            self.assertEqual(st_f["nav"]["plate_id"], pidA)
            self.assertEqual(st_f["nav"]["project_id"], projA)
            self.assertEqual(st_f["nav"]["world"], "print")

            # Close active project A -> falls back cleanly to B with full nav coherence
            res_after_close = hub.close_project(projA)
            st_after_close = res_after_close["state"]
            self.assertEqual(st_after_close["nav"]["project_id"], projB)
            self.assertEqual(st_after_close["assembly_project_id"], projB)
            self.assertNotIn(projA, hub.project_assembly_views)

            # Close remaining project B -> empty state invariants hold
            st_empty = hub.close_project(projB)["state"]
            self.assertIsNone(st_empty["active_project_id"])
            self.assertIsNone(st_empty["active_plate_id"])
            self.assertIsNone(st_empty["assembly_project_id"])
            self.assertFalse(st_empty["has_assembly_world"])
            self.assertFalse(st_empty["has_print_world"])

    def test_9_stale_browser_world_patch_assembly_no_locked_parse_and_session_edge_cases(self):
        """Dual-review hardening: stale browser world/plate_view drop, off-lock assembly nav, legacy assembly-only working.3mf resume, fallback plate view preservation."""
        with tempfile.TemporaryDirectory() as td:
            orig_work = os.environ.get("BAM_WORK_DIR")
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            try:
                fA = os.path.join(td, "a.3mf")
                fB = os.path.join(td, "b.3mf")
                _write_test_3mf(fA, "Alpha")
                _write_test_3mf(fB, "Beta")

                # 9a. Stale browser {world:'print', plate_view:'3d_model'} with for_world='print' dropped after switching to Assembly
                hub = _make_hub()
                stA = hub.open_file(fA, world="print")
                pidA = stA["active_plate_id"]
                projA = stA["nav"]["project_id"]
                hub.open_file(fB, world="print", append_plate=True)
                hub.select_plate(project_id=projA, world="assembly")
                seq_before = hub._select_seq
                hub.update_state({
                    "world": "print",
                    "plate_view": "3d_model",
                    "for_plate_id": pidA,
                    "for_project_id": projA,
                    "for_world": "print",
                }, source="browser")
                self.assertEqual(hub.snapshot_state()["world"], "assembly")
                self.assertEqual(hub._select_seq, seq_before)

                # 9b. Switching to an inactive uncached project's Assembly does NOT call assembly.load under hub.lock
                projB = next(pr["id"] for pr in hub.snapshot_state()["projects"] if pr["id"] != projA)
                plB = next(pl for pl in hub.plates if hub._plate_project_id_locked(pl) == projB)
                plB["_loaded_mesh"] = None
                with mock.patch("workspace.assembly.load", side_effect=AssertionError("must not parse print mesh under lock for assembly nav")):
                    st_asm_b = hub.navigate(project_id=projB, world="assembly")
                self.assertEqual(st_asm_b["world"], "assembly")
                self.assertEqual(st_asm_b["nav"]["project_id"], projB)

                # 9c. Fast XML undo/redo for slicer-settings edits (including meta=None entries) never flushes ZIP or calls assembly.load
                hub_su = _make_hub()
                hub_su.open_file(fA, world="print")
                sess_su, pl_su = hub_su._ensure_plate_session_locked(hub_su.plates[0]["id"])
                _, _, _, _, cfg_su = sess_su._read_xml_state()
                cfg_su["sparse_infill_density"] = "25%"
                sess_su._commit_xml("Update slicer settings (1 key)", cfg=cfg_su, defer_disk=True, structural=False)
                # Deliberately leave meta=None on the top entry (like older persisted history) and verify undo/redo stays <1ms off-disk!
                with mock.patch.object(sess_su, "flush_to_disk", side_effect=AssertionError("fast XML settings undo must not flush ZIP synchronously")), \
                     mock.patch("workspace.assembly.load", side_effect=AssertionError("fast XML settings undo must not re-parse 3MF")):
                    res_u = hub_su.plate_edit("undo", {"plate_id": pl_su["id"]})
                    self.assertTrue(res_u["ok"])
                    res_r = hub_su.plate_edit("redo", {"plate_id": pl_su["id"]})
                    self.assertTrue(res_r["ok"])

                # 9d. Fallback session restore when active_plate_file is missing preserves fallback plate B's own camera_print
                sess_fb = os.path.join(td, "sess_fallback.json")
                with open(sess_fb, "w", encoding="utf-8") as fh:
                    json.dump({
                        "plates": [
                            {"id": "pl_missing", "file": os.path.join(td, "gone.3mf"), "source_file": os.path.join(td, "gone.3mf"), "plate_num": 1},
                            {"id": "pl_b", "file": fB, "source_file": fB, "plate_num": 1, "view_state": {"camera_print": {"pos": [11, 22, 33], "target": [1, 2, 3], "fov": 38}}},
                        ],
                        "active_plate_file": os.path.join(td, "gone.3mf"),
                        "active_plate_num": 1,
                        "world": "print",
                        "camera_print": {"pos": [99, 99, 99], "target": [0, 0, 0], "fov": 38},
                    }, fh)
                hub_fb = server.WorkspaceHub(persist_path=sess_fb)
                hub_fb._schedule_save_session = lambda immediate=False: None
                hub_fb.broadcast = lambda *a, **kw: None
                self.assertTrue(session_store.restore_session(hub_fb))
                self.assertEqual(hub_fb.snapshot_state()["camera_print"]["pos"], [11, 22, 33])

                # 9e. Assembly -> Print on the SAME sliced plate re-binds self.parsed_slice & has_slice=True
                hub_sl = _make_hub()
                st_sl_asm = hub_sl.open_file(fA, world="assembly")
                pl_sl = hub_sl.plates[0]
                pl_sl["has_gcode"] = True
                pl_sl["_parsed_slice"] = None
                fake_parsed = {"layer_nums": [1, 2], "bbox": [0, 0, 20, 20], "layers": {1: {"segs": []}, 2: {"segs": []}}}
                with mock.patch("workspace.server.gc_parser.parse", return_value=fake_parsed), \
                     mock.patch("workspace.server.gc_lint.lint", return_value={"findings": []}):
                    st_sl_pr = hub_sl.navigate(plate_id=pl_sl["id"], world="print")
                self.assertTrue(st_sl_pr["has_slice"])
                self.assertIs(hub_sl.parsed_slice, fake_parsed)

                # 9f. Reopening a modified file at the same path re-activates & replaces stale print_loaded_mesh
                fMod = os.path.join(td, "mod.3mf")
                _write_test_3mf(fMod, "OrigPart", 0.0)
                hub_mod = _make_hub()
                hub_mod.open_file(fMod, world="print", resume_working=False)
                self.assertEqual(hub_mod.print_meta()["parts"][0]["name"], "OrigPart")
                _write_test_3mf(fMod, "UpdatedPart", 10.0)
                hub_mod.open_file(fMod, world="print", resume_working=False)
                self.assertEqual(hub_mod.print_meta()["parts"][0]["name"], "UpdatedPart")

                # 9g. Stale browser {world:'print', for_world:'print'} while on uncached plate in Assembly does NOT bump _select_seq
                plB["_loaded_mesh"] = None
                seq_pre = hub._select_seq
                hub.update_state({"world": "print", "for_world": "print"}, source="browser")
                self.assertEqual(hub._select_seq, seq_pre)
                self.assertEqual(hub.snapshot_state()["world"], "assembly")
            finally:
                if orig_work is None:
                    os.environ.pop("BAM_WORK_DIR", None)
                else:
                    os.environ["BAM_WORK_DIR"] = orig_work

    def test_10_content_addressed_slice_cache_survives_edit_and_undo(self):
        """Moving a part (or changing a slicer setting) and undoing produces the exact same slice key and restores the slice in 0 ms without reslicing."""
        with tempfile.TemporaryDirectory() as td:
            orig_work = os.environ.get("BAM_WORK_DIR")
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            try:
                fA = os.path.join(td, "helmet.3mf")
                _write_test_3mf(fA, "Helmet", 0.0)
                hub = _make_hub()
                st0 = hub.open_file(fA, world="print")
                pl = hub.plates[0]
                pid = pl["id"]
                sess, pl = hub._ensure_plate_session_locked(pid)
                part_id = hub.print_meta(pid)["parts"][0]["id"]

                # Simulate an already-sliced plate with parsed layers + packed 3D cache
                fake_parsed = {"layer_nums": [1, 2, 3], "bbox": [0, 0, 20, 20], "layers": {1: {"segs": []}}}
                fake_s3d = b"S3D_PACKED_BYTES"
                with hub.lock:
                    pl["has_gcode"] = True
                    pl["_parsed_slice"] = fake_parsed
                    pl["_slice_3d_cache"] = fake_s3d
                    pl["prediction_s"] = 1234
                    pl["weight_g"] = 42.5
                    hub.parsed_slice = fake_parsed
                    hub._slice_3d_cache = fake_s3d
                    hub.state["has_slice"] = True
                    sig_before = hub._slice_source_sig_locked(pl["file"])
                    key_before = hub._default_slice_key_for_plate(pl)

                # 1. Move part -> invalidates slice and changes content-addressed sig
                res_mv = hub.plate_edit("transform", {
                    "plate_id": pid,
                    "transforms": [{"part_id": part_id, "dx_mm": 12.0, "dy_mm": 5.0}],
                })
                self.assertTrue(res_mv["ok"])
                self.assertFalse(res_mv["state"]["has_slice"])
                with hub.lock:
                    sig_moved = hub._slice_source_sig_locked(pl["file"])
                self.assertNotEqual(sig_moved, sig_before)

                # 2. Undo move -> exact same content-addressed sig & slice key, and slice restored immediately in 0 ms!
                res_un = hub.plate_edit("undo", {"plate_id": pid})
                self.assertTrue(res_un["ok"])
                self.assertTrue(res_un["state"]["has_slice"], "Undoing back to sliced state must immediately restore has_slice=True")
                with hub.lock:
                    self.assertEqual(hub._slice_source_sig_locked(pl["file"]), sig_before)
                    self.assertEqual(hub._default_slice_key_for_plate(pl), key_before)
                    self.assertIs(pl["_parsed_slice"], fake_parsed)
                    self.assertEqual(pl["_slice_3d_cache"], fake_s3d)

                # 3. Change a slicer setting, then Undo -> restores the exact same slice immediately with zero reslice!
                res_set = hub.update_slicer_settings({"plate_id": pid, "settings": {"sparse_infill_density": "30%"}})
                self.assertTrue(res_set["ok"])
                self.assertFalse(res_set["state"]["has_slice"])
                res_un_set = hub.plate_edit("undo", {"plate_id": pid})
                self.assertTrue(res_un_set["ok"])
                self.assertTrue(res_un_set["state"]["has_slice"], "Undoing slicer setting must restore cached slice immediately")
                with hub.lock:
                    self.assertEqual(hub._slice_source_sig_locked(pl["file"]), sig_before)
            finally:
                if orig_work is None:
                    os.environ.pop("BAM_WORK_DIR", None)
                else:
                    os.environ["BAM_WORK_DIR"] = orig_work

    def test_11_adaptive_subdivided_sculpt_thumbnail_preserves_large_faces(self):
        """Area-stratified thumbnail extractor keeps ALL large structural faces alongside dense painted micro-tris."""
        import array
        import io
        import struct
        from PIL import Image
        from workspace import plate_thumbs

        # Build a synthetic adaptive-subdivided mesh mimicking Bambu Studio painted sculpts:
        # 2 large 60x60mm top faces + 32,000 tiny 0.2mm border micro-triangles.
        verts = array.array("f")
        idxs = array.array("I")
        # Large 60x60mm top quad (2 big upward-facing triangles at z=20)
        verts.extend([
            0.0, 0.0, 20.0,
            60.0, 0.0, 20.0,
            60.0, 60.0, 20.0,
            0.0, 60.0, 20.0,
        ])
        idxs.extend([0, 1, 2, 0, 2, 3])
        # 32,000 tiny 0.2mm paint-boundary micro-triangles tucked along one edge
        for k in range(32000):
            base_v = len(verts) // 3
            x = (k % 200) * 0.25
            y = (k // 200) * 0.02
            verts.extend([
                x, y, 20.1,
                x + 0.15, y, 20.1,
                x, y + 0.15, 20.1,
            ])
            idxs.extend([base_v, base_v + 1, base_v + 2])

        buf = struct.pack("<II", len(verts) // 3, len(idxs)) + verts.tobytes() + idxs.tobytes()
        part = {"id": "p_sculpt", "name": "Sculpt", "color_hex": "#FFFFFF", "bbox": [0.0, 0.0, 0.0, 60.0, 60.0, 20.1]}
        sps = plate_thumbs._extract_part_subparts_3d(part, buf, max_tris=4000)
        self.assertGreaterEqual(len(sps), 2, "Dense mesh must split into big structural + strided micro subparts")
        self.assertEqual(sps[0]["stride"], 1.0)
        self.assertGreaterEqual(len(sps[0]["triangles_3d"]), 2, "Both large structural faces must be preserved without striding")
        self.assertGreater(sps[1]["stride"], 1.0)

        png = plate_thumbs.render_assembly_thumb_png({"parts": [part], "buffers": {"p_sculpt": buf}}, size=120)
        self.assertIsNotNone(png)
        im = Image.open(io.BytesIO(png)).convert("RGBA")
        opaque = sum(1 for _, _, _, al in im.get_flattened_data() if al > 200)
        # Solid 60x60 quad at iso 30deg covers >2500 opaque pixels (Swiss-cheese failure had <400)
        self.assertGreater(opaque, 2000, f"Rendered sculpt thumbnail has holes (only {opaque} opaque px)")

    def test_12_close_project_prunes_assembly_load_locks(self):
        """Closing a project prunes its per-file assembly load lock while keeping locks for other open projects."""
        with tempfile.TemporaryDirectory() as td:
            fA = os.path.join(td, "lockA.3mf")
            fB = os.path.join(td, "lockB.3mf")
            _write_test_3mf(fA, "LockA")
            _write_test_3mf(fB, "LockB")
            hub = _make_hub()
            stA = hub.open_file(fA, world="assembly", append_plate=False)
            projA = stA["active_project_id"]
            stB = hub.open_file(fB, world="assembly", append_plate=True)
            projB = stB["active_project_id"]

            # Populate per-file assembly load locks for both projects
            hub.assembly_meta(project_id=projB)
            hub.select_plate(project_id=projA, world="assembly")
            hub.assembly_meta(project_id=projA)
            with hub.lock:
                self.assertIn(fA, hub._assembly_load_locks)
                self.assertIn(fB, hub._assembly_load_locks)

            # Close project A -> lock for fA pruned, lock for fB preserved
            hub.close_project(projA)
            with hub.lock:
                self.assertNotIn(fA, hub._assembly_load_locks)
                self.assertIn(fB, hub._assembly_load_locks)


if __name__ == "__main__":
    unittest.main()
