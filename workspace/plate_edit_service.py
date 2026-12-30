"""Plate editing, fast in-memory XML mesh/pose transforms, pin syncing, and CLI arrange.

Extracted from `workspace/server.py` as module-level functions operating on a
`WorkspaceHub` instance (`hub`) without importing `workspace.server`.
"""
import copy
import math
import os
import shutil
import uuid

from gui import slicer as gui_slicer
from workspace import assembly, layout


def known_parts_from_mesh(mesh):
    """Group cached assembly mesh subparts by rigid object_id for fast transform_parts (<1ms)."""
    if not mesh or not mesh.get("parts"):
        return None
    grouped = {}
    order = []
    for p in mesh["parts"]:
        oid = str(p.get("object_id") or "")
        key = ("oid", oid) if oid else ("id", p["id"])
        if key not in grouped:
            rec = dict(p)
            rec["part_ids"] = [p["id"]]
            rec["extruders"] = [p.get("extruder") if p.get("extruder") is not None else 1]
            col0 = str(p.get("color_hex") or "#60708A")
            rec["colors"] = list(p.get("paint_colors") or [col0])
            if isinstance(p.get("paint_ext_max_z"), dict):
                rec["paint_ext_max_z"] = dict(p["paint_ext_max_z"])
            grouped[key] = rec
            order.append(key)
        else:
            rec = grouped[key]
            rec["part_ids"].append(p["id"])
            ext_i = p.get("extruder") if p.get("extruder") is not None else 1
            if ext_i not in rec["extruders"]:
                rec["extruders"].append(ext_i)
            for col_i in (p.get("paint_colors") or [str(p.get("color_hex") or "#60708A")]):
                if col_i not in rec["colors"]:
                    rec["colors"].append(col_i)
            if isinstance(p.get("paint_ext_max_z"), dict):
                merged_ez = dict(rec.get("paint_ext_max_z") or {})
                for ek, ev in p["paint_ext_max_z"].items():
                    if ev is not None and float(ev) > float(merged_ez.get(ek, 0.0)):
                        merged_ez[ek] = float(ev)
                rec["paint_ext_max_z"] = merged_ez
            pb, rb = p.get("bbox"), rec.get("bbox")
            if pb and rb and len(pb) == 6 and len(rb) == 6:
                ub = [
                    min(rb[0], pb[0]), min(rb[1], pb[1]), min(rb[2], pb[2]),
                    max(rb[3], pb[3]), max(rb[4], pb[4]), max(rb[5], pb[5]),
                ]
                rec["bbox"] = ub
                rec["center"] = [
                    round((ub[0] + ub[3]) * 0.5, 3),
                    round((ub[1] + ub[4]) * 0.5, 3),
                    round((ub[2] + ub[5]) * 0.5, 3),
                ]
    return [grouped[k] for k in order]


def ensure_mesh_poses(mesh, bed_mm=None):
    """Ensure every part in `mesh['parts']` carries an authoritative object `pose` ({cx, cy, rot_z_deg, scale, scale_x, scale_y, scale_z})."""
    if not mesh or not mesh.get("parts"):
        return mesh
    parts = mesh["parts"]
    if all(
        isinstance(p.get("pose"), dict)
        and isinstance(p.get("buf_pose"), dict)
        and "scale" in p["pose"]
        and "scale_x" in p["pose"]
        and "scale_y" in p["pose"]
        and "scale_z" in p["pose"]
        for p in parts
    ):
        return mesh
    grouped_bb = {}
    for p in parts:
        oid = str(p.get("object_id") or "")
        key = ("oid", oid) if oid else ("id", p["id"])
        bb = p.get("bbox")
        if not (bb and len(bb) == 6):
            continue
        cur = grouped_bb.get(key)
        if cur is None:
            grouped_bb[key] = list(bb)
        else:
            grouped_bb[key] = [
                min(cur[0], bb[0]), min(cur[1], bb[1]), min(cur[2], bb[2]),
                max(cur[3], bb[3]), max(cur[4], bb[4]), max(cur[5], bb[5]),
            ]
    cx_bed, cy_bed = layout.bed_center_xy(bed_mm or mesh.get("bed_mm") or layout.DEFAULT_BED_MM)
    for p in parts:
        if isinstance(p.get("pose"), dict):
            sc = float(p["pose"].setdefault("scale", 1.0))
            p["pose"].setdefault("scale_x", sc)
            p["pose"].setdefault("scale_y", sc)
            p["pose"].setdefault("scale_z", sc)
            if not isinstance(p.get("buf_pose"), dict):
                p["buf_pose"] = dict(p["pose"])
            continue
        oid = str(p.get("object_id") or "")
        key = ("oid", oid) if oid else ("id", p["id"])
        ub = grouped_bb.get(key)
        if ub and len(ub) == 6:
            ucx = round((ub[0] + ub[3]) * 0.5, 3)
            ucy = round((ub[1] + ub[4]) * 0.5, 3)
        elif p.get("center") and len(p["center"]) >= 2:
            ucx = round(float(p["center"][0]), 3)
            ucy = round(float(p["center"][1]), 3)
        else:
            ucx, ucy = cx_bed, cy_bed
        p["pose"] = {
            "cx": ucx, "cy": ucy, "rot_z_deg": 0.0,
            "scale": 1.0, "scale_x": 1.0, "scale_y": 1.0, "scale_z": 1.0,
        }
        p["buf_pose"] = dict(p["pose"])
    return mesh


def clone_mesh_meta_snapshot(mesh):
    """Return a lightweight (~5 KB) deep copy of mesh metadata (no binary vertex buffers)."""
    if not mesh:
        return None
    ensure_mesh_poses(mesh)
    out = {k: copy.deepcopy(v) for k, v in mesh.items() if k != "buffers"}
    out["buffers"] = {}
    out["_buffers_stale"] = True
    return out


def apply_visibility_in_memory(mesh, changed_oids, hidden):
    """Toggle `hidden` on cached mesh metadata in <0.5 ms without touching binary buffers."""
    if not mesh:
        return None
    out = clone_mesh_meta_snapshot(mesh)
    oid_set = {str(o) for o in (changed_oids or ())}
    for p in (out.get("parts") or ()):
        oid = str(p.get("object_id") or "")
        if oid in oid_set or p.get("id") in oid_set:
            p["hidden"] = bool(hidden)
    return out


def apply_bed_type_in_memory(mesh, bed_type):
    if not mesh:
        return None
    out = clone_mesh_meta_snapshot(mesh)
    out["bed_type"] = bed_type
    return out


def apply_prime_tower_in_memory(mesh, enabled):
    if not mesh:
        return None
    out = clone_mesh_meta_snapshot(mesh)
    pt_cfg = dict(out.get("prime_tower_cfg") or {})
    pt_cfg["enable_prime_tower"] = "1" if bool(enabled) else "0"
    out["prime_tower_cfg"] = pt_cfg
    return out


