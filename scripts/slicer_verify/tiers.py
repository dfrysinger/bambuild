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

# Keys that are explicitly allowlisted as normalized or clamped by slicers during CONFIG_BLOCK emission.
# Any OTHER key that is dropped or mismatched in CONFIG_BLOCK fails Tier 1 closed!
_ALLOWED_COERCION_KEYS = frozenset({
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
    """Tier 1: Automated batched plumbing & CONFIG_BLOCK round-trip across ALL schema keys + 3-scope cascade."""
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
                elif act is None:
                    b_fail.append({
                        "key": k,
                        "expected": mv,
                        "actual": None,
                        "baseline": base_cb.get(k),
                        "error": "dropped_from_config_block",
                    })
                elif k in _ALLOWED_COERCION_KEYS:
                    b_warn.append({"key": k, "expected": mv, "actual": act, "baseline": base_cb.get(k)})
                else:
                    reason = (
                        "unchanged_from_baseline"
                        if _values_match_config_block(base_cb.get(k), act)
                        else "config_block_mismatch"
                    )
                    b_fail.append({
                        "key": k,
                        "expected": mv,
                        "actual": act,
                        "baseline": base_cb.get(k),
                        "error": "%s (expected=%r, actual=%r)" % (reason, mv, act),
                    })
            return {
                "ok": len(b_fail) == 0,
                "passed": b_pass,
                "warned": b_warn,
                "failed": b_fail,
                "unknown_features": sig["unknown_features"],
            }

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

    # 3-Scope Cascade Check on multi_object_plate: project (wall_loops=2), plate (print_sequence=by object),
    # and object (object 3 wall_loops=6) overrides must each take measurable effect.
    scope_check = {"ok": True, "skipped": bool(key_filter), "tested_scopes": []}
    if not key_filter:
        mo = fix_map["multi_object_plate"]
        mo_base = slice_cached(
            mo, engine, printer_model=printer_model,
            patch={"wall_loops": "2"},
            use_cache=use_cache, cache_dir=cache_dir,
        )
        mo_plate = slice_cached(
            mo, engine, printer_model=printer_model,
            patch={"wall_loops": "2"},
            plate_patch={"print_sequence": "by object"},
            use_cache=use_cache, cache_dir=cache_dir,
        )
        mo_obj = slice_cached(
            mo, engine, printer_model=printer_model,
            patch={"wall_loops": "2"},
            object_patches={"3": {"wall_loops": "6"}},
            use_cache=use_cache, cache_dir=cache_dir,
        )
        if mo_base["ok"] and mo_plate["ok"] and mo_obj["ok"]:
            sb = contracts.extract_gcode_signals(mo_base["path"])
            sp = contracts.extract_gcode_signals(mo_plate["path"])
            so = contracts.extract_gcode_signals(mo_obj["path"])
            proj_ok = _values_match_config_block("2", sb["config_block"].get("wall_loops"))
            plate_ok = (
                _values_match_config_block("by object", sp["config_block"].get("print_sequence"))
                or (sp["layer_count"] != sb["layer_count"])
            )
            obj_ok = so["inner_wall_segs"] > sb["inner_wall_segs"]
            scope_check = {
                "ok": proj_ok and plate_ok and obj_ok,
                "skipped": False,
                "tested_scopes": ["project", "plate", "object"],
                "project_ok": proj_ok,
                "plate_ok": plate_ok,
                "object_ok": obj_ok,
                "baseline_layer_count": sb["layer_count"],
                "plate_override_layer_count": sp["layer_count"],
                "plate_override_print_sequence": sp["config_block"].get("print_sequence"),
                "baseline_inner_walls": sb["inner_wall_segs"],
                "object_override_inner_walls": so["inner_wall_segs"],
            }
        else:
            scope_check = {
                "ok": False,
                "skipped": False,
                "tested_scopes": ["project", "plate", "object"],
                "error": mo_base.get("error") or mo_plate.get("error") or mo_obj.get("error"),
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


def _unpack_s3d_payload(buf):
    """Unpack and validate `slice_stream.pack_slice_3d()` binary payload framing and segment records."""
    if not isinstance(buf, (bytes, bytearray, memoryview)) or len(buf) < 8:
        raise ValueError("s3d buffer too short (%d bytes)" % (len(buf) if buf is not None else 0))
    hdr_len = struct.unpack_from("<I", buf, 0)[0]
    if hdr_len < 2 or 4 + hdr_len > len(buf):
        raise ValueError("invalid s3d header length %d for buffer size %d" % (hdr_len, len(buf)))
    hdr = json.loads(bytes(buf[4:4 + hdr_len]).decode("utf-8"))
    seg_total = int(hdr.get("seg_total") or 0)
    seam_total = int(hdr.get("seam_total") or 0)
    layers = hdr.get("layers") or []
    is_i16 = hdr.get("coords_fmt") == "i16_001"
    coord_stride = 8 if is_i16 else 16
    off_coords = 4 + hdr_len
    off_attrs = off_coords + seg_total * coord_stride
    off_dims = off_attrs + seg_total * 4
    off_env = off_dims + seg_total * 4
    off_seams = off_env + seg_total * 4
    expected_len = off_seams + seam_total * 16
    if len(buf) != expected_len:
        raise ValueError("s3d byte length mismatch: got %d, expected %d" % (len(buf), expected_len))

    scarf_segs = 0
    zoff_segs = 0
    invalid_dims = 0
    unpack_dims = struct.Struct("<HH").unpack_from
    for i in range(seg_total):
        w_code, h_code = unpack_dims(buf, off_dims + i * 4)
        if (w_code & 0x3FFF) == 0 or (h_code & 0xFF) == 0:
            invalid_dims += 1
        if (w_code & 0x8000) != 0:
            scarf_segs += 1
        if ((h_code >> 8) & 0xFF) != 0:
            zoff_segs += 1

    return {
        "header": hdr,
        "layers": len(layers),
        "seg_total": seg_total,
        "seam_total": seam_total,
        "scarf_segs": scarf_segs,
        "zoff_segs": zoff_segs,
        "invalid_dims": invalid_dims,
        "bytes": len(buf),
    }


def _unpack_layer_3d_payload(buf):
    """Unpack `slice_stream.build_slice_layer_3d_payload()` binary bytes into decoded segments."""
    if not isinstance(buf, (bytes, bytearray, memoryview)) or len(buf) < 8:
        raise ValueError("layer 3d payload missing or too short")
    hdr_len = struct.unpack_from("<I", buf, 0)[0]
    if hdr_len < 2 or 4 + hdr_len > len(buf):
        raise ValueError("invalid layer 3d header length %d for buffer size %d" % (hdr_len, len(buf)))
    hdr = json.loads(bytes(buf[4:4 + hdr_len]).decode("utf-8"))
    cnt = int(hdr.get("count") or 0)
    off_coords = 4 + hdr_len
    off_attrs = off_coords + cnt * 16
    off_dims = off_attrs + cnt * 4
    off_env = off_dims + cnt * 4
    expected_len = off_env + cnt * 4
    if len(buf) != expected_len:
        raise ValueError("layer 3d byte length mismatch: got %d, expected %d" % (len(buf), expected_len))

    z_lay = float(hdr.get("z") or 0.2)
    coords = []
    ztops = []
    widths = []
    invalid_dims = 0
    unpack_f4 = struct.Struct("<ffff").unpack_from
    unpack_u2u2 = struct.Struct("<HH").unpack_from
    for i in range(cnt):
        x0, y0, x1, y1 = unpack_f4(buf, off_coords + i * 16)
        w_code, h_code = unpack_u2u2(buf, off_dims + i * 4)
        w_raw = w_code & 0x3FFF
        h_raw = h_code & 0xFF
        if w_raw == 0 or h_raw == 0:
            invalid_dims += 1
        z_off = ((h_code >> 8) & 0xFF) / 200.0
        coords.extend([x0, y0, x1, y1])
        ztops.append(z_lay - z_off)
        widths.append(w_raw / 100.0)

    return {
        "header": hdr,
        "count": cnt,
        "coords": coords,
        "ztops": ztops,
        "widths": widths,
        "invalid_dims": invalid_dims,
        "bytes": len(buf),
    }


def run_tier3_buffer_fidelity(tier2_out, *, repo_root=None):
    """Tier 3: Headless slice_stream s3d_v5_i16 binary unpacking + Node bead_geometry.js fidelity checks."""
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
        ranges = packed[1] if isinstance(packed, tuple) and len(packed) > 1 else None
        if not s3d_bytes or len(s3d_bytes) < 8:
            errs.append("empty_s3d_buffer")
            per_item[cid] = {"id": cid, "ok": False, "errors": errs}
            continue
        s3d_info = None
        try:
            s3d_info = _unpack_s3d_payload(s3d_bytes)
            if s3d_info["layers"] <= 0:
                errs.append("empty_s3d_layers")
            if s3d_info["seg_total"] <= 0:
                errs.append("empty_s3d_segments")
            if s3d_info["invalid_dims"] > 0:
                errs.append("invalid_s3d_dims=%d" % s3d_info["invalid_dims"])
        except Exception as exc:
            errs.append("s3d_unpack_failed:%s" % exc)

        meta = slice_stream.build_slice_meta(parsed)
        if not meta or not meta.get("layers"):
            errs.append("empty_slice_meta_layers")

        # Unpack the ACTUAL binary single-layer 3D payload sent to Three.js (never treat bytes as dict!)
        layers_map = parsed.get("layers") or {}
        lnums = sorted(layers_map.keys())
        mid_lnum = lnums[len(lnums) // 2] if lnums else 1
        lay_payload = slice_stream.build_slice_layer_3d_payload(parsed, mid_lnum, ranges=ranges)
        lay_info = None
        if lay_payload is not None:
            try:
                lay_info = _unpack_layer_3d_payload(lay_payload)
            except Exception as exc:
                errs.append("layer_3d_unpack_failed:%s" % exc)
        if (lay_info is None or lay_info["count"] == 0) and len(lnums) > 1:
            for cand_ln in lnums:
                alt_payload = slice_stream.build_slice_layer_3d_payload(parsed, cand_ln, ranges=ranges)
                if alt_payload is None:
                    continue
                try:
                    alt_info = _unpack_layer_3d_payload(alt_payload)
                except Exception as exc:
                    errs.append("layer_3d_unpack_failed:%s" % exc)
                    break
                if alt_info["count"] > 0:
                    lay_info = alt_info
                    mid_lnum = cand_ln
                    break
        if lay_info is None or lay_info["count"] <= 0:
            errs.append("empty_layer_3d_payload")
        elif lay_info["invalid_dims"] > 0:
            errs.append("invalid_layer_3d_dims=%d" % lay_info["invalid_dims"])

        # Verify non-planar Z moves survive BOTH slice_stream._simplify_layer_segs() AND packed s3d_bytes!
        if r.get("nonplanar_segs", 0) > 0:
            kept_np = 0
            for ln in lnums:
                simp = slice_stream._simplify_layer_segs(layers_map[ln].get("segs") or [], 0.04)
                kept_np += sum(1 for s in simp if abs(float(s[9])) > 1e-4)
            if kept_np == 0:
                errs.append("nonplanar_z_flattened_by_simplifier")
            if s3d_info is not None and (s3d_info["scarf_segs"] + s3d_info["zoff_segs"]) == 0:
                errs.append("nonplanar_z_missing_from_s3d_bytes")

        # Verify unknown features didn't silently vanish
        if r.get("unknown_features"):
            errs.append("unmapped_features:%s" % ",".join(sorted(r["unknown_features"].keys())))

        # Feed decoded binary layer-3D coords/ztops/widths directly into headless Node bead_geometry.js check
        max_sample = 600
        if lay_info is not None and lay_info["count"] > 0:
            n_samp = min(max_sample, lay_info["count"])
            coords = lay_info["coords"][:n_samp * 4]
            ztops = lay_info["ztops"][:n_samp]
            widths = lay_info["widths"][:n_samp]
        else:
            coords, ztops, widths = [], [], []
        bead_cases.append({"id": cid, "coords": coords, "ztops": ztops, "widths": widths})
        per_item[cid] = {
            "id": cid,
            "ok": len(errs) == 0,
            "s3d_bytes": len(s3d_bytes),
            "s3d_segments": s3d_info["seg_total"] if s3d_info else 0,
            "layer_count": len(lnums),
            "mid_layer_segs": lay_info["count"] if lay_info else 0,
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
                rec["bead_weld_rate"] = nr.get("weld_rate")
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


def _extract_heater_targets(st):
    """Extract (nozzle_target, bed_target) from PrinterManager.get_status() (nested or flat)."""
    if not isinstance(st, dict):
        return (None, None)
    temps = st.get("temperatures") if isinstance(st.get("temperatures"), dict) else {}
    noz = st.get("nozzle_target")
    if noz is None:
        noz = temps.get("nozzle_target")
    bed = st.get("bed_target")
    if bed is None:
        bed = temps.get("bed_target")
    return (noz, bed)


def _heaters_confirmed_off(st):
    """Return True iff printer is connected and both nozzle & bed targets are explicitly 0°C."""
    if not isinstance(st, dict):
        return False
    if st.get("connected") is False or st.get("online") is False:
        return False
    noz, bed = _extract_heater_targets(st)
    if noz is None or bed is None:
        return False
    temps = st.get("temperatures") if isinstance(st.get("temperatures"), dict) else {}
    noz_r = temps.get("nozzle_right_target")
    for val in (noz, bed, noz_r):
        if val is None:
            continue
        try:
            if float(val) != 0.0:
                return False
        except (TypeError, ValueError):
            return False
    return True


def _is_printer_busy(st):
    """Return (is_busy, gcode_state_upper) checking both explicit `busy` flag and active gcode states."""
    if not isinstance(st, dict):
        return (False, "")
    gs = str(st.get("state") or st.get("gcode_state") or "").upper()
    return (bool(st.get("busy")) or gs in ("RUNNING", "PAUSE", "PREPARE")), gs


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
    wake_timeout_s=90.0,
    cool_timeout_s=25.0,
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
                stop_ok = bool(stop_res.get("ok"))
                heaters_off = _heaters_confirmed_off(final_snap)
                noz_t, bed_t = _extract_heater_targets(final_snap)
                return {
                    "tier": 5,
                    "mode": "ephemeral_virtual_lan",
                    "engine": engine["id"],
                    "ok": (
                        bool(send_res.get("ok"))
                        and accepted
                        and int(st_snap.get("print_error") or 0) == 0
                        and stop_ok
                        and heaters_off
                    ),
                    "accepted": accepted,
                    "print_error": int(st_snap.get("print_error") or 0),
                    "stage_reached": st_snap.get("state") or st_snap.get("gcode_state"),
                    "final_state": final_snap.get("state") or final_snap.get("gcode_state"),
                    "final_nozzle_target": noz_t,
                    "final_bed_target": bed_t,
                    "heaters_off": heaters_off,
                    "stop_ok": stop_ok,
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

    # Safety check: never touch a busy printer! (checks BOTH `busy` flag and `gcode_state`/`state`)
    st0 = pm.get_status(pr, include_plug=True)
    is_busy0, gstate0 = _is_printer_busy(st0)
    if is_busy0:
        return {
            "tier": 5,
            "ok": False,
            "aborted_busy": True,
            "printer_id": printer_id,
            "gcode_state": gstate0,
            "busy": bool(st0.get("busy")),
            "error": "printer %s is currently busy (%s) — refusing to interrupt active print" % (printer_id, gstate0 or "busy"),
        }

    # Dry-run mode for real hardware unless --hardware-live is explicitly passed
    is_lan_loopback = (transport == "lan" and str(pr.get("host") or "") in ("127.0.0.1", "localhost"))
    effective_dry_run = (not hardware_live) and (not is_lan_loopback)

    powered_on_by_test = False
    send_attempted = False
    aborted_busy_after_wake = False
    t0 = time.monotonic()

    try:
        if not st0.get("online"):
            if not allow_power_on:
                return {
                    "tier": 5,
                    "ok": False,
                    "printer_id": printer_id,
                    "error": "printer %s is offline (pass --allow-power-on to wake smart plug)" % printer_id,
                }
            initial_plug = str(st0.get("plug_state") or "").strip().upper()
            if initial_plug != "ON":
                pwr = pm.set_plug(pr, True)
                if not pwr.get("ok"):
                    return {"tier": 5, "ok": False, "printer_id": printer_id, "error": "failed to power on plug: %s" % pwr}
            if initial_plug == "OFF":
                powered_on_by_test = True
            wake_deadline = time.monotonic() + float(wake_timeout_s)
            while time.monotonic() < wake_deadline:
                st0 = pm.get_status(pr, include_plug=True)
                if st0.get("online"):
                    break
                time.sleep(min(2.0, max(0.01, wake_deadline - time.monotonic())))
            if not st0.get("online"):
                return {"tier": 5, "ok": False, "printer_id": printer_id, "error": "printer did not come online after wake"}
            is_busy_w, gstate_w = _is_printer_busy(st0)
            if is_busy_w:
                aborted_busy_after_wake = True
                return {
                    "tier": 5,
                    "ok": False,
                    "aborted_busy": True,
                    "printer_id": printer_id,
                    "gcode_state": gstate_w,
                    "busy": bool(st0.get("busy")),
                    "error": "printer %s came online busy (%s) — refusing to interrupt active print" % (printer_id, gstate_w or "busy"),
                }

        send_attempted = True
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
            time.sleep(min(1.0, max(0.01, poll_deadline - time.monotonic())))

        cancel_t = round(time.monotonic() - t0, 2)
        stop_res = pm.control_print(pr, "stop")
        # Mandatory thermal cooldown safeguard
        pm.set_nozzle_temp(pr, 0)
        pm.set_bed_temp(pr, 0)
        final_st = {}
        cool_deadline = time.monotonic() + float(cool_timeout_s)
        while True:
            final_st = pm.get_status(pr, include_plug=False)
            gs_f = str(final_st.get("state") or final_st.get("gcode_state") or "").upper()
            if gs_f in ("IDLE", "FAILED", "FINISH", "") and _heaters_confirmed_off(final_st):
                break
            if time.monotonic() >= cool_deadline:
                break
            time.sleep(min(1.0, max(0.01, cool_deadline - time.monotonic())))

        stop_ok = bool(stop_res.get("ok"))
        heaters_off = _heaters_confirmed_off(final_st)
        final_noz_t, final_bed_t = _extract_heater_targets(final_st)
        return {
            "tier": 5,
            "mode": "lan_live" if is_lan_loopback else "hardware_live_pre_extrusion_cancel",
            "printer_id": printer_id,
            "engine": engine["id"],
            "expected_path": expected_path,
            "ok": bool(send_res.get("ok")) and accepted and print_err == 0 and stop_ok and heaters_off,
            "accepted": accepted,
            "stage_reached": stage_reached,
            "print_error": print_err,
            "cancel_sent_s": cancel_t,
            "stop_ok": stop_ok,
            "heaters_off": heaters_off,
            "final_state": final_st.get("state") or final_st.get("gcode_state"),
            "final_nozzle_target": final_noz_t,
            "final_bed_target": final_bed_t,
            "powered_on_by_test": powered_on_by_test,
            "elapsed_s": round(time.monotonic() - t0, 2),
        }
    finally:
        # Fail-safe thermal & stop cleanup even on unexpected exception
        if send_attempted and not effective_dry_run:
            try:
                pm.control_print(pr, "stop")
            except Exception:
                pass
            try:
                pm.set_nozzle_temp(pr, 0)
                pm.set_bed_temp(pr, 0)
            except Exception:
                pass
        if powered_on_by_test and restore_power and not aborted_busy_after_wake:
            try:
                pm.set_plug(pr, False)
            except Exception:
                pass
