"""Workspace navigation, plate/project selection, preloading, and project lifecycle.

Extracted from `workspace/server.py` as module-level functions operating on a
`WorkspaceHub` instance (`hub`) without importing `workspace.server`.
"""
import json
import os
import sys

from gcode_inspect import lint as gc_lint, parser as gc_parser
from workspace import assembly, plate_ops, threemf


def default_assembly_view_state():
    return {
        "camera_assembly": {"pos": None, "target": None, "fov": 38},
        "explode": 0.0,
        "hidden_parts": [],
        "palette": {},
    }


def default_plate_view_state():
    return {
        "plate_view": None,
        "layer": None,
        "seg_in_layer": None,
        "below_mode": "solid",
        "color_mode": "feature",
        "show_seams": True,
        "top_2d": False,
        "gcode_open": False,
        "camera_print": {"pos": None, "target": None, "fov": 38},
    }


def active_assembly_source_locked(hub):
    """Return (asm_file, project_id, project_name, is_non_3mf) for the Assembled World.

    Always derives the active assembly strictly from the active project/plate (every opened file
    is a normal Project; zero hidden standalone assembly slot). `is_non_3mf` is True for raw
    .stl/.obj/.glb/.gltf projects that are not backed by a .3mf PlateWorkingSession XML file.
    """
    act_pl = next((x for x in hub.plates if x["id"] == hub.state.get("active_plate_id")), None)
    if act_pl is None and hub.plates:
        act_pl = hub.plates[0]
    if act_pl is not None:
        f = act_pl.get("file")
        if f and act_pl.get("has_mesh", True) and os.path.exists(f):
            proj_id = hub.plate_project_id_locked(act_pl)
            src_file = hub.plate_source_file_locked(act_pl)
            proj_name = hub.project_display_name_locked(
                proj_id, src_file, fallback_plate_name=act_pl.get("name") or "",
            )
            is_3mf = str(f).lower().endswith(".3mf")
            return (f, proj_id, proj_name, not is_3mf)
    return (None, None, None, False)


def is_plate_slicing_or_queued_locked(hub, plate_id):
    if not plate_id:
        return False
    try:
        with hub.orchestrator.lock:
            run = hub.orchestrator.slice_running
            if run and run.get("plate_id") == plate_id:
                return True
            for qj in (hub.orchestrator.slice_queue or ()):
                if qj.get("plate_id") == plate_id:
                    return True
    except Exception:
        pass
    return False


def enforce_nav_invariants_locked(hub, explicit_plate_view=None):
    """Enforce canonical navigation invariants over (world, active_project_id, active_plate_id, plate_view)."""
    if not hub.plates:
        hub.state["active_plate_id"] = None
        hub.state["active_project_id"] = None
        hub.state["world"] = "print"
        hub.state["plate_view"] = "3d_model"
        return

    act_id = hub.state.get("active_plate_id")
    act_pl = next((x for x in hub.plates if x["id"] == act_id), None)
    if act_pl is None:
        act_pl = hub.plates[0]
        hub.state["active_plate_id"] = act_pl["id"]
    proj_id = hub.plate_project_id_locked(act_pl)
    hub.state["active_project_id"] = proj_id
    if proj_id:
        hub.project_last_plate_id[proj_id] = act_pl["id"]

    has_mesh = bool(act_pl.get("has_mesh", True))
    has_gcode = bool(act_pl.get("has_gcode") or act_pl.get("_parsed_slice") is not None)
    w = hub.state.get("world")
    if w not in ("print", "assembly"):
        w = "print"
    if w == "assembly" and not has_mesh:
        w = "print"
    hub.state["world"] = w

    pv = hub.state.get("plate_view")
    if pv not in ("3d_model", "3d_sliced", "overlay", "2d"):
        pv = "3d_sliced" if has_gcode else "3d_model"
    if pv in ("3d_sliced", "overlay", "2d") and not has_gcode:
        allow_sliced_wait = (
            pv == "3d_sliced"
            and has_mesh
            and (
                explicit_plate_view == "3d_sliced"
                or is_plate_slicing_or_queued_locked(hub, act_pl["id"])
            )
        )
        if not allow_sliced_wait:
            pv = "3d_model"
    elif pv in ("3d_model", "overlay") and (not has_mesh) and has_gcode:
        pv = "3d_sliced"
    hub.state["plate_view"] = pv


def sync_camera_3d_from_world_locked(hub):
    w = hub.state.get("world")
    src_key = "camera_print" if w == "print" else "camera_assembly"
    cam = hub.state.get(src_key)
    if isinstance(cam, dict):
        hub.state["camera_3d"] = json.loads(json.dumps(cam))


def sync_active_world_fields(hub, explicit_plate_view=None):
    enforce_nav_invariants_locked(hub, explicit_plate_view=explicit_plate_view)
    w = hub.state["world"]
    pv = hub.state["plate_view"]
    hub.state["plates"] = hub.public_plates()
    hub.state["projects"] = hub.public_projects_locked()
    asm_f, asm_pid, asm_pname, is_non_3mf = active_assembly_source_locked(hub)
    hub.state["assembly_file"] = asm_f
    hub.state["assembly_project_id"] = asm_pid
    hub.state["assembly_project_name"] = asm_pname
    hub.state["assembly_is_project"] = bool(asm_f and not is_non_3mf)
    hub.state["has_assembly_world"] = bool(asm_f)
    hub.state["has_assembly"] = bool(asm_f) or (hub.print_loaded_mesh is not None)
    hub.state["has_print_world"] = len(hub.plates) > 0
    hub.state["mode"] = "slice" if (w == "print" and pv == "2d") else "assembly"
    hub.state["view_3d"] = (
        "sliced" if pv == "3d_sliced" else ("overlay" if pv == "overlay" else "model")
    )
    hub.state["file"] = (
        hub.state["print_file"] if (w == "print" and hub.state["print_file"])
        else (hub.state["assembly_file"] or hub.state["print_file"])
    )
    hub.state["nav"] = {
        "world": w,
        "project_id": hub.state.get("active_project_id"),
        "plate_id": hub.state.get("active_plate_id"),
        "plate_view": pv,
    }