def transform_loaded_mesh_in_memory(mesh, moved_objects, bed_mm=layout.DEFAULT_BED_MM):
    """Apply rigid XY move/rotation to cached mesh metadata (bbox/center/hull_2d/pose) in <1ms; mark buffers stale."""
    if not mesh or not moved_objects:
        return None
    if any(m.get("is_3d_rot") for m in moved_objects):
        return None
    ensure_mesh_poses(mesh)
    mv_by_oid = {str(m.get("object_id") or ""): m for m in moved_objects if m.get("object_id")}
    if not mv_by_oid:
        return None
    out = {k: v for k, v in mesh.items() if k not in ("parts", "buffers")}
    # Preserve cached binary vertex buffers (baked at each part's immutable `buf_pose`) so page reloads
    # after drags/rotations/scales NEVER trigger a 30-60s 289MB XML re-parse in assembly.load()!
    cached_bufs = mesh.get("buffers") or {}
    out["buffers"] = cached_bufs
    out["_buffers_stale"] = bool(mesh.get("_buffers_stale") or not cached_bufs)
    new_parts = []
    all_bb = None
    for p in (mesh.get("parts") or ()):
        np = copy.deepcopy(p)
        oid = str(p.get("object_id") or "")
        mv = mv_by_oid.get(oid)
        if mv:
            rot_deg = float(mv.get("rot_z_deg") or 0.0)
            sc = float(mv.get("scale") or 1.0)
            sx = float(mv["scale_x"]) if mv.get("scale_x") is not None else sc
            sy = float(mv["scale_y"]) if mv.get("scale_y") is not None else sc
            sz = float(mv["scale_z"]) if mv.get("scale_z") is not None else sc
            rad = math.radians(rot_deg)
            c, s = math.cos(rad), math.sin(rad)
            ocx, ocy = float(mv["old_cx"]), float(mv["old_cy"])
            ncx, ncy = float(mv["new_cx"]), float(mv["new_cy"])
            old_pose = np.get("pose") if isinstance(np.get("pose"), dict) else {}
            old_rot = float(old_pose.get("rot_z_deg") or 0.0)
            old_scale = float(old_pose.get("scale") or 1.0)
            old_sx = float(old_pose.get("scale_x") or old_scale)
            old_sy = float(old_pose.get("scale_y") or old_scale)
            old_sz = float(old_pose.get("scale_z") or old_scale)
            # World-axis non-uniform XY scale on an object rotated 90°/270° commutes with R(90°/270°) by swapping local X/Y;
            # oblique non-90° rotation + non-uniform XY scale introduces shear and falls back to exact structural reload.
            rot_mod = old_rot % 90.0
            if abs(sx - sy) > 1e-6 and rot_mod > 0.1 and rot_mod < 89.9:
                return None
            swap_xy = abs(((old_rot % 180.0) - 90.0)) < 0.1
            new_sx = old_sx * (sy if swap_xy else sx)
            new_sy = old_sy * (sx if swap_xy else sy)
            new_sz = old_sz * sz
            np["pose"] = {
                "cx": round(ncx, 3),
                "cy": round(ncy, 3),
                "rot_z_deg": round((old_rot + rot_deg) % 360.0, 3),
                "scale": round(old_scale * sc, 5),
                "scale_x": round(new_sx, 5),
                "scale_y": round(new_sy, 5),
                "scale_z": round(new_sz, 5),
            }
            hull = np.get("hull_2d")
            if hull and len(hull) >= 3:
                nh = []
                for pt in hull:
                    dx, dy = (float(pt[0]) - ocx) * sx, (float(pt[1]) - ocy) * sy
                    nh.append([round(dx * c - dy * s + ncx, 2), round(dx * s + dy * c + ncy, 2)])
                np["hull_2d"] = nh
                xs = [pt[0] for pt in nh]
                ys = [pt[1] for pt in nh]
                z0 = round(float(np["bbox"][2]) * sz, 3) if np.get("bbox") else 0.0
                z1 = round(float(np["bbox"][5]) * sz, 3) if np.get("bbox") else 0.0
                np["bbox"] = [round(min(xs), 3), round(min(ys), 3), z0, round(max(xs), 3), round(max(ys), 3), z1]
            elif np.get("bbox") and len(np["bbox"]) == 6:
                b = np["bbox"]
                corners = [(b[0], b[1]), (b[3], b[1]), (b[3], b[4]), (b[0], b[4])]
                xs, ys = [], []
                for px, py in corners:
                    dx, dy = (px - ocx) * sx, (py - ocy) * sy
                    xs.append(dx * c - dy * s + ncx)
                    ys.append(dx * s + dy * c + ncy)
                np["bbox"] = [
                    round(min(xs), 3), round(min(ys), 3), round(float(b[2]) * sz, 3),
                    round(max(xs), 3), round(max(ys), 3), round(float(b[5]) * sz, 3),
                ]
            if np.get("bbox") and len(np["bbox"]) == 6:
                b = np["bbox"]
                np["center"] = [
                    round((b[0] + b[3]) * 0.5, 3),
                    round((b[1] + b[4]) * 0.5, 3),
                    round((b[2] + b[5]) * 0.5, 3),
                ]
            if 0.0 <= ncx <= bed_mm[0] and 0.0 <= ncy <= bed_mm[1]:
                np["parked"] = False
        bb = np.get("bbox")
        if bb and len(bb) == 6:
            if all_bb is None:
                all_bb = list(bb)
            else:
                all_bb = [
                    min(all_bb[0], bb[0]), min(all_bb[1], bb[1]), min(all_bb[2], bb[2]),
                    max(all_bb[3], bb[3]), max(all_bb[4], bb[4]), max(all_bb[5], bb[5]),
                ]
        new_parts.append(np)
    out["parts"] = new_parts
    if all_bb is not None:
        out["bbox"] = [round(v, 3) for v in all_bb]
    return out


def apply_fast_xml_plate_state_locked(hub, pl, new_mesh, sess, invalidate_all_plates=False):
    """Update in-memory plate state for XML-only edits & undo/redo in <1 ms (no ZIP read or assembly.load)."""
    wp = sess.working_path
    targets = [x for x in hub.plates if x["file"] == wp] if invalidate_all_plates else [pl]
    for x in targets:
        x["has_gcode"] = False
        x["_cached_gcode_path"] = None
        x["_cached_cli_res"] = None
        x["_parsed_slice"] = None
        x["_lint_report"] = None
        x["_layer_cache"] = {}
        x["_slice_3d_cache"] = None
        x["_generated_thumb"] = None
        hub.slice_summaries.pop((wp, x["plate_num"]), None)
        hub.slice_summaries.pop((x["file"], x["plate_num"]), None)
    if new_mesh is not None:
        ensure_mesh_poses(new_mesh)
        # Re-attach existing in-RAM binary vertex buffers onto undo/redo metadata snapshots when every
        # part's immutable `buf_pose` matches — avoids triggering an expensive XML re-parse on reload!
        if new_mesh.get("_buffers_stale") or not new_mesh.get("buffers"):
            prev_loaded = pl.get("_loaded_mesh") or (
                hub.print_loaded_mesh if hub.state.get("active_plate_id") == pl["id"] else None
            )
            prev_bufs = (prev_loaded or {}).get("buffers") if (prev_loaded and not prev_loaded.get("_buffers_stale")) else None
            if prev_bufs:
                prev_bp = {p["id"]: p.get("buf_pose") for p in (prev_loaded.get("parts") or ())}
                new_parts = new_mesh.get("parts") or ()
                if new_parts and all(
                    p["id"] in prev_bufs and p.get("buf_pose") == prev_bp.get(p["id"])
                    for p in new_parts
                ):
                    new_mesh["buffers"] = prev_bufs
                    new_mesh["_buffers_stale"] = False
        pl["_loaded_mesh"] = new_mesh
    active_target = next((x for x in targets if x["id"] == hub.state.get("active_plate_id")), None)
    for x in targets:
        hub.restore_cached_slice_for_plate_locked(x)
    if active_target is not None:
        if new_mesh is not None and active_target["id"] == pl["id"]:
            hub.print_loaded_mesh = new_mesh
        restored_parsed = active_target.get("_parsed_slice")
        hub.parsed_slice = restored_parsed
        hub.lint_report = active_target.get("_lint_report")
        hub.layer_cache = active_target["_layer_cache"]
        hub.slice_3d_cache = active_target.get("_slice_3d_cache")
        hub.state["print_file"] = active_target["file"]
        hub.state["plate"] = active_target["plate_num"]
        hub.state["has_slice"] = restored_parsed is not None
        hub.state["slice_version"] = int(active_target.get("slice_version") or 0)
        if restored_parsed is not None:
            lnums = (restored_parsed.get("layer_nums") or []) if isinstance(restored_parsed, dict) else []
            hub.state["layer"] = lnums[-1] if lnums else 1
            hub.state["seg_in_layer"] = None
            if isinstance(restored_parsed, dict) and restored_parsed.get("bbox"):
                hub.state["viewport_2d"] = {"bbox": [round(v, 2) for v in restored_parsed["bbox"]]}
        else:
            hub.state["layer"] = None
            hub.state["seg_in_layer"] = None
            hub.state["gcode_open"] = False
            hub.state["plate_view"] = "3d_model"
        hub.state["has_assembly"] = bool(active_target.get("has_mesh", True)) or (hub.print_loaded_mesh is not None)
    hub.sync_active_world_fields()
    hub.bump_state_rev_locked()
    return hub.snapshot_state()


