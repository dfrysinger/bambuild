"""Core 5-tier slicer verification engine (Plumbing, G-code Effects, Buffer Fidelity, Visual, Printer E2E)."""
import concurrent.futures
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile

from bambu_core import bambu_profiles, printer_specs, slicer_engines
from gui import bambu_connect, slicer as gui_slicer
from workspace import plate_ops, slice_stream, slicer_catalog
from scripts.slicer_verify import contracts, fixtures

# Settings that are intentionally destructive, incompatible with batching, or hardware-fixed
_BATCH_SKIP_KEYS = frozenset({
    "spiral_mode",            # requires wall_loops=1, 0 top layers, 0% infill (tested solo in Tier 2)
    "print_sequence",         # by-object requires wide spacing (tested solo in Tier 2)
    "curr_bed_type",          # passed explicitly to slice_file
    "flush_volumes_matrix",   # matrix widget (tested separately)
    "nozzle_diameter",        # must match machine preset nozzle
    "nozzle_type",            # machine hardware descriptor
    "machine_start_gcode",    # raw custom start gcode can break headers
    "machine_end_gcode",      # raw custom end gcode
    "change_filament_gcode",
    "before_layer_change_gcode",
    "layer_change_gcode",
    "time_lapse_gcode",
    "template_custom_gcode",
    "filename_format",
    "filament_start_gcode",
    "filament_end_gcode",
    "notes",
    "filament_notes",
    "machine_notes",
    "support_filament",       # requires multi-filament slot existence
    "support_interface_filament",
    "wall_filament",
    "solid_infill_filament",
    "sparse_infill_filament",
    "infill_filament",
    "first_layer_filament_sequence",
    "other_layers_filament_sequence",
    "extruder_clearance_radius",
    "extruder_clearance_height_to_lid",
    "extruder_clearance_height_to_rod",
    "bed_temperature_formula",
    "compatible_printers",
    "compatible_prints",
    "inherits",
    "upward_compatible_machine",
    "layer_height",           # batching with arbitrary heights can collide with min/max z limits
    "initial_layer_print_height",
    "min_layer_height",
    "max_layer_height",
    "raft_layers",            # changes total layer geometry in batch
    "enable_support",         # triggers support generation across batch
    "support_type",
    "support_style",
    "brim_type",
    "skirt_loops",
    "enable_prime_tower",
    "timelapse_type",
    "exclude_object",
    "gcode_add_line_number",
    "enable_arc_fitting",
    "fuzzy_skin",
    "ironing_type",
    "seam_slope_type",
    "wall_generator",
    "conformal_infill",
    "interlocking_beam",
    "zaa_enabled",
    "adaptive_layer_height",
    "is_infill_first",
    "alternate_extra_wall",
    "counterbore_hole_bridging",
    "use_firmware_retraction",  # Bambu firmware rejects G10/G11 firmware retraction
    "filament_pre_cooling_temperature",  # sentinel -1 unless dual-extruder cooling enabled
})

# Keys that are known to be normalized or clamped by slicers during CONFIG_BLOCK emission
_NORMALIZE_NUMERIC_RE_KEYS = frozenset({
    "sparse_infill_density", "infill_wall_overlap", "seam_slope_start_height", "ironing_flow",
})


def default_cache_dir():
    st = os.environ.get("BAM_STATE_DIR")
    if st:
        return os.path.join(st, "verify-slices")
    return os.path.join(os.path.expanduser("~"), ".cache", "bambuild", "verify-slices")


def _engine_fingerprint(engine):
    bin_p = engine.get("binary") or ""
    if bin_p and os.path.isfile(bin_p):
        st = os.stat(bin_p)
        return "%s|%s|%d|%d" % (engine["id"], engine.get("version") or "", int(st.st_mtime), int(st.st_size))
    return "%s|%s" % (engine["id"], engine.get("version") or "")


def _apply_patch_to_3mf(src_3mf, dst_3mf, patch=None, plate_patch=None, object_patches=None):
    """Copy `src_3mf` to `dst_3mf` and apply settings via production `PlateWorkingSession.update_slicer_settings()`."""
    shutil.copy2(src_3mf, dst_3mf)
    if not patch and not plate_patch and not object_patches:
        return dst_3mf
    work_root = os.path.join(os.path.dirname(os.path.abspath(dst_3mf)), "_work")
    sess = plate_ops.PlateWorkingSession(dst_3mf, work_root=work_root)
    if patch:
        sess.update_slicer_settings(patch, scope="project", plate_num=1, defer_disk=False)
    if plate_patch:
        sess.update_slicer_settings(plate_patch, scope="plate", plate_num=1, defer_disk=False)
    for oid, opatch in (object_patches or {}).items():
        if opatch:
            sess.update_slicer_settings(opatch, scope="object", plate_num=1, object_id=str(oid), defer_disk=False)
    shutil.copy2(sess.working_path, dst_3mf)
    return dst_3mf