def ensure_plate_loaded(hub, pl):
    """Lazily load and cache mesh + gcode + async lint for a plate record."""
    sess = hub.session_for_file_locked(pl.get("file"))
    xml_ov = sess.get_xml_overrides() if (sess is not None and sess.is_dirty()) else None
    if pl["has_mesh"] and pl["_loaded_mesh"] is None:
        try:
            loaded_m = assembly.load(pl["file"], plate_num=pl["plate_num"], xml_overrides=xml_ov)
            hub.ensure_mesh_poses(loaded_m)
            pl["_loaded_mesh"] = loaded_m
            if pl["object_count"] is None:
                pl["object_count"] = len({
                    str(p.get("object_id") or p.get("id"))
                    for p in (pl["_loaded_mesh"].get("parts") or [])
                })
        except Exception:
            pl["has_mesh"] = False
    # Auto-hydrate persisted disk slice cache for unchanged un-sliced source .3mfs across server restarts!
    if (not pl["has_gcode"]) and pl["_parsed_slice"] is None and pl.get("file") and os.path.isfile(pl["file"]):
        try:
            skey = hub.default_slice_key_for_plate(pl)
            hit = hub.lookup_disk_slice_cache(skey)
            if hit:
                cached_g, cached_meta = hit
                pl["_cached_gcode_path"] = cached_g
                pl["_cached_cli_res"] = cached_meta.get("cli")
                pl["_slice_printer_id"] = hub.orchestrator.selected_printer_id
                pl["has_gcode"] = True
        except Exception:
            pass
    if pl["has_gcode"] and pl["_parsed_slice"] is None:
        gcode_src = pl.get("_cached_gcode_path") or pl["file"]
        parsed = gc_parser.parse(gcode_src, plate=pl["plate_num"])
        pl["_parsed_slice"] = parsed
        seg_est = sum(len(ld.get("segs") or ()) for ld in (parsed.get("layers") or {}).values())
        if seg_est > 250_000:
            hub.schedule_background_lint(pl, parsed)
        else:
            rep = gc_lint.lint(parsed)
            if isinstance(rep, dict):
                rep = dict(rep)
                rep["status"] = "ready"
            pl["_lint_report"] = rep


def capture_active_plate_view_locked(hub):
    cur_id = hub.state.get("active_plate_id")
    if not cur_id:
        return
    cur_pl = next((x for x in hub.plates if x["id"] == cur_id), None)
    if cur_pl is None:
        return
    has_slice = bool(cur_pl.get("has_gcode") or cur_pl.get("_parsed_slice") is not None)
    cur_pl["view_state"] = {
        "layer": hub.state.get("layer") if has_slice else None,
        "seg_in_layer": hub.state.get("seg_in_layer") if has_slice else None,
        "camera_print": json.loads(json.dumps(hub.state.get("camera_print") or {"pos": None, "target": None, "fov": 38})),
        "top_2d": bool(hub.state.get("top_2d")),
        "plate_view": hub.state.get("plate_view"),
        "below_mode": "single" if hub.state.get("below_mode") == "single" else "solid",
        "color_mode": hub.state.get("color_mode") or "feature",
        "show_seams": bool(hub.state.get("show_seams", True)),
        "gcode_open": bool(hub.state.get("gcode_open", False)) if has_slice else False,
    }


def capture_active_assembly_view_locked(hub):
    proj_id = hub.state.get("active_project_id") or hub.state.get("assembly_project_id")
    if not proj_id:
        return
    hub.project_assembly_views[proj_id] = {
        "camera_assembly": json.loads(json.dumps(hub.state.get("camera_assembly") or {"pos": None, "target": None, "fov": 38})),
        "explode": float(hub.state.get("explode") or 0.0),
        "hidden_parts": list(hub.state.get("hidden_parts") or []),
        "palette": json.loads(json.dumps(hub.state.get("palette") or {})),
    }


def restore_assembly_view_locked(hub, proj_id, fallback_mesh=None):
    avs = default_assembly_view_state()
    saved = hub.project_assembly_views.get(proj_id) if proj_id else None
    if isinstance(saved, dict):
        if isinstance(saved.get("camera_assembly"), dict):
            avs["camera_assembly"] = json.loads(json.dumps(saved["camera_assembly"]))
        if saved.get("explode") is not None:
            avs["explode"] = float(saved["explode"])
        if isinstance(saved.get("hidden_parts"), list):
            avs["hidden_parts"] = list(saved["hidden_parts"])
        if isinstance(saved.get("palette"), dict):
            avs["palette"] = json.loads(json.dumps(saved["palette"]))
    if not avs["palette"] and isinstance(fallback_mesh, dict) and fallback_mesh.get("parts"):
        avs["palette"] = {
            p["id"]: {
                "name": p["name"],
                "hex": p["color_hex"],
                "finish": p["finish"],
                "filament": p.get("filament") or "",
                "ams_slot": None,
            }
            for p in fallback_mesh["parts"]
        }
    hub.state["camera_assembly"] = avs["camera_assembly"]
    hub.state["explode"] = avs["explode"]
    hub.state["hidden_parts"] = avs["hidden_parts"]
    hub.state["palette"] = avs["palette"]