def sync_plates_after_edit_locked(hub, sess, preferred_plate_num=None, preloaded_meshes=None, inspected=None):
    """Refresh hub.plates entries from sess.working_path and reload active plate mesh."""
    wp = sess.working_path
    if inspected is None:
        inspected = assembly.inspect_3mf_plates(wp)
    old_for_file = {x["plate_num"]: x for x in hub.plates if x["file"] == wp}
    insert_idx = next((i for i, x in enumerate(hub.plates) if x["file"] == wp), None)
    other_plates = [x for x in hub.plates if x["file"] != wp]
    used_ids = {x["id"] for x in other_plates}
    pre_map = preloaded_meshes or {}
    new_for_file = []
    src_file = hub.plate_source_map.get(wp, wp)
    proj_id = hub.project_id_for_source(src_file)
    for ps in inspected:
        pn = ps["plate_num"]
        prev = old_for_file.get(pn)
        if prev:
            pid = prev["id"]
            view_st = prev.get("view_state")
        else:
            pid = hub.make_plate_id(wp, pn, existing_ids=used_ids)
            view_st = None
        used_ids.add(pid)
        rec = {
            "id": pid,
            "project_id": (prev.get("project_id") if prev else None) or proj_id,
            "source_file": (prev.get("source_file") if prev else None) or src_file,
            "file": wp,
            "plate_num": pn,
            "name": ps["name"],
            "has_gcode": bool(ps["has_gcode"]),
            "has_mesh": True,
            "thumb_file": ps.get("thumb_file"),
            "prediction_s": ps.get("prediction_s"),
            "weight_g": ps.get("weight_g"),
            "object_count": ps.get("object_count"),
            "_base_file_sig": (prev.get("_base_file_sig") if prev else None) or hub.file_sig(hub.plate_source_map.get(wp, wp)) or hub.file_sig(wp),
            "_loaded_mesh": pre_map.get(pn),
            "_parsed_slice": None,
            "_lint_report": None,
            "_layer_cache": {},
            "_slice_3d_cache": None,
        }
        if view_st:
            rec["view_state"] = view_st
        new_for_file.append(rec)

    if insert_idx is None:
        hub.plates = other_plates + new_for_file
    else:
        # Preserve exact plate order in the Left Drawer (never jump an edited plate to the bottom!)
        hub.plates = other_plates[:insert_idx] + new_for_file + other_plates[insert_idx:]
    # Clear stale slice summaries for this working file
    for k in [k for k in hub.slice_summaries if k[0] == wp]:
        hub.slice_summaries.pop(k, None)

    target = None
    if preferred_plate_num is not None:
        target = next((x for x in new_for_file if x["plate_num"] == int(preferred_plate_num)), None)
    if target is None and new_for_file:
        target = new_for_file[0]
    if target is None and hub.plates:
        target = hub.plates[0]
    if target:
        hub.activate_plate_locked(target["id"], preferred_view="3d_model")
    hub.bump_state_rev_locked()
    return hub.snapshot_state()


def transform_pins_for_moved_objects_locked(hub, moved_objects, wp, old_plate_id_by_pnum, new_plate_id_by_pnum, bed_mm=None):
    """Translate & rotate print-mode pins along with any moved/consolidated 3D parts."""
    if not moved_objects or not hub.state.get("pins"):
        return
    eff_bed = bed_mm if bed_mm is not None else hub.active_bed_mm()
    bed_cx, bed_cy = layout.bed_center_xy(eff_bed)
    for pin in hub.state["pins"]:
        if pin.get("mode") not in ("print", "slice"):
            continue
        if pin.get("x") is None or pin.get("y") is None:
            continue
        pid_on_pin = pin.get("plate_id")
        px_cad = float(pin["x"]) + bed_cx
        py_cad = float(pin["y"]) + bed_cy

        matched = None
        # 1. Exact part_id match (on matching plate if plate_id is set)
        pin_part_id = pin.get("part_id")
        if pin_part_id:
            for mv in moved_objects:
                src_pid = old_plate_id_by_pnum.get(mv["old_plate_num"])
                if pid_on_pin and src_pid and pid_on_pin != src_pid:
                    continue
                if pin_part_id in (mv.get("part_ids") or ()):
                    matched = mv
                    break
        # 2. Spatial bbox match (for pins dropped in Sliced mode where part_id is None)
        if matched is None:
            best_dist = 8.0
            for mv in moved_objects:
                src_pid = old_plate_id_by_pnum.get(mv["old_plate_num"])
                if pid_on_pin and src_pid and pid_on_pin != src_pid:
                    continue
                bb = mv.get("old_bbox") or []
                if len(bb) >= 6:
                    dx_box = max(bb[0] - px_cad, 0.0, px_cad - bb[3])
                    dy_box = max(bb[1] - py_cad, 0.0, py_cad - bb[4])
                    d_box = math.hypot(dx_box, dy_box)
                    if d_box <= best_dist:
                        best_dist = d_box
                        matched = mv
        if matched is None:
            continue

        rad = math.radians(float(matched.get("rot_z_deg") or 0.0))
        sc = float(matched.get("scale") or 1.0)
        sx = float(matched["scale_x"]) if matched.get("scale_x") is not None else sc
        sy = float(matched["scale_y"]) if matched.get("scale_y") is not None else sc
        sz = float(matched["scale_z"]) if matched.get("scale_z") is not None else sc
        c, s = math.cos(rad), math.sin(rad)
        dx = (px_cad - float(matched["old_cx"])) * sx
        dy = (py_cad - float(matched["old_cy"])) * sy
        new_x_cad = dx * c - dy * s + float(matched["new_cx"])
        new_y_cad = dx * s + dy * c + float(matched["new_cy"])
        pin["x"] = round(new_x_cad - bed_cx, 3)
        pin["y"] = round(new_y_cad - bed_cy, 3)
        if pin.get("z") is not None and abs(sz - 1.0) > 1e-6:
            pin["z"] = round(float(pin["z"]) * sz, 3)
        if pin.get("nx") is not None and pin.get("ny") is not None:
            nnx = float(pin["nx"]) / sx
            nny = float(pin["ny"]) / sy
            nnz = float(pin["nz"]) / sz if pin.get("nz") is not None else None
            if abs(rad) > 1e-6:
                rnx = nnx * c - nny * s
                rny = nnx * s + nny * c
            else:
                rnx, rny = nnx, nny
            if abs(rad) > 1e-6 or abs(sx - sy) > 1e-6 or abs(sx - sz) > 1e-6:
                nlen = math.sqrt(rnx * rnx + rny * rny + ((nnz * nnz) if nnz is not None else 0.0))
                if nlen > 1e-6:
                    pin["nx"] = round(rnx / nlen, 4)
                    pin["ny"] = round(rny / nlen, 4)
                    if nnz is not None:
                        pin["nz"] = round(nnz / nlen, 4)
        cam = pin.get("camera")
        if isinstance(cam, dict):
            for ck in ("pos", "target"):
                vec = cam.get(ck)
                if isinstance(vec, list) and len(vec) == 3:
                    cx_cad = float(vec[0]) + bed_cx
                    cy_cad = -float(vec[2]) + bed_cy
                    cdx = (cx_cad - float(matched["old_cx"])) * sx
                    cdy = (cy_cad - float(matched["old_cy"])) * sy
                    ncx = cdx * c - cdy * s + float(matched["new_cx"])
                    ncy = cdx * s + cdy * c + float(matched["new_cy"])
                    ny_cam = float(vec[1]) * sz if abs(sz - 1.0) > 1e-6 else float(vec[1])
                    cam[ck] = [round(ncx - bed_cx, 2), round(ny_cam, 2), round(-(ncy - bed_cy), 2)]
        new_pid = new_plate_id_by_pnum.get(matched["new_plate_num"])
        if new_pid:
            pin["plate_id"] = new_pid


