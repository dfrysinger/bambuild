"""Session persistence, recent projects, favorite folders, and host filesystem browsing.

Extracted from `workspace/server.py` as module-level functions operating on a
`WorkspaceHub` instance (`hub`) without importing `workspace.server`.
"""
import copy
import json
import os
import threading
import time
import uuid

from bambu_core import slicer_engines
from workspace import assembly, http_routes, plate_ops

HostPathDeniedError = http_routes.HostPathDeniedError
_SAVE_IO_LOCK = threading.Lock()


def schedule_save_session(hub, immediate=False):
    if not hub._persist_path or hub._restoring:
        return
    if immediate:
        if hub._save_timer is not None:
            hub._save_timer.cancel()
            hub._save_timer = None
        hub.save_session()
        return
    if hub._save_timer is not None:
        hub._save_timer.cancel()
    t = threading.Timer(0.45, hub.save_session)
    t.daemon = True
    hub._save_timer = t
    t.start()


def save_session(hub, strict=False):
    if not hub._persist_path or hub._restoring:
        return
    with hub.lock:
        path = hub._persist_path
        if not path or hub._restoring:
            return
        hub._capture_active_plate_view_locked()
        hub._capture_active_assembly_view_locked()
        active_pl = next((x for x in hub.plates if x["id"] == hub.state.get("active_plate_id")), None)
        data = copy.deepcopy({
            "plates": [
                {
                    "id": pl["id"],
                    "file": pl["file"],
                    "source_file": hub._plate_source_file_locked(pl),
                    "plate_num": pl["plate_num"],
                    "printer_id": pl.get("printer_id"),
                    "view_state": pl.get("view_state"),
                }
                for pl in hub.plates
            ],
            "project_names": dict(hub.project_names),
            "project_printers": dict(hub.project_printers),
            "project_assembly_views": dict(hub.project_assembly_views),
            "recent_projects": list(hub.recent_projects[:20]),
            "favorite_folders": list(hub.favorite_folders[:10]),
            "last_browse_dir": hub.last_browse_dir,
            "stashed_project_pins": hub.stashed_project_pins,
            "active_project_id": hub.state.get("active_project_id"),
            "active_plate_file": active_pl["file"] if active_pl else None,
            "active_plate_num": active_pl["plate_num"] if active_pl else None,
            "world": hub.state.get("world"),
            "plate_view": hub.state.get("plate_view"),
            "layer": hub.state.get("layer"),
            "seg_in_layer": hub.state.get("seg_in_layer"),
            "color_mode": hub.state.get("color_mode"),
            "show_ghost": hub.state.get("show_ghost"),
            "show_seams": hub.state.get("show_seams"),
            "show_travels": hub.state.get("show_travels"),
            "below_mode": hub.state.get("below_mode"),
            "top_2d": hub.state.get("top_2d"),
            "gcode_open": hub.state.get("gcode_open"),
            "camera_3d": hub.state.get("camera_3d"),
            "camera_assembly": hub.state.get("camera_assembly"),
            "camera_print": hub.state.get("camera_print"),
            "explode": hub.state.get("explode"),
            "hidden_parts": hub.state.get("hidden_parts"),
            "palette": hub.state.get("palette"),
            "pins": hub.state.get("pins"),
            "pin_seq": hub._pin_seq,
            "manual_ams_picks": hub._manual_ams_picks,
            "slicer_engine": hub.state.get("slicer_engine") or slicer_engines.DEFAULT_ENGINE_ID,
            "orchestrator": hub.orchestrator.export_persisted_state(),
        })
        save_seq = int(getattr(hub, "_save_seq", 0)) + 1
        hub._save_seq = save_seq
    io_lock = getattr(hub, "_save_io_lock", None) or _SAVE_IO_LOCK
    tmp = None
    with io_lock:
        if save_seq < int(getattr(hub, "_last_saved_seq", 0)):
            return
        try:
            os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
            tmp = "%s.tmp.%d.%d.%s" % (path, os.getpid(), threading.get_ident(), uuid.uuid4().hex[:8])
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, separators=(",", ":"))
            os.replace(tmp, path)
            tmp = None
            hub._last_saved_seq = save_seq
        except Exception:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            if strict:
                raise