def activate_plate_locked(hub, plate_id, preferred_view=None, bump_rev=True, explicit_plate_view=None, skip_load_if_assembly=True):
    pl = next((x for x in hub.plates if x["id"] == plate_id), None)
    if pl is None:
        return None
    prev_id = hub.state.get("active_plate_id")
    prev_proj = hub.state.get("active_project_id")
    next_proj = hub.plate_project_id_locked(pl)
    if prev_id and prev_id != plate_id:
        capture_active_plate_view_locked(hub)
    if prev_proj and prev_proj != next_proj:
        capture_active_assembly_view_locked(hub)
    # Never block hub.lock parsing uncached print-plate meshes/G-code when activating Assembly world;
    # Print world navigation preloads off-lock via preload_plate_off_lock().
    if not (skip_load_if_assembly and hub.state.get("world") == "assembly"):
        hub.ensure_plate_loaded(pl)
    hub.print_loaded_mesh = pl["_loaded_mesh"]
    hub.parsed_slice = pl["_parsed_slice"]
    hub.lint_report = pl["_lint_report"]
    hub.layer_cache = pl["_layer_cache"]
    hub.slice_3d_cache = pl["_slice_3d_cache"]
    hub.state["active_plate_id"] = pl["id"]
    hub.state["active_project_id"] = next_proj
    hub.state["print_file"] = pl["file"]
    hub.state["plate"] = pl["plate_num"]
    hub.state["has_slice"] = hub.parsed_slice is not None
    hub.state["slice_version"] = int(pl.get("slice_version") or 0)
    hub.state["has_assembly"] = bool(pl.get("has_mesh", True)) or (hub.print_loaded_mesh is not None)
    if next_proj != prev_proj:
        restore_assembly_view_locked(hub, next_proj, fallback_mesh=hub.print_loaded_mesh)

    # Always rebuild EVERY per-plate view field from canonical defaults + this plate's saved view_state
    # so zero state can ever bleed from the previously active plate.
    vs = default_plate_view_state()
    if isinstance(pl.get("view_state"), dict):
        vs.update(pl["view_state"])

    if hub.parsed_slice:
        lnums = hub.parsed_slice["layer_nums"]
        saved_lay = vs.get("layer")
        if saved_lay in lnums:
            hub.state["layer"] = saved_lay
        else:
            hub.state["layer"] = lnums[-1] if lnums else 1
        hub.state["seg_in_layer"] = vs.get("seg_in_layer")
        hub.state["viewport_2d"] = {"bbox": [round(v, 2) for v in hub.parsed_slice["bbox"]]}
    else:
        hub.state["layer"] = None
        hub.state["seg_in_layer"] = None
        hub.state["viewport_2d"] = {"bbox": None}

    cam_saved = vs.get("camera_print")
    if isinstance(cam_saved, dict) and cam_saved.get("pos"):
        hub.state["camera_print"] = json.loads(json.dumps(cam_saved))
    else:
        hub.state["camera_print"] = {"pos": None, "target": None, "fov": 38}
    hub.state["top_2d"] = bool(vs.get("top_2d"))
    hub.state["below_mode"] = "single" if vs.get("below_mode") == "single" else "solid"
    hub.state["color_mode"] = vs.get("color_mode") or "feature"
    hub.state["show_seams"] = bool(vs.get("show_seams", True))
    hub.state["gcode_open"] = bool(vs.get("gcode_open", False)) if hub.parsed_slice else False
    hub.state["selection"] = {"part_id": None, "finding_id": None, "point_mm": None}

    if preferred_view in ("3d_model", "3d_sliced", "overlay", "2d"):
        pv = preferred_view
    elif vs.get("plate_view") in ("3d_model", "3d_sliced", "overlay", "2d"):
        pv = vs["plate_view"]
    else:
        pv = "3d_sliced" if pl["has_gcode"] else "3d_model"
    hub.state["plate_view"] = pv
    sync_active_world_fields(hub, explicit_plate_view=explicit_plate_view)
    sync_camera_3d_from_world_locked(hub)
    if bump_rev:
        hub.bump_state_rev_locked()
    return pl


def resolve_target_plate_locked(hub, plate_id=None, project_id=None):
    if plate_id:
        pl = next((x for x in hub.plates if x["id"] == plate_id), None)
        if pl is None:
            raise KeyError("plate not found: %s" % plate_id)
        return pl
    if project_id:
        pid = str(project_id).strip()
        proj_plates = [x for x in hub.plates if hub.plate_project_id_locked(x) == pid]
        if not proj_plates:
            raise KeyError("project not found: %s" % pid)
        cur_id = hub.state.get("active_plate_id")
        cur_pl = next((x for x in proj_plates if x["id"] == cur_id), None)
        if cur_pl is not None:
            return cur_pl
        last_id = hub.project_last_plate_id.get(pid)
        last_pl = next((x for x in proj_plates if x["id"] == last_id), None) if last_id else None
        return last_pl or proj_plates[0]
    cur_id = hub.state.get("active_plate_id")
    return next((x for x in hub.plates if x["id"] == cur_id), None) or (hub.plates[0] if hub.plates else None)