def plate_edit_bambu_cli_arrange(hub, body):
    """Run external Bambu Studio CLI arrange outside `hub.lock` so state/HTTP stays responsive."""
    with hub.lock:
        sess, pl = hub.ensure_plate_session_locked(body.get("plate_id"))
        pn = int(body.get("plate_num") or pl["plate_num"])
        pl_id = pl["id"]
        working_path = sess.working_path
        work_dir = sess.work_dir
        plates_before = len(hub.plates)
        rev_before = sess.revision

    # Blocking disk flush + external CLI process runs strictly OUTSIDE hub.lock
    sess.flush_to_disk(wait=True)
    in_tmp = os.path.join(work_dir, "cli_arrange_in_%s.3mf" % uuid.uuid4().hex[:8])
    out_tmp = os.path.join(work_dir, "cli_arranged_%s.3mf" % uuid.uuid4().hex[:8])
    try:
        shutil.copy2(working_path, in_tmp)
        gui_slicer.arrange_file(in_tmp, out_tmp)
        inspected_out = assembly.inspect_3mf_plates(out_tmp)
    except Exception:
        for tmp_p in (in_tmp, out_tmp):
            try:
                if os.path.isfile(tmp_p):
                    os.remove(tmp_p)
            except OSError:
                pass
        raise
    finally:
        try:
            if os.path.isfile(in_tmp):
                os.remove(in_tmp)
        except OSError:
            pass

    # Validate & commit under hub.lock
    try:
        with hub.lock:
            sess_active = any(v is sess for v in hub.plate_sessions.values())
            has_live_plate = any(x.get("file") == sess.working_path for x in hub.plates)
            if not sess_active or not has_live_plate:
                raise RuntimeError("project was closed while arrange was running; please retry")
            if sess.revision != rev_before:
                raise RuntimeError("plate was modified while arrange was running; please retry")
            sess.replace_working_file(out_tmp, label="Bambu CLI Arrange")
            out_tmp = None
            sync_plates_after_edit_locked(hub, sess, preferred_plate_num=pn, inspected=inspected_out)
            res = {
                "ok": True,
                "engine": "bambu_cli",
                "plates_before": plates_before,
                "plates_after": len(inspected_out),
                "utilization_pct": 0,
                "revision": sess.revision,
                "can_undo": bool(sess.undo_stack),
                "can_redo": bool(sess.redo_stack),
            }
            edited_pids = [x["id"] for x in hub.plates if x["file"] == sess.working_path]
            if pl_id and pl_id not in edited_pids:
                edited_pids.append(pl_id)
    finally:
        if out_tmp and os.path.isfile(out_tmp):
            try:
                os.remove(out_tmp)
            except OSError:
                pass

    for pid in edited_pids:
        hub.orchestrator.cancel_slice(plate_id=pid)
    st = hub.snapshot_state()
    res["state"] = st
    res["violations"] = hub.get_plate_violations(st.get("active_plate_id"))
    hub.broadcast("loaded", st)
    hub.schedule_save_session(immediate=True)
    return res


def dirty_plate_edit_sessions_locked(hub, op, body):
    """Return any dirty sessions involved in cross-file plate edits (caller holds `hub.lock`)."""
    dirty_sessions = []
    if op == "move_parts":
        pl = hub.active_plate_record_locked(body.get("plate_id"))
        if pl:
            s = hub.session_for_file_locked(pl.get("file"))
            if s is not None and s.is_dirty():
                dirty_sessions.append(s)
        tgt_id = body.get("target_plate_id")
        if tgt_id and tgt_id != "new":
            tpl = next((x for x in hub.plates if x["id"] == tgt_id), None)
            if tpl:
                ts = hub.session_for_file_locked(tpl.get("file"))
                if ts is not None and ts.is_dirty() and ts not in dirty_sessions:
                    dirty_sessions.append(ts)
    elif op == "merge":
        for key in ("source_plate_id", "target_plate_id"):
            xpl = next((x for x in hub.plates if x["id"] == body.get(key)), None)
            if xpl:
                s = hub.session_for_file_locked(xpl.get("file"))
                if s is not None and s.is_dirty() and s not in dirty_sessions:
                    dirty_sessions.append(s)
    elif op == "consolidate":
        pids = body.get("plate_ids")
        pid_set = set(pids) if pids else None
        for x in hub.plates:
            if pid_set is None or x["id"] in pid_set:
                s = hub.session_for_file_locked(x.get("file"))
                if s is not None and s.is_dirty() and s not in dirty_sessions:
                    dirty_sessions.append(s)
    return dirty_sessions


def preflush_plate_edit_sessions(hub, op, body):
    """Flush any dirty sessions involved in cross-file plate edits strictly OUTSIDE `hub.lock`."""
    if op not in ("move_parts", "merge", "consolidate"):
        return
    for _ in range(3):
        with hub.lock:
            dirty_sessions = dirty_plate_edit_sessions_locked(hub, op, body)
        if not dirty_sessions:
            return
        for s in dirty_sessions:
            s.flush_to_disk(wait=True)


def finish_plate_edit_locked(
    hub, op, sess, pl, res, pref_pn, preloaded_meshes,
    fast_xml_mode, fast_xml_mesh, fast_xml_all_plates,
    old_plate_id_by_pnum, pins_before_edit,
    fast_xml_assembly_only=False,
    fast_xml_pl=None,
):
    """Finalize in-memory plate state & pin transforms under `hub.lock` after a plate edit."""
    if fast_xml_mode and fast_xml_assembly_only:
        hub.sync_project_assembly_from_xml_locked(sess)
        hub.sync_active_world_fields()
        hub.bump_state_rev_locked()
        res["can_undo"] = bool(sess.undo_stack)
        res["can_redo"] = bool(sess.redo_stack)
        return []
    if fast_xml_mode:
        hub.sync_project_assembly_from_xml_locked(sess)
    elif not hub.sync_project_assembly_from_xml_locked(sess):
        hub.project_assembly_cache = None
    cur_old_map = {x["plate_num"]: x["id"] for x in hub.plates if x["file"] == sess.working_path} or old_plate_id_by_pnum
    target_xml_pl = fast_xml_pl if fast_xml_pl is not None else pl
    if fast_xml_mode:
        apply_fast_xml_plate_state_locked(hub, target_xml_pl, fast_xml_mesh, sess, invalidate_all_plates=fast_xml_all_plates)
    else:
        sync_plates_after_edit_locked(hub, sess, preferred_plate_num=pref_pn, preloaded_meshes=preloaded_meshes)
    moved_objs = res.get("moved_objects") or []
    if moved_objs and op not in ("undo", "redo"):
        new_plate_id_by_pnum = {x["plate_num"]: x["id"] for x in hub.plates if x["file"] == sess.working_path}
        if not fast_xml_mode:
            hub.pin_undo_snapshots[(sess.working_path, sess.revision)] = pins_before_edit
        transform_pins_for_moved_objects_locked(hub, moved_objs, sess.working_path, cur_old_map, new_plate_id_by_pnum)
    res["can_undo"] = bool(sess.undo_stack)
    res["can_redo"] = bool(sess.redo_stack)
    if fast_xml_mode and not fast_xml_all_plates:
        edited_pids = [target_xml_pl["id"]] if target_xml_pl and target_xml_pl.get("id") else []
    else:
        edited_pids = [x["id"] for x in hub.plates if x["file"] == sess.working_path]
        if pl.get("id") and pl["id"] not in edited_pids:
            edited_pids.append(pl["id"])
    return edited_pids