def restore_session(hub):
    path = hub._persist_path
    if not path or not os.path.isfile(path):
        return False
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return False
    saved_eng = data.get("slicer_engine")
    restored_eng = slicer_engines.DEFAULT_ENGINE_ID
    if isinstance(saved_eng, str) and saved_eng.strip():
        try:
            eng_rec = slicer_engines.get_slicer_engine(saved_eng.strip())
            if eng_rec.get("available") or eng_rec["id"] == slicer_engines.DEFAULT_ENGINE_ID:
                restored_eng = eng_rec["id"]
        except ValueError:
            restored_eng = slicer_engines.DEFAULT_ENGINE_ID
    hub._restoring = True
    try:
        with hub.lock:
            hub.state["recovery_warning"] = None
            hub.state["slicer_engine"] = restored_eng
            if isinstance(data.get("project_names"), dict):
                hub.project_names = {str(k): str(v) for k, v in data["project_names"].items() if k and v}
            if isinstance(data.get("project_printers"), dict):
                hub.project_printers = {str(k): str(v) for k, v in data["project_printers"].items() if k and v}
            if isinstance(data.get("project_assembly_views"), dict):
                hub.project_assembly_views = {
                    str(k): json.loads(json.dumps(v))
                    for k, v in data["project_assembly_views"].items()
                    if k and isinstance(v, dict)
                }
            if isinstance(data.get("recent_projects"), list):
                hub.recent_projects = [dict(r) for r in data["recent_projects"][:20] if isinstance(r, dict) and r.get("path")]
            if isinstance(data.get("favorite_folders"), list):
                hub.favorite_folders = [dict(f) for f in data["favorite_folders"][:10] if isinstance(f, dict) and f.get("path")]
            if isinstance(data.get("last_browse_dir"), str) and data["last_browse_dir"]:
                hub.last_browse_dir = data["last_browse_dir"]
            if isinstance(data.get("stashed_project_pins"), dict):
                hub.stashed_project_pins = {
                    str(k): [dict(p) for p in v if isinstance(p, dict)]
                    for k, v in data["stashed_project_pins"].items()
                    if isinstance(v, list)
                }
        legacy_asm_file = data.get("assembly_file")
        plates = data.get("plates") or []
        loaded_any_plate = False
        old_plate_id_map = {}
        migrated_plate_ids = False
        for idx, pl in enumerate(plates):
            pf = pl.get("file")
            if pf and os.path.exists(pf):
                try:
                    saved_id = str(pl.get("id") or "")
                    stable_id = saved_id if hub._is_stable_plate_id(saved_id) else None
                    saved_src = pl.get("source_file") or pf
                    # Register plate stubs lazily without parsing all 16 plates' meshes/G-code up front!
                    hub.open_file(
                        pf, world="print", plate=pl.get("plate_num"),
                        append_plate=loaded_any_plate, activate=False,
                        plate_id=stable_id, source_file=saved_src, resume_working=False,
                    )
                    loaded_any_plate = True
                    with hub.lock:
                        match_p = next((x for x in reversed(hub.plates) if x["file"] == os.path.abspath(pf) and (pl.get("plate_num") is None or x["plate_num"] == pl.get("plate_num"))), None)
                        if match_p is not None:
                            if saved_id:
                                old_plate_id_map[saved_id] = match_p["id"]
                                if saved_id != match_p["id"]:
                                    migrated_plate_ids = True
                            if pl.get("printer_id"):
                                match_p["printer_id"] = str(pl["printer_id"])
                            if isinstance(pl.get("view_state"), dict):
                                vs_clean = json.loads(json.dumps(pl["view_state"]))
                                if not match_p.get("has_gcode"):
                                    vs_clean["layer"] = None
                                    vs_clean["seg_in_layer"] = None
                                match_p["view_state"] = vs_clean
                except Exception:
                    pass

        # Legacy upgrade: if an old session.json had ONLY "assembly_file" and zero plates, open it once as a normal Project.
        # If plates exist, ignore legacy "assembly_file" AND discard its top-level ghost assembly view fields!
        ignored_legacy_asm = bool(legacy_asm_file and loaded_any_plate)
        if not loaded_any_plate and legacy_asm_file and os.path.exists(legacy_asm_file):
            try:
                hub.open_file(legacy_asm_file, world="assembly", append_plate=False, activate=False, resume_working=True)
                loaded_any_plate = bool(hub.plates)
            except Exception:
                pass

        with hub.lock:
            act_file = data.get("active_plate_file")
            act_num = data.get("active_plate_num")
            target_pl = None
            matched_saved_active = False
            if act_file and hub.plates:
                target_pl = next((x for x in hub.plates if x["file"] == act_file and (act_num is None or x["plate_num"] == act_num)), None)
                matched_saved_active = target_pl is not None
            if target_pl is None and hub.plates:
                target_pl = hub.plates[-1]
            saved_world = data.get("world") if data.get("world") in ("print", "assembly") else "print"
            if target_pl is not None:
                hub._commit_nav_locked(
                    plate_id=target_pl["id"],
                    world=saved_world,
                    plate_view=(data.get("plate_view") if matched_saved_active else None),
                    bump_seq=False,
                    bump_rev=False,
                )
            skip_keys = set()
            if not matched_saved_active and loaded_any_plate:
                # Active plate file was missing on disk and we fell back to a different plate:
                # preserve the fallback plate's own saved view_state instead of overlaying the missing plate's top-level view!
                skip_keys.update((
                    "plate_view", "layer", "seg_in_layer", "color_mode",
                    "show_ghost", "show_seams", "show_travels", "below_mode", "top_2d",
                    "gcode_open", "camera_print", "camera_3d",
                ))
            if ignored_legacy_asm:
                # Discard ghost standalone assembly view fields so they never pollute the active project!
                skip_keys.update(("explode", "hidden_parts", "camera_assembly"))
                if saved_world == "assembly":
                    skip_keys.add("camera_3d")
            has_proj_asm_views = isinstance(data.get("project_assembly_views"), dict) and bool(data["project_assembly_views"])
            if has_proj_asm_views:
                # Per-project assembly views are authoritative over top-level legacy mirrors
                skip_keys.update(("explode", "hidden_parts", "camera_assembly"))
            for k in (
                "plate_view", "layer", "seg_in_layer", "color_mode",
                "show_ghost", "show_seams", "show_travels", "below_mode", "top_2d",
                "gcode_open", "camera_3d", "camera_assembly", "camera_print",
                "explode", "hidden_parts",
            ):
                if k in skip_keys:
                    continue
                if k in data and data[k] is not None:
                    hub.state[k] = data[k]
            if not ignored_legacy_asm and not has_proj_asm_views and isinstance(data.get("palette"), dict) and data["palette"]:
                if not hub.state.get("assembly_is_project"):
                    merged = dict(hub.state.get("palette") or {})
                    merged.update(data["palette"])
                    hub.state["palette"] = merged
            if isinstance(data.get("pins"), list):
                remapped_pins = []
                for pin in data["pins"]:
                    if not isinstance(pin, dict):
                        continue
                    p_copy = dict(pin)
                    if p_copy.get("mode") in ("print", "slice"):
                        match_p = None
                        pf = p_copy.get("plate_file")
                        pn = p_copy.get("plate_num")
                        if pf:
                            apf = os.path.abspath(pf)
                            match_p = next((x for x in hub.plates if x["file"] == apf and (pn is None or x["plate_num"] == pn)), None)
                        if match_p is None and p_copy.get("plate_id"):
                            mapped_id = old_plate_id_map.get(str(p_copy["plate_id"])) or str(p_copy["plate_id"])
                            match_p = next((x for x in hub.plates if x["id"] == mapped_id), None)
                        if match_p is not None:
                            p_copy["plate_id"] = match_p["id"]
                            p_copy["plate_file"] = match_p["file"]
                            p_copy["plate_num"] = match_p["plate_num"]
                            p_copy["plate_name"] = match_p.get("name") or p_copy.get("plate_name") or ""
                    remapped_pins.append(p_copy)
                hub.state["pins"] = remapped_pins
            if isinstance(data.get("pin_seq"), int):
                hub._pin_seq = max(hub._pin_seq, data["pin_seq"])
            if isinstance(data.get("manual_ams_picks"), dict):
                valid_pids = {x["id"] for x in hub.plates}
                restored_picks = {}
                for raw_pid, slot_map in data["manual_ams_picks"].items():
                    if not isinstance(slot_map, dict):
                        continue
                    mapped_pid = old_plate_id_map.get(str(raw_pid), str(raw_pid))
                    if mapped_pid in valid_pids:
                        restored_picks[mapped_pid] = {str(k): str(v).upper() for k, v in slot_map.items()}
                hub._manual_ams_picks = restored_picks
            hub._enforce_nav_invariants_locked()
            hub._sync_active_world_fields()
            hub._sync_camera_3d_from_world_locked()
            hub._bump_state_rev_locked()
    finally:
        hub._restoring = False
    if migrated_plate_ids or ignored_legacy_asm:
        hub._schedule_save_session(immediate=True)
    if isinstance(data.get("orchestrator"), dict):
        try:
            hub.orchestrator.recover_orphaned_jobs(data["orchestrator"])
        except Exception:
            pass
    act_pid = hub.state.get("active_plate_id")
    if act_pid:
        hub._sync_remembered_printer_for_plate(act_pid)
    return True