def preload_plate_off_lock(hub, target_plate_id, skip_mesh_if_assembly=False, my_sel_seq=None):
    """Preload uncached mesh / G-code for `target_plate_id` outside hub.lock, fenced by `select_seq`."""
    with hub.lock:
        if my_sel_seq is None:
            hub.select_seq += 1
            my_sel_seq = hub.select_seq
        elif my_sel_seq != hub.select_seq:
            return {
                "my_sel_seq": my_sel_seq,
                "pre_mesh": None,
                "mesh_failed": False,
                "disk_hit": None,
                "pre_parsed": None,
                "pre_lint": None,
                "pre_defer_lint": False,
            }
        pl = next((x for x in hub.plates if x["id"] == target_plate_id), None)
        if pl is None:
            raise KeyError("plate not found: %s" % target_plate_id)
        need_mesh = bool((not skip_mesh_if_assembly) and pl["has_mesh"] and pl["_loaded_mesh"] is None)
        pl_file = pl["file"]
        pl_num = pl["plate_num"]
        pl_sess = hub.session_for_file_locked(pl_file)
        need_disk_check = bool((not skip_mesh_if_assembly) and (not pl["has_gcode"]) and pl["_parsed_slice"] is None and pl_file and os.path.isfile(pl_file))
        need_gcode = bool((not skip_mesh_if_assembly) and pl["has_gcode"] and pl["_parsed_slice"] is None)
        cached_gcode_path = pl.get("_cached_gcode_path")
        skey_for_disk = hub.default_slice_key_for_plate(pl) if (need_disk_check and not (pl_sess and pl_sess.is_dirty())) else None

    if pl_sess and pl_sess.is_dirty():
        pl_sess.flush_to_disk(wait=True)
        if need_disk_check:
            with hub.lock:
                pl_ref = next((x for x in hub.plates if x["id"] == target_plate_id), None)
                if pl_ref:
                    skey_for_disk = hub.default_slice_key_for_plate(pl_ref)

    pre_mesh = None
    mesh_failed = False
    if need_mesh:
        try:
            pre_mesh = assembly.load(pl_file, plate_num=pl_num)
            hub.ensure_mesh_poses(pre_mesh)
        except Exception:
            mesh_failed = True

    disk_hit = None
    if need_disk_check and skey_for_disk:
        try:
            disk_hit = hub.lookup_disk_slice_cache(skey_for_disk)
        except Exception:
            disk_hit = None
        if disk_hit:
            cached_gcode_path = disk_hit[0]
            need_gcode = True

    pre_parsed = None
    pre_lint = None
    pre_defer_lint = False
    if need_gcode:
        try:
            gcode_src = cached_gcode_path or pl_file
            pre_parsed = gc_parser.parse(gcode_src, plate=pl_num)
            seg_est = sum(len(ld.get("segs") or ()) for ld in (pre_parsed.get("layers") or {}).values())
            if seg_est > 250_000:
                pre_defer_lint = True
            else:
                rep = gc_lint.lint(pre_parsed)
                if isinstance(rep, dict):
                    rep = dict(rep)
                    rep["status"] = "ready"
                pre_lint = rep
        except Exception:
            pre_parsed = None

    return {
        "my_sel_seq": my_sel_seq,
        "pre_mesh": pre_mesh,
        "mesh_failed": mesh_failed,
        "disk_hit": disk_hit,
        "pre_parsed": pre_parsed,
        "pre_lint": pre_lint,
        "pre_defer_lint": pre_defer_lint,
    }


def apply_preload_result_locked(hub, target_plate_id, preload):
    pl = next((x for x in hub.plates if x["id"] == target_plate_id), None)
    if pl is None:
        return None
    pre_mesh = preload["pre_mesh"]
    if pre_mesh is not None and pl["_loaded_mesh"] is None:
        pl["_loaded_mesh"] = pre_mesh
        if pl["object_count"] is None:
            pl["object_count"] = len({
                str(p.get("object_id") or p.get("id"))
                for p in (pre_mesh.get("parts") or [])
            })
    elif preload["mesh_failed"] and pl["_loaded_mesh"] is None:
        pl["has_mesh"] = False
    disk_hit = preload["disk_hit"]
    if disk_hit and not pl["has_gcode"]:
        pl["_cached_gcode_path"] = disk_hit[0]
        pl["_cached_cli_res"] = disk_hit[1].get("cli")
        pl["_slice_printer_id"] = hub.orchestrator.selected_printer_id
        pl["has_gcode"] = True
    pre_parsed = preload["pre_parsed"]
    if pre_parsed is not None and pl["_parsed_slice"] is None:
        pl["_parsed_slice"] = pre_parsed
        if preload["pre_defer_lint"]:
            hub.schedule_background_lint(pl, pre_parsed)
        else:
            pl["_lint_report"] = preload["pre_lint"]
    return pl


