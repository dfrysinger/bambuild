"""Assembly caching, XML pose sync, thumbnails, mating/features, edits, and headless 3D render.

Extracted from `workspace/server.py` as module-level functions operating on a
`WorkspaceHub` instance (`hub`) without importing `workspace.server`.
"""
import copy
import os
import threading
import xml.etree.ElementTree as ET

from workspace import (
    assembly,
    assembly_geom,
    filaments,
    layout,
    plate_thumbs,
    threemf,
)


def resolve_assembly_record(hub, expected_project_id=None):
    """Atomically resolve `(loaded_asm, project_id, project_name, asm_file, is_3mf_project)` for the active assembly.

    Returns:
      - `(loaded, proj_id, proj_name, asm_f, is_3mf)` on success
      - `("conflict", None, None, None, False)` when `expected_project_id` does not match the active assembly
      - `(None, None, None, None, False)` when no assembly is available
    """
    exp_pid = str(expected_project_id or "").strip() or None

    def _read_active_locked():
        asm_f, asm_pid, asm_pname, is_non_3mf = hub._active_assembly_source_locked()
        if not asm_f:
            return None, None, None, False, None, None
        sess = hub._session_for_file_locked(asm_f)
        xml_ov = sess.get_xml_overrides() if sess is not None else None
        cache_key = (
            asm_f,
            getattr(sess, "session_uid", "") if sess else "",
            int(sess.geometry_rev) if sess else 1,
            int(sess.layout_rev) if sess else 0,
            "" if sess else hub._file_sig(asm_f),
        )
        return asm_f, asm_pid, asm_pname, (not is_non_3mf), xml_ov, cache_key

    with hub.lock:
        asm_f, asm_pid, asm_pname, is_3mf, xml_ov, cache_key = _read_active_locked()
        if not asm_f:
            if exp_pid:
                return ("conflict", None, None, None, False)
            return (hub.print_loaded_mesh, None, None, None, False)
        if exp_pid and str(asm_pid or "") != exp_pid:
            return ("conflict", None, None, None, False)
        if hub._project_assembly_cache is not None and hub._project_assembly_cache[0] == cache_key:
            return (hub._project_assembly_cache[1], asm_pid, asm_pname, asm_f, is_3mf)
        locks_map = getattr(hub, "_assembly_load_locks", None)
        if locks_map is None:
            per_file_lock = hub._assembly_load_lock
        else:
            per_file_lock = locks_map.get(asm_f)
            if per_file_lock is None:
                per_file_lock = threading.Lock()
                locks_map[asm_f] = per_file_lock

    # Per-file lock allows switching away from a slow 60MB 3MF to a fast project immediately
    # without blocking behind the abandoned parse, while deduplicating concurrent requests for the same file.
    with per_file_lock:
        with hub.lock:
            asm_f, asm_pid, asm_pname, is_3mf, xml_ov, cache_key = _read_active_locked()
            if not asm_f:
                if exp_pid:
                    return ("conflict", None, None, None, False)
                return (hub.print_loaded_mesh, None, None, None, False)
            if exp_pid and str(asm_pid or "") != exp_pid:
                return ("conflict", None, None, None, False)
            if hub._project_assembly_cache is not None and hub._project_assembly_cache[0] == cache_key:
                return (hub._project_assembly_cache[1], asm_pid, asm_pname, asm_f, is_3mf)
        loaded = assembly.load(asm_f, use_assemble=True, xml_overrides=xml_ov)
        with hub.lock:
            # Final active-project check under hub.lock after off-lock load so a mid-lookup switch
            # returns HTTP 409 Conflict instead of serving stale bytes or overwriting the newly active cache!
            cur_f, cur_pid, cur_pname, cur_non_3mf = hub._active_assembly_source_locked()
            if exp_pid and str(cur_pid or "") != exp_pid:
                return ("conflict", None, None, None, False)
            if cur_f == asm_f and cur_pid == asm_pid:
                hub._project_assembly_cache = (cache_key, loaded)
                return (loaded, cur_pid, cur_pname, cur_f, not cur_non_3mf)
            return (loaded, asm_pid, asm_pname, asm_f, is_3mf)