def plate_edit(hub, op, body):
    """Dispatch a non-destructive .3mf plate edit, broadcast updated state, and return result."""
    if op != "duplicate" and isinstance(body, dict) and body.get("dry_run"):
        raise ValueError("dry_run is only supported for 'duplicate', not %r" % op)
    if op == "consolidate" and str(body.get("engine") or "outline_2d") == "bambu_cli":
        return plate_edit_bambu_cli_arrange(hub, body)
    preflush_plate_edit_sessions(hub, op, body)
    post_flush_sess = None
    bump_geom_rev = False
    edited_pids = []
    for _attempt in range(4):
        retry_flush = []
        post_flush_sess = None
        bump_geom_rev = False
        edited_pids = []
        with hub.lock:
            if op in ("move_parts", "merge", "consolidate"):
                retry_flush = dirty_plate_edit_sessions_locked(hub, op, body)
            if not retry_flush:
                pins_before_edit = copy.deepcopy(hub.state.get("pins") or [])
                sess, pl = hub.ensure_plate_session_locked(body.get("plate_id"))
                pn = int(body.get("plate_num") or pl["plate_num"])
                pr = hub.printer_mgr.get(hub.orchestrator.selected_printer_id)
                bed_mm = tuple(pr.get("bed_mm") or layout.DEFAULT_BED_MM)
                excl_mm = layout.resolve_exclude_mm(pr.get("exclude_mm"))
                old_plate_id_by_pnum = {x["plate_num"]: x["id"] for x in hub.plates if x["file"] == sess.working_path}

                preloaded_meshes = None
                fast_xml_mesh = None
                fast_xml_pl = pl
                fast_xml_mode = False
                fast_xml_all_plates = False
                fast_xml_assembly_only = False
                prev_mesh = pl.get("_loaded_mesh") or (
                    hub.print_loaded_mesh if hub.state.get("active_plate_id") == pl["id"] else None
                )
                if prev_mesh is not None:
                    ensure_mesh_poses(prev_mesh, bed_mm=bed_mm)
                if op not in ("undo", "redo"):
                    if op in ("transform", "visibility", "autofix", "duplicate", "delete_parts", "delete_plate"):
                        stash_targets = [pl]
                    elif op == "create_plate":
                        stash_targets = []
                    elif op == "move_parts":
                        stash_targets = []
                        tgt_id = body.get("target_plate_id")
                        if tgt_id and tgt_id != "new":
                            tpl_s = next((x for x in hub.plates if x["id"] == tgt_id and x is not pl), None)
                            if tpl_s is not None:
                                stash_targets.append(tpl_s)
                        elif body.get("target_plate_num") is not None:
                            tpl_s = next((x for x in hub.plates if x.get("file") == sess.working_path and x["plate_num"] == int(body["target_plate_num"]) and x is not pl), None)
                            if tpl_s is not None:
                                stash_targets.append(tpl_s)
                        stash_targets.append(pl)
                    elif op == "merge":
                        stash_targets = []
                        for mk in ("source_plate_id", "target_plate_id"):
                            mpl_s = next((x for x in hub.plates if x["id"] == body.get(mk)), None)
                            if mpl_s is not None and mpl_s not in stash_targets:
                                stash_targets.append(mpl_s)
                    elif op == "consolidate" and body.get("plate_ids"):
                        pid_set_s = set(body.get("plate_ids") or ())
                        stash_targets = [x for x in hub.plates if x["id"] in pid_set_s and x is not pl]
                        if pl["id"] in pid_set_s:
                            stash_targets.append(pl)
                    else:
                        same_file_others = [x for x in hub.plates if x.get("file") == sess.working_path and x is not pl]
                        stash_targets = same_file_others + [pl]
                    hub.stash_plate_slices_for_undo_locked(stash_targets)

                if op == "transform":
                    known_parts = known_parts_from_mesh(prev_mesh)
                    prev_snap = {"mesh": clone_mesh_meta_snapshot(prev_mesh), "pins": pins_before_edit, "plate_num": pn} if prev_mesh is not None else None
                    rev_before = sess.revision
                    res = sess.transform_parts(
                        pn, body.get("transforms") or [], bed_mm=bed_mm,
                        known_parts=known_parts, refresh_thumbs=(), defer_disk=True,
                    )
                    if prev_snap is not None and sess.revision != rev_before:
                        sess.attach_top_undo_meta(prev_snap)
                    fast_mesh = transform_loaded_mesh_in_memory(prev_mesh, res.get("moved_objects"), bed_mm=bed_mm)
                    if fast_mesh is not None:
                        fast_xml_mesh = fast_mesh
                        fast_xml_mode = True
                    elif res.get("moved_objects"):
                        post_flush_sess = sess
                        bump_geom_rev = True
                        fast_xml_mode = False
                    elif prev_mesh is not None:
                        fast_xml_mesh = prev_mesh
                        fast_xml_mode = True
                    pref_pn = pn
                elif op == "duplicate":
                    res = sess.duplicate_parts(
                        pn, body.get("part_ids") or [],
                        count=int(body.get("count") or 2),
                        auto_pack=bool(body.get("auto_pack", True)),
                        dry_run=bool(body.get("dry_run", False)),
                        spacing_mm=float(body.get("spacing_mm") or 4.0),
                        add_brim=bool(body.get("add_brim", False)),
                        auto_rotate=bool(body.get("auto_rotate", True)),
                        split_by_material=bool(body.get("split_by_material", True)),
                        split_by_color=bool(body.get("split_by_color", False)),
                        bed_mm=bed_mm, exclude_mm=excl_mm,
                    )
                    if body.get("dry_run"):
                        return res
                    pref_pn = pn
                elif op == "move_parts":
                    tgt_id = body.get("target_plate_id")
                    cross_file_tpl = None
                    if tgt_id == "new":
                        tgt_pn = "new"
                    elif body.get("target_plate_num") is not None:
                        tgt_pn = int(body["target_plate_num"])
                    else:
                        tpl = next((x for x in hub.plates if x["id"] == tgt_id), None)
                        if not tpl:
                            raise ValueError("target plate not found: %r" % tgt_id)
                        if tpl["file"] != pl["file"]:
                            cross_file_tpl = tpl
                        else:
                            tgt_pn = tpl["plate_num"]
                    if cross_file_tpl is not None:
                        tgt_sess, tgt_pl = hub.ensure_plate_session_locked(cross_file_tpl["id"])
                        part_ids = body.get("part_ids") or []
                        res = tgt_sess.import_from_3mf(
                            sess.working_path, pn, tgt_pl["plate_num"],
                            part_ids=part_ids, auto_pack=True,
                            spacing_mm=float(body.get("spacing_mm") or 4.0),
                            add_brim=bool(body.get("add_brim", False)),
                            auto_rotate=bool(body.get("auto_rotate", True)),
                            split_by_material=bool(body.get("split_by_material", True)),
                            split_by_color=bool(body.get("split_by_color", False)),
                            bed_mm=bed_mm, exclude_mm=excl_mm,
                        )
                        sess.delete_parts(pn, part_ids)
                        sync_plates_after_edit_locked(hub, sess, preferred_plate_num=None)
                        hub.cross_file_undo.append({
                            "dst_wp": tgt_sess.working_path,
                            "dst_rev": tgt_sess.revision,
                            "src_sessions": [sess],
                            "restored_plates": [],
                        })
                        sess = tgt_sess
                        pref_pn = tgt_pl["plate_num"]
                        res["moved"] = res.get("imported", len(part_ids))
                        res["target_plate_num"] = tgt_pl["plate_num"]
                    else:
                        res = sess.move_parts_to_plate(pn, body.get("part_ids") or [], tgt_pn, bed_mm=bed_mm)
                        pref_pn = res.get("target_plate_num") or pn
                elif op == "visibility":
                    known_parts = known_parts_from_mesh(prev_mesh)
                    prev_snap = {"mesh": clone_mesh_meta_snapshot(prev_mesh), "pins": pins_before_edit, "plate_num": pn} if prev_mesh is not None else None
                    rev_before = sess.revision
                    res = sess.set_parts_visibility(
                        pn, body.get("part_ids") or [], bool(body.get("hidden")),
                        known_parts=known_parts, defer_disk=True,
                    )
                    if prev_snap is not None and sess.revision != rev_before:
                        sess.attach_top_undo_meta(prev_snap)
                    if prev_mesh is not None:
                        fast_xml_mesh = apply_visibility_in_memory(prev_mesh, res.get("changed_oids") or body.get("part_ids"), bool(body.get("hidden")))
                        fast_xml_mode = True
                    pref_pn = pn
                elif op == "delete_parts":
                    res = sess.delete_parts(pn, body.get("part_ids") or [])
                    pref_pn = pn
                elif op == "create_plate":
                    res = sess.create_plate(name=body.get("name"))
                    pref_pn = res["plate_num"]
                elif op == "delete_plate":
                    res = sess.delete_plate(pn)
                    pref_pn = None
                elif op == "merge":
                    src_pl = next((x for x in hub.plates if x["id"] == body.get("source_plate_id")), None)
                    tgt_pl = next((x for x in hub.plates if x["id"] == body.get("target_plate_id")), None)
                    if not src_pl or not tgt_pl:
                        raise ValueError("source and target plates required")
                    if src_pl["file"] != tgt_pl["file"]:
                        # Cross-.3mf drag consolidation: destination is the dropped-onto plate (tgt_pl)!
                        tgt_sess, tgt_pl = hub.ensure_plate_session_locked(tgt_pl["id"])
                        src_sess, src_pl = hub.ensure_plate_session_locked(src_pl["id"])
                        src_file_plates = [x for x in hub.plates if x["file"] == src_sess.working_path]
                        res = tgt_sess.import_from_3mf(
                            src_sess.working_path, src_pl["plate_num"], tgt_pl["plate_num"],
                            auto_pack=True,
                            spacing_mm=float(body.get("spacing_mm") or 4.0),
                            add_brim=bool(body.get("add_brim", False)),
                            auto_rotate=bool(body.get("auto_rotate", True)),
                            split_by_material=bool(body.get("split_by_material", True)),
                            split_by_color=bool(body.get("split_by_color", False)),
                            bed_mm=bed_mm, exclude_mm=excl_mm,
                        )
                        if len(src_file_plates) > 1:
                            src_sess.delete_plate(src_pl["plate_num"])
                            sync_plates_after_edit_locked(hub, src_sess, preferred_plate_num=None)
                            hub.cross_file_undo.append({
                                "dst_wp": tgt_sess.working_path,
                                "dst_rev": tgt_sess.revision,
                                "src_sessions": [src_sess],
                                "restored_plates": [],
                            })
                        else:
                            saved_rec = {k: v for k, v in src_pl.items() if not k.startswith("_")}
                            hub.plates = [x for x in hub.plates if x["id"] != src_pl["id"]]
                            hub.cross_file_undo.append({
                                "dst_wp": tgt_sess.working_path,
                                "dst_rev": tgt_sess.revision,
                                "src_sessions": [],
                                "restored_plates": [saved_rec],
                            })
                        sess = tgt_sess
                        pref_pn = tgt_pl["plate_num"]
                    else:
                        tgt_sess, tgt_pl = hub.ensure_plate_session_locked(tgt_pl["id"])
                        res = tgt_sess.consolidate(
                            plate_nums=[tgt_pl["plate_num"], src_pl["plate_num"]],
                            spacing_mm=float(body.get("spacing_mm") or 4.0),
                            add_brim=bool(body.get("add_brim", False)),
                            auto_rotate=bool(body.get("auto_rotate", True)),
                            split_by_material=bool(body.get("split_by_material", True)),
                            split_by_color=bool(body.get("split_by_color", False)),
                            bed_mm=bed_mm, exclude_mm=excl_mm,
                        )
                        sess = tgt_sess
                        pref_pn = tgt_pl["plate_num"]
                elif op == "consolidate":
                    pids = body.get("plate_ids")
                    part_ids_filter = body.get("part_ids")
                    other_file_plates = [
                        x for x in hub.plates
                        if x["file"] != sess.working_path and (not pids or x["id"] in set(pids))
                    ] if not part_ids_filter else []
                    total_before = len(hub.plates) if not pids else len(pids)
                    if other_file_plates:
                        # Cross-.3mf Consolidate: import selected other-file plates onto the anchored plate's working .3mf, then pack!
                        same_file_pnums = [
                            x["plate_num"] for x in hub.plates
                            if x["file"] == sess.working_path and x["id"] in set(pids)
                        ] if pids else None
                        if same_file_pnums is not None and pn not in same_file_pnums:
                            same_file_pnums.append(pn)
                        sess.push_file_undo("Consolidate across %d plates" % total_before)
                        saved_others = []
                        src_sessions_to_sync = []
                        other_ids = {x["id"] for x in other_file_plates}
                        for opl in other_file_plates:
                            osess, opl_ref = hub.ensure_plate_session_locked(opl["id"])
                            sess.import_from_3mf(
                                osess.working_path, opl_ref["plate_num"], pn,
                                auto_pack=False, push_undo=False,
                                bed_mm=bed_mm, exclude_mm=excl_mm,
                            )
                            remaining_in_other = [
                                x for x in hub.plates
                                if x["file"] == osess.working_path and x["id"] not in other_ids
                            ]
                            if remaining_in_other:
                                osess.delete_plate(opl_ref["plate_num"])
                                if osess not in src_sessions_to_sync:
                                    src_sessions_to_sync.append(osess)
                            else:
                                saved_others.append({k: v for k, v in opl_ref.items() if not k.startswith("_")})
                        hub.plates = [x for x in hub.plates if x["id"] not in other_ids]
                        for osess in src_sessions_to_sync:
                            sync_plates_after_edit_locked(hub, osess, preferred_plate_num=None)
                        res = sess.consolidate(
                            plate_nums=same_file_pnums,
                            spacing_mm=float(body.get("spacing_mm") or 4.0),
                            add_brim=bool(body.get("add_brim", False)),
                            auto_rotate=bool(body.get("auto_rotate", True)),
                            split_by_material=bool(body.get("split_by_material", True)),
                            split_by_color=bool(body.get("split_by_color", False)),
                            bed_mm=bed_mm, exclude_mm=excl_mm,
                        )
                        # Collapse intermediate snapshot so 1 Undo reverts the entire cross-file consolidation
                        if len(sess.undo_stack) >= 2:
                            sess.pop_undo_entry()
                        hub.cross_file_undo.append({
                            "dst_wp": sess.working_path,
                            "dst_rev": sess.revision,
                            "src_sessions": src_sessions_to_sync,
                            "restored_plates": saved_others,
                        })
                        res["plates_before"] = total_before
                        pref_pn = (res.get("plate_nums") or [pn])[0]
                    else:
                        pnums = [x["plate_num"] for x in hub.plates if x["file"] == sess.working_path and x["id"] in set(pids)] if pids else None
                        res = sess.consolidate(
                            plate_nums=pnums,
                            part_ids=part_ids_filter,
                            spacing_mm=float(body.get("spacing_mm") or 4.0),
                            add_brim=bool(body.get("add_brim", False)),
                            auto_rotate=bool(body.get("auto_rotate", True)),
                            split_by_material=bool(body.get("split_by_material", True)),
                            split_by_color=bool(body.get("split_by_color", False)),
                            bed_mm=bed_mm, exclude_mm=excl_mm,
                        )
                        pref_pn = (res.get("plate_nums") or [pn])[0]
                elif op == "autofix":
                    known_parts = known_parts_from_mesh(prev_mesh)
                    pt_autofix = hub.prime_tower_for_plate_locked(pl, prev_mesh, bed_mm=bed_mm)
                    prev_snap = {"mesh": clone_mesh_meta_snapshot(prev_mesh), "pins": pins_before_edit, "plate_num": pn} if prev_mesh is not None else None
                    rev_before = sess.revision
                    res = sess.autofix_plate(
                        pn, issue_part_ids=body.get("part_ids"), bed_mm=bed_mm, exclude_mm=excl_mm,
                        known_parts=known_parts, refresh_thumbs=(), defer_disk=True,
                        prime_tower=pt_autofix, repack=bool(body.get("repack", False)),
                        max_z_mm=hub.printer_max_z_mm(pr),
                    )
                    pl["_cli_violations"] = None
                    pl["_viol_cache"] = None
                    if prev_snap is not None and sess.revision != rev_before:
                        sess.attach_top_undo_meta(prev_snap)
                    fast_mesh = transform_loaded_mesh_in_memory(prev_mesh, res.get("moved_objects"), bed_mm=bed_mm)
                    if fast_mesh is not None:
                        fast_xml_mesh = fast_mesh
                        fast_xml_mode = True
                    elif res.get("moved_objects"):
                        post_flush_sess = sess
                        bump_geom_rev = True
                        fast_xml_mode = False
                    elif prev_mesh is not None:
                        fast_xml_mesh = prev_mesh
                        fast_xml_mode = True
                    pref_pn = pn
                elif op == "bed_type":
                    prev_snap = {"mesh": clone_mesh_meta_snapshot(prev_mesh), "pins": pins_before_edit, "plate_num": pn} if prev_mesh is not None else None
                    rev_before = sess.revision
                    res = sess.set_bed_type(body["bed_type"], defer_disk=True)
                    if prev_snap is not None and sess.revision != rev_before:
                        sess.attach_top_undo_meta(prev_snap)
                    if prev_mesh is not None:
                        fast_xml_mesh = apply_bed_type_in_memory(prev_mesh, body["bed_type"])
                        fast_xml_mode = True
                        fast_xml_all_plates = True
                    for x in hub.plates:
                        if x.get("file") == sess.working_path:
                            x["_bed_type"] = body["bed_type"]
                    pref_pn = pn
                elif op == "prime_tower":
                    prev_snap = {"mesh": clone_mesh_meta_snapshot(prev_mesh), "pins": pins_before_edit, "plate_num": pn} if prev_mesh is not None else None
                    rev_before = sess.revision
                    enabled = bool(body.get("enabled", True))
                    res = sess.set_prime_tower(enabled, defer_disk=True)
                    if prev_snap is not None and sess.revision != rev_before:
                        sess.attach_top_undo_meta(prev_snap)
                    if prev_mesh is not None:
                        fast_xml_mesh = apply_prime_tower_in_memory(prev_mesh, enabled)
                        fast_xml_mode = True
                        fast_xml_all_plates = True
                    pref_pn = pn
                elif op == "undo":
                    xf = None
                    if hub.cross_file_undo and hub.cross_file_undo[-1]["dst_wp"] == sess.working_path and hub.cross_file_undo[-1]["dst_rev"] == sess.revision:
                        xf = hub.cross_file_undo.pop()
                    pin_snap = hub.pin_undo_snapshots.pop((sess.working_path, sess.revision), None)
                    top_entry = sess.undo_stack[-1] if (sess.undo_stack and isinstance(sess.undo_stack[-1], dict)) else None
                    top_meta = top_entry.get("meta") if top_entry else None
                    top_label = str((top_entry or {}).get("label") or "")
                    top_asm_only = isinstance(top_meta, dict) and bool(top_meta.get("assembly_only"))
                    top_settings_only = (
                        (isinstance(top_meta, dict) and bool(top_meta.get("settings_only")))
                        or top_label.startswith((
                            "Update slicer settings", "Update project settings",
                            "Update plate settings", "Update object settings",
                            "Update part settings", "Switch preset to",
                        ))
                    )
                    top_omit_pins = top_asm_only and top_meta.get("pins") is None
                    top_meta_pn = int(top_meta.get("plate_num") or pn) if isinstance(top_meta, dict) else pn
                    target_pl_for_meta = (
                        next((x for x in hub.plates if x["file"] == sess.working_path and x["plate_num"] == top_meta_pn), pl)
                        if top_meta_pn != pn else pl
                    )
                    target_prev_mesh = (
                        target_pl_for_meta.get("_loaded_mesh")
                        if target_pl_for_meta is not pl else prev_mesh
                    )
                    if target_prev_mesh is not None:
                        ensure_mesh_poses(target_prev_mesh, bed_mm=bed_mm)
                    # Preserve State B slice before Undo so Redo restores it in 0 ms
                    if top_entry is not None and not top_asm_only:
                        if top_settings_only or top_entry.get("kind") != "xml":
                            same_others = [x for x in hub.plates if x.get("file") == sess.working_path and x is not target_pl_for_meta]
                            hub.stash_plate_slices_for_undo_locked(same_others + [target_pl_for_meta])
                        else:
                            hub.stash_plate_slices_for_undo_locked([target_pl_for_meta])
                    if top_settings_only:
                        cur_meta = {"settings_only": True}
                    elif top_asm_only:
                        cur_meta = {"mesh": clone_mesh_meta_snapshot(target_prev_mesh) if target_prev_mesh is not None else None, "pins": None if top_omit_pins else pins_before_edit, "plate_num": top_meta_pn, "assembly_only": True}
                    else:
                        cur_meta = {"mesh": clone_mesh_meta_snapshot(target_prev_mesh), "pins": pins_before_edit, "plate_num": top_meta_pn} if target_prev_mesh is not None else None
                    res = sess.undo(current_meta=cur_meta, defer_disk=True)
                    if not res.get("ok"):
                        return res
                    restored_meta = res.pop("restored_meta", None)
                    restored_label = str(res.get("label") or "")
                    restored_settings_only = (
                        (isinstance(restored_meta, dict) and bool(restored_meta.get("settings_only")))
                        or restored_label.startswith((
                            "Update slicer settings", "Update project settings",
                            "Update plate settings", "Update object settings",
                            "Update part settings", "Switch preset to",
                        ))
                    )
                    restored_omit_pins = isinstance(restored_meta, dict) and bool(restored_meta.get("assembly_only")) and restored_meta.get("pins") is None
                    if isinstance(restored_meta, dict) and restored_meta.get("pins") is not None:
                        hub.state["pins"] = copy.deepcopy(restored_meta["pins"])
                    elif pin_snap is not None and not restored_omit_pins and not restored_settings_only:
                        hub.state["pins"] = pin_snap
                    if res.get("kind") == "xml" and not xf and isinstance(restored_meta, dict) and restored_meta.get("assembly_only"):
                        fast_xml_mode = True
                        fast_xml_assembly_only = True
                    elif res.get("kind") == "xml" and not xf and restored_settings_only:
                        # Slicer-settings-only XML undo: geometry & part poses are untouched (<1ms, zero ZIP flush or assembly.load!)
                        bt_now = sess.get_bed_type(plate_num=pn)
                        pt_cfg = sess.get_prime_tower_cfg()
                        pt_now = pt_cfg.get("enabled") if isinstance(pt_cfg, dict) else None
                        for x in hub.plates:
                            if x.get("file") == sess.working_path and bt_now:
                                x["_bed_type"] = bt_now
                        if prev_mesh is not None:
                            m_upd = prev_mesh
                            if bt_now:
                                m_upd = apply_bed_type_in_memory(m_upd, bt_now)
                            if pt_now is not None:
                                m_upd = apply_prime_tower_in_memory(m_upd, bool(pt_now))
                            fast_xml_mesh = m_upd
                        fast_xml_mode = True
                        fast_xml_all_plates = True
                    elif res.get("kind") == "xml" and not xf and isinstance(restored_meta, dict) and restored_meta.get("mesh") is not None:
                        meta_pn = int(restored_meta.get("plate_num") or pn)
                        if meta_pn == pn:
                            fast_xml_pl = pl
                            fast_xml_mesh = restored_meta["mesh"]
                            fast_xml_mode = True
                        else:
                            other_pl = next((x for x in hub.plates if x["file"] == sess.working_path and x["plate_num"] == meta_pn), None)
                            if other_pl is not None:
                                fast_xml_pl = other_pl
                                fast_xml_mesh = restored_meta["mesh"]
                                fast_xml_mode = True
                            else:
                                post_flush_sess = sess
                    elif res.get("kind") == "xml" and not xf:
                        # XML undo without cached mesh metadata: flush outside lock before full sync
                        post_flush_sess = sess
                    if xf:
                        for ss in xf.get("src_sessions") or []:
                            ss.undo()
                            sync_plates_after_edit_locked(hub, ss, preferred_plate_num=None)
                        for rrec in xf.get("restored_plates") or []:
                            if not any(x["id"] == rrec["id"] for x in hub.plates):
                                restored = dict(rrec)
                                restored.update({
                                    "_loaded_mesh": None,
                                    "_parsed_slice": None,
                                    "_lint_report": None,
                                    "_layer_cache": {},
                                    "_slice_3d_cache": None,
                                })
                                hub.plates.append(restored)
                    pref_pn = pn
                elif op == "redo":
                    top_entry = sess.redo_stack[-1] if (sess.redo_stack and isinstance(sess.redo_stack[-1], dict)) else None
                    top_meta = top_entry.get("meta") if top_entry else None
                    top_label = str((top_entry or {}).get("label") or "")
                    top_asm_only = isinstance(top_meta, dict) and bool(top_meta.get("assembly_only"))
                    top_settings_only = (
                        (isinstance(top_meta, dict) and bool(top_meta.get("settings_only")))
                        or top_label.startswith((
                            "Update slicer settings", "Update project settings",
                            "Update plate settings", "Update object settings",
                            "Update part settings", "Switch preset to",
                        ))
                    )
                    top_omit_pins = top_asm_only and top_meta.get("pins") is None
                    top_meta_pn = int(top_meta.get("plate_num") or pn) if isinstance(top_meta, dict) else pn
                    target_pl_for_meta = (
                        next((x for x in hub.plates if x["file"] == sess.working_path and x["plate_num"] == top_meta_pn), pl)
                        if top_meta_pn != pn else pl
                    )
                    target_prev_mesh = (
                        target_pl_for_meta.get("_loaded_mesh")
                        if target_pl_for_meta is not pl else prev_mesh
                    )
                    if target_prev_mesh is not None:
                        ensure_mesh_poses(target_prev_mesh, bed_mm=bed_mm)
                    if top_entry is not None and not top_asm_only:
                        if top_settings_only or top_entry.get("kind") != "xml":
                            same_others = [x for x in hub.plates if x.get("file") == sess.working_path and x is not target_pl_for_meta]
                            hub.stash_plate_slices_for_undo_locked(same_others + [target_pl_for_meta])
                        else:
                            hub.stash_plate_slices_for_undo_locked([target_pl_for_meta])
                    if top_settings_only:
                        cur_meta = {"settings_only": True}
                    elif top_asm_only:
                        cur_meta = {"mesh": clone_mesh_meta_snapshot(target_prev_mesh) if target_prev_mesh is not None else None, "pins": None if top_omit_pins else pins_before_edit, "plate_num": top_meta_pn, "assembly_only": True}
                    else:
                        cur_meta = {"mesh": clone_mesh_meta_snapshot(target_prev_mesh), "pins": pins_before_edit, "plate_num": top_meta_pn} if target_prev_mesh is not None else None
                    res = sess.redo(current_meta=cur_meta, defer_disk=True)
                    if not res.get("ok"):
                        return res
                    restored_meta = res.pop("restored_meta", None)
                    restored_label = str(res.get("label") or "")
                    restored_settings_only = (
                        (isinstance(restored_meta, dict) and bool(restored_meta.get("settings_only")))
                        or restored_label.startswith((
                            "Update slicer settings", "Update project settings",
                            "Update plate settings", "Update object settings",
                            "Update part settings", "Switch preset to",
                        ))
                    )
                    if isinstance(restored_meta, dict) and restored_meta.get("pins") is not None:
                        hub.state["pins"] = copy.deepcopy(restored_meta["pins"])
                    if res.get("kind") == "xml" and isinstance(restored_meta, dict) and restored_meta.get("assembly_only"):
                        fast_xml_mode = True
                        fast_xml_assembly_only = True
                    elif res.get("kind") == "xml" and restored_settings_only:
                        bt_now = sess.get_bed_type(plate_num=pn)
                        pt_cfg = sess.get_prime_tower_cfg()
                        pt_now = pt_cfg.get("enabled") if isinstance(pt_cfg, dict) else None
                        for x in hub.plates:
                            if x.get("file") == sess.working_path and bt_now:
                                x["_bed_type"] = bt_now
                        if prev_mesh is not None:
                            m_upd = prev_mesh
                            if bt_now:
                                m_upd = apply_bed_type_in_memory(m_upd, bt_now)
                            if pt_now is not None:
                                m_upd = apply_prime_tower_in_memory(m_upd, bool(pt_now))
                            fast_xml_mesh = m_upd
                        fast_xml_mode = True
                        fast_xml_all_plates = True
                    elif res.get("kind") == "xml" and isinstance(restored_meta, dict) and restored_meta.get("mesh") is not None:
                        meta_pn = int(restored_meta.get("plate_num") or pn)
                        if meta_pn == pn:
                            fast_xml_pl = pl
                            fast_xml_mesh = restored_meta["mesh"]
                            fast_xml_mode = True
                        else:
                            other_pl = next((x for x in hub.plates if x["file"] == sess.working_path and x["plate_num"] == meta_pn), None)
                            if other_pl is not None:
                                fast_xml_pl = other_pl
                                fast_xml_mesh = restored_meta["mesh"]
                                fast_xml_mode = True
                            else:
                                post_flush_sess = sess
                    elif res.get("kind") == "xml":
                        post_flush_sess = sess
                    pref_pn = pn
                else:
                    raise ValueError("unknown plate op: %s" % op)

                if post_flush_sess is None:
                    edited_pids = finish_plate_edit_locked(
                        hub, op, sess, pl, res, pref_pn, preloaded_meshes,
                        fast_xml_mode, fast_xml_mesh, fast_xml_all_plates,
                        old_plate_id_by_pnum, pins_before_edit,
                        fast_xml_assembly_only=fast_xml_assembly_only,
                        fast_xml_pl=fast_xml_pl,
                    )
        if retry_flush:
            for s in retry_flush:
                s.flush_to_disk(wait=True)
            continue
        break
    else:
        raise RuntimeError("source plate session remained dirty during cross-file %s" % op)

    if post_flush_sess is not None:
        post_flush_sess.flush_to_disk(wait=True)
        with hub.lock:
            if bump_geom_rev:
                post_flush_sess.bump_geometry_rev()
            edited_pids = finish_plate_edit_locked(
                hub, op, sess, pl, res, pref_pn, preloaded_meshes,
                fast_xml_mode, fast_xml_mesh, fast_xml_all_plates,
                old_plate_id_by_pnum, pins_before_edit,
                fast_xml_assembly_only=fast_xml_assembly_only,
                fast_xml_pl=fast_xml_pl,
            )

    # Cancel any obsolete background slice jobs for edited plates (terminating stale CLI processes)
    for pid in edited_pids:
        hub.orchestrator.cancel_slice(plate_id=pid)
    st = hub.snapshot_state()
    res["state"] = st
    res["violations"] = hub.get_plate_violations(st.get("active_plate_id"))
    hub.broadcast("loaded", st)
    hub.schedule_save_session(immediate=(not fast_xml_mode and op not in ("transform", "visibility", "bed_type", "prime_tower")))
    return res
