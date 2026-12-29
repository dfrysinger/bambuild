"""Unit tests for workspace/slicer_catalog.py, 4-scope settings cascade, presets, and version reconciliation."""
import json
import os
import plistlib
import sys
import tempfile
import unittest
import zipfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from workspace import plate_ops, slicer_catalog  # noqa: E402


def _make_mock_studio_app(root, version, proc_files):
    app_dir = os.path.join(root, "MockStudio.app")
    p_dir = os.path.join(app_dir, "Contents", "Resources", "profiles", "BBL", "process")
    os.makedirs(p_dir, exist_ok=True)
    with open(os.path.join(app_dir, "Contents", "Info.plist"), "wb") as fh:
        plistlib.dump({"CFBundleShortVersionString": version}, fh)
    for fname, data in proc_files.items():
        with open(os.path.join(p_dir, fname), "w", encoding="utf-8") as fh:
            json.dump(data, fh)
    return app_dir


def _make_sample_3mf(path):
    model_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
        '<resources><object id="1" type="model"><mesh>'
        '<vertices><vertex x="0" y="0" z="0"/><vertex x="10" y="0" z="0"/><vertex x="0" y="10" z="0"/></vertices>'
        '<triangles><triangle v1="0" v2="1" v3="2"/></triangles>'
        '</mesh></object></resources>'
        '<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 100 100 0"/></build>'
        '</model>'
    )
    ms_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<config>'
        '<object id="1">'
        '<metadata key="name" value="Gear"/>'
        '<metadata key="extruder" value="1"/>'
        '<part id="2" subtype="normal_part"><metadata key="name" value="Hub"/><metadata key="extruder" value="1"/></part>'
        '</object>'
        '<plate><metadata key="plater_id" value="1"/><metadata key="plater_name" value="Main"/>'
        '<model_instance><metadata key="object_id" value="1"/><metadata key="instance_id" value="0"/></model_instance>'
        '</plate>'
        '</config>'
    )
    cfg = {
        "print_settings_id": "0.20mm Standard @BBL X1C",
        "layer_height": "0.2",
        "wall_loops": "2",
        "sparse_infill_density": "15%",
        "different_settings_to_system": [""],
        "filament_colour": ["#FF0000", "#0000FF"],
        "filament_type": ["PLA", "PETG"],
        "filament_settings_id": ["Bambu PLA Basic", "Bambu PETG HF"],
    }
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("3D/3dmodel.model", model_xml)
        z.writestr("Metadata/model_settings.config", ms_xml)
        z.writestr("Metadata/project_settings.config", json.dumps(cfg))