def ensure_project_assembly(hub, expected_project_id=None):
    """Lazily load and cache the active project's Bambu Studio `<assemble>` 3D view.

    Parses outside `hub.lock` so the HTTP server stays responsive while loading multi-plate 3MFs.
    """
    loaded, _, _, _, _ = resolve_assembly_record(hub, expected_project_id=expected_project_id)
    if loaded == "conflict":
        return None
    return loaded


def assembly_thumb_key_locked(hub):
    asm_f, asm_pid, _, _ = hub._active_assembly_source_locked()
    if not asm_f:
        return None
    sess = hub._session_for_file_locked(asm_f)
    return (
        "project",
        asm_pid,
        asm_f,
        str(getattr(sess, "session_uid", "") or "") if sess else "",
        int(sess.geometry_rev) if sess else 1,
        int(sess.layout_rev) if sess else 0,
        "" if sess else hub._file_sig(asm_f),
    )


def assembly_thumb(hub, project_id=None):
    """Return a cached isometric 3D PNG thumbnail of the active or named project's Assembly.

    Uses RAM + disk cache (~2ms across restarts) and fast embedded .3mf cover PNG fallback for
    heavy inactive projects (>1.5MB) so opening the project list NEVER triggers multi-second
    XML mesh parses across 10+ background projects.
    """
    with hub.lock:
        active_proj_id = hub.state.get("assembly_project_id")
        use_active = (not project_id) or (project_id == active_proj_id)
        other_file = None
        other_xml_ov = None
        other_thumb_file = None
        other_cached_pl_thumb = None
        if use_active:
            if not hub.state.get("has_assembly_world"):
                return None
            sig = hub._assembly_thumb_key_locked()
            if sig is None:
                return None
            cached = hub._assembly_thumb_cache.get(sig)
            if cached is not None:
                return cached
        else:
            pl = next((x for x in hub.plates if hub._plate_project_id_locked(x) == project_id), None)
            if not pl:
                return None
            other_file = pl["file"]
            other_thumb_file = pl.get("thumb_file")
            other_cached_pl_thumb = pl.get("_generated_thumb")
            sess = hub._session_for_file_locked(other_file)
            other_xml_ov = sess.get_xml_overrides() if sess is not None else None
            sig = (
                "project",
                other_file,
                str(getattr(sess, "session_uid", "") or "") if sess else "",
                int(sess.geometry_rev) if sess else 1,
                int(sess.layout_rev) if sess else 0,
                "" if sess else hub._file_sig(other_file),
            )
            cached = hub._assembly_thumb_cache.get(sig)
            if cached is not None:
                return cached

    # Check persistent disk cache before doing any 3MF parsing or rendering
    disk_key = ("asm_thumb_v3", sig)
    disk_png = plate_thumbs.disk_thumb_get(disk_key)
    if disk_png is not None:
        with hub.lock:
            if len(hub._assembly_thumb_cache) >= 24:
                hub._assembly_thumb_cache.pop(next(iter(hub._assembly_thumb_cache)))
            hub._assembly_thumb_cache[sig] = disk_png
        return disk_png

    # For heavy inactive projects (>1.5MB 3MF), serve their embedded cover/plate PNG in ~2ms
    # instead of parsing millions of triangles just for a sidebar thumbnail. Once the user opens
    # that project, `use_active=True` renders & caches the exact live 3D assembled view to disk!
    if not use_active and other_file:
        try:
            fsize = os.path.getsize(other_file)
        except OSError:
            fsize = 0
        if fsize > 1_500_000:
            fast_png = plate_thumbs.read_embedded_3mf_thumb(other_file, preferred_entry=other_thumb_file) or other_cached_pl_thumb
            if fast_png:
                return fast_png

    with hub._thumb_render_sem:
        if use_active:
            asm = hub._ensure_project_assembly()
        else:
            try:
                asm = assembly.load(other_file, use_assemble=True, xml_overrides=other_xml_ov)
            except Exception:
                asm = None
        if not asm:
            return None
        try:
            png = plate_thumbs.render_assembly_thumb_png(asm, size=180)
        except Exception:
            png = None
    if png:
        plate_thumbs.disk_thumb_put(disk_key, png)
        with hub.lock:
            if len(hub._assembly_thumb_cache) >= 24:
                hub._assembly_thumb_cache.pop(next(iter(hub._assembly_thumb_cache)))
            hub._assembly_thumb_cache[sig] = png
    return png