def record_recent_project_locked(hub, src_path, name=None, plate_count=None):
    if not src_path:
        return
    ap = os.path.abspath(os.path.expanduser(src_path))
    pid = hub._project_id_for_source(ap)
    prev = next((r for r in hub.recent_projects if os.path.abspath(r.get("path", "")) == ap), None)
    disp = name or hub.project_names.get(pid) or (prev.get("name") if prev else None) or hub._default_project_name(ap)
    entry = {
        "path": ap,
        "project_id": pid,
        "name": disp,
        "dir": os.path.dirname(ap),
        "last_opened": int(time.time()),
        "plate_count": int(plate_count) if plate_count is not None else (prev.get("plate_count") if prev else None),
    }
    hub.recent_projects = [r for r in hub.recent_projects if os.path.abspath(r.get("path", "")) != ap]
    hub.recent_projects.insert(0, entry)
    hub.recent_projects = hub.recent_projects[:hub.MAX_RECENT_PROJECTS]


def list_recent_projects(hub):
    with hub.lock:
        open_srcs = {hub._plate_source_file_locked(pl) for pl in hub.plates}
        items = []
        for r in hub.recent_projects:
            ap = os.path.abspath(os.path.expanduser(r.get("path") or ""))
            if not ap:
                continue
            exists = os.path.isfile(ap)
            pid = r.get("project_id") or hub._project_id_for_source(ap)
            _, det_wp = plate_ops.working_copy_path_for_source(ap) if ap.lower().endswith(".3mf") else ("", "")
            has_edits = bool(det_wp and det_wp != ap and os.path.isfile(det_wp))
            items.append({
                "path": ap,
                "project_id": pid,
                "name": hub.project_names.get(pid) or r.get("name") or hub._default_project_name(ap),
                "dir": os.path.dirname(ap),
                "last_opened": r.get("last_opened"),
                "plate_count": r.get("plate_count"),
                "exists": exists or has_edits,
                "is_open": ap in open_srcs,
                "has_working_edits": has_edits,
            })
    return {"ok": True, "recent": items}