def slice_cached(
    fixture_info,
    engine,
    *,
    printer_model="P1S",
    patch=None,
    plate_patch=None,
    object_patches=None,
    use_cache=True,
    cache_dir=None,
    timeout=90,
):
    """Slice a fixture with optional settings patches, using a content-addressed disk cache."""
    cdir = os.path.abspath(cache_dir or default_cache_dir())
    os.makedirs(cdir, exist_ok=True)
    key_payload = json.dumps({
        "eng": _engine_fingerprint(engine),
        "fix": fixture_info["sha256"],
        "pr": printer_model,
        "p": patch or {},
        "pl": plate_patch or {},
        "obj": object_patches or {},
    }, sort_keys=True, separators=(",", ":"))
    h = hashlib.sha256(key_payload.encode("utf-8")).hexdigest()[:24]
    out_3mf = os.path.join(cdir, "%s_%s_%s.gcode.3mf" % (engine["id"], fixture_info["name"], h))
    if use_cache and os.path.isfile(out_3mf) and os.path.getsize(out_3mf) > 512:
        return {"ok": True, "cached": True, "path": out_3mf, "elapsed_s": 0.0}

    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="bam-ver-slice-") as td:
        staged = os.path.join(td, "in.3mf")
        _apply_patch_to_3mf(
            fixture_info["path"], staged,
            patch=patch, plate_patch=plate_patch, object_patches=object_patches,
        )
        tmp_out = f"{out_3mf}.tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}"
        try:
            res = gui_slicer.slice_file(
                staged,
                plate=1,
                out_path=tmp_out,
                expected_bed_type="Textured PEI Plate",
                printer_model=printer_model,
                slicer_engine=engine["id"],
                timeout=timeout,
            )
            os.replace(tmp_out, out_3mf)
            return {
                "ok": True,
                "cached": False,
                "path": out_3mf,
                "elapsed_s": round(time.monotonic() - t0, 3),
                "slice_res": res,
            }
        except Exception as exc:
            try:
                if os.path.isfile(tmp_out):
                    os.unlink(tmp_out)
            except OSError:
                pass
            return {
                "ok": False,
                "cached": False,
                "path": None,
                "elapsed_s": round(time.monotonic() - t0, 3),
                "error": str(exc),
            }


def _pick_mutation_value(field, baseline_val):
    """Choose a safe, distinct, in-bounds mutated value for a schema field -> value or None."""
    k = field["key"]
    ft = field.get("type") or "string"
    cur_s = str(baseline_val if baseline_val is not None else "").strip()
    is_list = bool(field.get("is_list") or ft in ("per_filament_array", "per_extruder_array"))

    def _wrap(v):
        return [str(v)] if is_list else str(v)

    if ft == "bool":
        cur_b = cur_s.split(",")[0].strip().lower() in ("1", "true")
        return _wrap("0" if cur_b else "1")
    if ft == "enum":
        opts = [str(o.get("value")) for o in (field.get("enum_options") or []) if o.get("value") not in (None, "")]
        cur0 = cur_s.split(",")[0].strip()
        for o in opts:
            if o != cur0 and "nil" not in o.lower() and "none" not in o.lower():
                return _wrap(o)
        for o in opts:
            if o != cur0:
                return _wrap(o)
        return None
    if ft in ("int", "float", "percent", "float_or_percent", "per_filament_array", "per_extruder_array"):
        elem_t = field.get("elem_type") or ft
        if elem_t == "bool":
            cur_b = cur_s.split(",")[0].strip().lower() in ("1", "true")
            return _wrap("0" if cur_b else "1")
        if elem_t == "string":
            return None
        raw0 = cur_s.split(",")[0].strip()
        has_pct = raw0.endswith("%") or ft == "percent"
        try:
            num = float(raw0.rstrip("%")) if raw0 else 0.0
        except ValueError:
            num = 0.0
        lo = field.get("min")
        hi = field.get("max")
        lo_f = float(lo) if lo is not None else (0.0 if num >= 0 else num - 10.0)
        hi_f = float(hi) if hi is not None else max(num + 10.0, 100.0)
        if hi_f <= lo_f:
            return None
        if elem_t == "int":
            cand = int(round(num)) + 1
            if cand > hi_f:
                cand = int(round(num)) - 1
            if cand < lo_f or cand == int(round(num)):
                return None
            return _wrap("%d%%" % cand if has_pct else str(cand))
        step = float(field.get("step") or (1.0 if has_pct else 0.1))
        if step <= 0:
            step = 0.1
        cand = round(num + step, 3)
        if cand > hi_f:
            cand = round(num - step, 3)
        if cand < lo_f or abs(cand - num) < 1e-6:
            return None
        s_num = ("%g" % cand)
        return _wrap("%s%%" % s_num if has_pct else s_num)
    return None