def part_thumb(hub, scope, part_ids, plate_id=None):
    """Return a cached isometric 3D PNG thumbnail for one part (or multi-color object sub-parts)."""
    pids = tuple(str(x).strip() for x in (part_ids or ()) if str(x).strip())
    if not pids:
        return None
    scope = (scope or "plate").strip().lower()
    with hub.lock:
        if scope == "assembly":
            if not hub.state.get("has_assembly_world"):
                return None
            rev_sig = hub._assembly_thumb_key_locked()
            if rev_sig is None:
                return None
            ck = ("assembly", rev_sig, pids)
            cached = hub._part_thumb_cache.get(ck)
            if cached is not None:
                return cached
            pl_mesh = None
            pl_file = None
            pl_num = None
            pl_xml_ov = None
        else:
            target_pid = plate_id or hub.state.get("active_plate_id")
            pl = next((x for x in hub.plates if x["id"] == target_pid), None)
            if not pl:
                return None
            pl_file = pl["file"]
            pl_num = pl.get("plate_num") or 1
            sess = hub._session_for_file_locked(pl_file)
            pl_xml_ov = sess.get_xml_overrides() if sess is not None else None
            rev_sig = (
                pl["id"],
                pl_file,
                pl_num,
                str(getattr(sess, "session_uid", "") or "") if sess else "",
                int(sess.geometry_rev) if sess else 1,
                int(sess.layout_rev) if sess else 0,
                "" if sess else hub._file_sig(pl_file),
            )
            ck = ("plate", rev_sig, pids)
            cached = hub._part_thumb_cache.get(ck)
            if cached is not None:
                return cached
            pl_mesh = pl.get("_loaded_mesh") or (
                hub.print_loaded_mesh if hub.state.get("active_plate_id") == pl["id"] else None
            )

    disk_key = ("part_thumb_v3", ck)
    disk_png = plate_thumbs.disk_thumb_get(disk_key)
    if disk_png is not None:
        with hub.lock:
            if len(hub._part_thumb_cache) >= 256:
                hub._part_thumb_cache.pop(next(iter(hub._part_thumb_cache)))
            hub._part_thumb_cache[ck] = disk_png
        return disk_png

    with hub._thumb_render_sem:
        if scope == "assembly":
            src_data = hub._ensure_project_assembly()
        else:
            src_data = pl_mesh
            if src_data is None and pl_file:
                try:
                    src_data = assembly.load(pl_file, plate_num=pl_num, xml_overrides=pl_xml_ov)
                except Exception:
                    src_data = None
        if not src_data:
            return None
        try:
            png = plate_thumbs.render_parts_thumb_png(src_data, part_ids=pids, size=72)
        except Exception:
            png = None
    if png:
        plate_thumbs.disk_thumb_put(disk_key, png)
        with hub.lock:
            if len(hub._part_thumb_cache) >= 256:
                hub._part_thumb_cache.pop(next(iter(hub._part_thumb_cache)))
            hub._part_thumb_cache[ck] = png
    return png


def assembly_subparts(hub, part_id=None):
    """Return connected triangle shells for one or all assembly parts (for semantic hide/inspection)."""
    a = hub._ensure_project_assembly()
    if not a:
        return {"ok": False, "error": "no assembly loaded"}
    parts = list(a.get("parts") or ())
    buffers = a.get("buffers") or {}
    if part_id:
        target = next(
            (p for p in parts if p.get("id") == part_id or p.get("name") == part_id),
            None,
        )
        if not target:
            return {"ok": False, "error": "assembly part not found: %s" % part_id}
        buf = buffers.get(target["id"])
        return assembly.analyze_mesh_subparts(buf, part_meta=target)
    out_parts = []
    for p in parts:
        buf = buffers.get(p.get("id"))
        info = assembly.analyze_mesh_subparts(buf, part_meta=p)
        out_parts.append(info)
    return {"ok": True, "part_count": len(out_parts), "parts": out_parts}