def remove_recent_project(hub, path):
    ap = os.path.abspath(os.path.expanduser(path or ""))
    with hub.lock:
        hub.recent_projects = [r for r in hub.recent_projects if os.path.abspath(os.path.expanduser(r.get("path") or "")) != ap]
    hub._schedule_save_session(immediate=True)
    return hub.list_recent_projects()


def fs_presets():
    home = os.path.expanduser("~")
    cands = [
        ("Home", home),
        ("Downloads", os.path.join(home, "Downloads")),
        ("Desktop", os.path.join(home, "Desktop")),
        ("Documents", os.path.join(home, "Documents")),
    ]
    return [{"label": lbl, "path": os.path.abspath(p)} for lbl, p in cands if os.path.isdir(p)]


def fs_list(hub, raw_path=None):
    home = os.path.realpath(os.path.abspath(os.path.expanduser("~")))
    if raw_path:
        target = hub.validate_host_path(raw_path, purpose="list")
    else:
        with hub.lock:
            cand = hub.last_browse_dir
        target = home
        if cand and os.path.isdir(cand):
            try:
                target = hub.validate_host_path(cand, purpose="list")
            except HostPathDeniedError:
                target = home
    if not os.path.isdir(target):
        raise FileNotFoundError("folder not found: %s" % target)

    with hub.lock:
        open_srcs = {hub._plate_source_file_locked(pl) for pl in hub.plates}
        favs = [dict(f) for f in hub.favorite_folders[:hub.MAX_FAVORITE_FOLDERS]]

    dirs = []
    files = []
    scan_err = [None]
    done_ev = threading.Event()

    def _do_scan():
        try:
            with os.scandir(target) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith("."):
                        continue
                    try:
                        st = entry.stat()
                    except OSError:
                        continue
                    full = os.path.abspath(entry.path)
                    if entry.is_dir():
                        dirs.append({"name": name, "path": full, "mtime": int(st.st_mtime)})
                    elif entry.is_file():
                        ext = os.path.splitext(name)[1].lower()
                        if ext in hub.SUPPORTED_PROJECT_EXTS:
                            files.append({
                                "name": name,
                                "path": full,
                                "ext": ext,
                                "size": int(st.st_size),
                                "mtime": int(st.st_mtime),
                                "is_open": full in open_srcs,
                            })
        except PermissionError:
            scan_err[0] = "Permission denied for %s — grant folder access on the host computer." % target
        except OSError as exc:
            scan_err[0] = str(exc)
        finally:
            done_ev.set()

    t_scan = threading.Thread(target=_do_scan, daemon=True)
    t_scan.start()
    if not done_ev.wait(2.5):
        scan_err[0] = "Waiting for macOS permission on %s — approve the access prompt on the host Mac or choose another folder." % target

    if scan_err[0] is None:
        with hub.lock:
            hub.last_browse_dir = target
        hub._schedule_save_session(immediate=False)

    dirs.sort(key=lambda d: d["name"].lower())
    files.sort(key=lambda f: (-f["mtime"], f["name"].lower()))
    parent = os.path.dirname(target)
    if parent == target:
        parent = None
    fav_paths = {os.path.realpath(os.path.abspath(os.path.expanduser(f["path"]))) for f in favs}
    return {
        "ok": True,
        "path": target,
        "parent": parent,
        "home": home,
        "presets": hub._fs_presets(),
        "favorites": favs,
        "max_favorites": hub.MAX_FAVORITE_FOLDERS,
        "is_favorite": target in fav_paths,
        "dirs": dirs,
        "files": files,
        "folder_error": scan_err[0],
    }


