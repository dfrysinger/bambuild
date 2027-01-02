"""Background slicing, content-addressed slice caches, undo slice stash/restore, and publication.

Extracted from `workspace/server.py` as module-level functions operating on a
`WorkspaceHub` instance (`hub`) without importing `workspace.server`.
"""
import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import time
import uuid

from bambu_core import platform_paths, slicer_engines
from gcode_inspect import lint as gc_lint, parser as gc_parser
from gui import slicer as gui_slicer
from workspace import (
    assembly,
    filaments,
    layout,
    print_pipeline,
    printers,
    slice_summary,
    slicer_catalog,
)


def schedule_background_lint(hub, pl, parsed, summary_ctx=None):
    """Run gc_lint.lint(parsed) asynchronously so giant models render immediately while lint finishes."""
    pending = {"status": "processing", "findings": [], "counts": {}, "summary": {}}
    with hub.lock:
        pl["_lint_report"] = pending
        target_sv = pl.get("slice_version")
        target_pid = pl["id"]
        if hub.state.get("active_plate_id") == target_pid:
            hub.lint_report = pending

    def _worker():
        try:
            rep = gc_lint.lint(parsed)
            if isinstance(rep, dict):
                rep = dict(rep)
                rep["status"] = "ready"
        except Exception as e:
            rep = {"status": "error", "error": str(e), "findings": [], "counts": {}, "summary": {}}
        broadcast_needed = False
        with hub.lock:
            cur_pl = next((x for x in hub.plates if x["id"] == target_pid), None)
            if cur_pl is None or cur_pl.get("_parsed_slice") is not parsed:
                return
            if target_sv is not None and cur_pl.get("slice_version") != target_sv:
                return
            cur_pl["_lint_report"] = rep
            if hub.state.get("active_plate_id") == target_pid:
                hub.lint_report = rep
                hub.bump_state_rev_locked()
                broadcast_needed = True
            hub.sync_active_world_fields()
            if summary_ctx is not None:
                ctx_pid = summary_ctx.get("printer_id")
                cur_sel_pid = hub.orchestrator.selected_printer_id
                if not ctx_pid or not cur_sel_pid or str(ctx_pid) == str(cur_sel_pid):
                    try:
                        updated_sum = slice_summary.summarize_slice(
                            parsed,
                            result_json=summary_ctx.get("cli_res"),
                            plate_parts=summary_ctx.get("plate_parts") or [],
                            source_path=summary_ctx.get("out_path") or cur_pl["file"],
                            plate_num=cur_pl["plate_num"],
                            bed_mm=summary_ctx.get("bed_mm") or layout.DEFAULT_BED_MM,
                            exclude_mm=layout.resolve_exclude_mm(summary_ctx.get("exclude_mm")),
                            lint_report=rep,
                            max_z_mm=summary_ctx.get("max_z_mm"),
                            printer_model=summary_ctx.get("printer_model"),
                        )
                        updated_sum["lint_status"] = rep.get("status", "ready")
                        if summary_ctx.get("printer_model"):
                            updated_sum["printer_model"] = summary_ctx["printer_model"]
                        if ctx_pid:
                            updated_sum["printer_id"] = ctx_pid
                        hub.slice_summaries[(cur_pl["file"], cur_pl["plate_num"])] = updated_sum
                    except Exception:
                        pass
        if broadcast_needed:
            hub.broadcast("lint_ready", {
                "plate_id": target_pid,
                "slice_version": target_sv,
                "status": rep.get("status", "ready"),
                "finding_count": len(rep.get("findings") or []),
            })

    threading.Thread(target=_worker, daemon=True).start()
    return pending


def slice_disk_cache_dir():
    explicit = os.environ.get("BAM_SLICE_CACHE_DIR")
    if explicit:
        return explicit
    st_dir = os.environ.get("BAM_STATE_DIR")
    if st_dir:
        return os.path.join(st_dir, "slice-cache")
    return os.path.join(platform_paths.bambuild_cache_dir(), "slice-cache")


def slice_key_hash(skey):
    raw = json.dumps(skey, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def prune_disk_slice_cache(max_entries=12, max_bytes=600 * 1024 * 1024, keep_paths=None):
    cdir = slice_disk_cache_dir()
    if not os.path.isdir(cdir):
        return
    keep = {os.path.abspath(p) for p in (keep_paths or ()) if p}
    entries = []
    total_bytes = 0
    try:
        for fn in os.listdir(cdir):
            if not fn.endswith(".gcode.3mf"):
                continue
            fp = os.path.join(cdir, fn)
            try:
                st = os.stat(fp)
            except OSError:
                continue
            jp = fp[:-len(".gcode.3mf")] + ".json"
            try:
                j_mtime = os.stat(jp).st_mtime
            except OSError:
                j_mtime = 0.0
            lru_mtime = max(st.st_mtime, j_mtime)
            entries.append((lru_mtime, st.st_size, fp, jp))
            total_bytes += st.st_size
    except OSError:
        return
    entries.sort(key=lambda x: x[0])  # oldest first
    evictable = [e for e in entries if os.path.abspath(e[2]) not in keep]
    live_count = len(entries)
    while evictable and (live_count > max_entries or total_bytes > max_bytes):
        _, sz, gp, jp = evictable.pop(0)
        live_count -= 1
        total_bytes -= sz
        for p in (gp, jp):
            try:
                os.remove(p)
            except OSError:
                pass


def save_disk_slice_cache(skey, gcode_path, cli_res, plate_num):
    if not skey or not gcode_path or not os.path.isfile(gcode_path):
        return None
    cdir = slice_disk_cache_dir()
    tmp_g = None
    tmp_j = None
    try:
        os.makedirs(cdir, exist_ok=True)
        h = slice_key_hash(skey)
        dst_g = os.path.join(cdir, f"{h}.gcode.3mf")
        dst_j = os.path.join(cdir, f"{h}.json")
        tmp_g = f"{dst_g}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
        tmp_j = f"{dst_j}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
        if os.path.abspath(gcode_path) != os.path.abspath(dst_g):
            shutil.copy2(gcode_path, tmp_g)
            os.utime(tmp_g, None)
            os.replace(tmp_g, dst_g)
            tmp_g = None
        else:
            os.utime(dst_g, None)
        meta = {
            "slice_key": list(skey) if isinstance(skey, (list, tuple)) else skey,
            "plate_num": int(plate_num or 1),
            "cli": dict(cli_res or {}, file=dst_g),
            "saved_at": round(time.time(), 3),
        }
        with open(tmp_j, "w", encoding="utf-8") as f:
            json.dump(meta, f, separators=(",", ":"), default=str)
        os.replace(tmp_j, dst_j)
        tmp_j = None
        prune_disk_slice_cache(keep_paths={dst_g})
        return dst_g if os.path.isfile(dst_g) else None
    except OSError:
        for tp in (tmp_g, tmp_j):
            if tp:
                try:
                    if os.path.exists(tp):
                        os.unlink(tp)
                except OSError:
                    pass
        return None


def undo_stash_dir():
    return os.path.join(slice_disk_cache_dir(), "undo_stash")


def prune_undo_stash(keep_paths=None, max_entries=16, max_bytes=800 * 1024 * 1024):
    """Bound undo_stash/ by entry count and bytes while protecting live references."""
    udir = undo_stash_dir()
    if not os.path.isdir(udir):
        return
    keep = {os.path.abspath(p) for p in (keep_paths or ()) if p}
    entries = []
    total_bytes = 0
    my_pid = os.getpid()
    try:
        for nm in os.listdir(udir):
            if not nm.endswith(".gcode.3mf"):
                continue
            m = re.match(r"^stash_p(\d+)_[0-9a-f]+\.gcode\.3mf$", nm)
            if m:
                owner = int(m.group(1))
                if owner != my_pid and _pid_is_alive(owner):
                    continue
            gp = os.path.join(udir, nm)
            try:
                st = os.stat(gp)
            except OSError:
                continue
            entries.append((st.st_mtime_ns, st.st_size, os.path.abspath(gp)))
            total_bytes += st.st_size
    except OSError:
        return
    entries.sort(key=lambda x: x[0])  # oldest first
    rem_count = len(entries)
    for _, sz, gp in entries:
        if rem_count <= max_entries and total_bytes <= max_bytes:
            break
        if gp in keep:
            continue
        try:
            os.unlink(gp)
            rem_count -= 1
            total_bytes -= sz
        except OSError:
            pass


def _pid_is_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, ValueError):
        return False