def resolve_assembly_moving_parts(hub, parts, refs, target_world="assembly", skip_group=False, exclude_keys=None, strict=True):
    """Resolve part reference(s) into ordered unique parts, expanding Rigid Groups in Assembly world."""
    def _find_part(ref):
        return next(
            (p for p in parts if p.get("id") == ref or p.get("name") == ref or str(p.get("object_id")) == str(ref)),
            None,
        )

    groups = []
    if target_world != "print" and not bool(skip_group):
        with hub.lock:
            asm_f, _, _, is_explicit = hub._active_assembly_source_locked()
            sess_g = hub._session_for_file_locked(asm_f) if (asm_f and not is_explicit) else None
            if sess_g is not None:
                groups = sess_g.get_assembly_groups()

    def _group_member_keys(oid, iid):
        s_oid = str(oid or "")
        n_iid = int(iid or 0)
        for g in groups:
            members = g.get("members") or ()
            if any(str(m.get("oid") or "") == s_oid and int(m.get("iid") or 0) == n_iid for m in members):
                return [(str(m.get("oid") or ""), int(m.get("iid") or 0)) for m in members if m.get("oid")]
        return [(s_oid, n_iid)]

    def _find_part_by_key(oid, iid):
        s_oid = str(oid or "")
        n_iid = int(iid or 0)
        return next(
            (p for p in parts if str(p.get("object_id") or "") == s_oid and int(p.get("instance_id") or 0) == n_iid),
            None,
        )

    excl = set(exclude_keys or ())
    targets = []
    seen_k = set()
    ref_list = refs if isinstance(refs, (list, tuple)) else [refs]
    for ref in ref_list:
        p = _find_part(ref)
        if not p:
            if strict:
                raise ValueError("part not found: %s" % ref)
            continue
        k = (str(p.get("object_id") or ""), int(p.get("instance_id") or 0))
        if k not in seen_k and k not in excl:
            seen_k.add(k)
            targets.append(p)
        for gk in _group_member_keys(*k):
            if gk in seen_k or gk in excl:
                continue
            gp = _find_part_by_key(*gk)
            if not gp:
                continue
            seen_k.add(gk)
            targets.append(gp)
    return targets


def assembly_features(hub, part_id=None, hinges_for=None, world=None, plate_id=None, skip_group=False):
    """Extract planar faces, circular bolt holes, and optional 1-DOF shared hinge axes."""
    target_world = world or "assembly"
    a = hub._get_print_mesh_data(plate_id=plate_id) if target_world == "print" else hub._ensure_project_assembly()
    if not a:
        return {"ok": False, "error": "no 3D model or assembly loaded"}
    parts = list(a.get("parts") or ())
    buffers = a.get("buffers") or {}

    def _find_part(ref):
        return next(
            (p for p in parts if p.get("id") == ref or p.get("name") == ref or str(p.get("object_id")) == str(ref)),
            None,
        )

    res = {"ok": True, "world": target_world}
    if part_id:
        target = _find_part(part_id)
        if not target:
            return {"ok": False, "error": "part not found: %s" % part_id}
        res.update(assembly_geom.extract_part_features(buffers.get(target["id"]), part_meta=target))
    else:
        feats = []
        for p in parts:
            if p.get("hidden"):
                continue
            feats.append(assembly_geom.extract_part_features(buffers.get(p["id"]), part_meta=p, max_faces=8))
        res["part_count"] = len(feats)
        res["parts"] = feats

    if hinges_for:
        h_targets = hub._resolve_assembly_moving_parts(
            parts, hinges_for, target_world=target_world, skip_group=skip_group, strict=False,
        )
        res["hinges"] = assembly_geom.detect_hinges(
            [(p, buffers.get(p["id"])) for p in parts], [p["id"] for p in h_targets]
        )
    return res