def commit_nav_locked(
    hub,
    *,
    plate_id=None,
    project_id=None,
    world=None,
    plate_view=None,
    bump_seq=True,
    bump_rev=True,
    force_activate=False,
):
    """Atomically commit a navigation transition under `hub.lock`. Returns `(structural_changed, target_plate_id)`."""
    prev_plate = hub.state.get("active_plate_id")
    prev_proj = hub.state.get("active_project_id")
    prev_world = hub.state.get("world")
    pl = resolve_target_plate_locked(hub, plate_id=plate_id, project_id=project_id)
    if pl is None:
        sync_active_world_fields(hub)
        if bump_rev:
            hub.bump_state_rev_locked()
        return False, None

    if bump_seq:
        hub.select_seq += 1

    target_id = pl["id"]
    target_proj = hub.plate_project_id_locked(pl)
    next_world = world if world in ("print", "assembly") else prev_world
    explicit_pv = plate_view if plate_view in ("3d_model", "3d_sliced", "overlay", "2d") else None
    structural = (target_id != prev_plate) or (target_proj != prev_proj)
    need_print_rebind = bool(
        next_world == "print"
        and (
            (pl.get("has_mesh") and (hub.print_loaded_mesh is None or hub.print_loaded_mesh is not pl.get("_loaded_mesh")))
            or (pl.get("has_gcode") and (hub.parsed_slice is None or hub.parsed_slice is not pl.get("_parsed_slice")))
        )
    )

    if structural or force_activate or need_print_rebind or hub.state.get("active_plate_id") is None:
        if next_world in ("print", "assembly"):
            hub.state["world"] = next_world
        activate_plate_locked(
            hub,
            target_id,
            preferred_view=explicit_pv,
            bump_rev=False,
            explicit_plate_view=explicit_pv,
        )
    else:
        if next_world != prev_world:
            capture_active_plate_view_locked(hub)
            capture_active_assembly_view_locked(hub)
            hub.state["world"] = next_world
            hub.state["selection"] = {"part_id": None, "finding_id": None, "point_mm": None}
        if explicit_pv is not None:
            hub.state["plate_view"] = explicit_pv
        sync_active_world_fields(hub, explicit_plate_view=explicit_pv)
        if next_world != prev_world:
            sync_camera_3d_from_world_locked(hub)

    if bump_rev:
        hub.bump_state_rev_locked()
    return structural, target_id


def navigate(
    hub,
    *,
    project_id=None,
    plate_id=None,
    world=None,
    plate_view=None,
    source="browser",
    sync_printer=True,
):
    """Canonical atomic server navigation entrypoint for project, plate, world, and plate_view switches."""
    with hub.lock:
        target_pl = resolve_target_plate_locked(hub, plate_id=plate_id, project_id=project_id)
        if target_pl is None:
            return hub.snapshot_state()
        target_id = target_pl["id"]
        hub.select_seq += 1
        my_sel_seq = hub.select_seq
        eff_world = world if world in ("print", "assembly") else hub.state.get("world")
        need_preload = (
            eff_world != "assembly"
            and (
                (target_pl["has_mesh"] and target_pl["_loaded_mesh"] is None)
                or (target_pl["has_gcode"] and target_pl["_parsed_slice"] is None)
                or (not target_pl["has_gcode"] and target_pl["_parsed_slice"] is None and target_id != hub.state.get("active_plate_id"))
            )
        )

    if sync_printer:
        hub.sync_remembered_printer_for_plate(target_id)

    preload = None
    if need_preload:
        preload = preload_plate_off_lock(
            hub,
            target_id,
            skip_mesh_if_assembly=(eff_world == "assembly"),
            my_sel_seq=my_sel_seq,
        )

    with hub.lock:
        if preload is not None:
            pl_live = apply_preload_result_locked(hub, target_id, preload)
            if pl_live is None or my_sel_seq != hub.select_seq:
                return hub.snapshot_state()
        elif my_sel_seq != hub.select_seq or not any(x["id"] == target_id for x in hub.plates):
            return hub.snapshot_state()
        structural, _committed_pid = commit_nav_locked(
            hub,
            plate_id=target_id,
            world=world,
            plate_view=plate_view,
            bump_seq=False,
            bump_rev=True,
        )
        st = hub.snapshot_state()

    hub.broadcast("loaded" if structural else "state", st)
    hub.schedule_save_session(immediate=True)
    return st


def select_plate(hub, plate_id=None, project_id=None, world=None, plate_view=None):
    """Select a plate or project assembly atomically.

    Compatibility default: legacy plate-only calls (`plate_id` set, `world` omitted)
    default to `world="print"` matching prior `select_plate` behavior.
    """
    eff_world = world
    if eff_world is None and plate_id is not None:
        eff_world = "print"
    return navigate(
        hub,
        project_id=project_id,
        plate_id=plate_id,
        world=eff_world,
        plate_view=plate_view,
        source="browser",
        sync_printer=True,
    )


def remove_plates(hub, plate_ids):
    rem_ids = [str(x) for x in (plate_ids or []) if x]
    rem_set = set(rem_ids)
    if not rem_set:
        with hub.lock:
            return {"ok": True, "deleted": 0, "state": hub.snapshot_state()}
    for pid in rem_set:
        hub.orchestrator.cancel_slice(plate_id=pid)
    with hub.lock:
        to_remove = [pl for pl in hub.plates if pl["id"] in rem_set]
        if not to_remove:
            return {"ok": True, "deleted": 0, "state": hub.snapshot_state()}
        # If a deleted plate shares its .3mf file with other remaining plates, also remove it from
        # the working copy so future edits on that .3mf never resurrect the deleted plate.
        # If ALL plates of a .3mf are being removed, simply drop them from memory without touching disk (I1).
        by_file = {}
        removed_paths = set()
        for pl in to_remove:
            by_file.setdefault(pl["file"], []).append(pl)
            removed_paths.add(pl["file"])
            removed_paths.add(hub.plate_source_file_locked(pl))
        touched_sessions = []
        for fpath, group in by_file.items():
            remaining_same = [x for x in hub.plates if x["file"] == fpath and x["id"] not in rem_set]
            if remaining_same and fpath.lower().endswith(".3mf"):
                sess, _ = hub.ensure_plate_session_locked(group[0]["id"])
                sess.delete_plates([pl["plate_num"] for pl in group])
                touched_sessions.append(sess)

        was_active_removed = hub.state.get("active_plate_id") in rem_set
        hub.plates = [pl for pl in hub.plates if pl["id"] not in rem_set]
        for pid in rem_set:
            if hasattr(hub, "purge_manual_ams_picks_for_plate_locked"):
                hub.purge_manual_ams_picks_for_plate_locked(pid)
            else:
                hub.manual_ams_picks.pop(pid, None)
        hub.state["pins"] = [
            pin for pin in (hub.state.get("pins") or [])
            if not (pin.get("mode") in ("print", "slice") and pin.get("plate_id") in rem_set)
        ]
        for sess in touched_sessions:
            hub.sync_plates_after_edit_locked(sess, preferred_plate_num=None)

        fallback_pid = None
        if was_active_removed or (hub.state.get("active_plate_id") and not any(x["id"] == hub.state.get("active_plate_id") for x in hub.plates)):
            hub.select_seq += 1
            if hub.plates:
                fallback_pid = hub.plates[0]["id"]
                activate_plate_locked(hub, fallback_pid, bump_rev=False)
            else:
                hub.print_loaded_mesh = None
                hub.parsed_slice = None
                hub.lint_report = None
                hub.layer_cache = {}
                hub.slice_3d_cache = None
                hub.project_assembly_cache = None
                hub.state["active_plate_id"] = None
                hub.state["active_project_id"] = None
                hub.state["print_file"] = None
                hub.state["has_slice"] = False
                hub.state["has_assembly"] = False
                hub.state["world"] = "print"
                hub.state["plate_view"] = "3d_model"
        hub.prune_assembly_load_locks_locked(removed_paths)
        sync_active_world_fields(hub)
        hub.bump_state_rev_locked()
        st = hub.snapshot_state()
    if fallback_pid and hub.sync_remembered_printer_for_plate(fallback_pid):
        st = hub.snapshot_state()
    hub.broadcast("loaded", st)
    hub.schedule_save_session(immediate=True)
    return {"ok": True, "deleted": len(to_remove), "state": st}