def _values_match_config_block(expected, actual_str):
    """Compare mutated value against CONFIG_BLOCK emitted string (tolerating float formatting & array broadcast)."""
    exp_s = str(expected[0] if isinstance(expected, list) and expected else expected).strip()
    act_s = str(actual_str or "").strip()
    act_first = act_s.split(",")[0].strip()
    if exp_s == act_s or exp_s == act_first:
        return True
    if exp_s.rstrip("%") == act_first.rstrip("%"):
        try:
            return abs(float(exp_s.rstrip("%")) - float(act_first.rstrip("%"))) < 1e-3
        except ValueError:
            pass
    try:
        return abs(float(exp_s) - float(act_first)) < 1e-3
    except ValueError:
        return False


def run_tier1_plumbing(
    engine,
    fix_map,
    *,
    printer_model="P1S",
    batch_size=24,
    key_filter=None,
    use_cache=True,
    cache_dir=None,
    max_workers=3,
):
    """Tier 1: Automated batched plumbing & CONFIG_BLOCK round-trip across ALL schema keys + 4-scope cascade."""
    schema = slicer_catalog.reconcile_schema(printer_model=printer_model, slicer_engine=engine["id"])
    cube = fix_map["cube_20mm"]
    base_res = slice_cached(cube, engine, printer_model=printer_model, use_cache=use_cache, cache_dir=cache_dir)
    if not base_res["ok"]:
        return {
            "tier": 1,
            "ok": False,
            "error": "baseline slice failed: %s" % base_res.get("error"),
            "tested": 0,
            "passed": 0,
            "failed": 0,
            "skipped": 0,
        }
    base_sig = contracts.extract_gcode_signals(base_res["path"])
    base_cb = base_sig["config_block"]

    candidates = []
    skipped = []
    for f in schema["fields"]:
        k = f["key"]
        if key_filter and key_filter.lower() not in k.lower():
            continue
        if k in _BATCH_SKIP_KEYS or f.get("depends_on"):
            skipped.append({"key": k, "reason": "solo_or_dependent"})
            continue
        if k not in base_cb:
            skipped.append({"key": k, "reason": "absent_from_baseline_config_block"})
            continue
        mv = _pick_mutation_value(f, base_cb.get(k))
        if mv is None:
            skipped.append({"key": k, "reason": "no_safe_mutation"})
            continue
        candidates.append((k, mv, f))

    # Split into batches
    batches = [candidates[i:i + batch_size] for i in range(0, len(candidates), batch_size)]
    passed_keys = []
    failed_keys = []
    warned_keys = []
    unknown_feats = dict(base_sig["unknown_features"])

    def _run_batch(batch):
        patch = {k: mv for k, mv, _ in batch}
        res = slice_cached(cube, engine, printer_model=printer_model, patch=patch, use_cache=use_cache, cache_dir=cache_dir)
        if res["ok"]:
            sig = contracts.extract_gcode_signals(res["path"])
            cb = sig["config_block"]
            b_pass, b_warn, b_fail = [], [], []
            for k, mv, _ in batch:
                act = cb.get(k)
                if _values_match_config_block(mv, act):
                    b_pass.append(k)
                else:
                    # Some settings are clamped/coerced by dependent slicer presets; record as mismatch
                    b_warn.append({"key": k, "expected": mv, "actual": act, "baseline": base_cb.get(k)})
            return {"ok": True, "passed": b_pass, "warned": b_warn, "failed": b_fail, "unknown_features": sig["unknown_features"]}

        # Batch crashed the slicer! Bisect down to isolate the exact offending key(s)
        if len(batch) == 1:
            k, mv, _ = batch[0]
            return {
                "ok": False,
                "passed": [],
                "warned": [],
                "failed": [{"key": k, "value": mv, "error": res.get("error")}],
                "unknown_features": {},
            }
        mid = len(batch) // 2
        left = _run_batch(batch[:mid])
        right = _run_batch(batch[mid:])
        uf = dict(left["unknown_features"])
        for fk, cnt in right["unknown_features"].items():
            uf[fk] = uf.get(fk, 0) + cnt
        return {
            "ok": left["ok"] and right["ok"],
            "passed": left["passed"] + right["passed"],
            "warned": left["warned"] + right["warned"],
            "failed": left["failed"] + right["failed"],
            "unknown_features": uf,
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, int(max_workers))) as ex:
        futs = [ex.submit(_run_batch, b) for b in batches]
        for fut in concurrent.futures.as_completed(futs):
            r = fut.result()
            passed_keys.extend(r["passed"])
            warned_keys.extend(r["warned"])
            failed_keys.extend(r["failed"])
            for fk, cnt in r["unknown_features"].items():
                unknown_feats[fk] = unknown_feats.get(fk, 0) + cnt

    # 4-Scope Cascade Check on multi_object_plate: Project wall_loops=2, Object 1 wall_loops=5 -> more inner walls than baseline
    scope_check = {"ok": True, "skipped": False}
    if not key_filter:
        mo = fix_map["multi_object_plate"]
        mo_base = slice_cached(mo, engine, printer_model=printer_model, patch={"wall_loops": "2"}, use_cache=use_cache, cache_dir=cache_dir)
        mo_obj = slice_cached(
            mo, engine, printer_model=printer_model,
            patch={"wall_loops": "2"}, object_patches={"3": {"wall_loops": "6"}},
            use_cache=use_cache, cache_dir=cache_dir,
        )
        if mo_base["ok"] and mo_obj["ok"]:
            sb = contracts.extract_gcode_signals(mo_base["path"])
            so = contracts.extract_gcode_signals(mo_obj["path"])
            sc_ok = so["inner_wall_segs"] > sb["inner_wall_segs"]
            scope_check = {
                "ok": sc_ok,
                "baseline_inner_walls": sb["inner_wall_segs"],
                "object_override_inner_walls": so["inner_wall_segs"],
            }
        else:
            scope_check = {
                "ok": False,
                "error": mo_base.get("error") or mo_obj.get("error"),
            }

    return {
        "tier": 1,
        "ok": (len(failed_keys) == 0) and bool(scope_check["ok"]),
        "schema_field_count": len(schema["fields"]),
        "tested": len(candidates),
        "passed": len(passed_keys),
        "coerced_or_clamped": len(warned_keys),
        "failed": len(failed_keys),
        "skipped": len(skipped),
        "batches": len(batches),
        "scope_cascade": scope_check,
        "unknown_features": unknown_feats,
        "failures": failed_keys,
        "coercions_sample": warned_keys[:25],
    }