def assembly_mate(hub, body):
    """Semantic 3D geometry operations: lay_flat, mate_faces, or hinge_rotate, persisted to .3mf."""
    body = body if isinstance(body, dict) else {}
    op = str(body.get("op") or "").strip().lower()
    target_world = str(body.get("world") or "assembly").strip().lower()
    plate_id = body.get("plate_id")
    skip_group = bool(body.get("skip_group"))
    a = hub._get_print_mesh_data(plate_id=plate_id) if target_world == "print" else hub._ensure_project_assembly()
    if not a:
        raise ValueError("no 3D model or assembly loaded")
    parts = list(a.get("parts") or ())
    buffers = a.get("buffers") or {}

    def _find_part(ref):
        return next(
            (p for p in parts if p.get("id") == ref or p.get("name") == ref or str(p.get("object_id")) == str(ref)),
            None,
        )

    if op == "lay_flat":
        ref = body.get("part_id")
        if not ref:
            raise ValueError("part_id is required for lay_flat")
        p = _find_part(ref)
        if not p:
            raise ValueError("part not found: %s" % ref)
        sibling_parts = None
        if target_world == "print":
            p_oid = str(p.get("object_id") or "")
            p_iid = int(p.get("instance_id") or 0)
            if p_oid:
                sibling_parts = [
                    (sp, buffers.get(sp["id"]))
                    for sp in parts
                    if sp["id"] != p["id"]
                    and str(sp.get("object_id") or "") == p_oid
                    and int(sp.get("instance_id") or 0) == p_iid
                    and buffers.get(sp["id"])
                ]
        solved = assembly_geom.solve_lay_flat(
            buffers.get(p["id"]), part_meta=p,
            face_idx=body.get("face_idx"), direction=body.get("direction"),
            drop_to_bed=(target_world == "print"),
            sibling_parts=sibling_parts,
        )
        tf = solved["transform"]
        if target_world == "print":
            applied = hub.plate_edit("transform", {"plate_id": plate_id, "transforms": [tf]})
        else:
            tfs = [tf]
            p_key = (str(p.get("object_id") or ""), int(p.get("instance_id") or 0))
            seen_keys = {p_key}
            for gp in hub._resolve_assembly_moving_parts(
                parts, [p["id"]], target_world=target_world, skip_group=skip_group, strict=True,
            ):
                gk = (str(gp.get("object_id") or ""), int(gp.get("instance_id") or 0))
                if gk in seen_keys:
                    continue
                seen_keys.add(gk)
                tfs.append(dict(tf, object_id=gk[0], instance_id=gk[1], part_id=gp["id"]))
            applied = hub.assembly_edit("transform", {"plate_id": plate_id, "transforms": tfs})
        return {"ok": True, "op": "lay_flat", "world": target_world, "solved": solved, "applied": applied}

    if op == "mate_faces":
        m_ref = body.get("moving_part_id")
        t_ref = body.get("target_part_id")
        if not m_ref or not t_ref:
            raise ValueError("moving_part_id and target_part_id are required for mate_faces")
        mp = _find_part(m_ref)
        tp = _find_part(t_ref)
        if not mp:
            raise ValueError("moving part not found: %s" % m_ref)
        if not tp:
            raise ValueError("target part not found: %s" % t_ref)
        solved = assembly_geom.solve_mate_faces(
            buffers.get(mp["id"]), mp,
            buffers.get(tp["id"]), tp,
            moving_face_idx=int(body.get("moving_face_idx") or 0),
            target_face_idx=int(body.get("target_face_idx") or 0),
            twist_deg=float(body.get("twist_deg") or 0.0),
            offset_mm=float(body.get("offset_mm") or 0.0),
            align_holes=bool(body.get("align_holes", True)),
        )
        tfs = [solved["transform"]]
        mp_key = (str(mp.get("object_id") or ""), int(mp.get("instance_id") or 0))
        tp_key = (str(tp.get("object_id") or ""), int(tp.get("instance_id") or 0))
        seen_keys = {mp_key}
        # Auto-carry rigid assembly group siblings along with the moving part (unless skip_group=True)
        for gp in hub._resolve_assembly_moving_parts(
            parts, [mp["id"]], target_world=target_world, skip_group=skip_group, exclude_keys={tp_key}, strict=True,
        ):
            gk = (str(gp.get("object_id") or ""), int(gp.get("instance_id") or 0))
            if gk in seen_keys:
                continue
            seen_keys.add(gk)
            tfs.append(dict(solved["transform"], object_id=gk[0], instance_id=gk[1], part_id=gp["id"]))
        # Optionally carry explicit rigid sibling part_ids along with the moving part
        extra_ids = body.get("move_with_part_ids") or []
        for eref in extra_ids:
            ep = _find_part(eref)
            if not ep:
                continue
            ek = (str(ep.get("object_id") or ""), int(ep.get("instance_id") or 0))
            if ek in seen_keys:
                continue
            seen_keys.add(ek)
            tfs.append(dict(solved["transform"], object_id=ek[0], instance_id=ek[1], part_id=ep["id"]))
        applied = hub.assembly_edit("transform", {"plate_id": plate_id, "transforms": tfs})
        return {"ok": True, "op": "mate_faces", "solved": solved, "applied": applied}

    if op == "hinge_rotate":
        refs = body.get("part_ids") or ([body["part_id"]] if body.get("part_id") else [])
        if not refs:
            raise ValueError("part_id or part_ids required for hinge_rotate")
        angle_deg = float(body.get("angle_deg") or 0.0)
        targets = hub._resolve_assembly_moving_parts(
            parts, refs, target_world=target_world, skip_group=skip_group, strict=True,
        )
        pivot = body.get("pivot")
        axis = body.get("axis")
        if not (pivot and axis):
            hinges = assembly_geom.detect_hinges(
                [(p, buffers.get(p["id"])) for p in parts], [p["id"] for p in targets]
            )
            if not hinges:
                raise ValueError("no coaxial hinge axis detected (pass explicit pivot and axis)")
            h_idx = int(body.get("hinge_idx") or 0)
            if not (0 <= h_idx < len(hinges)):
                raise ValueError("hinge_idx %d out of range (0..%d)" % (h_idx, len(hinges) - 1))
            pivot = hinges[h_idx]["pivot"]
            axis = hinges[h_idx]["axis"]
        solved = assembly_geom.solve_hinge_rotate(pivot, axis, angle_deg, targets)
        applied = hub.assembly_edit("transform", {"plate_id": plate_id, "transforms": solved["transforms"]})
        return {"ok": True, "op": "hinge_rotate", "solved": solved, "applied": applied}

    raise ValueError("unsupported assembly mate op: %r (use lay_flat, mate_faces, or hinge_rotate)" % op)