def open_file(
    hub,
    path,
    mode=None,
    plate=None,
    world=None,
    append_plate=None,
    activate=True,
    plate_id=None,
    source_file=None,
    project_name=None,
    resume_working=True,
):
    raw_ap = os.path.abspath(os.path.expanduser(path))
    if not os.path.exists(raw_ap):
        raise FileNotFoundError("file not found: %s" % raw_ap)
    canonical_src = os.path.abspath(os.path.expanduser(source_file)) if source_file else raw_ap
    ap = raw_ap
    recovery_warning = None

    # Always resume a persisted working.3mf across EVERY world (print AND assembly) when resume_working=True,
    # so reopening an edited .3mf into Assembly never overwrites working.3mf or drops undo history!
    if (
        resume_working
        and ap.lower().endswith(".3mf")
        and os.path.basename(ap) != "working.3mf"
    ):
        _, det_wp = plate_ops.working_copy_path_for_source(canonical_src)
        if det_wp != ap and os.path.isfile(det_wp):
            try:
                plate_ops.recover_pending_journal(det_wp)
                threemf.validate_3mf_zip(det_wp)
                ap = det_wp
            except OSError as exc:
                recovery_warning = (
                    "Could not finalize crash recovery (disk full or I/O error: %s). "
                    "Opened original file; unsaved edits remain preserved in the recovery journal."
                ) % exc
                sys.stderr.write("[server] journal recovery OSError for %s: %s\n" % (det_wp, exc))
                ap = raw_ap
            except Exception:
                ap = raw_ap

    if ap.lower().endswith(".3mf"):
        try:
            plate_ops.recover_pending_journal(ap)
        except OSError as exc:
            recovery_warning = (
                "Could not finalize crash recovery (disk full or I/O error: %s). "
                "Opened original file; unsaved edits remain preserved in the recovery journal."
            ) % exc
            sys.stderr.write("[server] journal recovery OSError for %s: %s\n" % (ap, exc))
        except Exception as exc:
            sys.stderr.write("[server] journal recovery warning for %s: %s\n" % (ap, exc))
        threemf.validate_3mf_zip(ap)
        if not recovery_warning and plate_ops.has_persisted_undo_history(ap):
            with hub.lock:
                src_k = canonical_src if canonical_src != ap else hub.plate_source_map.get(ap, ap)
                if src_k not in hub.plate_sessions:
                    try:
                        sess = plate_ops.PlateWorkingSession(ap, on_save_state_change=hub.on_plate_save_state_change)
                        hub.plate_sessions[src_k] = sess
                        hub.plate_source_map[sess.working_path] = src_k
                    except Exception as exc:
                        sys.stderr.write("[server] undo history restore warning for %s: %s\n" % (ap, exc))
        elif canonical_src != ap:
            with hub.lock:
                hub.plate_source_map[ap] = canonical_src
    has_slice, has_asm = threemf.detect_capabilities(ap)
    if not has_slice and not has_asm:
        raise ValueError("unsupported file or empty 3MF: %s" % ap)

    inspected = assembly.inspect_3mf_plates(ap) if ap.lower().endswith(".3mf") else []
    want_mode = (mode or "").lower()
    want_world = (world or "").lower()
    is_gltf = ap.lower().endswith((".glb", ".gltf"))
    if want_world not in ("assembly", "print"):
        if is_gltf:
            want_world = "assembly"
        elif want_mode == "slice" or has_slice or len(inspected) > 1 or bool(append_plate):
            want_world = "print"
        else:
            want_world = "assembly"
    if want_world == "assembly" and not has_asm:
        want_world = "print"

    # Resolve omitted append_plate=None AFTER world inference:
    # assembly opens preserve existing open projects by default; print opens replace unless append_plate=True.
    eff_append = (want_world == "assembly") if append_plate is None else bool(append_plate)

    # Every opened file (.3mf, .stl, .obj, .glb, .gltf, STL dir) registers as a standard Project in hub.plates.
    plate_specs = inspected or [{
        "plate_num": 1,
        "name": os.path.splitext(os.path.basename(canonical_src))[0],
        "object_ids": None,
        "has_gcode": has_slice,
        "gcode_file": None,
        "thumb_file": None,
        "prediction_s": None,
        "weight_g": None,
        "object_count": None,
    }]

    proj_id = hub.project_id_for_source(canonical_src)
    with hub.lock:
        if not eff_append:
            hub.plates = []
        if project_name:
            hub.project_names[proj_id] = str(project_name).strip()
        used_ids = {x["id"] for x in hub.plates}
        added_ids = []
        for ps in plate_specs:
            existing = next(
                (
                    x for x in hub.plates
                    if (x["file"] == ap or hub.plate_source_file_locked(x) == canonical_src)
                    and x["plate_num"] == ps["plate_num"]
                ),
                None,
            )
            if existing is not None:
                added_ids.append(existing["id"])
                continue
            if plate_id and (plate is None or int(plate) == int(ps["plate_num"])) and plate_id not in used_ids:
                pid = str(plate_id)
            else:
                pid = hub.make_plate_id(ap, ps["plate_num"], existing_ids=used_ids)
            used_ids.add(pid)
            hub.plates.append({
                "id": pid,
                "project_id": proj_id,
                "source_file": canonical_src,
                "file": ap,
                "plate_num": ps["plate_num"],
                "name": ps["name"],
                "has_gcode": bool(ps["has_gcode"]),
                "has_mesh": has_asm,
                "thumb_file": ps.get("thumb_file"),
                "prediction_s": ps.get("prediction_s"),
                "weight_g": ps.get("weight_g"),
                "object_count": ps.get("object_count"),
                "_base_file_sig": hub.file_sig(canonical_src) or hub.file_sig(ap),
                "_loaded_mesh": None,
                "_parsed_slice": None,
                "_lint_report": None,
                "_layer_cache": {},
                "_slice_3d_cache": None,
            })
            added_ids.append(pid)

        # Restore any pins stashed when this project was previously closed
        stashed = hub.stashed_project_pins.pop(proj_id, None)
        if stashed:
            existing_pin_ids = {p.get("id") for p in (hub.state.get("pins") or [])}
            proj_plates = [x for x in hub.plates if hub.plate_project_id_locked(x) == proj_id]
            for sp in stashed:
                if sp.get("id") in existing_pin_ids:
                    continue
                sp_copy = dict(sp)
                pn = sp_copy.get("plate_num")
                match_pl = next((x for x in proj_plates if x["plate_num"] == pn), None) or (proj_plates[0] if proj_plates else None)
                if match_pl:
                    sp_copy["plate_id"] = match_pl["id"]
                    sp_copy["plate_file"] = match_pl["file"]
                    sp_copy["plate_num"] = match_pl["plate_num"]
                    sp_copy["project_id"] = proj_id
                hub.state["pins"].append(sp_copy)
                existing_pin_ids.add(sp_copy.get("id"))

        if not hub.restoring:
            proj_pl_count = sum(1 for x in hub.plates if hub.plate_project_id_locked(x) == proj_id)
            first_name = plate_specs[0].get("name") if plate_specs else ""
            disp_name = hub.project_display_name_locked(proj_id, canonical_src, fallback_plate_name=first_name)
            hub.record_recent_project_locked(canonical_src, name=disp_name, plate_count=proj_pl_count)

        target_id = added_ids[0] if added_ids else (hub.plates[0]["id"] if hub.plates else None)
        if plate is not None:
            match = next((x["id"] for x in hub.plates if (x["file"] == ap or hub.plate_source_file_locked(x) == canonical_src) and x["plate_num"] == int(plate)), None)
            if match:
                target_id = match

        if want_mode == "slice":
            pref_view = "2d"
        else:
            target_pl = next((x for x in hub.plates if x["id"] == target_id), None)
            pref_view = "3d_sliced" if (target_pl and target_pl["has_gcode"]) else "3d_model"

        if not hub.restoring or recovery_warning:
            hub.state["recovery_warning"] = recovery_warning
        if not activate:
            return None

        commit_nav_locked(
            hub,
            plate_id=target_id,
            world=want_world,
            plate_view=pref_view,
            bump_seq=True,
            bump_rev=True,
            force_activate=True,
        )
        st = hub.snapshot_state()
    if hub.sync_remembered_printer_for_plate(target_id):
        st = hub.snapshot_state()
    hub.broadcast("loaded", st)
    hub.schedule_save_session(immediate=True)
    return st