class SlicerCatalogTest(unittest.TestCase):
    def test_older_and_newer_studio_version_reconciliation(self):
        with tempfile.TemporaryDirectory() as td:
            # 1. Mock OLDER Studio build missing newer scarf seam keys
            old_app = _make_mock_studio_app(
                os.path.join(td, "old"), "01.08.00.00",
                {"fdm_process_common.json": {
                    "type": "process", "name": "fdm_process_common", "instantiation": "false",
                    "layer_height": "0.2", "wall_loops": "2", "sparse_infill_density": "15%",
                }},
            )
            old_schema = slicer_catalog.reconcile_schema(printer_model="P1S", app_path=old_app)
            old_keys = {f["key"] for f in old_schema["fields"]}
            self.assertEqual(old_schema["studio_version"], "01.08.00.00")
            self.assertIn("wall_loops", old_keys)
            # Scarf seam did not exist in old mock bundle -> hidden automatically!
            self.assertNotIn("seam_slope_steps", old_keys)

            # 2. Mock NEWER Studio build with a brand-new unseen setting + preset inheritance
            new_app = _make_mock_studio_app(
                os.path.join(td, "new"), "03.01.00.00",
                {
                    "fdm_process_common.json": {
                        "type": "process", "name": "fdm_process_common", "instantiation": "false",
                        "layer_height": "0.2", "wall_loops": "2", "future_mega_ironing_pct": "35%",
                    },
                    "0.16mm Optimal @BBL X1C.json": {
                        "type": "process", "name": "0.16mm Optimal @BBL X1C",
                        "inherits": "fdm_process_common", "instantiation": "true",
                        "layer_height": "0.16", "wall_loops": "3",
                    },
                },
            )
            new_schema = slicer_catalog.reconcile_schema(printer_model="P1S", app_path=new_app)
            by_k = {f["key"]: f for f in new_schema["fields"]}
            self.assertIn("future_mega_ironing_pct", by_k)
            self.assertEqual(by_k["future_mega_ironing_pct"]["type"], "percent")
            self.assertTrue(by_k["future_mega_ironing_pct"].get("auto_discovered"))

            # Preset inheritance resolves cleanly and filters for P1S (process_preset_tag == X1C)
            self.assertEqual(len(new_schema["presets"]), 1)
            self.assertEqual(new_schema["presets"][0]["id"], "0.16mm Optimal @BBL X1C")
            resolved = slicer_catalog.resolve_process_preset("0.16mm Optimal @BBL X1C", app_path=new_app)
            self.assertEqual(resolved["layer_height"], "0.16")
            self.assertEqual(resolved["wall_loops"], "3")
            self.assertEqual(resolved["future_mega_ironing_pct"], "35%")

    def test_printer_hardware_capability_filtering_and_temp_clamping(self):
        # Pass non-existent app_path to test pure base schema + printer capability reconciliation
        p1s = slicer_catalog.reconcile_schema(printer_model="P1S", app_path="/nonexistent/studio.app")
        x1e = slicer_catalog.reconcile_schema(printer_model="X1E", app_path="/nonexistent/studio.app")
        p1s_map = {f["key"]: f for f in p1s["fields"]}
        x1e_map = {f["key"]: f for f in x1e["fields"]}

        # P1S has no chamber heater; X1E has a 60C chamber heater and 320C nozzle
        self.assertNotIn("chamber_temperature", p1s_map)
        self.assertIn("chamber_temperature", x1e_map)
        self.assertEqual(p1s_map["textured_plate_temp"]["max"], 100)
        self.assertEqual(x1e_map["textured_plate_temp"]["max"], 120)
        self.assertEqual(x1e_map["nozzle_temperature"]["max"], 320)
        # Bed type enum comes straight from plate_ops.BED_TYPES SSOT
        self.assertEqual([o["value"] for o in p1s_map["curr_bed_type"]["enum_options"]], list(plate_ops.BED_TYPES))

    def test_four_scope_cascade_diffs_presets_and_undo(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "sample.3mf")
            _make_sample_3mf(src)
            sess = plate_ops.PlateWorkingSession(src, work_root=os.path.join(td, "work"))
            preset_defs = {"layer_height": "0.2", "wall_loops": "2", "sparse_infill_density": "15%"}

            # 1. Project-level edit updates different_settings_to_system
            sess.update_slicer_settings({"wall_loops": "4"}, scope="project", preset_defaults=preset_defs, defer_disk=False)
            st1 = sess.get_effective_slicer_state(plate_num=1, object_id="1", part_id="2", preset_defaults=preset_defs)
            self.assertEqual(st1["project"]["wall_loops"], "4")
            self.assertIn("wall_loops", st1["project_modified"])

            # 2. Plate-level edit (print_sequence)
            sess.update_slicer_settings({"print_sequence": "by object"}, scope="plate", plate_num=1, defer_disk=False)
            # 3. Object-level edit (wall_loops -> 6)
            sess.update_slicer_settings({"wall_loops": "6"}, scope="object", object_id="1", defer_disk=False)
            # 4. Sub-part-level edit (sparse_infill_density -> 80%)
            sess.update_slicer_settings({"sparse_infill_density": "80%"}, scope="part", object_id="1", part_id="2", defer_disk=False)

            st2 = sess.get_effective_slicer_state(plate_num=1, object_id="1", part_id="2", preset_defaults=preset_defs)
            self.assertEqual(st2["plate"]["print_sequence"], "by object")
            self.assertEqual(st2["object"]["wall_loops"], "6")
            self.assertEqual(st2["part"]["sparse_infill_density"], "80%")
            self.assertIn("wall_loops", st2["child_overrides"])
            self.assertEqual(len(st2["filaments"]), 2)

            # Reset project wall_loops back to preset default (None -> restores preset default & clears diff)
            sess.update_slicer_settings({"wall_loops": None}, scope="project", preset_defaults=preset_defs, defer_disk=False)
            st3 = sess.get_effective_slicer_state(plate_num=1, object_id="1", part_id="2", preset_defaults=preset_defs)
            self.assertEqual(st3["project"]["wall_loops"], "2")
            self.assertNotIn("wall_loops", st3["project_modified"])

            # Switch preset while keeping user override on sparse_infill_density
            sess.update_slicer_settings({"sparse_infill_density": "35%"}, scope="project", preset_defaults=preset_defs, defer_disk=False)
            new_defs = {"layer_height": "0.16", "wall_loops": "3", "sparse_infill_density": "15%"}
            r_pre = sess.apply_process_preset("0.16mm Optimal @BBL X1C", new_defs, keep_overrides=True, defer_disk=False)
            self.assertTrue(r_pre["ok"])
            st4 = sess.get_effective_slicer_state(plate_num=1, preset_defaults=new_defs)
            self.assertEqual(st4["preset_id"], "0.16mm Optimal @BBL X1C")
            self.assertEqual(st4["project"]["layer_height"], "0.16")
            self.assertEqual(st4["project"]["sparse_infill_density"], "35%")  # kept user diff!

            # Undo restores previous preset cleanly
            sess.undo(defer_disk=False)
            st5 = sess.get_effective_slicer_state(plate_num=1, preset_defaults=preset_defs)
            self.assertEqual(st5["preset_id"], "0.20mm Standard @BBL X1C")

    def test_cross_printer_cli_retarget_preserves_user_edits_and_clamps_thermals(self):
        from gui import slicer as gui_slicer

        if not gui_slicer._bambu_system_profile_dir():
            self.skipTest("Bambu Studio system profiles not installed")

        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "p1s_custom.3mf")
            _make_sample_3mf(src)
            # Enrich sample 3MF with realistic P1S presets + user overrides across process, filament, machine
            with zipfile.ZipFile(src, "r") as zin:
                entries = {info.filename: zin.read(info.filename) for info in zin.infolist()}
            cfg = json.loads(entries["Metadata/project_settings.config"].decode("utf-8"))
            cfg.update({
                "printer_model": "Bambu Lab P1S",
                "printer_settings_id": "Bambu Lab P1S 0.4 nozzle",
                "print_settings_id": "0.20mm Standard @BBL X1C",
                "nozzle_diameter": ["0.4"],
                "printable_area": ["0x0", "256x0", "256x256", "0x256"],
                "curr_bed_type": "High Temp Plate",
                "enable_prime_tower": "0",
                "wall_loops": "5",
                "sparse_infill_density": "40%",
                "filament_settings_id": ["Bambu PLA Basic @BBL X1C"],
                "filament_colour": ["#FF0000"],
                "filament_type": ["PLA"],
                "nozzle_temperature": ["235"],
                "textured_plate_temp": ["95"],
                "retraction_length": ["1.4"],
                "different_settings_to_system": [
                    "wall_loops;sparse_infill_density",
                    "nozzle_temperature;textured_plate_temp",
                    "retraction_length",
                ],
            })
            entries["Metadata/project_settings.config"] = json.dumps(cfg).encode("utf-8")
            with zipfile.ZipFile(src, "w") as zout:
                for fn, data in entries.items():
                    zout.writestr(fn, data)

            for target_model, expected_bed_max in (("H2D", 95), ("A1 mini", 80)):
                out_dir = os.path.join(td, "retarget_%s" % target_model.replace(" ", "_"))
                os.makedirs(out_dir, exist_ok=True)
                prep = gui_slicer.prepare_3mf_for_cli(
                    src, 1, out_dir,
                    expected_bed_type="High Temp Plate",
                    printer_model=target_model,
                )
                ret_3mf = prep["input_path"]
                self.assertNotEqual(ret_3mf, src)

                # 1. Verify retargeted .3mf project_settings.config preserves user edits & clamps bed temp
                with zipfile.ZipFile(ret_3mf, "r") as zr:
                    rcfg = json.loads(zr.read("Metadata/project_settings.config").decode("utf-8"))
                self.assertEqual(str(rcfg["wall_loops"]), "5")
                self.assertEqual(str(rcfg["sparse_infill_density"]), "40%")
                self.assertEqual(rcfg["curr_bed_type"], "High Temp Plate")
                self.assertEqual(str(rcfg["enable_prime_tower"]), "0")
                self.assertEqual(rcfg["nozzle_temperature"][0], "235")
                self.assertEqual(int(rcfg["textured_plate_temp"][0]), expected_bed_max)

                # 2. Verify generated --load-settings machine & process JSONs preserve user edits
                load_settings = prep["load_settings"] or []
                self.assertGreaterEqual(len(load_settings), 2)
                by_type = {}
                for sp in load_settings:
                    with open(sp, "r", encoding="utf-8") as sf:
                        sd = json.load(sf)
                    by_type[sd.get("type")] = sd
                self.assertIn("process", by_type)
                self.assertIn("machine", by_type)
                self.assertEqual(str(by_type["process"]["wall_loops"]), "5")
                self.assertEqual(str(by_type["process"]["sparse_infill_density"]), "40%")
                self.assertEqual(by_type["process"]["curr_bed_type"], "High Temp Plate")
                self.assertEqual(str(by_type["process"]["enable_prime_tower"]), "0")
                self.assertEqual(by_type["machine"]["retraction_length"][0], "1.4")

                # 3. Verify generated --load-filaments JSON preserves user nozzle temp & clamps bed temp
                load_fils = prep["load_filaments"] or []
                self.assertEqual(len(load_fils), 1)
                with open(load_fils[0], "r", encoding="utf-8") as ff:
                    fd = json.load(ff)
                self.assertEqual(fd["nozzle_temperature"][0], "235")
                self.assertEqual(int(fd["textured_plate_temp"][0]), expected_bed_max)
                self.assertEqual(fd["filament_colour"], ["#FF0000"])

    def test_hub_slicer_state_sliced_flag_invalidation_and_cancel_slice(self):
        from unittest import mock
        from workspace import assembly, server as ws_server

        with tempfile.TemporaryDirectory(prefix="bam_r1_hub_") as td:
            old_env = {k: os.environ.get(k) for k in ("BAM_WORK_DIR", "BAM_STATE_DIR", "BAM_PRINTERS_CONFIG")}
            printers_cfg = os.path.join(td, "printers.json")
            with open(printers_cfg, "w", encoding="utf-8") as fh:
                json.dump({"printers": [{"id": "p1s-r1", "name": "P1S", "model": "P1S", "bed_mm": [256, 256]}]}, fh)
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            os.environ["BAM_STATE_DIR"] = os.path.join(td, "state")
            os.environ["BAM_PRINTERS_CONFIG"] = printers_cfg
            try:
                hub = ws_server.WorkspaceHub()
                src_3mf = os.path.join(td, "box.3mf")
                verts = [
                    (110, 110, 0), (140, 110, 0), (140, 140, 0), (110, 140, 0),
                    (110, 110, 12), (140, 110, 12), (140, 140, 12), (110, 140, 12),
                ]
                tris = [
                    (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
                    (0, 1, 5), (0, 5, 4), (2, 3, 7), (2, 7, 6),
                    (0, 4, 7), (0, 7, 3), (1, 2, 6), (1, 6, 5),
                ]
                assembly.write_assembly_3mf(
                    [{"name": "Box", "vertices": verts, "triangles": tris, "color_hex": "#3DA5FF"}],
                    src_3mf, title="R1HubTest",
                )
                hub.open_file(src_3mf, world="print")
                pl = hub.plates[0]
                pid = pl["id"]

                # Mark plate as sliced using real has_gcode + slice_summaries (NOT phantom 'sliced' key)
                pl["has_gcode"] = True
                pl["_parsed_slice"] = {"layers": 10}
                hub.parsed_slice = {"layers": 10}
                hub.state["has_slice"] = True
                hub.slice_summaries[(pl["file"], pl["plate_num"])] = {"time_s": 120}

                st_before = hub.get_slicer_state(plate_id=pid)
                self.assertTrue(st_before["sliced"], "get_slicer_state()['sliced'] must reflect pl['has_gcode']")

                with mock.patch.object(hub.orchestrator, "cancel_slice", wraps=hub.orchestrator.cancel_slice) as m_cancel:
                    hub.update_slicer_settings({
                        "plate_id": pid,
                        "scope": "project",
                        "settings": {"wall_loops": "4", "curr_bed_type": "High Temp Plate", "enable_prime_tower": "0"},
                    })
                    m_cancel.assert_called_with(plate_id=pid)

                self.assertFalse(pl["has_gcode"])
                self.assertIsNone(pl["_parsed_slice"])
                self.assertIsNone(hub.parsed_slice)
                self.assertFalse(hub.state["has_slice"])
                self.assertNotIn((pl["file"], pl["plate_num"]), hub.slice_summaries)
                self.assertEqual(pl["_loaded_mesh"]["bed_type"], "High Temp Plate")
                self.assertEqual(pl["_loaded_mesh"]["prime_tower_cfg"].get("enable_prime_tower"), "0")
                st_after = hub.get_slicer_state(plate_id=pid)
                self.assertFalse(st_after["sliced"])

                # Same-printer custom filament mapping preserves in-3MF user filament edits
                from gui import slicer as _gui_slicer
                if _gui_slicer._bambu_system_profile_dir():
                    proj_cfg = {
                        "filament_settings_id": ["Bambu PLA Basic @BBL X1C"],
                        "nozzle_temperature": ["235"],
                        "textured_plate_temp": ["62"],
                        "different_settings_to_system": ["", "nozzle_temperature;textured_plate_temp", ""],
                    }
                    profs = hub._resolve_profile_paths_for_mapping(
                        [{"slot": "A1", "expected_material": "PLA", "requires_reslice": True}],
                        "p1s-r1",
                        project_cfg=proj_cfg,
                    )
                    if profs:
                        with open(profs[0], "r", encoding="utf-8") as ff:
                            fdoc = json.load(ff)
                        self.assertEqual(fdoc["nozzle_temperature"][0], "235")
                        self.assertEqual(fdoc["textured_plate_temp"][0], "62")
                for sess in hub.plate_sessions.values():
                    sess.flush_to_disk(wait=True)
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_plate_scoped_curr_bed_type_override(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "multiplate_bed.3mf")
            _make_sample_3mf(src)
            # Add a second plate to model_settings.config
            with zipfile.ZipFile(src, "r") as zin:
                entries = {info.filename: zin.read(info.filename) for info in zin.infolist()}
            ms = entries["Metadata/model_settings.config"].decode("utf-8").replace(
                "</config>",
                '<plate><metadata key="plater_id" value="2"/><metadata key="plater_name" value="Second"/></plate></config>',
            )
            entries["Metadata/model_settings.config"] = ms.encode("utf-8")
            with zipfile.ZipFile(src, "w") as zout:
                for fn, data in entries.items():
                    zout.writestr(fn, data)

            sess = plate_ops.PlateWorkingSession(src, work_root=os.path.join(td, "work"))
            sess.set_bed_type("Textured PEI Plate", defer_disk=False)
            sess.update_slicer_settings({"curr_bed_type": "High Temp Plate"}, scope="plate", plate_num=1, defer_disk=False)
            self.assertEqual(sess.get_bed_type(plate_num=1), "High Temp Plate")
            self.assertEqual(sess.get_bed_type(plate_num=2), "Textured PEI Plate")
            self.assertEqual(sess.get_bed_type(), "Textured PEI Plate")

    def test_filament_machine_reset_preserves_keys_slots_and_bambu29_list_shape(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "reset_slots.3mf")
            _make_sample_3mf(src)
            with zipfile.ZipFile(src, "r") as zin:
                entries = {info.filename: zin.read(info.filename) for info in zin.infolist()}
            cfg = json.loads(entries["Metadata/project_settings.config"].decode("utf-8"))
            cfg.update({
                "nozzle_temperature": ["220", "240"],
                "retraction_length": ["0.8"],
                "outer_wall_speed": ["200", "200"],
                "different_settings_to_system": ["", "", "", ""],
            })
            entries["Metadata/project_settings.config"] = json.dumps(cfg).encode("utf-8")
            with zipfile.ZipFile(src, "w") as zout:
                for fn, data in entries.items():
                    zout.writestr(fn, data)

            sess = plate_ops.PlateWorkingSession(src, work_root=os.path.join(td, "work"))
            pdefs = {"wall_loops": "2", "outer_wall_speed": ["200", "200"]}
            fdefs = [{"nozzle_temperature": ["220"]}, {"nozzle_temperature": ["240"]}]
            mdefs = {"retraction_length": ["0.8"]}

            # 1. Edit filament slot 0 nozzle_temperature & machine retraction_length
            sess.update_slicer_settings(
                {"nozzle_temperature": ["235", "240"], "retraction_length": ["1.3"]},
                scope="project", preset_defaults=pdefs, filament_defaults=fdefs, machine_defaults=mdefs,
                defer_disk=False,
            )
            st1 = sess.get_effective_slicer_state(preset_defaults=pdefs, filament_defaults=fdefs, machine_defaults=mdefs)
            diffs1 = st1["project"]["different_settings_to_system"]
            self.assertEqual(len(diffs1), 4)
            self.assertEqual(diffs1[0], "")
            self.assertIn("nozzle_temperature", diffs1[1])
            self.assertEqual(diffs1[2], "")
            self.assertIn("retraction_length", diffs1[3])

            # 2. Reset both via None -> restores preset defaults (NEVER deletes keys!) & clears slots
            sess.update_slicer_settings(
                {"nozzle_temperature": None, "retraction_length": None},
                scope="project", preset_defaults=pdefs, filament_defaults=fdefs, machine_defaults=mdefs,
                defer_disk=False,
            )
            st2 = sess.get_effective_slicer_state(preset_defaults=pdefs, filament_defaults=fdefs, machine_defaults=mdefs)
            self.assertEqual(st2["project"]["nozzle_temperature"], ["220", "240"])
            self.assertEqual(st2["project"]["retraction_length"], ["0.8"])
            self.assertEqual(st2["project"]["different_settings_to_system"], ["", "", "", ""])
            self.assertNotIn("nozzle_temperature", st2["project_modified"])
            self.assertNotIn("retraction_length", st2["project_modified"])

            # 3. Bambu 2.9 list-typed speed key preserves 2-element list shape on scalar write
            sess.update_slicer_settings(
                {"outer_wall_speed": "150"},
                scope="project", preset_defaults=pdefs, filament_defaults=fdefs, machine_defaults=mdefs,
                defer_disk=False,
            )
            st3 = sess.get_effective_slicer_state(preset_defaults=pdefs, filament_defaults=fdefs, machine_defaults=mdefs)
            self.assertEqual(st3["project"]["outer_wall_speed"], ["150", "150"])
            self.assertIn("outer_wall_speed", st3["project_modified"])

            # Writing matching scalar "200" clears diff (no false orange!) while keeping list shape
            sess.update_slicer_settings(
                {"outer_wall_speed": "200"},
                scope="project", preset_defaults=pdefs, filament_defaults=fdefs, machine_defaults=mdefs,
                defer_disk=False,
            )
            st4 = sess.get_effective_slicer_state(preset_defaults=pdefs, filament_defaults=fdefs, machine_defaults=mdefs)
            self.assertEqual(st4["project"]["outer_wall_speed"], ["200", "200"])
            self.assertNotIn("outer_wall_speed", st4["project_modified"])

    def test_js_per_extruder_vs_per_filament_widget_sizing(self):
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not installed")

        widgets_path = os.path.join(REPO_ROOT, "workspace", "web", "settings_widgets.js")
        js_script = (
            f"import {{ renderFieldControlHtml, preserveListShape }} from {json.dumps('file://' + widgets_path)};\n"
            "const fourFils = [1, 2, 3, 4].map((n) => ({ index: n - 1, slot_num: n, color: '#ff0000', type: 'PLA', name: `F${n}` }));\n"
            "const machHtml = renderFieldControlHtml(\n"
            "  { key: 'retraction_length', type: 'per_extruder_array', elem_type: 'float', unit: 'mm' },\n"
            "  ['0.8'],\n"
            "  { filaments: fourFils, nozzleCount: 1 },\n"
            ");\n"
            "const filHtml = renderFieldControlHtml(\n"
            "  { key: 'nozzle_temperature', type: 'per_filament_array', elem_type: 'int', unit: '°C' },\n"
            "  ['220', '220', '220', '220'],\n"
            "  { filaments: fourFils, nozzleCount: 1 },\n"
            ");\n"
            "const machInputs = (machHtml.match(/class=\"ss-inp-arr/g) || []).length;\n"
            "const filInputs = (filHtml.match(/class=\"ss-inp-arr/g) || []).length;\n"
            "const shaped = preserveListShape(['200', '200'], '150', { key: 'outer_wall_speed', is_list: true });\n"
            "console.log(JSON.stringify({ machInputs, filInputs, shaped, hasCount1: machHtml.includes('data-count=\"1\"') }));\n"
        )
        proc = subprocess.run(
            [node_bin, "--input-type=module", "-e", js_script],
            capture_output=True, text=True, check=True,
        )
        res = json.loads(proc.stdout.strip())
        self.assertEqual(res["machInputs"], 1, "per_extruder_array on 1-nozzle P1S must render 1 input even with 4 AMS filaments")
        self.assertTrue(res["hasCount1"])
        self.assertEqual(res["filInputs"], 4, "per_filament_array must render 4 inputs for 4 AMS filaments")
        self.assertEqual(res["shaped"], ["150", "150"])

    def test_multivariant_retarget_gcode_exclusion_plate_bed_and_sparse_mapping(self):
        from gui import slicer as gui_slicer
        from workspace import assembly, server as ws_server

        sys_dir = gui_slicer._bambu_system_profile_dir()
        if not sys_dir:
            self.skipTest("Bambu Studio system profiles not installed")

        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "x1c_multivar.3mf")
            _make_sample_3mf(src)
            src_fchain = gui_slicer._load_bambu_preset_chain(sys_dir, "filament", "Bambu PLA Basic @BBL X1C")
            tgt_fchain = gui_slicer._load_bambu_preset_chain(sys_dir, "filament", "Bambu PLA Basic @BBL H2D")
            if not src_fchain or not tgt_fchain:
                self.skipTest("Bambu PLA Basic presets for X1C/H2D not found")

            # Use source preset's exact multi-variant filament_max_volumetric_speed (unmodified!)
            src_mvs = src_fchain.get("filament_max_volumetric_speed")
            mvs_list = list(src_mvs) if isinstance(src_mvs, list) else [str(src_mvs)]
            k_var = max(2, len(mvs_list))
            while len(mvs_list) < k_var:
                mvs_list.append(mvs_list[-1])

            with zipfile.ZipFile(src, "r") as zin:
                entries = {info.filename: zin.read(info.filename) for info in zin.infolist()}
            # Project has Textured PEI Plate, but Plate 1 has a plate-scoped High Temp Plate override!
            ms_xml = entries["Metadata/model_settings.config"].decode("utf-8").replace(
                '<metadata key="plater_name" value="Main"/>',
                '<metadata key="plater_name" value="Main"/><metadata key="curr_bed_type" value="High Temp Plate"/>',
            )
            entries["Metadata/model_settings.config"] = ms_xml.encode("utf-8")
            cfg = json.loads(entries["Metadata/project_settings.config"].decode("utf-8"))
            cfg.update({
                "printer_model": "Bambu Lab X1 Carbon",
                "printer_settings_id": "Bambu Lab X1 Carbon 0.4 nozzle",
                "print_settings_id": "0.20mm Standard @BBL X1C",
                "nozzle_diameter": ["0.4"],
                "printable_area": ["0x0", "256x0", "256x256", "0x256"],
                "curr_bed_type": "Textured PEI Plate",
                "filament_settings_id": ["Bambu PLA Basic @BBL X1C"],
                "filament_colour": ["#FF0000"],
                "filament_type": ["PLA"],
                "filament_self_index": ["1"] * k_var,
                "filament_extruder_variant": ["Direct Drive Standard"] * k_var,
                "filament_max_volumetric_speed": mvs_list,
                "machine_start_gcode": "; SOURCE X1C START GCODE DO NOT CARRY",
                "machine_max_acceleration_x": ["20000", "20000"],
                "retraction_length": ["1.3"],
                "different_settings_to_system": [
                    "",
                    "",
                    "machine_start_gcode;machine_max_acceleration_x;retraction_length",
                ],
            })
            entries["Metadata/project_settings.config"] = json.dumps(cfg).encode("utf-8")
            with zipfile.ZipFile(src, "w") as zout:
                for fn, data in entries.items():
                    zout.writestr(fn, data)

            out_dir = os.path.join(td, "retarget_h2d")
            os.makedirs(out_dir, exist_ok=True)
            prep = gui_slicer.prepare_3mf_for_cli(
                src, 1, out_dir,
                expected_bed_type="High Temp Plate",
                printer_model="H2D",
            )
            with zipfile.ZipFile(prep["input_path"], "r") as zr:
                rcfg = json.loads(zr.read("Metadata/project_settings.config").decode("utf-8"))

            # C1-7: plate-scoped curr_bed_type must win over project curr_bed_type in BOTH temp 3MF and process preset!
            self.assertEqual(rcfg["curr_bed_type"], "High Temp Plate")
            by_type = {}
            for sp in (prep["load_settings"] or []):
                with open(sp, "r", encoding="utf-8") as sf:
                    sd = json.load(sf)
                by_type[sd.get("type")] = sd
            self.assertEqual(by_type["process"]["curr_bed_type"], "High Temp Plate")

            # C1-3: machine_start_gcode & machine_max_acceleration_x must NOT carry across models; portable retraction_length MUST carry!
            self.assertNotIn("SOURCE X1C START GCODE", str(by_type["machine"].get("machine_start_gcode") or ""))
            self.assertNotIn("SOURCE X1C START GCODE", str(rcfg.get("machine_start_gcode") or ""))
            self.assertEqual(by_type["machine"]["retraction_length"][0], "1.3")

            # C1-2: unmodified multi-variant PLA Basic must NOT falsely override target H2D filament_max_volumetric_speed!
            load_fils = prep["load_filaments"] or []
            self.assertEqual(len(load_fils), 1)
            with open(load_fils[0], "r", encoding="utf-8") as ff:
                fd = json.load(ff)
            self.assertEqual(
                fd.get("filament_max_volumetric_speed"),
                tgt_fchain.get("filament_max_volumetric_speed"),
                "unmodified multi-variant source filament must preserve target printer's volumetric speed",
            )

            # C1-8: sparse model_idx=1 mapping must extract slot 1 overrides (not slot 0!)
            old_env = {k: os.environ.get(k) for k in ("BAM_WORK_DIR", "BAM_STATE_DIR", "BAM_PRINTERS_CONFIG")}
            printers_cfg = os.path.join(td, "printers.json")
            with open(printers_cfg, "w", encoding="utf-8") as fh:
                json.dump({"printers": [{"id": "p1s-sparse", "name": "P1S", "model": "P1S", "bed_mm": [256, 256]}]}, fh)
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work_sp")
            os.environ["BAM_STATE_DIR"] = os.path.join(td, "state_sp")
            os.environ["BAM_PRINTERS_CONFIG"] = printers_cfg
            try:
                hub = ws_server.WorkspaceHub()
                proj_cfg = {
                    "filament_settings_id": ["Bambu PLA Basic @BBL X1C", "Bambu PLA Basic @BBL X1C"],
                    "nozzle_temperature": ["215", "238"],
                    "different_settings_to_system": ["", "nozzle_temperature", "nozzle_temperature", ""],
                }
                profs = hub._resolve_profile_paths_for_mapping(
                    [{"model_idx": 1, "slot": "A2", "expected_material": "PLA", "requires_reslice": True}],
                    "p1s-sparse",
                    project_cfg=proj_cfg,
                )
                self.assertEqual(len(profs), 1)
                with open(profs[0], "r", encoding="utf-8") as ff:
                    fdoc = json.load(ff)
                self.assertEqual(
                    fdoc["nozzle_temperature"][0], "238",
                    "sparse model_idx=1 mapping must use Filament 2's override (238), not Filament 1's (215)",
                )
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_variant_aware_diff_and_unresolved_slot_reset_preservation(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "multivar_reset.3mf")
            _make_sample_3mf(src)
            with zipfile.ZipFile(src, "r") as zin:
                entries = {info.filename: zin.read(info.filename) for info in zin.infolist()}
            cfg = json.loads(entries["Metadata/project_settings.config"].decode("utf-8"))
            cfg.update({
                "filament_settings_id": ["Bambu PLA Basic @BBL X1C", "My Custom Filament"],
                "filament_colour": ["#FF0000", "#00FF00"],
                "filament_type": ["PLA", "PETG"],
                "filament_self_index": ["1", "1", "2", "2"],
                "filament_max_volumetric_speed": ["21", "29", "14", "18"],
                "nozzle_temperature": ["235", "235", "255", "265"],
                "different_settings_to_system": ["", "nozzle_temperature", "nozzle_temperature", ""],
            })
            entries["Metadata/project_settings.config"] = json.dumps(cfg).encode("utf-8")
            with zipfile.ZipFile(src, "w") as zout:
                for fn, data in entries.items():
                    zout.writestr(fn, data)

            sess = plate_ops.PlateWorkingSession(src, work_root=os.path.join(td, "work"))
            # Slot 0 has resolved multi-variant preset defaults; Slot 1 is unresolved custom preset ({})
            fdefs = [
                {"filament_max_volumetric_speed": ["21", "29"], "nozzle_temperature": ["220", "220"]},
                {},
            ]

            # C1-2: Unmodified multi-variant filament_max_volumetric_speed ["21", "29"] must NOT be flagged modified!
            st0 = sess.get_effective_slicer_state(filament_defaults=fdefs)
            self.assertNotIn("filament_max_volumetric_speed", st0["project_modified"])
            self.assertIn("nozzle_temperature", st0["project_modified"])

            # C1-9: Resetting nozzle_temperature restores slot 0 to ["220", "220"] AND preserves slot 1's full
            # variant slice ["255", "265"] AND keeps slot 1's diff marker in different_settings_to_system[2]!
            sess.update_slicer_settings(
                {"nozzle_temperature": None},
                scope="project",
                filament_defaults=fdefs,
                defer_disk=False,
            )
            st1 = sess.get_effective_slicer_state(filament_defaults=fdefs)
            self.assertEqual(st1["project"]["nozzle_temperature"], ["220", "220", "255", "265"])
            diffs = st1["project"]["different_settings_to_system"]
            self.assertEqual(diffs[1], "", "resolved slot 0 diff marker should clear after reset")
            self.assertIn("nozzle_temperature", diffs[2], "unresolved slot 1 diff marker must be preserved")

            # C1-1 backend defense: writing unexpanded 2-slot list against 4-element variant array expands, never truncates!
            sess.update_slicer_settings(
                {"nozzle_temperature": ["225", "250"]},
                scope="project",
                filament_defaults=fdefs,
                defer_disk=False,
            )
            st2 = sess.get_effective_slicer_state(filament_defaults=fdefs)
            self.assertEqual(st2["project"]["nozzle_temperature"], ["225", "225", "250", "250"])

    def test_start_print_job_and_cross_file_move_retry_flush_on_concurrent_dirty(self):
        from unittest import mock
        from workspace import assembly, server as ws_server

        with tempfile.TemporaryDirectory(prefix="bam_c1_11_") as td:
            old_env = {k: os.environ.get(k) for k in ("BAM_WORK_DIR", "BAM_STATE_DIR", "BAM_PRINTERS_CONFIG")}
            printers_cfg = os.path.join(td, "printers.json")
            with open(printers_cfg, "w", encoding="utf-8") as fh:
                json.dump({"printers": [{"id": "p1s-c11", "name": "P1S", "model": "P1S", "bed_mm": [256, 256]}]}, fh)
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            os.environ["BAM_STATE_DIR"] = os.path.join(td, "state")
            os.environ["BAM_PRINTERS_CONFIG"] = printers_cfg
            try:
                hub = ws_server.WorkspaceHub()
                src_a = os.path.join(td, "a.3mf")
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
                    [{"name": "PartA", "vertices": verts, "triangles": tris, "color_hex": "#3DA5FF"}],
                    src_a, title="A",
                )
                hub.open_file(src_a, world="print")
                pl = hub.plates[0]
                with hub.lock:
                    sess, pl = hub._ensure_plate_session_locked(pl["id"])
                # Dirty session via deferred XML edit
                sess.set_bed_type("High Temp Plate", defer_disk=True)
                self.assertTrue(sess.is_dirty())
                flush_calls = []
                orig_flush = sess.flush_to_disk

                def _spy_flush(*args, **kwargs):
                    flush_calls.append(True)
                    return orig_flush(*args, **kwargs)

                with mock.patch.object(sess, "flush_to_disk", side_effect=_spy_flush):
                    with mock.patch.object(hub.orchestrator, "start_print", return_value={"ok": True}) as m_sp:
                        res = hub.start_print_job({"plate_id": pl["id"], "printer_id": "p1s-c11", "dry_run": True})
                        self.assertTrue(res["ok"])
                        self.assertGreaterEqual(len(flush_calls), 1)
                        self.assertFalse(sess.is_dirty())
                        self.assertEqual(m_sp.call_args[0][0]["bed_type"], "High Temp Plate")

                # Also test cross-file move_parts re-check catches session dirtied AFTER preflush (TOCTOU!)
                src_b = os.path.join(td, "b.3mf")
                assembly.write_assembly_3mf(
                    [{"name": "PartB", "vertices": verts, "triangles": tris, "color_hex": "#FF8833"}],
                    src_b, title="B",
                )
                hub.open_file(src_b, world="print", append_plate=True)
                pl_a, pl_b = hub.plates[0], hub.plates[1]
                part_id = (pl_a.get("_loaded_mesh") or hub.print_loaded_mesh)["parts"][0]["id"]
                flush_calls.clear()

                def _dirty_after_preflush(op_name, body_arg):
                    sess.set_bed_type("Engineering Plate", defer_disk=True)

                with mock.patch.object(hub, "_preflush_plate_edit_sessions", side_effect=_dirty_after_preflush):
                    with mock.patch.object(sess, "flush_to_disk", side_effect=_spy_flush):
                        hub.plate_edit("move_parts", {
                            "plate_id": pl_a["id"],
                            "target_plate_id": pl_b["id"],
                            "part_ids": [part_id],
                        })
                self.assertGreaterEqual(
                    len(flush_calls), 1,
                    "cross-file move_parts must re-check dirty source session under lock and flush outside lock before import",
                )
                self.assertFalse(sess.is_dirty())
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_retarget_strips_uncatalogued_source_gcode_and_classifies_filaments_pre_clamp(self):
        """R2-codex-2 & R2-codex-3: strip all source machine *_gcode keys independently of catalog,
        and classify filament user overrides against original pre-clamped source project_settings.config."""
        from unittest import mock
        from gui import slicer as gui_slicer

        with tempfile.TemporaryDirectory() as td:
            src_3mf = os.path.join(td, "x1e_source.3mf")
            _make_sample_3mf(src_3mf)
            sys_dir = gui_slicer._bambu_system_profile_dir()
            if not (sys_dir and os.path.isdir(sys_dir)):
                self.skipTest("BambuStudio system profile dir not installed")

            # Resolve real X1E/X1C ABS preset default so we have an unmodified thermal key above A1 mini's 80C bed cap
            src_fil_name, _ = gui_slicer.resolve_filament_preset_for_model("X1E", material="ABS", sys_dir=sys_dir)
            self.assertTrue(src_fil_name)
            src_fchain = gui_slicer._load_bambu_preset_chain(sys_dir, "filament", src_fil_name)
            tgt_fil_name, _ = gui_slicer.resolve_filament_preset_for_model("A1_MINI", material="ABS", sys_dir=sys_dir)
            self.assertTrue(tgt_fil_name)
            tgt_fchain = gui_slicer._load_bambu_preset_chain(sys_dir, "filament", tgt_fil_name)

            # Pick a bed plate temp key present in source preset with value > 80C (A1 mini max bed temp is 80C)
            src_bed_val = None
            bed_key = None
            for cand_k in ("textured_plate_temp", "hot_plate_temp", "eng_plate_temp"):
                v = src_fchain.get(cand_k)
                v0 = v[0] if isinstance(v, list) and v else v
                try:
                    if v0 is not None and float(v0) > 80.0:
                        bed_key = cand_k
                        src_bed_val = str(v0)
                        break
                except (TypeError, ValueError):
                    pass
            self.assertIsNotNone(bed_key, "Expected X1E ABS preset to have a plate temp > 80C")

            # Build source project_settings.config with:
            # - uncatalogued source printer G-code keys (must be stripped even if _all_bambu_machine_keys returns empty!)
            # - filament_start_gcode / filament_end_gcode (must NOT be stripped!)
            # - slot 0 unmodified at source preset default (src_bed_val > 80C); slot 1 user-overridden to 95C
            cfg = {
                "printer_model": "Bambu Lab X1E",
                "printer_settings_id": "Bambu Lab X1E 0.4 nozzle",
                "print_settings_id": "0.20mm Standard @BBL X1C",
                "nozzle_diameter": ["0.4"],
                "printable_area": ["0x0", "256x0", "256x256", "0x256"],
                "machine_start_gcode": "; X1E START",
                "machine_future_custom_gcode": "; FUTURE UNCATALOGUED X1E",
                "before_layer_change_gcode": "; X1E BEFORE LAYER",
                "template_custom_gcode": "; X1E TEMPLATE",
                "pause_print_gcode": "; X1E PAUSE",
                "change_filament_gcode": "; X1E CHANGE",
                "layer_change_gcode": "; X1E LAYER",
                "time_lapse_gcode": "; X1E TIMELAPSE",
                "filament_start_gcode": ["; USER FIL START 0", "; USER FIL START 1"],
                "filament_end_gcode": ["; USER FIL END 0", "; USER FIL END 1"],
                "filament_settings_id": [src_fil_name, src_fil_name],
                "filament_type": ["ABS", "ABS"],
                "filament_colour": ["#111111", "#222222"],
                bed_key: [src_bed_val, "95"],
                "different_settings_to_system": ["", "", "", ""],
            }
            plate_ops._atomic_rewrite_3mf(
                src_3mf, src_3mf, {"Metadata/project_settings.config": json.dumps(cfg).encode("utf-8")},
            )

            # 1. R2-codex-2: Even if _all_bambu_machine_keys is empty, ALL source printer *_gcode keys are stripped
            with mock.patch.object(gui_slicer, "_all_bambu_machine_keys", return_value=frozenset()):
                retargeted, _ = gui_slicer._apply_target_printer_for_cli(
                    src_3mf, 1, td,
                    printer_model="A1_MINI",
                    bed_mm=(180.0, 180.0),
                    exclude_mm=(0.0, 0.0, 0.0, 0.0),
                )
            with zipfile.ZipFile(retargeted, "r") as z:
                rcfg = json.loads(z.read("Metadata/project_settings.config").decode("utf-8"))
            for stripped_k in (
                "machine_future_custom_gcode",
                "before_layer_change_gcode",
                "template_custom_gcode",
                "pause_print_gcode",
            ):
                self.assertNotIn(stripped_k, rcfg, f"uncatalogued source G-code key {stripped_k} must be stripped")
            self.assertNotIn("; X1E START", str(rcfg.get("machine_start_gcode") or ""))
            self.assertEqual(rcfg.get("filament_start_gcode"), ["; USER FIL START 0", "; USER FIL START 1"])
            self.assertEqual(rcfg.get("filament_end_gcode"), ["; USER FIL END 0", "; USER FIL END 1"])

            # 2. R2-codex-3: Now verify _retarget_filaments_for_cli classifies against pre-clamped source_path!
            # Use a fake target preset default (e.g. "65") distinct from A1 mini's 80C clamp so a false override is unmistakable.
            fake_tgt_chain = dict(tgt_fchain)
            fake_tgt_chain[bed_key] = ["65"]
            orig_load_chain = gui_slicer._load_bambu_preset_chain

            def _patched_chain(sd, kind, name):
                ch = orig_load_chain(sd, kind, name)
                if kind == "filament" and name == tgt_fil_name:
                    ch = dict(ch)
                    ch[bed_key] = ["65"]
                return ch

            with mock.patch.object(gui_slicer, "_load_bambu_preset_chain", side_effect=_patched_chain):
                fil_paths = gui_slicer._retarget_filaments_for_cli(
                    retargeted, td, printer_model="A1_MINI", source_path=src_3mf,
                )
            self.assertEqual(len(fil_paths), 2)
            with open(fil_paths[0], "r", encoding="utf-8") as f0:
                d0 = json.load(f0)
            with open(fil_paths[1], "r", encoding="utf-8") as f1:
                d1 = json.load(f1)
            # Slot 0 was UNMODIFIED in source (matched src_fchain) -> must keep target preset default "65", NOT clamped "80"!
            self.assertEqual(d0.get(bed_key), ["65"], "unmodified source thermal key must not become a false override after clamping")
            # Slot 1 WAS genuinely user-overridden (95 vs src default) -> must be carried and clamped to A1 mini's 80C cap!
            self.assertEqual(d1.get(bed_key), ["80"], "genuine user thermal override must be preserved and clamped to target cap")

    def test_schema_numeric_types_bed_formula_bool_coercion_and_render_buffers_preserved(self):
        """Verify numeric keys are not misclassified as bool, bed_temperature_formula enum works,
        Python bools coerce to '1'/'0', and slicer setting edits keep in-RAM print mesh buffers alive."""
        from workspace import assembly, server as ws_server, slicer_settings_ops

        # 1. Numeric keys with 0/1 defaults must NOT be bool, and bed_temperature_formula must be enum with no °C/max
        schema = slicer_catalog.reconcile_schema("A1 mini", app_path="/nonexistent/studio.app")
        by_key = {f["key"]: f for f in schema["fields"]}
        for num_k in ("travel_speed_z", "small_perimeter_threshold", "top_solid_infill_flow_ratio", "slowdown_start_height"):
            self.assertIn(num_k, by_key)
            self.assertNotEqual(by_key[num_k]["type"], "bool", f"{num_k} must not be classified as bool")
        btf = by_key.get("bed_temperature_formula")
        self.assertIsNotNone(btf)
        self.assertEqual(btf["type"], "enum")
        self.assertNotIn("unit", btf)
        self.assertNotIn("max", btf)

        # 2. bed_temperature_formula accepted by validator & Python bools coerced to "1"/"0"
        slicer_settings_ops.validate_slicer_setting_write("bed_temperature_formula", "by_highest_temp", "project")
        with tempfile.TemporaryDirectory(prefix="bam_rev_buf_") as td:
            old_env = {k: os.environ.get(k) for k in ("BAM_WORK_DIR", "BAM_STATE_DIR", "BAM_PRINTERS_CONFIG")}
            printers_cfg = os.path.join(td, "printers.json")
            with open(printers_cfg, "w", encoding="utf-8") as fh:
                json.dump({"printers": [{"id": "a1m-t", "name": "A1 mini", "model": "A1_MINI", "bed_mm": [180, 180]}]}, fh)
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            os.environ["BAM_STATE_DIR"] = os.path.join(td, "state")
            os.environ["BAM_PRINTERS_CONFIG"] = printers_cfg
            try:
                hub = ws_server.WorkspaceHub()
                hub.select_printer("a1m-t")
                src = os.path.join(td, "cube.3mf")
                verts = [
                    (80, 80, 0), (100, 80, 0), (100, 100, 0), (80, 100, 0),
                    (80, 80, 10), (100, 80, 10), (100, 100, 10), (80, 100, 10),
                ]
                tris = [
                    (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
                    (0, 1, 5), (0, 5, 4), (2, 3, 7), (2, 7, 6),
                    (0, 4, 7), (0, 7, 3), (1, 2, 6), (1, 6, 5),
                ]
                assembly.write_assembly_3mf(
                    [{"name": "Cube", "vertices": verts, "triangles": tris, "color_hex": "#3DA5FF"}],
                    src, title="Cube",
                )
                hub.open_file(src, world="print")
                pl = hub.plates[0]
                mesh_before = hub._get_print_mesh_data(pl["id"])
                self.assertTrue(mesh_before and mesh_before.get("buffers"))

                # Resolve selected printer model properly (not "")
                with hub.lock:
                    self.assertEqual(hub._selected_printer_model_locked(), "A1_MINI")

                # Patch with Python bool + bed_temperature_formula and verify buffers stay intact!
                res = hub.update_slicer_settings({
                    "plate_id": pl["id"],
                    "scope": "project",
                    "settings": {"enable_support": True, "bed_temperature_formula": "by_highest_temp"},
                })
                self.assertTrue(res["ok"])
                mesh_after = hub._get_print_mesh_data(pl["id"])
                self.assertTrue(mesh_after and mesh_after.get("buffers"), "mesh buffers must survive slicer setting edit")
                self.assertFalse(mesh_after.get("_buffers_stale"))
                st = hub.get_slicer_state(plate_id=pl["id"])
                en_sup = st["project"].get("enable_support")
                self.assertIn(en_sup, ("1", ["1"]))
                self.assertEqual(st["project"].get("bed_temperature_formula"), "by_highest_temp")
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    @unittest.skipUnless(
        os.path.exists("/Applications/BambuStudio.app/Contents/MacOS/BambuStudio"),
        "requires local BambuStudio.app",
    )
    def test_live_cli_cross_printer_retarget_emits_user_overrides_in_gcode(self):
        """F1: Live BambuStudio CLI slicing a P1S cube retargeted to A1_MINI honors user overrides in G-code."""
        import re
        from gui import slicer as gui_slicer
        from workspace import assembly

        with tempfile.TemporaryDirectory(prefix="bam_f1_live_cli_") as td:
            src = os.path.join(td, "p1s_cube.3mf")
            # 20x20x10 mm manifold cube centered at (90, 90) so it fits both P1S (256x256) and A1 mini (180x180)
            verts = [
                (80, 80, 0), (100, 80, 0), (100, 100, 0), (80, 100, 0),
                (80, 80, 10), (100, 80, 10), (100, 100, 10), (80, 100, 10),
            ]
            tris = [
                (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
                (0, 1, 5), (0, 5, 4), (2, 3, 7), (2, 7, 6),
                (0, 4, 7), (0, 7, 3), (1, 2, 6), (1, 6, 5),
            ]
            assembly.write_assembly_3mf(
                [{"name": "Cube", "vertices": verts, "triangles": tris, "color_hex": "#3DA5FF"}],
                src, title="P1SCube",
            )
            with zipfile.ZipFile(src, "r") as zin:
                entries = {info.filename: zin.read(info.filename) for info in zin.infolist()}
            ms = entries["Metadata/model_settings.config"].decode("utf-8").replace(
                "</config>",
                '<plate><metadata key="plater_id" value="1"/><metadata key="plater_name" value="Plate 1"/>'
                '<model_instance><metadata key="object_id" value="1001"/><metadata key="instance_id" value="0"/>'
                '</model_instance></plate></config>',
            )
            cfg = {
                "printer_model": "Bambu Lab P1S",
                "printer_settings_id": "Bambu Lab P1S 0.4 nozzle",
                "print_settings_id": "0.20mm Standard @BBL X1C",
                "nozzle_diameter": ["0.4"],
                "printable_area": ["0x0", "256x0", "256x256", "0x256"],
                "curr_bed_type": "Textured PEI Plate",
                "layer_height": "0.2",
                "wall_loops": "2",
                "sparse_infill_density": "15%",
                "filament_settings_id": ["Bambu PLA Basic @BBL X1C"],
                "filament_colour": ["#3DA5FF"],
                "filament_type": ["PLA"],
                "nozzle_temperature": ["220"],
                "different_settings_to_system": ["", "", ""],
            }
            entries["Metadata/model_settings.config"] = ms.encode("utf-8")
            entries["Metadata/project_settings.config"] = json.dumps(cfg).encode("utf-8")
            with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as zout:
                for fn, data in entries.items():
                    zout.writestr(fn, data)

            sess = plate_ops.PlateWorkingSession(src, work_root=os.path.join(td, "work"))
            sess.update_slicer_settings(
                {
                    "wall_loops": "4",
                    "sparse_infill_density": "35%",
                    "nozzle_temperature": ["230"],
                },
                scope="project",
                preset_defaults={"wall_loops": "2", "sparse_infill_density": "15%"},
                filament_defaults=[{"nozzle_temperature": ["220"]}],
                defer_disk=True,
            )
            sess.flush_to_disk(wait=True)

            out_3mf = os.path.join(td, "p1s_cube_a1mini.gcode.3mf")
            res = gui_slicer.slice_file(
                sess.working_path,
                plate=1,
                out_path=out_3mf,
                printer_model="A1_MINI",
                bed_mm=(180.0, 180.0),
            )
            self.assertTrue(os.path.isfile(res["file"]))

            with zipfile.ZipFile(res["file"], "r") as z:
                self.assertIn("Metadata/plate_1.gcode", z.namelist())
                gcode = z.read("Metadata/plate_1.gcode").decode("utf-8", errors="replace")

            self.assertRegex(gcode, r"(?m)^;\s*printer_model\s*=\s*Bambu Lab A1 mini\b")
            self.assertRegex(gcode, r"(?m)^;\s*wall_loops\s*=\s*4\b")
            self.assertRegex(gcode, r"(?m)^;\s*sparse_infill_density\s*=\s*35%")
            self.assertRegex(gcode, r"(?m)^;\s*nozzle_temperature\s*=\s*230\b")
            self.assertRegex(gcode, r"(?m)^M10[49]\b[^\n]*\bS230\b")

    def test_hidden_bs_metadata_excluded_and_semantic_diff_and_include_order(self):
        """Internal BS metadata keys stay hidden; numeric/percent format diffs and include-over-inherits work."""
        from bambu_core import bambu_profiles
        from workspace import slicer_settings_ops

        # 1. Hidden internal keys must never surface in schema or reconciled output
        schema = slicer_catalog.reconcile_schema(printer_model="P1S")
        keys = {f["key"] for f in schema["fields"]}
        for forbidden in (
            "upward_compatible_machine", "bed_texture", "right_icon_offset_bed",
            "filament_map_mode", "filament_maps", "first_layer_print_sequence",
            "other_layers_print_sequence", "gcode_file", "GM003", "param_sets",
            "Bambu Lab H2C 0.6 nozzle",
        ):
            self.assertNotIn(forbidden, keys, f"hidden/internal key leaked into schema: {forbidden}")
        # Legitimate user-facing printer setting remains available
        self.assertIn("bed_temperature_formula", keys)
        self.assertIn("retraction_length", keys)

        # 2. Numeric & percent-equivalent values must NOT report false diffs
        self.assertTrue(slicer_settings_ops.norm_setting_values_equal("1", "1.0"))
        self.assertTrue(slicer_settings_ops.norm_setting_values_equal("0", "0.0"))
        self.assertTrue(slicer_settings_ops.norm_setting_values_equal("100%", "100"))
        self.assertTrue(slicer_settings_ops.norm_setting_values_equal("0%", "0.0"))
        self.assertFalse(slicer_settings_ops.norm_setting_values_equal("100%", "95"))
        self.assertTrue(slicer_settings_ops.filament_slot_values_equal(["70", "90"], ["70", "90.0"]))

        # 3. Internal plate XML metadata keys must be filtered out by extract_xml_settings
        import xml.etree.ElementTree as ET
        pl = ET.fromstring(
            '<plate>'
            '<metadata key="plater_id" value="1"/>'
            '<metadata key="filament_map_mode" value="Auto For Flush"/>'
            '<metadata key="first_layer_print_sequence" value="0"/>'
            '<metadata key="gcode_file" value="Metadata/plate_1.gcode"/>'
            '<metadata key="curr_bed_type" value="Supertack Plate"/>'
            '</plate>'
        )
        extracted = slicer_settings_ops.extract_xml_settings(pl)
        self.assertEqual(extracted, {"curr_bed_type": "Supertack Plate"})

        # 4. Preset inheritance: `include` template overrides `inherits` base parent (matches Bambu Studio)
        with tempfile.TemporaryDirectory() as td:
            mdir = os.path.join(td, "machine")
            os.makedirs(mdir)
            with open(os.path.join(mdir, "base.json"), "w", encoding="utf-8") as fh:
                json.dump({"type": "machine", "name": "base", "machine_start_gcode": "BASE_GCODE"}, fh)
            with open(os.path.join(mdir, "tpl.json"), "w", encoding="utf-8") as fh:
                json.dump({"name": "tpl", "machine_start_gcode": "P1S_TEMPLATE_GCODE"}, fh)
            with open(os.path.join(mdir, "p1s.json"), "w", encoding="utf-8") as fh:
                json.dump({"type": "machine", "name": "p1s", "inherits": "base", "include": ["tpl"]}, fh)
            resolved = bambu_profiles.resolve_bambu_preset_raw(td, "machine", "p1s")
            self.assertEqual(resolved.get("machine_start_gcode"), "P1S_TEMPLATE_GCODE")

        # 5. Help media resolver rejects traversal & serves dark illustration from mock studio bundle
        self.assertEqual(slicer_catalog.resolve_help_media_path("../etc/passwd"), (None, None))
        with tempfile.TemporaryDirectory() as td:
            img_dir = os.path.join(td, "MockBS.app", "Contents", "Resources", "tooltip", "images")
            os.makedirs(img_dir)
            dark_png = os.path.join(img_dir, "wall_loops_dark.png")
            with open(dark_png, "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\nFAKE")
            p, mime = slicer_catalog.resolve_help_media_path("wall_loops", app_path=os.path.join(td, "MockBS.app"))
            self.assertEqual(os.path.realpath(p), os.path.realpath(dark_png))
            self.assertEqual(mime, "image/png")

    def test_cpp_probed_reset_and_preset_switch_and_validation_caps(self):
        from workspace import slicer_settings_ops

        # 1. Reset (v is None) and apply_process_preset(keep_overrides=False) clear/restore C++-probed keys
        with tempfile.TemporaryDirectory(prefix="bam_cpp_reset_") as td:
            src = os.path.join(td, "cpp_probed.3mf")
            _make_sample_3mf(src)
            sess = plate_ops.PlateWorkingSession(src, work_root=os.path.join(td, "work"))
            pdefs = {"layer_height": "0.2", "wall_loops": "2", "sparse_infill_density": "15%"}
            sdefs = {"zaa_enabled": "0", "conformal_infill": "0"}

            # Enable C++-only keys (not in pdefs)
            sess.update_slicer_settings(
                {"zaa_enabled": "1", "conformal_infill": "1"},
                scope="project",
                preset_defaults=pdefs,
                schema_defaults=sdefs,
                defer_disk=False,
            )
            st1 = sess.get_effective_slicer_state(preset_defaults=pdefs, schema_defaults=sdefs)
            self.assertEqual(st1["project"]["zaa_enabled"], "1")
            self.assertEqual(st1["project"]["conformal_infill"], "1")
            self.assertIn("zaa_enabled", st1["project_modified"])
            self.assertIn("conformal_infill", st1["project_modified"])

            # Reset zaa_enabled WITH schema_defaults -> restores "0", clears diff
            sess.update_slicer_settings(
                {"zaa_enabled": None},
                scope="project",
                preset_defaults=pdefs,
                schema_defaults=sdefs,
                defer_disk=False,
            )
            st2 = sess.get_effective_slicer_state(preset_defaults=pdefs, schema_defaults=sdefs)
            self.assertEqual(st2["project"]["zaa_enabled"], "0")
            self.assertNotIn("zaa_enabled", st2["project_modified"])

            # Reset conformal_infill WITHOUT schema_defaults -> cleanly pops key from project_settings.config
            sess.update_slicer_settings(
                {"conformal_infill": None},
                scope="project",
                preset_defaults=pdefs,
                defer_disk=False,
            )
            st3 = sess.get_effective_slicer_state(preset_defaults=pdefs)
            self.assertNotIn("conformal_infill", st3["project"])
            self.assertNotIn("conformal_infill", st3["project_modified"])

            # Re-enable both, then apply_process_preset(..., keep_overrides=False) (used by Cancel!)
            sess.update_slicer_settings(
                {"zaa_enabled": "1", "conformal_infill": "1", "wall_loops": "5"},
                scope="project",
                preset_defaults=pdefs,
                schema_defaults=sdefs,
                defer_disk=False,
            )
            sess.apply_process_preset(
                "0.20mm Standard @BBL X1C",
                pdefs,
                keep_overrides=False,
                defer_disk=False,
                schema_defaults=sdefs,
            )
            st4 = sess.get_effective_slicer_state(preset_defaults=pdefs, schema_defaults=sdefs)
            self.assertEqual(st4["project"].get("zaa_enabled"), "0")
            self.assertEqual(st4["project"].get("conformal_infill"), "0")
            self.assertEqual(st4["project"].get("wall_loops"), "2")
            self.assertNotIn("zaa_enabled", st4["project_modified"])
            self.assertNotIn("conformal_infill", st4["project_modified"])

            # Also verify keep_overrides=False WITHOUT schema_defaults pops C++-probed keys from diff_sets[0]
            sess.update_slicer_settings(
                {"zaa_enabled": "1", "conformal_infill": "1"},
                scope="project",
                preset_defaults=pdefs,
                defer_disk=False,
            )
            sess.apply_process_preset(
                "0.20mm Standard @BBL X1C",
                pdefs,
                keep_overrides=False,
                defer_disk=False,
            )
            st5 = sess.get_effective_slicer_state(preset_defaults=pdefs)
            self.assertNotEqual(st5["project"].get("zaa_enabled"), "1")
            self.assertNotEqual(st5["project"].get("conformal_infill"), "1")

        # 2. validate_slicer_setting_write blocks _SKIP_EXTRA_KEYS & enforces active printer thermal caps
        for blocked_k in ("different_settings_to_system", "printer_settings_id", "print_settings_id", "printhost_apikey"):
            with self.assertRaises(ValueError, msg=f"expected ValueError for _SKIP_EXTRA_KEYS member {blocked_k!r}"):
                slicer_settings_ops.validate_slicer_setting_write(blocked_k, "tampered", "project")

        with self.assertRaises(ValueError):
            slicer_settings_ops.validate_slicer_setting_write("textured_plate_temp", "110", "project", printer_model="A1_MINI")
        slicer_settings_ops.validate_slicer_setting_write("textured_plate_temp", "80", "project", printer_model="A1_MINI")
        with self.assertRaises(ValueError):
            slicer_settings_ops.validate_slicer_setting_write("chamber_temperature", "60", "project", printer_model="P1S")
        slicer_settings_ops.validate_slicer_setting_write("chamber_temperature", "60", "project", printer_model="X1E")

    def test_custom_fork_only_process_preset_applies_via_hub(self):
        from bambu_core import slicer_engines
        from workspace import assembly, server as ws_server

        with tempfile.TemporaryDirectory(prefix="bam_fork_preset_") as td:
            old_env = {
                k: os.environ.get(k)
                for k in (
                    "BAM_WORK_DIR", "BAM_STATE_DIR", "BAM_PRINTERS_CONFIG",
                    "BAMBUILD_SLICERS_FILE", "BAMBUILD_DISABLE_APP_AUTODISCOVERY", "BAMBUILD_ALLOWED_SLICER_ROOTS",
                )
            }
            printers_cfg = os.path.join(td, "printers.json")
            with open(printers_cfg, "w", encoding="utf-8") as fh:
                json.dump({"printers": [{"id": "p1s-fork", "name": "P1S", "model": "P1S", "bed_mm": [256, 256]}]}, fh)
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            os.environ["BAM_STATE_DIR"] = os.path.join(td, "state")
            os.environ["BAM_PRINTERS_CONFIG"] = printers_cfg
            os.environ["BAMBUILD_SLICERS_FILE"] = os.path.join(td, "slicers.json")
            os.environ["BAMBUILD_DISABLE_APP_AUTODISCOVERY"] = "1"
            os.environ["BAMBUILD_ALLOWED_SLICER_ROOTS"] = td
            try:
                app = os.path.join(td, "OrcaForkPreset.app")
                mac = os.path.join(app, "Contents", "MacOS")
                pdir = os.path.join(app, "Contents", "Resources", "profiles", "BBL", "process")
                os.makedirs(mac, exist_ok=True)
                os.makedirs(pdir, exist_ok=True)
                bin_p = os.path.join(mac, "OrcaSlicer")
                with open(bin_p, "w", encoding="utf-8") as fh:
                    fh.write("#!/bin/sh\nexit 0\n")
                os.chmod(bin_p, 0o755)
                with open(os.path.join(app, "Contents", "Info.plist"), "wb") as fh:
                    plistlib.dump({
                        "CFBundleName": "OrcaForkPreset",
                        "CFBundleExecutable": "OrcaSlicer",
                        "CFBundleShortVersionString": "2.4.9-fork",
                        "CFBundleIdentifier": "com.orcaslicer.ForkPreset",
                    }, fh)
                with open(os.path.join(pdir, "0.12mm ForkUltra @BBL X1C.json"), "w", encoding="utf-8") as fh:
                    json.dump({
                        "type": "process",
                        "name": "0.12mm ForkUltra @BBL X1C",
                        "instantiation": "true",
                        "layer_height": "0.12",
                        "wall_loops": "4",
                        "fork_only_magic_ratio": "0.75",
                    }, fh)

                slicer_engines.upsert_slicer_engine({
                    "id": "orca-fork-preset",
                    "name": "Orca Fork Preset",
                    "app_path": app,
                })

                hub = ws_server.WorkspaceHub()
                src = os.path.join(td, "cube.3mf")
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
                    [{"name": "Cube", "vertices": verts, "triangles": tris, "color_hex": "#3DA5FF"}],
                    src, title="ForkPreset",
                )
                hub.open_file(src, world="print")
                pl = hub.plates[0]
                hub.set_slicer_engine("orca-fork-preset")

                res = hub.apply_slicer_preset({
                    "plate_id": pl["id"],
                    "preset_id": "0.12mm ForkUltra @BBL X1C",
                    "keep_overrides": False,
                })
                self.assertTrue(res["ok"])
                st = hub.get_slicer_state(plate_id=pl["id"])
                self.assertEqual(st["preset_id"], "0.12mm ForkUltra @BBL X1C")
                self.assertEqual(st["project"]["layer_height"], "0.12")
                self.assertEqual(st["project"]["wall_loops"], "4")
                self.assertEqual(st["project"]["fork_only_magic_ratio"], "0.75")
                for sess in hub.plate_sessions.values():
                    sess.flush_to_disk(wait=True)
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_probe_coalescing_and_transient_failure_recovery(self):
        import threading
        import time
        from unittest import mock
        from gui import slicer as gui_slicer

        with tempfile.TemporaryDirectory(prefix="bam_probe_coal_") as td:
            old_state = os.environ.get("BAM_STATE_DIR")
            old_roots = os.environ.get("BAMBUILD_ALLOWED_SLICER_ROOTS")
            os.environ["BAM_STATE_DIR"] = os.path.join(td, "state")
            os.environ["BAMBUILD_ALLOWED_SLICER_ROOTS"] = td
            try:
                app = os.path.join(td, "FakeProbe.app")
                mac = os.path.join(app, "Contents", "MacOS")
                os.makedirs(mac, exist_ok=True)
                bin_p = os.path.join(mac, "OrcaSlicer")
                # Must be >= 4096 bytes to pass the real-binary size threshold
                with open(bin_p, "wb") as fh:
                    fh.write(b"#!/bin/sh\n# " + b"A" * 5000 + b"\nexit 0\n")
                os.chmod(bin_p, 0o755)
                eng = {"id": "fake-probe", "binary": bin_p, "builtin": False}

                # 1. Concurrent cold probes coalesce to at most ONE subprocess
                calls = []
                barrier = threading.Event()

                def _fake_slice_ok(stl, plate=1, out_path=None, **kw):
                    calls.append(1)
                    time.sleep(0.08)
                    with zipfile.ZipFile(out_path, "w") as zf:
                        zf.writestr(
                            "Metadata/plate_1.gcode",
                            "; CONFIG_BLOCK_START\n; zaa_enabled = 0\n; wall_loops = 2\n; CONFIG_BLOCK_END\n",
                        )
                    return {"file": out_path}

                results = []
                with mock.patch.object(gui_slicer, "slice_file", side_effect=_fake_slice_ok):
                    def _worker():
                        barrier.wait()
                        results.append(slicer_catalog._probe_engine_config_keys(eng))

                    threads = [threading.Thread(target=_worker) for _ in range(4)]
                    for t in threads:
                        t.start()
                    barrier.set()
                    for t in threads:
                        t.join(timeout=5.0)

                self.assertEqual(len(calls), 1, "concurrent cold probes must spawn at most 1 subprocess")
                self.assertEqual(len(results), 4)
                for r in results:
                    self.assertEqual(r.get("zaa_enabled"), "0")

                # 2. Transient probe failure must NOT permanently poison _ENGINE_PROBE_CACHE
                bin_p2 = os.path.join(mac, "OrcaSlicerTransient")
                with open(bin_p2, "wb") as fh:
                    fh.write(b"#!/bin/sh\n# " + b"B" * 5000 + b"\nexit 0\n")
                os.chmod(bin_p2, 0o755)
                eng2 = {"id": "fake-probe-transient", "binary": bin_p2, "builtin": False}

                attempt = {"n": 0}

                def _flaky_slice(stl, plate=1, out_path=None, **kw):
                    attempt["n"] += 1
                    if attempt["n"] == 1:
                        raise RuntimeError("transient slicer busy")
                    with zipfile.ZipFile(out_path, "w") as zf:
                        zf.writestr(
                            "Metadata/plate_1.gcode",
                            "; CONFIG_BLOCK_START\n; conformal_infill = 0\n; CONFIG_BLOCK_END\n",
                        )
                    return {"file": out_path}

                orig_ttl = slicer_catalog._ENGINE_PROBE_FAIL_TTL_S
                try:
                    slicer_catalog._ENGINE_PROBE_FAIL_TTL_S = 0.05
                    with mock.patch.object(gui_slicer, "slice_file", side_effect=_flaky_slice):
                        r1 = slicer_catalog._probe_engine_config_keys(eng2)
                        self.assertEqual(r1, {})
                        # Within TTL -> does not hammer immediately
                        r2 = slicer_catalog._probe_engine_config_keys(eng2)
                        self.assertEqual(r2, {})
                        self.assertEqual(attempt["n"], 1)
                        # After TTL -> retries and succeeds cleanly!
                        time.sleep(0.08)
                        r3 = slicer_catalog._probe_engine_config_keys(eng2)
                        self.assertEqual(r3.get("conformal_infill"), "0")
                        self.assertEqual(attempt["n"], 2)
                finally:
                    slicer_catalog._ENGINE_PROBE_FAIL_TTL_S = orig_ttl
            finally:
                if old_state is None:
                    os.environ.pop("BAM_STATE_DIR", None)
                else:
                    os.environ["BAM_STATE_DIR"] = old_state
                if old_roots is None:
                    os.environ.pop("BAMBUILD_ALLOWED_SLICER_ROOTS", None)
                else:
                    os.environ["BAMBUILD_ALLOWED_SLICER_ROOTS"] = old_roots

    def test_r1_probed_defaults_exclude_project_state_and_reset_preserves_unresolved_filament_machine(self):
        from unittest import mock
        from workspace import plate_ops

        # 1. get_engine_probed_process_defaults must exclude project-state keys
        fake_probed = {
            "curr_bed_type": "Textured PEI Plate",
            "flush_volumes_matrix": "0,280,280,0",
            "flush_multiplier": "1",
            "print_sequence": "by layer",
            "timelapse_type": "0",
            "zaa_enabled": "0",
            "conformal_infill": "0",
        }
        with mock.patch.object(slicer_catalog, "_probe_engine_config_keys", return_value=fake_probed):
            filtered = slicer_catalog.get_engine_probed_process_defaults("bambu_studio")
        for excluded in ("curr_bed_type", "flush_volumes_matrix", "flush_multiplier", "print_sequence", "timelapse_type"):
            self.assertNotIn(excluded, filtered)
        self.assertEqual(filtered.get("zaa_enabled"), "0")
        self.assertEqual(filtered.get("conformal_infill"), "0")

        # 2. apply_process_preset(keep_overrides=False) must NOT clobber curr_bed_type or flush_volumes_matrix
        #    even if a caller passes raw probed values in schema_defaults, and reset must preserve unresolved filament/machine keys
        with tempfile.TemporaryDirectory(prefix="bam_r1_cfg_") as td:
            src_3mf = os.path.join(td, "r1.3mf")
            init_cfg = {
                "print_settings_id": "0.20mm Standard @BBL X1C",
                "printer_settings_id": "Unknown Custom Printer",
                "filament_settings_id": ["Unknown Custom Filament"],
                "curr_bed_type": "High Temp Plate",
                "flush_volumes_matrix": ["0", "140", "140", "0"],
                "wall_loops": "4",
                "zaa_enabled": "1",
                "additional_cooling_fan_speed": ["80"],
                "filament_flow_ratio": ["0.95"],
                "layer_change_gcode": "; custom layer gcode",
                "different_settings_to_system": [
                    "wall_loops;zaa_enabled",
                    "additional_cooling_fan_speed;filament_flow_ratio",
                    "layer_change_gcode",
                ],
            }
            with zipfile.ZipFile(src_3mf, "w") as zf:
                zf.writestr("Metadata/project_settings.config", json.dumps(init_cfg))
                zf.writestr("Metadata/model_settings.config", "<config><plate><metadata key='plater_id' value='1'/></plate></config>")
                zf.writestr("3D/3dmodel.model", "<model><resources/></model>")

            sess = plate_ops.PlateWorkingSession(src_3mf, work_root=os.path.join(td, "work"))
            sess.apply_process_preset(
                "0.20mm Standard @BBL X1C",
                {"wall_loops": "2"},
                keep_overrides=False,
                defer_disk=True,
                schema_defaults=fake_probed,
            )
            _, _, _, _, cfg1 = sess._read_xml_state()
            self.assertEqual(cfg1["curr_bed_type"], "High Temp Plate")
            self.assertEqual(cfg1["flush_volumes_matrix"], ["0", "140", "140", "0"])
            self.assertEqual(cfg1["zaa_enabled"], "0")
            self.assertEqual(cfg1["wall_loops"], "2")

            # Resetting unresolved filament/machine keys must NOT delete them and MUST preserve diff markers!
            sess.update_slicer_settings(
                {
                    "additional_cooling_fan_speed": None,
                    "filament_flow_ratio": None,
                    "layer_change_gcode": None,
                },
                preset_defaults={"wall_loops": "2"},
                filament_defaults=[],
                machine_defaults={},
                schema_defaults={},
                defer_disk=True,
            )
            _, _, _, _, cfg2 = sess._read_xml_state()
            self.assertEqual(cfg2.get("additional_cooling_fan_speed"), ["80"])
            self.assertEqual(cfg2.get("filament_flow_ratio"), ["0.95"])
            self.assertEqual(cfg2.get("layer_change_gcode"), "; custom layer gcode")
            diffs = cfg2.get("different_settings_to_system") or []
            self.assertIn("additional_cooling_fan_speed", diffs[1])
            self.assertIn("filament_flow_ratio", diffs[1])
            self.assertIn("layer_change_gcode", diffs[-1])


if __name__ == "__main__":
    unittest.main()