def sync_project_assembly_from_xml_locked(hub, sess):
    """Sync cached project assembly poses & colors directly from in-memory session XML in <1ms.

    Keeps binary mesh `buffers` & `buf_mat` frozen so Assembly moves, rotates, snaps, color
    changes, and XML Undo/Redo NEVER re-parse the 3MF ZIP or trigger a mesh reload!
    Returns True if cache was updated in place, False if cache was absent or geometry_rev changed.
    """
    if sess is None or hub._project_assembly_cache is None:
        return False
    ck, cached_asm = hub._project_assembly_cache
    valid_paths = {sess.working_path, getattr(sess, "source_path", None)}
    sess_uid = getattr(sess, "session_uid", "")
    valid_uid = (len(ck) >= 5) and (
        ck[1] == sess_uid or (ck[0] == getattr(sess, "source_path", None) and ck[1] == "")
    )
    if not valid_uid or ck[0] not in valid_paths or ck[2] != int(sess.geometry_rev):
        hub._project_assembly_cache = None
        return False
    try:
        _, _, build_el, ms_root, cfg = sess._read_xml_state()
    except Exception:
        hub._project_assembly_cache = None
        return False
    # Build (oid, inst_idx) -> baseline build transform
    build_inst_mat = {}
    ic = {}
    if build_el is not None:
        for it in build_el:
            if threemf.local_tag(it.tag) != "item":
                continue
            oid = str(it.get("objectid") or "").strip()
            if not oid:
                continue
            iid = ic.get(oid, 0)
            ic[oid] = iid + 1
            build_inst_mat[(oid, iid)] = threemf.parse_transform(it.get("transform"))

    ms_bytes = ET.tostring(ms_root, encoding="utf-8", xml_declaration=True)
    asm_inst_map, _ = assembly._parse_model_settings_assemble(ms_bytes)
    ms_parts = assembly._parse_model_settings_parts(ms_bytes)
    fil_cols = list((cfg or {}).get("filament_colour") or [])
    fil_types = list((cfg or {}).get("filament_type") or [])
    fil_ids = list((cfg or {}).get("filament_settings_id") or [])

    for p in (cached_asm.get("parts") or []):
        oid = str(p.get("object_id") or "")
        iid = int(p.get("instance_id") or 0)
        key = (oid, iid)
        ai = asm_inst_map.get(key)
        new_inst = ai["transform"] if ai is not None else build_inst_mat.get(key)
        buf_inst = p.get("buf_inst_mat")
        buf_mat = p.get("buf_mat")
        buf_bb = p.get("buf_bbox")
        if new_inst is not None and buf_inst and buf_mat:
            delta = threemf.mat_mul(new_inst, threemf.mat_inv(buf_inst))
            p["asm_mat"] = [round(float(v), 6) for v in threemf.mat_mul(delta, buf_mat)]
            if buf_bb and len(buf_bb) >= 6:
                xs, ys, zs = [], [], []
                for bx in (buf_bb[0], buf_bb[3]):
                    for by in (buf_bb[1], buf_bb[4]):
                        for bz in (buf_bb[2], buf_bb[5]):
                            xs.append(delta[0] * bx + delta[1] * by + delta[2] * bz + delta[3])
                            ys.append(delta[4] * bx + delta[5] * by + delta[6] * bz + delta[7])
                            zs.append(delta[8] * bx + delta[9] * by + delta[10] * bz + delta[11])
                p["bbox"] = [round(min(xs), 3), round(min(ys), 3), round(min(zs), 3),
                             round(max(xs), 3), round(max(ys), 3), round(max(zs), 3)]
                p["center"] = [
                    round((p["bbox"][0] + p["bbox"][3]) * 0.5, 3),
                    round((p["bbox"][1] + p["bbox"][4]) * 0.5, 3),
                    round((p["bbox"][2] + p["bbox"][5]) * 0.5, 3),
                ]
        if ai is not None and ai.get("offset") is not None:
            p["assemble_offset"] = [round(float(v), 3) for v in ai["offset"][:3]]

        # Also sync per-part filament/color and hidden/parked flags from XML so Undo/Redo stays instant
        om = ms_parts.get(oid) or {}
        p["hidden"] = bool(om.get("hidden"))
        p["parked"] = bool(om.get("parked"))
        spid = str(p.get("part_id") or "")
        sm = (om.get("parts") or {}).get(spid) or {}
        ext = sm.get("extruder") if sm.get("extruder") is not None else om.get("extruder")
        if ext is not None and 1 <= int(ext) <= len(fil_cols):
            idx = int(ext) - 1
            p["extruder"] = int(ext)
            p["color_hex"] = filaments.normalize_hex(fil_cols[idx], p.get("color_hex") or "#DCDCDC")
            if idx < len(fil_types):
                p["material"] = str(fil_types[idx] or "PLA")
            if idx < len(fil_ids):
                p["filament"] = str(fil_ids[idx] or "")
            p["finish"] = filaments.infer_finish(p.get("filament") or "", p.get("material") or "", "")

    cached_asm["has_bambu_assemble"] = bool(asm_inst_map)
    new_ck = (sess.working_path, getattr(sess, "session_uid", ""), int(sess.geometry_rev), int(sess.layout_rev), "")
    hub._project_assembly_cache = (new_ck, cached_asm)
    return True