def resolve_project_id_locked(hub, project_id=None):
    pid = str(project_id or "").strip()
    if pid:
        return pid
    active_pid = str(hub.state.get("assembly_project_id") or "").strip()
    if active_pid:
        return active_pid
    ap = hub.state.get("active_plate_id")
    if ap:
        pl = next((x for x in hub.plates if x.get("id") == ap), None)
        if pl is not None:
            return str(hub.plate_project_id_locked(pl) or "").strip()
    return ""


def close_project(hub, project_id=None):
    """Close all plates of a project cleanly: flush working edits, stash its pins, prune load locks, keep files on disk."""
    with hub.lock:
        pid = resolve_project_id_locked(hub, project_id)
        if not pid:
            raise ValueError("project_id required")
        proj_plates = [pl for pl in hub.plates if hub.plate_project_id_locked(pl) == pid]
        if not proj_plates:
            return {"ok": True, "closed": 0, "state": hub.snapshot_state()}
        plate_ids = {pl["id"] for pl in proj_plates}
        src_file = hub.plate_source_file_locked(proj_plates[0])
        work_file = proj_plates[0]["file"]
        proj_files = {pl.get("file") for pl in proj_plates} | {src_file, work_file}
        sess = hub.session_for_file_locked(work_file)
        disp_name = hub.project_display_name_locked(pid, src_file, fallback_plate_name=proj_plates[0].get("name") or "")
        pl_count = len(proj_plates)

    # Flush any dirty XML edits to working.3mf BEFORE removing plates so zero edits are lost!
    if sess is not None and sess.is_dirty():
        sess.flush_to_disk(wait=True)
    for pl_id in plate_ids:
        hub.orchestrator.cancel_slice(plate_id=pl_id)

    with hub.lock:
        # Stash pins belonging to this project so they are hidden while closed and restored on reopen
        keep_pins = []
        stash_pins = list(hub.stashed_project_pins.get(pid) or [])
        stash_ids = {p.get("id") for p in stash_pins}
        for pin in (hub.state.get("pins") or []):
            belongs = (
                pin.get("mode") in ("print", "slice")
                and (pin.get("plate_id") in plate_ids or pin.get("project_id") == pid)
            )
            if belongs:
                if pin.get("id") not in stash_ids:
                    p_copy = dict(pin)
                    p_copy["project_id"] = pid
                    stash_pins.append(p_copy)
                    stash_ids.add(pin.get("id"))
            else:
                keep_pins.append(pin)
        if stash_pins:
            hub.stashed_project_pins[pid] = stash_pins
        hub.state["pins"] = keep_pins

        hub.record_recent_project_locked(src_file, name=disp_name, plate_count=pl_count)

        was_active = hub.state.get("active_plate_id") in plate_ids
        hub.plates = [pl for pl in hub.plates if pl["id"] not in plate_ids]
        for pl_id in plate_ids:
            if hasattr(hub, "purge_manual_ams_picks_for_plate_locked"):
                hub.purge_manual_ams_picks_for_plate_locked(pl_id)
            else:
                hub.manual_ams_picks.pop(pl_id, None)

        if was_active or (hub.state.get("active_plate_id") and not any(x["id"] == hub.state.get("active_plate_id") for x in hub.plates)):
            hub.select_seq += 1
            if hub.plates:
                activate_plate_locked(hub, hub.plates[0]["id"], bump_rev=False)
            else:
                hub.print_loaded_mesh = None
                hub.parsed_slice = None
                hub.lint_report = None
                hub.layer_cache = {}
                hub.slice_3d_cache = None
                hub.project_assembly_cache = None
                hub.state["active_plate_id"] = None
                hub.state["active_project_id"] = None
                hub.state["print_file"] = None
                hub.state["has_slice"] = False
                hub.state["has_assembly"] = False
                hub.state["world"] = "print"
                hub.state["plate_view"] = "3d_model"
        # Prune closed project AFTER fallback activation so capture_active_assembly_view_locked
        # cannot re-insert the closed project's view state!
        hub.project_assembly_views.pop(pid, None)
        hub.project_last_plate_id.pop(pid, None)
        hub.prune_assembly_load_locks_locked(proj_files)
        sync_active_world_fields(hub)
        hub.bump_state_rev_locked()
        st = hub.snapshot_state()
    hub.broadcast("loaded", st)
    hub.schedule_save_session(immediate=True)
    return {"ok": True, "closed": len(plate_ids), "project_id": pid, "state": st}