def fs_list_favorites(hub):
    with hub.lock:
        favs = [dict(f) for f in hub.favorite_folders[:hub.MAX_FAVORITE_FOLDERS]]
    return {"ok": True, "favorites": favs, "max_favorites": hub.MAX_FAVORITE_FOLDERS}


def fs_add_favorite(hub, raw_path, label=None):
    ap = hub.validate_host_path(raw_path, purpose="list")
    if not ap or not os.path.isdir(ap):
        raise FileNotFoundError("folder not found: %s" % (raw_path or ""))
    lbl = str(label or "").strip() or os.path.basename(ap) or ap
    with hub.lock:
        existing = next(
            (f for f in hub.favorite_folders if os.path.realpath(os.path.abspath(os.path.expanduser(f["path"]))) == ap),
            None,
        )
        if existing is not None:
            existing["label"] = lbl
        else:
            if len(hub.favorite_folders) >= hub.MAX_FAVORITE_FOLDERS:
                raise ValueError("maximum of %d favorite folders reached" % hub.MAX_FAVORITE_FOLDERS)
            hub.favorite_folders.append({"path": ap, "label": lbl})
        favs = [dict(f) for f in hub.favorite_folders]
    hub._schedule_save_session(immediate=True)
    return {"ok": True, "favorites": favs, "max_favorites": hub.MAX_FAVORITE_FOLDERS}


def fs_remove_favorite(hub, raw_path):
    ap = os.path.realpath(os.path.abspath(os.path.expanduser(str(raw_path or "").strip())))
    with hub.lock:
        hub.favorite_folders = [
            f for f in hub.favorite_folders
            if os.path.realpath(os.path.abspath(os.path.expanduser(f.get("path") or ""))) != ap
        ]
        favs = [dict(f) for f in hub.favorite_folders]
    hub._schedule_save_session(immediate=True)
    return {"ok": True, "favorites": favs, "max_favorites": hub.MAX_FAVORITE_FOLDERS}