def assembly_edit(hub, op, body):
    """Mutate Bambu Studio `<assemble>` poses, groups, or hidden sub-regions in the active project's working .3mf."""
    if op not in ("transform", "hidden_subregions", "groups"):
        raise ValueError("unknown assembly op: %s" % op)
    body = body if isinstance(body, dict) else {}
    if op == "hidden_subregions":
        items = body.get("items") or []
        with hub.lock:
            sess, pl = hub._ensure_plate_session_locked(body.get("plate_id"))
            pn = int(body.get("plate_num") or pl["plate_num"])
            prev_snap = hub._build_assembly_prev_snap_locked(pl, pn, None)
            rev_before = sess.revision
            res = sess.set_hidden_subregions(items, defer_disk=True)
            if sess.revision != rev_before:
                sess.attach_top_undo_meta(prev_snap)
            hub._sync_project_assembly_from_xml_locked(sess)
            hub._sync_active_world_fields()
            hub._bump_state_rev_locked()
            st = hub.snapshot_state()
        res["state"] = st
        hub.broadcast("state", st)
        hub._schedule_save_session()
        return res
    if op == "groups":
        groups = body.get("groups") or []
        with hub.lock:
            sess, pl = hub._ensure_plate_session_locked(body.get("plate_id"))
            pn = int(body.get("plate_num") or pl["plate_num"])
            prev_snap = hub._build_assembly_prev_snap_locked(pl, pn, None)
            rev_before = sess.revision
            res = sess.set_assembly_groups(groups, defer_disk=True)
            if sess.revision != rev_before:
                sess.attach_top_undo_meta(prev_snap)
            hub._sync_project_assembly_from_xml_locked(sess)
            hub._sync_active_world_fields()
            hub._bump_state_rev_locked()
            st = hub.snapshot_state()
        res["state"] = st
        hub.broadcast("state", st)
        hub._schedule_save_session()
        return res
    transforms = body.get("transforms") or []
    reset_all = bool(body.get("reset_all"))
    asm_cur = hub._ensure_project_assembly()
    known_parts = list((asm_cur or {}).get("parts") or [])
    with hub.lock:
        pins_before = copy.deepcopy(hub.state.get("pins") or [])
        sess, pl = hub._ensure_plate_session_locked(body.get("plate_id"))
        pn = int(body.get("plate_num") or pl["plate_num"])
        prev_snap = hub._build_assembly_prev_snap_locked(pl, pn, pins_before)
        rev_before = sess.revision
        res = sess.transform_assemble(
            transforms, known_parts=known_parts, defer_disk=True, reset_all=reset_all,
        )
        if sess.revision != rev_before:
            sess.attach_top_undo_meta(prev_snap)
        if not hub._sync_project_assembly_from_xml_locked(sess):
            hub._project_assembly_cache = None
        hub._sync_active_world_fields()
        hub._bump_state_rev_locked()
        st = hub.snapshot_state()
    res["state"] = st
    res["assembly_meta"] = hub.assembly_meta()
    hub.broadcast("state", st)
    hub._schedule_save_session()
    return res