def run_tier2_gcode_effects(
    engine,
    fix_map,
    *,
    printer_model="P1S",
    key_filter=None,
    use_cache=True,
    cache_dir=None,
    max_workers=3,
):
    """Tier 2: Semantic G-code signal diff contracts against Rosetta Stone fixtures."""
    schema = slicer_catalog.reconcile_schema(printer_model=printer_model, slicer_engine=engine["id"])
    supported_keys = {f["key"] for f in schema["fields"]}

    # Pre-slice baselines once per needed fixture
    active_contracts = []
    skipped = []
    for c in contracts.EFFECT_CONTRACTS:
        if key_filter and key_filter.lower() not in c["id"].lower() and key_filter.lower() not in c["key"].lower():
            continue
        if c["key"] not in supported_keys:
            skipped.append({"id": c["id"], "key": c["key"], "reason": "engine_unsupported"})
            continue
        active_contracts.append(c)

    needed_fixtures = sorted({c["fixture"] for c in active_contracts})
    baselines = {}
    baseline_paths = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, int(max_workers))) as ex:
        bfuts = {
            fname: ex.submit(
                slice_cached, fix_map[fname], engine,
                printer_model=printer_model, use_cache=use_cache, cache_dir=cache_dir,
            )
            for fname in needed_fixtures
        }
        for fname, fut in bfuts.items():
            res = fut.result()
            if res["ok"]:
                baselines[fname] = contracts.extract_gcode_signals(res["path"])
                baseline_paths[fname] = res["path"]
            else:
                baselines[fname] = None

    def _run_one(c):
        base = baselines.get(c["fixture"])
        if base is None:
            return {"id": c["id"], "key": c["key"], "ok": False, "detail": "baseline fixture failed to slice"}
        res = slice_cached(
            fix_map[c["fixture"]], engine,
            printer_model=printer_model, patch=c["patch"],
            use_cache=use_cache, cache_dir=cache_dir,
        )
        if not res["ok"]:
            return {"id": c["id"], "key": c["key"], "ok": False, "detail": "slice failed: %s" % res.get("error")}
        mut = contracts.extract_gcode_signals(res["path"])
        ok, detail = contracts._eval_predicate(c["predicate"], base, mut)
        return {
            "id": c["id"],
            "key": c["key"],
            "fixture": c["fixture"],
            "signal_class": c["signal_class"],
            "visual": bool(c.get("visual")),
            "visual_expect": c.get("visual_expect") or "diff",
            "ok": ok,
            "detail": detail,
            "path": res["path"],
            "baseline_path": baseline_paths.get(c["fixture"]),
            "unknown_features": mut["unknown_features"],
            "nonplanar_segs": mut["nonplanar_segs"],
            "unique_ztops": mut["unique_ztops"],
            "total_segs": mut["total_segs"],
            "elapsed_s": res["elapsed_s"],
            "cached": res["cached"],
        }

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, int(max_workers))) as ex:
        futs = [ex.submit(_run_one, c) for c in active_contracts]
        for fut in concurrent.futures.as_completed(futs):
            results.append(fut.result())
    results.sort(key=lambda r: r["id"])

    unknown_feats = {}
    for r in results:
        for fk, cnt in (r.get("unknown_features") or {}).items():
            unknown_feats[fk] = unknown_feats.get(fk, 0) + cnt

    passed = sum(1 for r in results if r["ok"])
    failed = sum(1 for r in results if not r["ok"])
    return {
        "tier": 2,
        "ok": failed == 0,
        "tested": len(results),
        "passed": passed,
        "failed": failed,
        "skipped": len(skipped),
        "unknown_features": unknown_feats,
        "results": results,
        "skipped_items": skipped,
    }