def clear_dead_undo_stashes():
    """Remove undo_stash/ files owned by exited processes (never touches a live server's stash)."""
    udir = undo_stash_dir()
    if not os.path.isdir(udir):
        return
    now = time.time()
    try:
        for nm in os.listdir(udir):
            fp = os.path.join(udir, nm)
            m = re.match(r"^stash_p(\d+)_[0-9a-f]+\.gcode\.3mf(?:\.|$)", nm)
            if m:
                if _pid_is_alive(int(m.group(1))):
                    continue
                try:
                    os.unlink(fp)
                except OSError:
                    pass
            elif nm.endswith(".gcode.3mf") or nm.endswith(".tmp"):
                try:
                    if (now - os.path.getmtime(fp)) > 86400.0:
                        os.unlink(fp)
                except OSError:
                    pass
    except OSError:
        pass


def _preserve_working_for_undo(gsrc, preserved_by_key=None):
    """Preserve a mutable working.3mf into undo_stash/ via O(1) hardlink (copy fallback on cross-FS).

    Shares ONE linked artifact per (working_path, dev, ino, mtime_ns, size) across all plates
    stashed in the same edit, without polluting the exact-request disk slice cache.
    """
    if not gsrc or not os.path.isfile(gsrc):
        return None
    try:
        st = os.stat(gsrc)
    except OSError:
        return None
    abs_src = os.path.abspath(gsrc)
    fkey = (abs_src, st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
    if preserved_by_key is not None and fkey in preserved_by_key:
        existing = preserved_by_key[fkey]
        if existing and os.path.isfile(existing):
            return existing
    udir = undo_stash_dir()
    digest = hashlib.sha256(
        f"{abs_src}|{st.st_dev}|{st.st_ino}|{st.st_mtime_ns}|{st.st_size}".encode("utf-8")
    ).hexdigest()[:20]
    dst = os.path.join(udir, f"stash_p{os.getpid()}_{digest}.gcode.3mf")
    tmp = None
    try:
        os.makedirs(udir, exist_ok=True)
        if not (os.path.isfile(dst) and os.path.getsize(dst) > 0):
            tmp = f"{dst}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
            try:
                os.link(gsrc, tmp)
            except OSError:
                shutil.copy2(gsrc, tmp)
                os.utime(tmp, None)
            os.replace(tmp, dst)
            tmp = None
        if os.path.isfile(dst):
            if preserved_by_key is not None:
                preserved_by_key[fkey] = dst
            return dst
        return None
    except OSError:
        if tmp:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
        return None


def lookup_disk_slice_cache(skey):
    if not skey:
        return None
    cdir = slice_disk_cache_dir()
    h = slice_key_hash(skey)
    dst_g = os.path.join(cdir, f"{h}.gcode.3mf")
    dst_j = os.path.join(cdir, f"{h}.json")
    if not (os.path.isfile(dst_g) and os.path.getsize(dst_g) > 0 and os.path.isfile(dst_j)):
        return None
    try:
        with open(dst_j, "r", encoding="utf-8") as f:
            meta = json.load(f)
        now = time.time()
        try:
            # Touch only metadata json for LRU ordering — never mutate dst_g mtime so file_sig & client/s3d caches stay stable!
            os.utime(dst_j, (now, now))
        except OSError:
            pass
        return dst_g, meta
    except Exception:
        return None


def slice_source_sig_locked(hub, fpath):
    sess = hub.session_for_file_locked(fpath)
    if sess is not None:
        pl_match = next((x for x in hub.plates if x.get("file") == fpath), None)
        src_key = hub.plate_source_map.get(fpath, fpath)
        if pl_match is not None and not pl_match.get("_base_file_sig"):
            pl_match["_base_file_sig"] = hub.file_sig(src_key) or hub.file_sig(fpath)
        base = (pl_match.get("_base_file_sig") if pl_match else None) or hub.file_sig(src_key) or hub.file_sig(fpath)
        if not base:
            return ""
        try:
            xml_sig = sess.xml_content_sig()
        except Exception:
            xml_sig = f"l{sess.layout_rev}"
        return f"{base}:g{int(sess.geometry_rev)}:x{xml_sig}"
    return hub.file_sig(fpath)


def stash_plate_slices_for_undo_locked(hub, targets):
    """Cache any currently parsed plate slices under their pre-edit content-addressed key so Undo restores them in 0 ms."""
    preserved_by_key = {}
    for x in (targets or ()):
        if not x.get("has_gcode"):
            continue
        parsed = x.get("_parsed_slice")
        try:
            skey = default_slice_key_for_plate(hub, x)
        except Exception:
            skey = None
        if not skey:
            continue
        gsrc = x.get("_cached_gcode_path") or x.get("file")
        sess_x = hub.session_for_file_locked(x.get("file"))
        is_mutable_working = bool(
            gsrc and (
                os.path.basename(gsrc) == "working.3mf"
                or (sess_x is not None and os.path.abspath(gsrc) == os.path.abspath(sess_x.working_path))
            )
        )
        if is_mutable_working:
            persisted = _preserve_working_for_undo(gsrc, preserved_by_key) if os.path.isfile(gsrc) else None
            if not persisted:
                continue
            gsrc = persisted
            x["_cached_gcode_path"] = persisted
        if parsed is None:
            continue
        summary = hub.slice_summaries.get((x["file"], x["plate_num"])) or {
            "time_s": x.get("prediction_s"),
            "total_g": x.get("weight_g"),
        }
        hub.orchestrator.put_cached_slice(skey, {
            "file": gsrc,
            "cli": x.get("_cached_cli_res"),
            "summary": summary,
            "_parsed": parsed,
            "_lint": x.get("_lint_report"),
            "_slice_3d_cache": x.get("_slice_3d_cache"),
            "_slice_3d_ranges": x.get("_slice_3d_ranges"),
        })
    if preserved_by_key:
        keep_paths = set(preserved_by_key.values())
        for pl in (hub.plates or ()):
            p = pl.get("_cached_gcode_path")
            if p:
                keep_paths.add(p)
        try:
            for cached_file in hub.orchestrator.iter_cached_slice_files():
                keep_paths.add(cached_file)
        except Exception:
            pass
        prune_undo_stash(keep_paths=keep_paths)


def restore_cached_slice_for_plate_locked(hub, x):
    """If `x`'s current content-addressed slice_key hits RAM cache (e.g. after Undo/Redo), restore its parsed slice immediately."""
    try:
        skey = default_slice_key_for_plate(hub, x)
    except Exception:
        skey = None
    if not skey:
        return False
    pkg = hub.orchestrator.get_cached_slice(skey)
    if not isinstance(pkg, dict) or not pkg.get("_parsed"):
        return False
    parsed = pkg["_parsed"]
    summary = pkg.get("summary") or {}
    x["_parsed_slice"] = parsed
    x["_lint_report"] = pkg.get("_lint")
    x["_cached_gcode_path"] = pkg.get("file")
    x["_cached_cli_res"] = pkg.get("cli")
    x["_layer_cache"] = {}
    x["_slice_3d_cache"] = pkg.get("_slice_3d_cache")
    if pkg.get("_slice_3d_ranges") is not None:
        x["_slice_3d_ranges"] = pkg.get("_slice_3d_ranges")
    x["has_gcode"] = True
    x["slice_version"] = int(x.get("slice_version") or 0) + 1
    if summary.get("time_s") is not None:
        x["prediction_s"] = summary["time_s"]
    if summary.get("total_g") is not None:
        x["weight_g"] = summary["total_g"]
    if summary:
        hub.slice_summaries[(x["file"], x["plate_num"])] = summary
    return True


def default_slice_key_for_plate(hub, pl):
    if not pl or not pl.get("file") or not os.path.isfile(pl["file"]):
        return None
    f = pl["file"]
    pn = int(pl.get("plate_num") or 1)
    src_key = hub.plate_source_map.get(f, f)
    sess = hub.plate_sessions.get(src_key)
    skip_objs = sess.get_skip_object_ids(pn) if sess else []
    bed_type = sess.get_bed_type(plate_num=pn) if sess else ((pl.get("_loaded_mesh") or {}).get("bed_type") or "Textured PEI Plate")
    print_sig = slice_source_sig_locked(hub, f)
    printer_id = hub.orchestrator.selected_printer_id
    pr = hub.printer_mgr.get(printer_id)
    printer_model = str((pr or {}).get("model") or "").strip().upper()
    parts = ((pl.get("_loaded_mesh") or {}).get("parts")) or []
    proj_cfg = None
    if sess is not None:
        try:
            proj_cfg = sess.get_project_config()
        except Exception:
            proj_cfg = None
    try:
        mapping = derive_canonical_mapping(hub, pl, parts, printer_id)
        prof_paths = resolve_profile_paths_for_mapping(hub, mapping, printer_id, project_cfg=proj_cfg)
    except Exception:
        prof_paths = []
    slicer_eng = str(hub.state.get("slicer_engine") or slicer_engines.DEFAULT_ENGINE_ID).strip()
    return print_pipeline.build_slice_key(
        print_sig, pn, bed_type, False, skip_objs, prof_paths,
        printer_model=printer_model, slicer_engine=slicer_eng, printer_id=printer_id,
    )


def resolve_profile_paths_for_mapping(hub, mapping, printer_id, project_cfg=None):
    """Resolve ordered filament JSON paths for CLI --load-filaments preserving in-3MF filament overrides."""
    if not mapping:
        return []
    printer_model = None
    try:
        pr = hub.printer_mgr.get(printer_id)
        printer_model = pr.get("model")
    except (KeyError, AttributeError):
        pass
    norm_model = printers.normalize_printer_model(printer_model)
    caps = printers.PRINTER_MODEL_CAPABILITIES.get(norm_model) or {}
    all_profiles = filaments.load_bambu_profiles()
    compat_profiles = (
        filaments.load_bambu_profiles(printer_model=printer_model)
        if printer_model else all_profiles
    )
    by_id = {p["id"]: p for p in all_profiles}
    by_name = {p["name"]: p for p in all_profiles}
    overrides = filaments.load_ams_overrides().get(str(printer_id)) or {}
    out_dir = os.path.join(tempfile.gettempdir(), "bambuild-resolved-filaments")
    os.makedirs(out_dir, exist_ok=True)

    cfg = project_cfg if isinstance(project_cfg, dict) else {}
    diff_list = cfg.get("different_settings_to_system") if isinstance(cfg.get("different_settings_to_system"), list) else []
    fil_ids_cfg = cfg.get("filament_settings_id") if isinstance(cfg.get("filament_settings_id"), list) else []
    n_cfg_fils = max(len(fil_ids_cfg), len(mapping))
    fsi = cfg.get("filament_self_index")
    k_var = (len(fsi) // n_cfg_fils) if (n_cfg_fils > 0 and isinstance(fsi, list) and len(fsi) > n_cfg_fils and (len(fsi) % n_cfg_fils) == 0) else 1

    def _extract_slot_overrides(slot_idx):
        if not cfg or slot_idx < 0 or (1 + slot_idx) >= len(diff_list):
            return {}
        raw = diff_list[1 + slot_idx]
        if not isinstance(raw, str) or not raw.strip():
            return {}
        slot_ov = {}
        for fk in sorted({t.strip() for t in raw.split(";") if t.strip()}):
            if fk not in cfg or fk in slicer_catalog._SKIP_EXTRA_KEYS:
                continue
            rv = cfg[fk]
            if isinstance(rv, list):
                if k_var > 1 and len(rv) == n_cfg_fils * k_var:
                    sv = rv[slot_idx * k_var]
                elif slot_idx < len(rv):
                    sv = rv[slot_idx]
                else:
                    sv = rv[0] if rv else ""
            else:
                sv = rv
            # Clamp thermal values to target printer capabilities
            max_c = None
            if fk.startswith("nozzle_temperature"):
                max_c = caps.get("max_nozzle_temp_c")
            elif ("_plate_temp" in fk or fk.startswith("bed_temperature")) and fk != "bed_temperature_formula":
                max_c = caps.get("max_bed_temp_c")
            elif fk.startswith("chamber_temperature"):
                max_c = caps.get("chamber_temp_max_c") if caps.get("chamber_heater") else 0
            if max_c is not None:
                try:
                    if float(str(sv).strip()) > float(max_c):
                        sv = str(int(max_c))
                except (TypeError, ValueError):
                    pass
            slot_ov[fk] = [str(sv)] if isinstance(rv, list) else sv
        return slot_ov

    paths = []
    any_custom = False
    unresolved = []
    for idx, m in enumerate(mapping):
        slot = str(m.get("slot") or "").upper()
        ov = overrides.get(slot) or {}
        pid = m.get("profile_id") or ov.get("profile_id")
        pnm = m.get("profile_name") or ov.get("profile_name")
        if pid or pnm or m.get("requires_reslice"):
            any_custom = True
        prof = by_id.get(pid) or by_name.get(pnm)
        if not prof and m.get("expected_material"):
            want_mat = str(m["expected_material"]).upper()
            mat_cands = [p for p in compat_profiles if p["material"].upper().startswith(want_mat)]
            if not mat_cands:
                mat_cands = [p for p in all_profiles if p["material"].upper().startswith(want_mat)]
            if mat_cands:
                prof = mat_cands[0]
        if prof:
            raw_midx = m.get("model_idx")
            if raw_midx is not None:
                proj_idx = int(raw_midx)
            elif m.get("filament_id") is not None:
                proj_idx = max(0, int(m.get("filament_id")) - 1)
            else:
                proj_idx = idx
            slot_ov = _extract_slot_overrides(proj_idx)
            prof_id_str = str(prof["id"])
            prof_hash = hashlib.sha256(prof_id_str.encode("utf-8")).hexdigest()[:12]
            prof_slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", prof_id_str[:24]).strip("_") or "prof"
            if slot_ov:
                ov_sig = hashlib.sha256(json.dumps(slot_ov, sort_keys=True).encode("utf-8")).hexdigest()[:10]
                out_fp = os.path.join(out_dir, "fil_%s_%s_%d_%s.json" % (prof_slug, prof_hash, proj_idx, ov_sig))
            else:
                out_fp = os.path.join(out_dir, "fil_%s_%s_%d.json" % (prof_slug, prof_hash, proj_idx))
            filaments.write_resolved_filament_json(prof, out_fp, extra_overrides=slot_ov or None)
            paths.append(out_fp)
        else:
            unresolved.append(slot or ("slot_%d" % (idx + 1)))
    if any_custom and unresolved:
        raise ValueError("could not resolve filament profile for slot(s): %s" % ", ".join(unresolved))
    return paths if any_custom else []


def stage_snapshot_source_for_slice(src_path, print_sig):
    """Stage mutable working.3mf into a private temp file outside hub.lock before promoting to snap_path.

    Returns (snap_path, tmp_snap). If snap_path already exists, tmp_snap is None.
    """
    snap_dir = os.path.join(tempfile.gettempdir(), "bambuild-slices", "src_snaps")
    os.makedirs(snap_dir, exist_ok=True)
    digest = hashlib.sha256(("%s|%s" % (os.path.abspath(src_path), print_sig or "")).encode("utf-8")).hexdigest()[:24]
    snap_path = os.path.join(snap_dir, "snap_%s.3mf" % digest)
    if os.path.isfile(snap_path):
        return snap_path, None
    tmp_snap = f"{snap_path}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        try:
            os.link(src_path, tmp_snap)
        except OSError:
            shutil.copy2(src_path, tmp_snap)
        return snap_path, tmp_snap
    except Exception:
        discard_staged_snapshot(tmp_snap)
        raise


def promote_staged_snapshot(snap_path, tmp_snap):
    """Atomically promote a lock-verified staged snapshot into its content-keyed snap_path."""
    if tmp_snap is None:
        return snap_path
    try:
        os.replace(tmp_snap, snap_path)
    except Exception:
        discard_staged_snapshot(tmp_snap)
        raise
    return snap_path


def discard_staged_snapshot(tmp_snap):
    if not tmp_snap:
        return
    try:
        if os.path.exists(tmp_snap):
            os.unlink(tmp_snap)
    except OSError:
        pass


def snapshot_source_for_slice(src_path, print_sig):
    """Snapshot mutable working.3mf to a content-keyed immutable path so edits never race CLI slicing."""
    snap_path, tmp_snap = stage_snapshot_source_for_slice(src_path, print_sig)
    return promote_staged_snapshot(snap_path, tmp_snap)


def execute_slice_request(hub, slice_req, progress_cb):
    """Run headless BambuStudio CLI slice in an isolated per-run dir + publish ONLY if slice_key still matches."""
    src = slice_req.get("source_3mf")
    live_src = slice_req.get("live_source_3mf") or src
    plate_num = int(slice_req.get("plate_num") or 1)
    req_key = slice_req.get("slice_key")
    req_sig = slice_req.get("print_sig")
    if not src or not os.path.isfile(src):
        raise ValueError("no source .3mf available to slice")

    def _emit_prog(pct, stage, phase=None):
        if not progress_cb:
            return
        try:
            progress_cb(pct, stage, phase=phase)
        except TypeError:
            progress_cb(pct, stage)

    # Check persistent disk slice cache first so unchanged plates survive server restarts without re-slicing!
    disk_hit = lookup_disk_slice_cache(req_key)
    if disk_hit:
        out_path, cached_meta = disk_hit
        cli_res = dict(cached_meta.get("cli") or {}, file=out_path)
        _emit_prog(75, "Loading cached slice", phase="parsing")
    else:
        # Unique per-run directory prevents parallel CLI runs from colliding on result.json!
        run_dir = os.path.join(tempfile.gettempdir(), "bambuild-slices", "run_%s" % uuid.uuid4().hex[:10])
        os.makedirs(run_dir, exist_ok=True)
        out_path = os.path.join(run_dir, "plate_%d.gcode.3mf" % plate_num)
        want_bed = slice_req.get("bed_type") or "Textured PEI Plate"

        try:
            cli_res = gui_slicer.slice_file(
                src,
                plate=plate_num,
                out_path=out_path,
                timelapse=bool(slice_req.get("timelapse", False)),
                min_save=True,
                skip_objects=slice_req.get("skip_objects") or None,
                load_filaments=slice_req.get("resolved_filament_profiles") or None,
                progress_cb=progress_cb,
                timeout=int(slice_req.get("timeout_s") or print_pipeline.DEFAULT_SLICE_TIMEOUT_S),
                cancel_event=slice_req.get("cancel_event"),
                expected_bed_type=want_bed,
                printer_model=slice_req.get("printer_model"),
                bed_mm=slice_req.get("bed_mm"),
                exclude_mm=slice_req.get("exclude_mm"),
                prime_tower=slice_req.get("prime_tower"),
                slicer_engine=slice_req.get("slicer_engine"),
            )
        except gui_slicer.SlicerError as exc:
            conflict = getattr(exc, "conflict", None)
            with hub.lock:
                pl_c = next((x for x in hub.plates if x["file"] == live_src and x["plate_num"] == plate_num), None)
                mesh_c = pl_c.get("_loaded_mesh") if pl_c else None
                pr_id_c = slice_req.get("printer_id") or hub.orchestrator.selected_printer_id
                pr_c = hub.printer_mgr.get(pr_id_c)
                bed_c = tuple(pr_c.get("bed_mm") or layout.DEFAULT_BED_MM)
                model_c = str(slice_req.get("printer_model") or (pr_c or {}).get("model") or "").strip().upper()
                pt_c = hub.prime_tower_for_plate_locked(pl_c, mesh_c, bed_mm=bed_c) if pl_c else None
            if isinstance(conflict, dict):
                c_parts = [p for p in ((mesh_c or {}).get("parts") or []) if not p.get("hidden") and not p.get("parked")]
                pname = str(conflict.get("part_name") or "").strip()
                oname = str(conflict.get("other_name") or "").strip()
                exact_a = [p for p in c_parts if str(p.get("name") or "").strip().lower() == pname.lower()]
                if not exact_a and pname:
                    exact_a = [p for p in c_parts if pname.lower() in str(p.get("name") or "").lower()]
                hit = exact_a[0] if exact_a else None
                hit_other = None
                # When multiple parts share the same model name (e.g. duplicated gears), pick the closest colliding pair
                if conflict.get("kind") == "part_collision":
                    exact_b = [p for p in c_parts if oname and str(p.get("name") or "").strip().lower() == oname.lower()]
                    if not exact_b and oname:
                        exact_b = [p for p in c_parts if oname.lower() in str(p.get("name") or "").lower()]
                    pool_a = exact_a or c_parts
                    pool_b = exact_b or pool_a
                    best_d = 1e9
                    for pa_cand in pool_a:
                        ca = pa_cand.get("center") or [0.0, 0.0]
                        for pb_cand in pool_b:
                            if pa_cand.get("id") == pb_cand.get("id"):
                                continue
                            cb = pb_cand.get("center") or [0.0, 0.0]
                            d = ((float(ca[0]) - float(cb[0])) ** 2 + (float(ca[1]) - float(cb[1])) ** 2) ** 0.5
                            if d < best_d:
                                best_d = d
                                hit = pa_cand
                                hit_other = pb_cand
                elif conflict.get("kind") == "prime_tower_collision" and len(exact_a) > 1 and isinstance(pt_c, dict):
                    pr_rect = pt_c.get("brim_rect_mm") or pt_c.get("rect_mm")
                    if pr_rect and len(pr_rect) >= 4:
                        tcx = (float(pr_rect[0]) + float(pr_rect[2])) * 0.5
                        tcy = (float(pr_rect[1]) + float(pr_rect[3])) * 0.5
                        hit = min(
                            exact_a,
                            key=lambda p: ((float((p.get("center") or [0.0, 0.0])[0]) - tcx) ** 2
                                           + (float((p.get("center") or [0.0, 0.0])[1]) - tcy) ** 2),
                        )
                pbb = hit.get("bbox") if hit else None
                obb = hit_other.get("bbox") if hit_other else None
                clip_bb = pbb
                if pbb and obb and len(pbb) >= 6 and len(obb) >= 6:
                    clip_bb = [
                        min(pbb[0], obb[0]), min(pbb[1], obb[1]), min(pbb[2], obb[2]),
                        max(pbb[3], obb[3]), max(pbb[4], obb[4]), max(pbb[5], obb[5]),
                    ]
                elif conflict.get("kind") == "prime_tower_collision" and isinstance(pt_c, dict) and pt_c.get("brim_rect_mm"):
                    r = pt_c["brim_rect_mm"]
                    ph = float(pt_c.get("height_mm") or 10.0)
                    if pbb and len(pbb) >= 6:
                        ix0, iy0 = max(pbb[0], r[0]), max(pbb[1], r[1])
                        ix1, iy1 = min(pbb[3], r[2]), min(pbb[4], r[3])
                        if ix1 > ix0 + 0.1 and iy1 > iy0 + 0.1:
                            clip_bb = [round(ix0, 2), round(iy0, 2), round(pbb[2], 2),
                                       round(ix1, 2), round(iy1, 2), round(max(pbb[2] + 2.0, min(pbb[5], ph)), 2)]
                    else:
                        clip_bb = [r[0], r[1], 0.0, r[2], r[3], ph]
                ckind = conflict.get("kind") or "part_collision"
                disp_name = (hit or {}).get("name") or pname or "Part"
                if ckind == "part_collision":
                    same_nm = bool(oname and oname.lower() == disp_name.lower())
                    v_title = ("%s · Support/brim overlap" % disp_name) if same_nm else ("%s · Collides with %s" % (disp_name, oname or "neighbor"))
                    v_detail = "Parts are too close — support or brim paths overlap"
                else:
                    v_title = conflict.get("title") or ("%s · Slicer conflict" % disp_name)
                    v_detail = conflict.get("detail") or "G-code path conflict"
                part_ids_list = [x["id"] for x in (hit, hit_other) if x and x.get("id")]
                exc.violation = {
                    "id": "viol_cli_%s_%s" % (ckind, (hit or {}).get("id") or pname or "part"),
                    "severity": "error",
                    "blocking": True,
                    "kind": ckind,
                    "autofix_kind": "move_inside",
                    "part_id": (hit or {}).get("id"),
                    "object_id": (hit or {}).get("object_id"),
                    "other_part_id": (hit_other or {}).get("id"),
                    "other_object_id": (hit_other or {}).get("object_id"),
                    "part_ids": part_ids_list,
                    "part_name": disp_name,
                    "title": v_title,
                    "detail": v_detail,
                    "clip_bbox": clip_bb,
                    "part_bbox": pbb,
                    "other_part_bbox": obb,
                }
            elif not isinstance(exc, gui_slicer.SliceCancelledError):
                raw_msg = str(exc or "Slicing failed").strip()
                clean_msg = re.sub(r"^CLI slice failed:\s*", "", raw_msg, flags=re.I)[:180]
                lo_msg = clean_msg.lower()
                can_repack = any(tok in lo_msg for tok in ("outside", "printable", "wipe tower", "brim", "support", "conflict", "exclusion", "too close"))
                exc.violation = {
                    "id": "viol_cli_slice_error_%s" % (pl_c["id"] if pl_c else plate_num),
                    "severity": "error",
                    "blocking": True,
                    "kind": "slice_error",
                    "autofix_kind": "move_inside" if can_repack else None,
                    "part_id": None,
                    "object_id": None,
                    "part_name": "Plate %d" % plate_num,
                    "title": "Slicer could not finish",
                    "detail": clean_msg,
                    "clip_bbox": None,
                    "part_bbox": None,
                }
            if getattr(exc, "violation", None) and pl_c is not None:
                req_pid = pr_id_c
                wrote_viol = False
                with hub.lock:
                    sel_pid = getattr(hub.orchestrator, "selected_printer_id", None) if hasattr(hub, "orchestrator") else None
                    if not req_pid or not sel_pid or str(sel_pid) == str(req_pid):
                        cur_rev = hub.plate_layout_rev_locked(pl_c)
                        pl_c["_cli_violations"] = (cur_rev, model_c, req_pid, [exc.violation])
                        pl_c["_viol_cache"] = None
                        hub.state["plates"] = hub.public_plates()
                        hub.bump_state_rev_locked()
                        wrote_viol = True
                if wrote_viol:
                    hub.broadcast("state", hub.snapshot_state())
            raise
        gui_slicer.verify_sliced_bed_type(out_path, want_bed, plate_num=plate_num)
        saved_g = save_disk_slice_cache(req_key, out_path, cli_res, plate_num)
        if saved_g:
            out_path = saved_g
            cli_res = dict(cli_res, file=saved_g)

    # Parse resulting G-code & compute Slice Breakdown right away; run heavy gc_lint in background!
    _emit_prog(85, "Parsing G-code…", phase="parsing")
    parsed = gc_parser.parse(out_path, plate=plate_num)
    seg_est = sum(len(ld.get("segs") or ()) for ld in (parsed.get("layers") or {}).values())
    defer_lint = seg_est > 250_000
    if defer_lint:
        lint_rep = {"status": "processing", "findings": [], "counts": {}, "summary": {}}
    else:
        lint_rep = gc_lint.lint(parsed)
        if isinstance(lint_rep, dict):
            lint_rep = dict(lint_rep)
            lint_rep["status"] = "ready"
    with hub.lock:
        pl = next((x for x in hub.plates if x["file"] == live_src and x["plate_num"] == plate_num), None)
        mesh = pl.get("_loaded_mesh") if pl else None
        pr_id_for_slice = slice_req.get("printer_id") or hub.orchestrator.selected_printer_id
        pr = hub.printer_mgr.get(pr_id_for_slice)
        bed_mm = tuple(pr.get("bed_mm") or layout.DEFAULT_BED_MM)
        excl_mm = layout.resolve_exclude_mm(pr.get("exclude_mm"))
        max_z_mm = hub.printer_max_z_mm(pr)
        pr_model_for_slice = str((pr or {}).get("model") or "").strip().upper()
    # Never borrow an unrelated currently-selected plate's mesh if pl wasn't loaded; read from pinned snapshot!
    if mesh is None:
        try:
            mesh = assembly.load(src, plate_num=plate_num)
        except Exception:
            mesh = None
    plate_parts = (mesh or {}).get("parts") or []

    _emit_prog(92, "Summarizing layers…", phase="parsing")
    summary = slice_summary.summarize_slice(
        parsed, result_json=cli_res, plate_parts=plate_parts,
        source_path=out_path, plate_num=plate_num,
        bed_mm=bed_mm, exclude_mm=excl_mm, lint_report=lint_rep,
        max_z_mm=max_z_mm, printer_model=pr_model_for_slice,
    )
    summary["lint_status"] = lint_rep.get("status", "ready")
    summary["printer_model"] = pr_model_for_slice
    summary["printer_id"] = pr.get("id")

    # Publish to active plate/workspace ONLY if geometry sig, printer_id, AND active slice_key still match (§5.3 / §6)!
    result_pkg = {"file": out_path, "cli": cli_res, "summary": summary, "_parsed": parsed, "_lint": lint_rep}
    published = publish_slice_result_if_current(
        hub, live_src, plate_num, req_sig, req_key, result_pkg,
        plate_id=slice_req.get("plate_id"),
        req_printer_id=slice_req.get("printer_id") or pr.get("id"),
    )
    if published:
        snap = hub.snapshot_state()
        evt = "loaded" if (pl is not None and snap.get("active_plate_id") == pl["id"]) else "state"
        hub.broadcast(evt, snap)
        if defer_lint and pl is not None:
            schedule_background_lint(
                hub, pl, parsed,
                summary_ctx={
                    "cli_res": cli_res,
                    "plate_parts": plate_parts,
                    "out_path": out_path,
                    "bed_mm": bed_mm,
                    "exclude_mm": excl_mm,
                    "max_z_mm": max_z_mm,
                    "printer_model": pr_model_for_slice,
                    "printer_id": pr.get("id"),
                },
            )
    return result_pkg


def publish_slice_result_if_current(
    hub, live_src, plate_num, req_sig, req_key, result_pkg, plate_id=None, req_printer_id=None,
):
    """Attach parsed slice + summary to active plate ONLY if geometry sig, printer_id, and slice_key still match."""
    parsed = result_pkg.get("_parsed")
    lint_rep = result_pkg.get("_lint")
    summary = result_pkg.get("summary")
    if not parsed or not summary:
        return False
    eff_req_pid = req_printer_id or (summary.get("printer_id") if isinstance(summary, dict) else None)
    with hub.lock:
        with hub.orchestrator.lock:
            cur_sig = slice_source_sig_locked(hub, live_src)
            pl = (
                next((x for x in hub.plates if x["id"] == plate_id), None)
                if plate_id else None
            ) or next((x for x in hub.plates if x["file"] == live_src and x["plate_num"] == plate_num), None)
            scope_key = (pl["id"] if pl is not None else plate_id) or plate_num
            cur_engine = str(hub.state.get("slicer_engine") or slicer_engines.DEFAULT_ENGINE_ID)
            req_engine = slicer_engines.DEFAULT_ENGINE_ID
            if isinstance(req_key, (tuple, list)):
                for item in req_key:
                    if isinstance(item, str) and item.startswith("eng:"):
                        req_engine = item[4:] or slicer_engines.DEFAULT_ENGINE_ID
                        break
            cur_pid = hub.orchestrator.selected_printer_id
            printer_matches = (not eff_req_pid or not cur_pid or str(eff_req_pid) == str(cur_pid))
            still_current = (
                (not req_sig or cur_sig == req_sig)
                and cur_engine == req_engine
                and printer_matches
                and hub.orchestrator.is_active_slice_key(scope_key, req_key, fallback_scope=plate_num)
            )
            if not still_current:
                return False
            sum_to_store = dict(summary)
            if eff_req_pid:
                sum_to_store["printer_id"] = eff_req_pid
            hub.slice_summaries[(live_src, plate_num)] = sum_to_store
            if pl is not None:
                was_unsliced = not bool(pl.get("has_gcode"))
                pl["_cli_violations"] = None
                pl["_viol_cache"] = None
                pl["_slice_printer_id"] = eff_req_pid
                pl["_parsed_slice"] = parsed
                pl["_lint_report"] = lint_rep
                pl["_cached_gcode_path"] = result_pkg.get("file") or pl.get("_cached_gcode_path")
                pl["_cached_cli_res"] = result_pkg.get("cli") or pl.get("_cached_cli_res")
                pl["_layer_cache"] = {}
                pl["_slice_3d_cache"] = None
                pl["has_gcode"] = True
                pl["slice_version"] = int(pl.get("slice_version") or 0) + 1
                pl["prediction_s"] = summary["time_s"]
                pl["weight_g"] = summary["total_g"]
                lnums = (parsed.get("layer_nums") or []) if isinstance(parsed, dict) else []
                top_layer = lnums[-1] if lnums else 1
                if isinstance(pl.get("view_state"), dict):
                    if was_unsliced or pl["view_state"].get("layer") not in lnums:
                        pl["view_state"]["layer"] = top_layer
                        pl["view_state"]["seg_in_layer"] = None
                hub.state["plates"] = hub.public_plates()
                hub.bump_state_rev_locked()
                if hub.state.get("active_plate_id") == pl["id"]:
                    hub.parsed_slice = parsed
                    hub.lint_report = lint_rep
                    hub.layer_cache = {}
                    hub.slice_3d_cache = None
                    hub.state["has_slice"] = True
                    hub.state["slice_version"] = pl["slice_version"]
                    if was_unsliced or hub.state.get("layer") not in lnums:
                        hub.state["layer"] = top_layer
                        hub.state["seg_in_layer"] = None
                    if isinstance(parsed, dict) and parsed.get("bbox"):
                        hub.state["viewport_2d"] = {"bbox": [round(v, 2) for v in parsed["bbox"]]}
                    hub.capture_active_plate_view_locked()
        return True


def extract_mesh_model_filaments(mesh, parts):
    """Extract all active 1-based model filaments from plate parts, including multi-color vertex-painted extruders."""
    m = mesh or {}
    fil_cols = list(m.get("filament_colours") or ())
    fil_types = list(m.get("filament_types") or ())
    fil_ids = list(m.get("filament_settings_id") or ())

    def _norm_hex(v):
        s = str(v or "").strip().upper()
        if not s:
            return ""
        if not s.startswith("#"):
            s = "#" + s
        return s[:7] if len(s) >= 7 else s

    norm_fil_cols = [_norm_hex(c) for c in fil_cols]
    seen_ext = {}

    def _add_ext(ext_num, fallback_part, fallback_hex=None):
        ext = max(1, int(ext_num or 1))
        if ext in seen_ext:
            return
        idx = ext - 1
        hx = (norm_fil_cols[idx] if idx < len(norm_fil_cols) and norm_fil_cols[idx] else "") or _norm_hex(fallback_hex) or _norm_hex(fallback_part.get("color_hex")) or "#888888"
        mat = (str(fil_types[idx]).strip() if idx < len(fil_types) and fil_types[idx] else "") or str(fallback_part.get("material") or "PLA")
        nm = (str(fil_ids[idx]).strip() if idx < len(fil_ids) and fil_ids[idx] else "") or str(fallback_part.get("filament") or mat or ("Color %d" % ext))
        seen_ext[ext] = {
            "slot_key": "fil_%d" % ext,
            "filament_id": ext,
            "extruder": ext,
            "model_idx": idx,
            "name": nm,
            "material": mat,
            "hex": hx,
            "total_g": 0.0,
        }

    for p in (parts or ()):
        if p.get("hidden") or p.get("parked"):
            continue
        base_ext = int(p.get("extruder") or 1)
        paint_exts = p.get("paint_extruders")
        if isinstance(paint_exts, (list, tuple)) and paint_exts:
            for pe in paint_exts:
                _add_ext(pe, p)
            continue
        _add_ext(base_ext, p)
        paint_cols = p.get("paint_colors")
        if isinstance(paint_cols, (list, tuple)) and len(paint_cols) > 1:
            for pc in paint_cols:
                nh = _norm_hex(pc)
                if not nh:
                    continue
                # Match painted hex to its 1-based project filament slot (skip already-added base slot if same color)
                matched_idx = None
                for ci, fc in enumerate(norm_fil_cols, 1):
                    if fc == nh and ci not in seen_ext:
                        matched_idx = ci
                        break
                if matched_idx is not None:
                    _add_ext(matched_idx, p, fallback_hex=nh)
                elif not any(v["hex"] == nh for v in seen_ext.values()):
                    next_ext = max(seen_ext.keys(), default=0) + 1
                    _add_ext(next_ext, p, fallback_hex=nh)

    return [seen_ext[k] for k in sorted(seen_ext.keys())]


def derive_canonical_mapping(hub, pl, parts, printer_id, status=None, mesh=None):
    """Derive the exact same AMS auto-matched mapping as Print Drawer (non-blocking cached status)."""
    if status is None:
        pr = hub.printer_mgr.get(printer_id)
        status = hub.printer_mgr.get_status_cached(pr)
    with hub.lock:
        if hasattr(hub, "get_manual_ams_picks_locked"):
            picks = hub.get_manual_ams_picks_locked(pl["id"] if pl else "", printer_id)
        else:
            picks = dict(hub.manual_ams_picks.get(pl["id"] if pl else "") or {})
        if mesh is None and pl is not None:
            mesh = pl.get("_loaded_mesh") or (hub.print_loaded_mesh if hub.state.get("active_plate_id") == pl.get("id") else None)
    model_fils = extract_mesh_model_filaments(mesh, parts)
    matched = filaments.auto_match_filaments(model_fils, status.get("trays") or [], manual_picks=picks)
    ams_off = bool(status.get("connected") and not status.get("ams_online"))
    out = []
    for m in matched:
        tray = m.get("tray") or {}
        out.append({
            "slot_key": m["slot_key"],
            "filament_id": m["filament_id"],
            "model_idx": m["model_idx"],
            "slot": "EXT" if ams_off else (m.get("slot") or "EXT"),
            "expected_material": tray.get("material") or m.get("model_material") or "PLA",
            "expected_hex": tray.get("color_hex") or m.get("model_hex") or "#888888",
            "profile_id": tray.get("profile_id"),
            "profile_name": tray.get("profile_name"),
            "requires_reslice": bool(m.get("material_mismatch_warn")),
        })
    return out


def start_background_slice(hub, body):
    snap_src = None
    ctx = None
    for _ in range(4):
        sess_to_flush = None
        with hub.lock:
            pl = hub.active_plate_record_locked(body.get("plate_id"))
            if not pl:
                raise ValueError("no active plate to slice")
            f = pl["file"]
            sess = hub.session_for_file_locked(f)
            if sess is not None and sess.is_dirty():
                sess_to_flush = sess
            else:
                pn = pl["plate_num"]
                pl_id = pl["id"]
                raw_nm = str(pl.get("name") or "").strip()
                proj_id_sl = hub.plate_project_id_locked(pl)
                src_sl = hub.plate_source_file_locked(pl)
                proj_nm_sl = hub.project_display_name_locked(proj_id_sl, src_sl, fallback_plate_name=raw_nm)
                if proj_nm_sl:
                    pl_label = f"{proj_nm_sl} · Plate {pn}"
                else:
                    pl_label = f"Plate {pn}" + (f" · {raw_nm}" if raw_nm and not raw_nm.lower().startswith("plate ") else "")
                skip_objs = sess.get_skip_object_ids(pn) if sess else []
                bed_type = sess.get_bed_type(plate_num=pn) if sess else ((pl.get("_loaded_mesh") or {}).get("bed_type") or "Textured PEI Plate")
                proj_cfg = None
                if sess is not None:
                    try:
                        proj_cfg = sess.get_project_config()
                    except Exception:
                        proj_cfg = None
                print_sig = slice_source_sig_locked(hub, f)
                file_sig0 = hub.file_sig(f)
                raw_printer_id = body.get("printer_id") or hub.orchestrator.selected_printer_id
                pr = hub.printer_mgr.get(raw_printer_id)
                printer_id = pr["id"] if pr else raw_printer_id
                printer_model = str((pr or {}).get("model") or "").strip().upper()
                bed_mm = list((pr or {}).get("bed_mm") or layout.DEFAULT_BED_MM)
                excl_mm = list(layout.resolve_exclude_mm((pr or {}).get("exclude_mm")))
                timelapse = bool(body.get("timelapse", False))
                mesh = pl.get("_loaded_mesh") or (hub.print_loaded_mesh if hub.state.get("active_plate_id") == pl_id else None)
                parts = (mesh or {}).get("parts") or []
                pt_slice = hub.prime_tower_for_plate_locked(pl, mesh, bed_mm=tuple(bed_mm))
                client_mapping = body.get("mapping") or []
                slicer_eng = str(body.get("slicer_engine") or hub.state.get("slicer_engine") or slicer_engines.DEFAULT_ENGINE_ID).strip()
                ctx = (pl, f, pn, pl_id, pl_label, skip_objs, bed_type, proj_cfg, print_sig, file_sig0,
                       printer_id, printer_model, bed_mm, excl_mm, timelapse, mesh, parts, pt_slice, client_mapping, slicer_eng)
        if sess_to_flush is not None:
            sess_to_flush.flush_to_disk(wait=True)
            continue
        f_snap = ctx[1]
        sig_snap = ctx[8]
        fsig_snap = ctx[9]
        snap_path, tmp_snap = stage_snapshot_source_for_slice(f_snap, sig_snap)
        with hub.lock:
            sess_now = hub.session_for_file_locked(f_snap)
            verified = (
                not (sess_now is not None and sess_now.is_dirty())
                and slice_source_sig_locked(hub, f_snap) == sig_snap
                and hub.file_sig(f_snap) == fsig_snap
            )
        if verified:
            snap_src = promote_staged_snapshot(snap_path, tmp_snap)
            break
        discard_staged_snapshot(tmp_snap)
        ctx = None
    if ctx is None or not snap_src:
        raise RuntimeError("plate source changed concurrently while preparing slice snapshot")
    (pl, f, pn, pl_id, pl_label, skip_objs, bed_type, proj_cfg, print_sig, _fsig,
     printer_id, printer_model, bed_mm, excl_mm, timelapse, mesh, parts, pt_slice, client_mapping, slicer_eng) = ctx
    mapping = client_mapping if client_mapping else derive_canonical_mapping(hub, pl, parts, printer_id, mesh=mesh)
    prof_paths = resolve_profile_paths_for_mapping(hub, mapping, printer_id, project_cfg=proj_cfg)
    skey = print_pipeline.build_slice_key(
        print_sig, pn, bed_type, timelapse, skip_objs, prof_paths,
        printer_model=printer_model, slicer_engine=slicer_eng, printer_id=printer_id,
    )
    req = {
        "plate_id": pl_id,
        "plate_label": pl_label,
        "printer_id": printer_id,
        "slice_key": skey,
        "print_sig": print_sig,
        "plate_num": pn,
        "bed_type": bed_type,
        "printer_model": printer_model,
        "slicer_engine": slicer_eng,
        "bed_mm": bed_mm,
        "exclude_mm": excl_mm,
        "prime_tower": pt_slice,
        "timelapse": timelapse,
        "skip_objects": skip_objs,
        "resolved_filament_profiles": prof_paths,
        "source_3mf": snap_src,
        "live_source_3mf": f,
        "timeout_s": hub.orchestrator.slice_timeout_s,
    }
    res = hub.orchestrator.start_slice(
        req,
        priority=bool(body.get("priority", False)),
        preempt=bool(body.get("preempt", False)),
    )
    if res.get("state") == "done" and res.get("cached"):
        cached_pkg = hub.orchestrator.get_cached_slice(skey)
        if cached_pkg:
            if publish_slice_result_if_current(
                hub, f, pn, print_sig, skey, cached_pkg, plate_id=pl_id, req_printer_id=printer_id,
            ):
                hub.broadcast("loaded", hub.snapshot_state())
    return res