def render_3d_view(
    hub,
    world=None,
    plate_id=None,
    view="iso",
    azim_deg=None,
    elev_deg=None,
    camera_pos=None,
    camera_target=None,
    width=960,
    height=720,
    part_ids=None,
    explode=0.0,
    show_pins=True,
    show_grid=True,
):
    """Render a headless 3D shaded PNG of the active Assembly or Print Plate from any angle."""
    width = max(64, min(2048, int(width)))
    height = max(64, min(2048, int(height)))
    with hub.lock:
        st = hub.snapshot_state()
        target_world = world or st.get("world") or "assembly"
        pr = hub.printer_mgr.get(hub.orchestrator.selected_printer_id)
        bed_mm = tuple(pr.get("bed_mm") or layout.DEFAULT_BED_MM) if target_world == "print" else None
        pins = list(st.get("pins") or ()) if show_pins else []
    if target_world == "print":
        asm_data = hub._get_print_mesh_data(plate_id=plate_id)
        active_pid = plate_id or st.get("active_plate_id")
        pins = [p for p in pins if p.get("plate_id") == active_pid]
    else:
        asm_data = hub._ensure_project_assembly()
        pins = [p for p in pins if p.get("mode") == "assembly"]
    if not asm_data:
        return None
    with hub._thumb_render_sem:
        if str(view or "").lower() == "contact_sheet":
            return plate_thumbs.render_contact_sheet_png(
                asm_data,
                width=width,
                height=height,
                part_ids=part_ids,
                explode=explode,
                bed_mm=bed_mm,
                show_grid=show_grid,
                pins=pins,
            )
        lbl = f"{target_world.upper()} · {str(view or 'custom').upper()}"
        return plate_thumbs.render_3d_view_png(
            asm_data,
            view=view,
            azim_deg=azim_deg,
            elev_deg=elev_deg,
            camera_pos=camera_pos,
            camera_target=camera_target,
            width=width,
            height=height,
            part_ids=part_ids,
            explode=explode,
            bed_mm=bed_mm,
            show_grid=show_grid,
            pins=pins,
            label=lbl,
        )