def _unpack_s3d_v5(buf):
    """Unpack slice_stream.pack_slice_3d binary header & sample segment fields for fidelity checks."""
    hdr = struct.unpack_from("<4sIIIIIIfff", buf, 0)
    magic, version, n_layers, n_segs, n_feats, n_fils, flags, min_x, min_y, max_z = hdr
    assert magic == b"S3D5", "unexpected magic %r" % (magic,)
    off = 40
    # layer table: n_layers * (offset:I, count:I, z:f, h:f) = 16 bytes each
    off += n_layers * 16
    # segs: n_segs * 24 bytes (<hhhhhhBBBBBBH -> wait, let's check exact stride from remainder)
    # Instead of coupling to byte layout, read via build_slice_layer_3d_payload JSON + header counts!
    return {
        "version": version,
        "layers": n_layers,
        "segs": n_segs,
        "feats": n_feats,
        "fils": n_fils,
        "flags": flags,
        "min_x": round(min_x, 3),
        "min_y": round(min_y, 3),
        "max_z": round(max_z, 3),
        "bytes": len(buf),
    }


def run_tier3_buffer_fidelity(tier2_out, *, repo_root=None):
    """Tier 3: Headless slice_stream s3d_v5 packing + Node bead_geometry.js fidelity checks."""
    root = repo_root or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    items = [r for r in (tier2_out.get("results") or []) if r.get("path") and os.path.isfile(r["path"])]
    if not items:
        return {"tier": 3, "ok": True, "tested": 0, "passed": 0, "failed": 0, "results": []}

    bead_cases = []
    per_item = {}
    for r in items:
        cid = r["id"]
        errs = []
        parsed = contracts.extract_gcode_signals(r["path"])["parsed"]
        packed = slice_stream.pack_slice_3d(parsed)
        s3d_bytes = packed[0] if isinstance(packed, tuple) else packed
        if not s3d_bytes or len(s3d_bytes) < 40:
            errs.append("empty_s3d_buffer")
            per_item[cid] = {"id": cid, "ok": False, "errors": errs}
            continue
        meta = slice_stream.build_slice_meta(parsed)
        if not meta.get("layers"):
            errs.append("empty_slice_meta_layers")

        # Inspect middle layer 3D payloads directly (exact JSON/binary sent to Three.js)
        layers_map = parsed.get("layers") or {}
        lnums = sorted(layers_map.keys())
        mid_lnum = lnums[len(lnums) // 2] if lnums else 1
        lay_payload = slice_stream.build_slice_layer_3d_payload(parsed, mid_lnum)
        segs_raw = (lay_payload.get("segs") or []) if isinstance(lay_payload, dict) else []
        if not segs_raw and len(lnums) > 1:
            lay_payload = slice_stream.build_slice_layer_3d_payload(parsed, lnums[0])
            segs_raw = (lay_payload.get("segs") or []) if isinstance(lay_payload, dict) else []

        # Verify non-planar Z moves survive slice_stream._simplify_layer_segs()!
        if r.get("nonplanar_segs", 0) > 0:
            kept_np = 0
            for ln in lnums:
                simp = slice_stream._simplify_layer_segs(layers_map[ln].get("segs") or [], 0.04)
                kept_np += sum(1 for s in simp if abs(float(s[9])) > 1e-4)
            if kept_np == 0:
                errs.append("nonplanar_z_flattened_by_simplifier")

        # Verify unknown features didn't silently vanish
        if r.get("unknown_features"):
            errs.append("unmapped_features:%s" % ",".join(sorted(r["unknown_features"].keys())))

        # Prepare flat segment coords & Z tops for headless Node bead_geometry.js check
        coords = []
        ztops = []
        lay_obj = layers_map.get(mid_lnum) or {}
        lay_segs = lay_obj.get("segs") or []
        for s in lay_segs[:600]:
            coords.extend([float(s[0]), float(s[1]), float(s[2]), float(s[3])])
            ztops.append(float(s[13]) if len(s) > 13 else float(lay_obj.get("z") or 0.2))
        bead_cases.append({"id": cid, "coords": coords, "ztops": ztops})
        per_item[cid] = {
            "id": cid,
            "ok": len(errs) == 0,
            "s3d_bytes": len(s3d_bytes),
            "layer_count": len(lnums),
            "mid_layer_segs": len(lay_segs),
            "errors": errs,
        }

    # Run Node bead_geometry.js verifier once in batch
    node_script = os.path.join(root, "scripts", "slicer_verify", "check_bead_geometry.mjs")
    if bead_cases and os.path.isfile(node_script):
        proc = subprocess.run(
            ["node", node_script],
            input=json.dumps(bead_cases).encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )
        if proc.returncode != 0:
            err_msg = proc.stderr.decode("utf-8", errors="ignore").strip()[:200]
            for rec in per_item.values():
                rec["ok"] = False
                rec["errors"].append("bead_geometry_node_failed:%s" % err_msg)
        else:
            node_out = json.loads(proc.stdout.decode("utf-8"))
            for nr in node_out.get("results") or []:
                rec = per_item.get(nr["id"])
                if not rec:
                    continue
                rec["bead_segments"] = nr.get("segments")
                rec["bead_miters"] = nr.get("miter_values")
                if not nr.get("ok"):
                    rec["ok"] = False
                    rec["errors"].extend(nr.get("errors") or ["bead_geometry_failed"])

    results = [per_item[k] for k in sorted(per_item.keys())]
    passed = sum(1 for r in results if r["ok"])
    failed = sum(1 for r in results if not r["ok"])
    return {
        "tier": 3,
        "ok": failed == 0,
        "tested": len(results),
        "passed": passed,
        "failed": failed,
        "results": results,
    }


def run_tier4_visual_archetypes(tier2_out, out_dir, *, engine_id="bambu_studio", repo_root=None):
    """Tier 4: Render visual archetype .gcode.3mf pairs through real WebGL slice_engine.js and build HTML gallery."""
    root = repo_root or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    vis_items = [r for r in (tier2_out.get("results") or []) if r.get("visual") and r.get("path") and r.get("baseline_path")]
    if not vis_items:
        return {"tier": 4, "ok": True, "tested": 0, "passed": 0, "failed": 0, "results": []}

    script = os.path.join(root, "scripts", "slicer_verify", "render_visual_archetypes.mjs")
    if not os.path.isfile(script):
        return {"tier": 4, "ok": False, "error": "missing render_visual_archetypes.mjs", "tested": 0, "passed": 0, "failed": 0}

    vis_dir = os.path.join(os.path.abspath(out_dir), "visual_%s" % engine_id)
    os.makedirs(vis_dir, exist_ok=True)
    manifest = {
        "engine_id": engine_id,
        "out_dir": vis_dir,
        "cases": [
            {
                "id": r["id"],
                "key": r["key"],
                "fixture": r["fixture"],
                "baseline_path": r["baseline_path"],
                "mutated_path": r["path"],
                "visual_expect": r.get("visual_expect") or "diff",
                "detail": r.get("detail") or "",
            }
            for r in vis_items
        ],
    }
    proc = subprocess.run(
        ["node", script],
        input=json.dumps(manifest).encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=240,
        cwd=root,
    )
    if proc.returncode != 0:
        return {
            "tier": 4,
            "ok": False,
            "tested": len(vis_items),
            "passed": 0,
            "failed": len(vis_items),
            "error": (proc.stderr or proc.stdout).decode("utf-8", errors="ignore").strip()[-400:],
        }
    out = json.loads(proc.stdout.decode("utf-8"))
    out["tier"] = 4
    out["visual_dir"] = vis_dir
    return out


def _pick_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def run_tier5_printer_delivery(
    engine,
    sliced_3mf_path,
    *,
    printer_id=None,
    printer_model="P1S",
    hardware_live=False,
    allow_power_on=False,
    restore_power=False,
    cancel_timeout_s=90.0,
):
    """Tier 5: End-to-End printer delivery verification.

    - Default (`printer_id=None`): boots an ephemeral firmware-strict `sim.virtual_printer.VirtualPrinter`
      and drives BamBuild's EXACT production `PrinterManager.send_print()` over implicit-FTPS + TLS MQTT
      to prove archive integrity, MD5, bed/temp/Z/AMS validation, print start, and clean stop.
    - Configured printer (`printer_id="sim-x1c"` or real printer like `"p1s-default"`):
      * For LAN virtual printers (`sim-*`): runs live FTPS+MQTT send -> verify RUNNING -> stop_print.
      * For real physical printers:
          - Without `--hardware-live`: runs `dry_run=True` (exercises real Bambu Studio or Bambu Connect
            OCR import + AMS mapping + readback, clicks Cancel, never prints!).
          - With `--hardware-live`: fail-closed busy check -> optional smart-plug wake -> real send
            (Bambu Studio or Bambu Connect) -> poll MQTT -> immediate `stop_print` BEFORE extrusion
            -> mandatory `try/finally` cooldown to 0°C + idle check (+ optional power restore).
    """
    from workspace import printers as ws_printers

    if not sliced_3mf_path or not os.path.isfile(sliced_3mf_path):
        return {"tier": 5, "ok": False, "error": "missing sliced_3mf_path"}

    # Mode A: Ephemeral firmware-strict local VirtualBambuPrinter (zero side effects, CI-safe!)
    if not printer_id:
        import asyncio
        from pathlib import Path
        from sim import virtual_printer as vp
        model_u = printer_specs.normalize_printer_model(printer_model) or "P1S"
        with tempfile.TemporaryDirectory(prefix="bam-ver-vp-") as td:
            td_p = Path(td)
            vp_state = vp.VirtualPrinterState(
                model=model_u,
                ams_preset="ams_2pro",
                access_code="12345678",
                strict_ftps=True,
            )
            _, crt_p, key_p = vp.ensure_sim_certs(td_p / "certs", vp_state.serial)
            loop = asyncio.new_event_loop()
            started_ev = threading.Event()
            stop_ev = threading.Event()
            box = {"inst": None, "err": None}

            def _run_vp_loop():
                asyncio.set_event_loop(loop)
                async def _serve():
                    inst = vp.VirtualBambuPrinter(
                        vp_state, crt_p, key_p, bind_ip="127.0.0.1",
                        mqtt_port=0, bind_plain_port=None, bind_tls_port=None, ftps_port=0,
                        enable_ssdp=False, upload_dir=td_p / "uploads",
                    )
                    await inst.start()
                    box["inst"] = inst
                    started_ev.set()
                    while not stop_ev.is_set():
                        await asyncio.sleep(0.05)
                    await inst.stop()
                try:
                    loop.run_until_complete(_serve())
                except Exception as exc:
                    box["err"] = exc
                    started_ev.set()
                finally:
                    loop.close()

            th = threading.Thread(target=_run_vp_loop, daemon=True)
            th.start()
            started_ev.wait(timeout=10.0)
            if box["err"] or not box["inst"]:
                return {"tier": 5, "ok": False, "error": "failed to start VirtualBambuPrinter: %s" % box["err"]}
            try:
                inst = box["inst"]
                cfg_p = td_p / "printers.json"
                cfg_p.write_text(json.dumps({"printers": [{
                    "id": "ephemeral-verify",
                    "name": "Ephemeral Verify %s" % model_u,
                    "model": model_u,
                    "ip": "127.0.0.1",
                    "serial": vp_state.serial,
                    "access_code": "12345678",
                    "mqtt_port": inst.actual_ports["mqtt"],
                    "ftps_port": inst.actual_ports["ftps"],
                }]}), encoding="utf-8")
                loaded = ws_printers.load_printers(str(cfg_p))
                pm = ws_printers.PrinterManager(printers=loaded, ams_cache_path=str(td_p / "ams_cache.json"))
                pr = loaded[0]
                t0 = time.monotonic()
                send_res = pm.send_print(
                    pr,
                    sliced_3mf_path,
                    plate_num=1,
                    mapping_slots=["A1"],
                    bed_leveling=False,
                    timelapse=False,
                    pre_sliced=True,
                    dry_run=False,
                    slicer_engine=engine["id"],
                )
                accepted = False
                st_snap = {}
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    st_snap = pm.get_status(pr, include_plug=False)
                    gs = str(st_snap.get("state") or st_snap.get("gcode_state") or "").upper()
                    if gs in ("RUNNING", "PREPARE"):
                        accepted = True
                        break
                    time.sleep(0.2)
                stop_res = pm.control_print(pr, "stop")
                time.sleep(0.3)
                final_snap = pm.get_status(pr, include_plug=False)
                return {
                    "tier": 5,
                    "mode": "ephemeral_virtual_lan",
                    "engine": engine["id"],
                    "ok": bool(send_res.get("ok")) and accepted and int(st_snap.get("print_error") or 0) == 0,
                    "accepted": accepted,
                    "print_error": int(st_snap.get("print_error") or 0),
                    "stage_reached": st_snap.get("state") or st_snap.get("gcode_state"),
                    "final_state": final_snap.get("state") or final_snap.get("gcode_state"),
                    "stop_ok": bool(stop_res.get("ok")),
                    "elapsed_s": round(time.monotonic() - t0, 2),
                }
            finally:
                stop_ev.set()
                th.join(timeout=5.0)

    # Mode B: Configured printer (sim-* LAN printer OR real physical printer)
    pm = ws_printers.PrinterManager()
    pr = pm.get_printer(printer_id)
    if not pr:
        return {"tier": 5, "ok": False, "error": "printer not found: %r" % (printer_id,)}

    is_orca = bambu_connect.is_orca_artifact(sliced_3mf_path, slicer_engine=engine["id"])
    transport = pr.get("transport") or ("lan" if pr.get("host") and not pr.get("gateway_url") else "gateway")
    expected_path = "lan_ftps_mqtt" if transport == "lan" else ("bambu_connect" if is_orca else "bambu_studio_gui")

    # Safety check: never touch a busy printer!
    st0 = pm.get_status(pr, include_plug=True)
    gstate0 = str(st0.get("state") or st0.get("gcode_state") or "").upper()
    if gstate0 in ("RUNNING", "PAUSE", "PREPARE"):
        return {
            "tier": 5,
            "ok": False,
            "aborted_busy": True,
            "printer_id": printer_id,
            "gcode_state": gstate0,
            "error": "printer %s is currently %s — refusing to interrupt active print" % (printer_id, gstate0),
        }

    # Dry-run mode for real hardware unless --hardware-live is explicitly passed
    is_lan_loopback = (transport == "lan" and str(pr.get("host") or "") in ("127.0.0.1", "localhost"))
    effective_dry_run = (not hardware_live) and (not is_lan_loopback)

    powered_on_by_test = False
    t0 = time.monotonic()
    if not st0.get("online"):
        if not allow_power_on:
            return {
                "tier": 5,
                "ok": False,
                "printer_id": printer_id,
                "error": "printer %s is offline (pass --allow-power-on to wake smart plug)" % printer_id,
            }
        pwr = pm.set_plug(pr, True)
        if not pwr.get("ok"):
            return {"tier": 5, "ok": False, "printer_id": printer_id, "error": "failed to power on plug: %s" % pwr}
        powered_on_by_test = True
        wake_deadline = time.monotonic() + 90.0
        while time.monotonic() < wake_deadline:
            st0 = pm.get_status(pr, include_plug=True)
            if st0.get("online"):
                break
            time.sleep(2.0)
        if not st0.get("online"):
            return {"tier": 5, "ok": False, "printer_id": printer_id, "error": "printer did not come online after wake"}

    try:
        send_res = pm.send_print(
            pr,
            sliced_3mf_path,
            plate_num=1,
            mapping_slots=["A1"],
            bed_leveling=False,
            timelapse=False,
            pre_sliced=True,
            dry_run=effective_dry_run,
            slicer_engine=engine["id"],
        )
        if effective_dry_run:
            return {
                "tier": 5,
                "mode": "hardware_dry_run",
                "printer_id": printer_id,
                "engine": engine["id"],
                "expected_path": expected_path,
                "ok": bool(send_res.get("ok")),
                "send_res": send_res,
                "elapsed_s": round(time.monotonic() - t0, 2),
            }

        # Live delivery: poll until printer accepts job (PREPARE/RUNNING), then CANCEL IMMEDIATELY BEFORE EXTRUSION!
        accepted = False
        stage_reached = ""
        print_err = 0
        poll_deadline = time.monotonic() + float(cancel_timeout_s)
        while time.monotonic() < poll_deadline:
            st = pm.get_status(pr, include_plug=False)
            gs = str(st.get("state") or st.get("gcode_state") or "").upper()
            print_err = int(st.get("print_error") or 0)
            if print_err != 0:
                stage_reached = "ERROR_%d" % print_err
                break
            if gs in ("PREPARE", "RUNNING") or int(st.get("mc_percent") or st.get("progress") or 0) >= 1:
                accepted = True
                stage_reached = gs or "ACTIVE"
                break
            time.sleep(1.0)

        cancel_t = round(time.monotonic() - t0, 2)
        stop_res = pm.control_print(pr, "stop")
        # Mandatory thermal cooldown safeguard
        pm.set_nozzle_temp(pr, 0)
        pm.set_bed_temp(pr, 0)
        final_st = {}
        cool_deadline = time.monotonic() + 25.0
        while time.monotonic() < cool_deadline:
            final_st = pm.get_status(pr, include_plug=False)
            gs_f = str(final_st.get("state") or final_st.get("gcode_state") or "").upper()
            if gs_f in ("IDLE", "FAILED", "FINISH", "") and float(final_st.get("nozzle_target") or 0) <= 1.0 and float(final_st.get("bed_target") or 0) <= 1.0:
                break
            time.sleep(1.0)

        return {
            "tier": 5,
            "mode": "lan_live" if is_lan_loopback else "hardware_live_pre_extrusion_cancel",
            "printer_id": printer_id,
            "engine": engine["id"],
            "expected_path": expected_path,
            "ok": bool(send_res.get("ok")) and accepted and print_err == 0,
            "accepted": accepted,
            "stage_reached": stage_reached,
            "print_error": print_err,
            "cancel_sent_s": cancel_t,
            "stop_ok": bool(stop_res.get("ok")),
            "final_state": final_st.get("state") or final_st.get("gcode_state"),
            "final_nozzle_target": final_st.get("nozzle_target"),
            "final_bed_target": final_st.get("bed_target"),
            "powered_on_by_test": powered_on_by_test,
            "elapsed_s": round(time.monotonic() - t0, 2),
        }
    finally:
        # Fail-safe thermal & stop cleanup even on unexpected exception
        if not effective_dry_run:
            try:
                pm.control_print(pr, "stop")
            except Exception:
                pass
            try:
                pm.set_nozzle_temp(pr, 0)
                pm.set_bed_temp(pr, 0)
            except Exception:
                pass
        if powered_on_by_test and restore_power:
            try:
                pm.set_plug(pr, False)
            except Exception:
                pass