def revert_project(hub, project_id=None):
    """Discard working copy edits for a project and reload cleanly from its untouched source file."""
    with hub.lock:
        pid = resolve_project_id_locked(hub, project_id)
        if not pid:
            raise ValueError("project_id required")
        proj_plates = [pl for pl in hub.plates if hub.plate_project_id_locked(pl) == pid]
        if not proj_plates:
            raise KeyError("project not found: %s" % pid)
        src_file = hub.plate_source_file_locked(proj_plates[0])
        work_file = proj_plates[0]["file"]
        if not src_file or not os.path.isfile(src_file):
            raise FileNotFoundError("original source file not found: %s" % src_file)
        if src_file == work_file:
            return {"ok": True, "reverted": False, "state": hub.snapshot_state()}
        plate_ids = {pl["id"] for pl in proj_plates}
        sess = hub.plate_sessions.pop(src_file, None)
        if sess is not None:
            hub.plate_source_map.pop(sess.working_path, None)
        hub.plate_source_map.pop(work_file, None)
        hub.project_assembly_cache = None
    for pl_id in plate_ids:
        hub.orchestrator.cancel_slice(plate_id=pl_id)
    plate_ops.clear_working_copy_for_source(src_file)
    with hub.lock:
        hub.plates = [pl for pl in hub.plates if pl["id"] not in plate_ids]
        hub.project_assembly_cache = None
        hub.prune_assembly_load_locks_locked([work_file, src_file])
    st = hub.open_file(src_file, world="print", append_plate=bool(hub.plates), activate=True, resume_working=False)
    return {"ok": True, "reverted": True, "project_id": pid, "state": st}


def rename_project(hub, project_id, name):
    clean = str(name or "").strip()[:80]
    if not clean:
        raise ValueError("project_id and name required")
    with hub.lock:
        pid = resolve_project_id_locked(hub, project_id)
        if not pid:
            raise ValueError("project_id and name required")
        hub.project_names[pid] = clean
        for r in hub.recent_projects:
            if r.get("project_id") == pid:
                r["name"] = clean
        sync_active_world_fields(hub)
        hub.bump_state_rev_locked()
        st = hub.snapshot_state()
    hub.broadcast("state", st)
    hub.schedule_save_session(immediate=True)
    return {"ok": True, "project_id": pid, "name": clean, "state": st}
