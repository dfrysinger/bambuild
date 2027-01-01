"""Headless slicing and 3MF/STL inspection through Bambu Studio's official CLI.

Uses `/Applications/BambuStudio.app/Contents/MacOS/BambuStudio` directly (never touches the running GUI
window, never steals focus, works alongside `single_instance: true`).

Exporting with `--slice <plate> --min-save --export-3mf` produces a pure gcode `.gcode.3mf` (empty
3D/<resources>, single sliced plate + thumbnails + filament metadata) that Bambu Studio opens directly
on the Preview tab with "Print plate" already enabled — eliminating both GUI thumbnail-strip plate
selection and GUI Cmd+R slicing.
"""
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile

from bambu_core import platform_paths, slicer_engines

_LOG = logging.getLogger(__name__)
APP_PATH = os.environ.get("BSGUI_APP") or platform_paths.default_slicer_app_path("bambu")
BINARY = os.environ.get("BSGUI_CLI") or (
    os.path.join(APP_PATH, "Contents", "MacOS", "BambuStudio")
    if str(APP_PATH).lower().endswith(".app")
    else APP_PATH
)

# Sentinel/schema normalizations when slicing Bambu Studio .3mf configs with OrcaSlicer (or Orca forks).
_ORCA_NEG_ONE_AUTO_KEYS = (
    # Bambu Studio 2.x uses "-1" (Auto) for these keys; OrcaSlicer enforces non-negative bounds where 0 = Auto.
    "tree_support_wall_count",
    "raft_first_layer_expansion",
)


def _sanitize_config_for_orca(cfg):
    """Return a copy of a BambuStudio config dict normalized for OrcaSlicer CLI validation."""
    if not isinstance(cfg, dict):
        return cfg
    out = dict(cfg)
    changed = False
    for key in _ORCA_NEG_ONE_AUTO_KEYS:
        val = out.get(key)
        if isinstance(val, list):
            fixed = ["0" if str(x).strip() == "-1" else x for x in val]
            if fixed != val:
                out[key] = fixed
                changed = True
        elif val is not None and str(val).strip() == "-1":
            out[key] = "0"
            changed = True
    return out if changed else cfg


def _sanitize_3mf_project_cfg_for_orca(path):
    """Patch Metadata/project_settings.config inside a staged .3mf when slicing with OrcaSlicer."""
    if not path or not os.path.isfile(path) or not str(path).lower().endswith(".3mf"):
        return
    tmp = None
    try:
        with zipfile.ZipFile(path, "r") as zin:
            if "Metadata/project_settings.config" not in zin.namelist():
                return
            raw = zin.read("Metadata/project_settings.config")
            cfg = json.loads(raw.decode("utf-8"))
            fixed = _sanitize_config_for_orca(cfg)
            if fixed is cfg:
                return
            fd, tmp = tempfile.mkstemp(
                prefix=".bambuild-orca-",
                suffix=".tmp",
                dir=os.path.dirname(os.path.abspath(path)),
            )
            os.close(fd)
            with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zout:
                for info in zin.infolist():
                    if info.filename == "Metadata/project_settings.config":
                        zout.writestr(info, json.dumps(fixed, indent=2).encode("utf-8"))
                    else:
                        zout.writestr(info, zin.read(info.filename))
            os.replace(tmp, path)
    except Exception as exc:
        _LOG.warning("failed to sanitize 3MF project_settings.config for OrcaSlicer (%s): %s", path, exc)
    finally:
        try:
            if tmp and os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _engine_system_profile_dir(slicer_engine=None):
    """Resolve the active slicer engine's BBL system profile dir, falling back to Bambu Studio."""
    if slicer_engine and str(slicer_engine).strip().lower() != slicer_engines.DEFAULT_ENGINE_ID:
        try:
            eng = slicer_engines.get_slicer_engine(slicer_engine)
            pd = eng.get("profiles_dir")
            if pd and os.path.isdir(pd):
                return pd
            ap = eng.get("app_path")
            if ap:
                d = _bambu_system_profile_dir(app_path=ap)
                if d:
                    return d
        except Exception:
            pass
    return _bambu_system_profile_dir()


def _resolve_slice_engine(slicer_engine=None):
    """Resolve (engine_dict, cli_binary) preserving legacy module BINARY overrides when default."""
    if not slicer_engine or str(slicer_engine).strip().lower() == slicer_engines.DEFAULT_ENGINE_ID:
        try:
            eng = slicer_engines.get_slicer_engine(slicer_engines.DEFAULT_ENGINE_ID)
        except Exception:
            eng = {
                "id": slicer_engines.DEFAULT_ENGINE_ID,
                "name": "Bambu Studio",
                "family": "bambu",
                "app_path": APP_PATH,
                "binary": BINARY,
                "version": None,
                "bundle_id": "com.bambulab.bambu-studio",
            }
        # Preserve monkeypatched gui.slicer.BINARY in isolated tests
        return eng, BINARY
    try:
        eng = slicer_engines.get_slicer_engine(slicer_engine)
    except ValueError as exc:
        raise SlicerError(str(exc), exit_code=64)
    cli_bin = slicer_engines.resolve_engine_binary(eng)
    if not cli_bin:
        raise SlicerError("Slicer engine %r CLI binary not found or disallowed at %s" % (eng["id"], eng.get("binary") or ""), exit_code=3)
    return eng, cli_bin


class SlicerError(Exception):
    def __init__(self, msg, exit_code=6, conflict=None):
        super().__init__(msg)
        self.exit_code = exit_code
        self.conflict = conflict


class SliceCancelledError(SlicerError):
    def __init__(self, msg="Slice cancelled"):
        super().__init__(msg, exit_code=130)


def plate_names(path):
    """{plate number: name} from the 3MF's model_settings.config (names may be empty)."""
    try:
        with zipfile.ZipFile(path) as z:
            cfg = z.read("Metadata/model_settings.config").decode("utf-8", "replace")
    except (KeyError, zipfile.BadZipFile, OSError):
        return {}
    out = {}
    for blk in re.findall(r"<plate>(.*?)</plate>", cfg, re.S):
        n = re.search(r'key="plater_id" value="(\d+)"', blk)
        nm = re.search(r'key="plater_name" value="([^"]*)"', blk)
        if n:
            out[int(n.group(1))] = (nm.group(1).strip() if nm else "")
    return out


def sliced_plates(path):
    """{plate number: total_layers_or_None} for every plate gcode already embedded in the 3MF."""
    out = {}
    try:
        with zipfile.ZipFile(path) as z:
            for n in z.namelist():
                m = re.fullmatch(r"Metadata/plate_(\d+)\.gcode", n)
                if not m:
                    continue
                pid = int(m.group(1))
                with z.open(n) as f:
                    lm = re.search(rb"; total layer number: (\d+)", f.read(8192))
                out[pid] = int(lm.group(1)) if lm else None
    except (zipfile.BadZipFile, OSError):
        pass
    return out


def is_min_save(path):
    """True when `path` is a pure sliced `.gcode.3mf` (no 3D/Objects/* and exactly one embedded plate gcode).
    Bambu Studio opens these directly on Preview with "Print plate" already enabled."""
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
    except (zipfile.BadZipFile, OSError):
        return False
    has_objects = any(n.startswith("3D/Objects/") for n in names)
    gcodes = [n for n in names if re.fullmatch(r"Metadata/plate_\d+\.gcode", n)]
    return (not has_objects) and len(gcodes) == 1


def _fmt_duration(sec):
    if sec is None:
        return None
    s = int(round(sec))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    if h:
        return "%dh%dm%ds" % (h, m, s)
    return "%dm%ds" % (m, s)


def info(path, timeout=60, slicer_engine=None):
    """Inspect a .3mf / .gcode.3mf / .stl headlessly: plates, embedded layers, and slicer --info metrics."""
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise SlicerError("no such file: %s" % path, exit_code=64)
    _, cli_bin = _resolve_slice_engine(slicer_engine)
    plates = plate_names(path)
    sliced = sliced_plates(path)
    out = {
        "file": path,
        "plates": [{"plate": k, "name": v, "sliced": k in sliced, "layers": sliced.get(k)}
                   for k, v in sorted(plates.items())],
        "plate_count": len(plates),
        "is_min_save": is_min_save(path),
        "model": {},
    }
    if cli_bin and os.path.isfile(cli_bin):
        p = subprocess.run(
            [cli_bin, "--info", path],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout,
            **platform_paths.popen_hidden_kwargs(),
        )
        if p.returncode == 0:
            for line in (p.stdout or "").splitlines():
                m = re.match(r"\s*([A-Za-z0-9_]+)\s*=\s*(.+?)\s*$", line)
                if not m:
                    continue
                k, v = m.group(1), m.group(2)
                if v in ("yes", "no"):
                    out["model"][k] = (v == "yes")
                else:
                    try:
                        out["model"][k] = int(v) if re.fullmatch(r"-?\d+", v) else round(float(v), 3)
                    except ValueError:
                        out["model"][k] = v
    return out


def _sanitize_3mf_for_cli(src_path, target_plate, out_dir):
    """Sanitize `Metadata/model_settings.config` for BambuStudio CLI.

    BambuStudio CLI's bbs_3mf.cpp rejects:
      1. Direct `<metadata>` children under `<config>` (aborts with 'Cannot find object for metadata, id -1').
      2. `<plate>` plater_ids with gaps (e.g. 1,2,3,7..13 after deleting middle plates) with 'invalid plate index'.
      3. Archives with empty plates.
    Returns (cli_input_path, cli_plate_num, is_temp_copy).
    """
    if not str(src_path).lower().endswith(".3mf"):
        return src_path, int(target_plate), False
    try:
        with zipfile.ZipFile(src_path, "r") as zin:
            if "Metadata/model_settings.config" not in zin.namelist():
                return src_path, int(target_plate), False
            ms_raw = zin.read("Metadata/model_settings.config")
            root = ET.fromstring(ms_raw)
            root_metas = list(root.findall("metadata"))
            plates = root.findall("plate")
            if not plates and not root_metas:
                return src_path, int(target_plate), False

            parsed = []
            for idx, pl in enumerate(plates, 1):
                pid_el = next((m for m in pl.findall("metadata") if m.get("key") == "plater_id"), None)
                try:
                    pnum = int(pid_el.get("value")) if pid_el is not None and pid_el.get("value") else idx
                except ValueError:
                    pnum = idx
                has_items = len(pl.findall("model_instance")) > 0
                parsed.append((pnum, has_items, pl, pid_el))

            orig_nums = [p[0] for p in parsed]
            has_gaps = bool(parsed) and orig_nums != list(range(1, len(parsed) + 1))
            has_other_empty = any((not p[1]) and p[0] != int(target_plate) for p in parsed)
            if not has_gaps and not has_other_empty and not root_metas:
                return src_path, int(target_plate), False

            for m in root_metas:
                root.remove(m)

            cli_plate = int(target_plate)
            if parsed and (has_gaps or has_other_empty):
                kept = [p for p in parsed if p[1] or p[0] == int(target_plate)]
                if kept:
                    for pl in list(plates):
                        root.remove(pl)
                    for new_idx, (old_num, _, pl, pid_el) in enumerate(kept, 1):
                        if pid_el is None:
                            pid_el = ET.SubElement(pl, "metadata", {"key": "plater_id", "value": str(new_idx)})
                        else:
                            pid_el.set("value", str(new_idx))
                        if old_num == int(target_plate):
                            cli_plate = new_idx
                        root.append(pl)

            new_ms = ET.tostring(root, encoding="utf-8", xml_declaration=True)
            tmp_in = os.path.join(out_dir, "_cli_sanitized_input.3mf")
            with zipfile.ZipFile(tmp_in, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zout:
                for info in zin.infolist():
                    if info.filename == "Metadata/model_settings.config":
                        zout.writestr(info.filename, new_ms, compress_type=zipfile.ZIP_DEFLATED, compresslevel=1)
                    else:
                        zout.writestr(info.filename, zin.read(info.filename), compress_type=zipfile.ZIP_DEFLATED, compresslevel=1)
            return tmp_in, cli_plate, True
    except Exception:
        return src_path, int(target_plate), False


def _remap_exported_plate_num(out_abs, src_pnum, dst_pnum):
    """If CLI sliced under a contiguous temp plate index != target_plate, remap plate_N entries back."""
    if int(src_pnum) == int(dst_pnum) or not os.path.isfile(out_abs):
        return
    src_prefix = "Metadata/plate_%d." % int(src_pnum)
    dst_prefix = "Metadata/plate_%d." % int(dst_pnum)
    tmp_out = f"{out_abs}.remap.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with zipfile.ZipFile(out_abs, "r") as zin, zipfile.ZipFile(tmp_out, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for info in zin.infolist():
                fn = info.filename
                data = zin.read(fn)
                if fn.startswith(src_prefix):
                    fn = dst_prefix + fn[len(src_prefix):]
                elif fn == "Metadata/model_settings.config":
                    try:
                        root = ET.fromstring(data)
                        for pl in root.findall("plate"):
                            pid_el = next((m for m in pl.findall("metadata") if m.get("key") == "plater_id"), None)
                            if pid_el is not None and pid_el.get("value") == str(int(src_pnum)):
                                pid_el.set("value", str(int(dst_pnum)))
                                for m in pl.findall("metadata"):
                                    v = m.get("value") or ""
                                    if src_prefix in v:
                                        m.set("value", v.replace(src_prefix, dst_prefix))
                        data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
                    except ET.ParseError:
                        pass
                elif fn == "Metadata/slice_info.config":
                    try:
                        root = ET.fromstring(data)
                        for pl in root.findall("plate"):
                            idx_el = next((m for m in pl.findall("metadata") if m.get("key") == "index"), None)
                            if idx_el is not None and idx_el.get("value") == str(int(src_pnum)):
                                idx_el.set("value", str(int(dst_pnum)))
                        data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
                    except ET.ParseError:
                        pass
                zout.writestr(fn, data)
        os.replace(tmp_out, out_abs)
    except Exception:
        try:
            if os.path.isfile(tmp_out):
                os.remove(tmp_out)
        except OSError:
            pass


def _import_core_modules():
    """Import canonical bambu_core leaf modules (with repo-relative fallback when run directly)."""
    try:
        from bambu_core import bambu_profiles, printer_specs, threemf
        return bambu_profiles, printer_specs, threemf
    except ImportError:
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if repo_root not in sys.path:
            sys.path.insert(0, repo_root)
        from bambu_core import bambu_profiles, printer_specs, threemf
        return bambu_profiles, printer_specs, threemf


_core_profiles, _core_printers, _core_threemf = _import_core_modules()
_bambu_system_profile_dir = _core_profiles.bambu_system_profile_dir
_index_bambu_presets = _core_profiles.index_bambu_presets
_resolve_bambu_preset_raw = _core_profiles.resolve_bambu_preset_raw
_load_bambu_preset_chain = _core_profiles.load_bambu_preset_chain


def _write_flattened_bambu_preset(sys_dir, kind, preset_name, out_path, extra_overrides=None):
    """Write a flattened BambuStudio preset JSON (`inherits` resolved, `compatible_printers` preserved) for CLI flags."""
    merged = _resolve_bambu_preset_raw(sys_dir, kind, preset_name)
    if not merged:
        return None
    merged.pop("inherits", None)
    merged.pop("include", None)
    merged["type"] = kind
    merged["name"] = preset_name
    merged["instantiation"] = "true"
    if extra_overrides:
        merged.update(extra_overrides)
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(merged, fh)
    return out_path


def _fallback_validate_3mf_zip(path):
    """Minimal fail-closed ZIP safety check when bambu_core.threemf is unavailable."""
    ap = os.path.abspath(os.path.expanduser(path))
    if not os.path.isfile(ap) or not zipfile.is_zipfile(ap):
        raise SlicerError("not a valid .3mf ZIP archive: %s" % path, exit_code=64)
    with zipfile.ZipFile(ap, "r") as z:
        infos = z.infolist()
        if len(infos) > 2000:
            raise SlicerError("archive exceeds max entry count", exit_code=64)
        total_bytes = 0
        for info in infos:
            fn = info.filename
            norm = os.path.normpath(fn).replace("\\", "/")
            if fn.startswith("/") or fn.startswith("\\") or norm.startswith("..") or "/../" in ("/" + norm + "/"):
                raise SlicerError("unsafe archive path traversal: %s" % fn, exit_code=64)
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise SlicerError("symlinks forbidden in archive: %s" % fn, exit_code=64)
            total_bytes += info.file_size
            if total_bytes > 1024 * 1024 * 1024:
                raise SlicerError("archive exceeds max uncompressed size (1 GB)", exit_code=64)
            if info.file_size >= 1024 * 1024:
                comp = max(1, int(info.compress_size or 0))
                if (info.file_size / comp) > 100.0:
                    raise SlicerError("suspicious zip compression ratio in entry: %s" % fn, exit_code=64)
        if "3D/3dmodel.model" not in set(z.namelist()):
            raise SlicerError("invalid .3mf archive: missing 3D/3dmodel.model", exit_code=64)


# Additional canonical BambuStudio CLI bed-type enum strings outside BamBuild's 4-entry UI Bed Picker
# (so genuine MakerWorld / BambuStudio Cool Plate .3mf files still slice while non-canonical UI labels fail closed).
CLI_EXTRA_BED_TYPES = frozenset({"Cool Plate", "Textured Cool Plate", "Smooth Cool Plate"})


def _validate_bed_type_value(bed_type, valid_bed_types, label):
    if valid_bed_types is not None and bed_type not in valid_bed_types:
        raise SlicerError(
            "non-canonical %s %r; expected one of %s" % (label, bed_type, ", ".join(sorted(valid_bed_types))),
            exit_code=64,
        )


def _build_promoted_project_settings(sys_dir, orig_cfg, mach_name, proc_name, fil_name, default_bed_type=None):
    """Build a complete BambuStudio project_settings.config dict from bundled system preset chains."""
    raw_cols = orig_cfg.get("filament_colour") if isinstance(orig_cfg.get("filament_colour"), list) else []
    raw_types = orig_cfg.get("filament_type") if isinstance(orig_cfg.get("filament_type"), list) else []
    n_slots = max(1, len(raw_cols), len(raw_types))

    m = _load_bambu_preset_chain(sys_dir, "machine", mach_name)
    p = _load_bambu_preset_chain(sys_dir, "process", proc_name)
    f = _load_bambu_preset_chain(sys_dir, "filament", fil_name)
    fev = f.get("filament_extruder_variant")
    variants = [str(v) for v in fev] if (isinstance(fev, list) and fev) else ["Direct Drive Standard"]
    k_var = len(variants)
    total_var = n_slots * k_var

    cfg = {}
    cfg.update(m)
    cfg.update(p)
    for k, v in f.items():
        if isinstance(v, list) and not k.startswith("filament_dev_") and (len(v) == 1 or (k_var > 1 and len(v) == k_var)):
            cfg[k] = v * n_slots
        else:
            cfg[k] = v
    cfg["from"] = "project"
    cfg["printer_settings_id"] = mach_name
    cfg["print_settings_id"] = proc_name
    n_ext = len(m.get("nozzle_diameter") or ["0.4"]) if isinstance(m.get("nozzle_diameter"), list) else 1
    cfg["nozzle_volume_type"] = list(m.get("default_nozzle_volume_type") or (["Standard"] * max(1, n_ext)))
    cfg["filament_settings_id"] = [fil_name] * n_slots
    cfg["filament_self_index"] = [str(i + 1) for i in range(n_slots) for _ in range(k_var)]
    cfg["filament_extruder_variant"] = variants * n_slots
    cfg.setdefault("filament_extruder_id", ["1"] * n_slots)
    cfg.setdefault("filament_ids", ["GFL99"] * n_slots)
    if raw_cols:
        cfg["filament_colour"] = list(raw_cols)
    if raw_types:
        cfg["filament_type"] = list(raw_types)
    pt_val = orig_cfg.get("enable_prime_tower")
    cfg["enable_prime_tower"] = str(pt_val) if pt_val is not None else "1"
    for pt_k in ("wipe_tower_x", "wipe_tower_y", "prime_tower_width", "prime_tower_brim_width"):
        if orig_cfg.get(pt_k) is not None:
            cfg[pt_k] = orig_cfg[pt_k]
    # Preserve any explicit user overrides present in orig_cfg (excluding machine identity metadata)
    _keep_skip = frozenset({
        "from", "version", "type", "name", "inherits", "instantiation",
        "printer_model", "printer_settings_id", "print_settings_id",
        "filament_settings_id", "filament_colour", "filament_type",
        "filament_self_index", "filament_extruder_id", "filament_extruder_variant",
        "filament_ids", "nozzle_volume_type", "enable_prime_tower", "curr_bed_type",
    })
    for ok_k, ok_v in (orig_cfg or {}).items():
        if ok_k in _keep_skip or ok_v is None:
            continue
        if (
            isinstance(ok_v, list)
            and len(ok_v) == 1
            and isinstance(cfg.get(ok_k), list)
            and len(cfg[ok_k]) in (n_slots, total_var)
            and len(cfg[ok_k]) > 1
        ):
            cfg[ok_k] = ok_v * len(cfg[ok_k])
        elif (
            k_var > 1
            and isinstance(ok_v, list)
            and len(ok_v) == n_slots
            and isinstance(cfg.get(ok_k), list)
            and len(cfg[ok_k]) == total_var
        ):
            cfg[ok_k] = [x for x in ok_v for _ in range(k_var)]
        else:
            cfg[ok_k] = ok_v
    if orig_cfg.get("curr_bed_type"):
        cfg["curr_bed_type"] = orig_cfg["curr_bed_type"]
    elif default_bed_type:
        cfg["curr_bed_type"] = default_bed_type
    return cfg, n_slots


normalize_printer_model = _core_printers.normalize_printer_model


def resolve_machine_preset_for_model(printer_model, nozzle_mm="0.4", sys_dir=None):
    """Resolve `(preset_name, json_path)` in Bambu Studio's bundled system machine profiles."""
    prefix = _core_printers.slicer_machine_name_for_model(printer_model)
    if not prefix:
        return None, None
    sdir = sys_dir or _bambu_system_profile_dir()
    if not sdir:
        return None, None
    mdir = os.path.join(sdir, "machine")
    noz = str(nozzle_mm or "0.4").strip()
    cands = [noz] if noz == "0.4" else [noz, "0.4"]
    for nz in cands:
        name = "%s %s nozzle" % (prefix, nz)
        path = os.path.join(mdir, "%s.json" % name)
        if os.path.isfile(path):
            return name, path
    return None, None


def _strip_bbl_tag(preset_name):
    return re.sub(r"\s*@BBL\b.*$", "", str(preset_name or "")).strip()


def resolve_process_preset_for_model(printer_model, orig_print_id=None, nozzle_mm="0.4", sys_dir=None):
    """Resolve a target-printer-compatible process `(preset_name, json_path)` from Bambu Studio's profiles."""
    sdir = sys_dir or _bambu_system_profile_dir()
    if not sdir:
        return None, None
    mach_name, _ = resolve_machine_preset_for_model(printer_model, nozzle_mm=nozzle_mm, sys_dir=sdir)
    if not mach_name:
        return None, None
    p_idx = _index_bambu_presets(sdir, "process")
    proc_tag = _core_printers.process_preset_tag_for_model(printer_model)

    def _compat(doc):
        comp = doc.get("compatible_printers")
        return (not comp) or (mach_name in comp)

    if orig_print_id:
        orig_s = str(orig_print_id).strip()
        if orig_s in p_idx and _compat(p_idx[orig_s][1]):
            return orig_s, p_idx[orig_s][0]
        base = _strip_bbl_tag(orig_s)
        if base and proc_tag:
            cand = "%s @BBL %s" % (base, proc_tag)
            if cand in p_idx and _compat(p_idx[cand][1]):
                return cand, p_idx[cand][0]
            # Also match variants like "0.20mm Standard @BBL X2D 0.4 nozzle" if present
            for nm, (fp, doc) in p_idx.items():
                if nm.startswith(base + " @BBL") and _compat(doc):
                    return nm, fp

    mchain = _load_bambu_preset_chain(sdir, "machine", mach_name)
    dp = mchain.get("default_print_profile")
    if isinstance(dp, str) and dp in p_idx:
        return dp, p_idx[dp][0]
    if proc_tag:
        std = "0.20mm Standard @BBL %s" % proc_tag
        if std in p_idx:
            return std, p_idx[std][0]
    for nm, (fp, doc) in p_idx.items():
        if nm.startswith("0.20mm Standard") and _compat(doc):
            return nm, fp
    return None, None


def resolve_filament_preset_for_model(printer_model, orig_fil_id=None, material=None, nozzle_mm="0.4", sys_dir=None):
    """Resolve a target-printer-compatible filament `(preset_name, json_path)` from Bambu Studio's profiles."""
    sdir = sys_dir or _bambu_system_profile_dir()
    if not sdir:
        return None, None
    mach_name, _ = resolve_machine_preset_for_model(printer_model, nozzle_mm=nozzle_mm, sys_dir=sdir)
    if not mach_name:
        return None, None
    f_idx = _index_bambu_presets(sdir, "filament")
    fil_tag = _core_printers.filament_preset_tag_for_model(printer_model)

    def _compat(doc):
        if str(doc.get("instantiation", "true")).lower() == "false":
            return False
        comp = doc.get("compatible_printers")
        return bool(comp and mach_name in comp)

    if orig_fil_id:
        orig_s = str(orig_fil_id).strip()
        if orig_s in f_idx and _compat(f_idx[orig_s][1]):
            return orig_s, f_idx[orig_s][0]
        base = _strip_bbl_tag(orig_s)
        if base:
            matches = [
                (nm, fp) for nm, (fp, doc) in f_idx.items()
                if nm.startswith(base + " @BBL") and _compat(doc)
            ]
            if matches:
                if fil_tag:
                    matches.sort(key=lambda kv: (0 if ("@BBL " + fil_tag) in kv[0] else 1, kv[0]))
                return matches[0]

    mchain = _load_bambu_preset_chain(sdir, "machine", mach_name)
    df = mchain.get("default_filament_profile")
    df0 = df[0] if isinstance(df, list) and df else df

    if material:
        mat_u = str(material).strip().upper()
        # Prefer machine's official default filament profile when material matches (e.g. PLA -> Bambu PLA Basic)
        if isinstance(df0, str) and df0 in f_idx:
            df_resolved = _resolve_bambu_preset_raw(sdir, "filament", df0)
            df_ft = df_resolved.get("filament_type")
            df_ft0 = str(df_ft[0] if isinstance(df_ft, list) and df_ft else (df_ft or "")).strip().upper()
            if df_ft0 == mat_u or (not df_ft0 and mat_u == "PLA"):
                return df0, f_idx[df0][0]
        mat_matches = []
        for nm, (fp, doc) in f_idx.items():
            if not _compat(doc):
                continue
            ft = doc.get("filament_type")
            ft0 = str(ft[0] if isinstance(ft, list) and ft else (ft or "")).strip().upper()
            if ft0 == mat_u or (not ft0 and re.search(r"\b" + re.escape(mat_u) + r"\b", nm, re.I)):
                is_std = 0 if any(tok in nm for tok in ("Basic", " HF ", "Standard")) else 1
                pref = 0 if nm.startswith("Bambu ") else (1 if nm.startswith("Generic ") else 2)
                mat_matches.append((pref, is_std, nm, fp))
        if mat_matches:
            mat_matches.sort()
            return mat_matches[0][2], mat_matches[0][3]

    if isinstance(df0, str) and df0 in f_idx:
        return df0, f_idx[df0][0]
    for nm, (fp, doc) in f_idx.items():
        if nm.startswith("Bambu PLA Basic") and _compat(doc):
            return nm, fp
    return None, None


_MACHINE_CHAIN_SKIP_KEYS = frozenset({
    "include", "default_filament_profile", "default_print_profile",
    "upward_compatible_machine", "curr_bed_type",
    "enable_prime_tower", "wipe_tower_x", "wipe_tower_y",
    "printer_settings_id", "print_settings_id", "filament_settings_id",
    "type", "name", "from", "instantiation", "inherits", "setting_id",
    "compatible_printers", "compatible_prints",
    "compatible_prints_condition", "compatible_printers_condition",
})

_ALL_MACHINE_KEYS_CACHE = {}


def _all_bambu_machine_keys(sys_dir):
    """Return cached union of all machine-owned keys across BambuStudio's BBL/machine/*.json presets."""
    if not sys_dir:
        return frozenset()
    cached = _ALL_MACHINE_KEYS_CACHE.get(sys_dir)
    if cached is not None:
        return cached
    mdir = os.path.join(sys_dir, "machine")
    keys = set()
    if os.path.isdir(mdir):
        for fn in os.listdir(mdir):
            if not fn.endswith(".json"):
                continue
            try:
                with open(os.path.join(mdir, fn), "r", encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, dict):
                    keys.update(d.keys())
            except Exception:
                pass
    res = frozenset(k for k in keys if k not in _MACHINE_CHAIN_SKIP_KEYS)
    _ALL_MACHINE_KEYS_CACHE[sys_dir] = res
    return res


_FILAMENT_GCODE_KEYS = frozenset({"filament_start_gcode", "filament_end_gcode"})


def _is_source_machine_gcode_key(key):
    """True for any printer/machine custom G-code key that must never survive a cross-model swap."""
    if not isinstance(key, str):
        return False
    low = key.lower()
    if low in _FILAMENT_GCODE_KEYS:
        return False
    if low.startswith("machine_") and "gcode" in low:
        return True
    return low.endswith("_gcode")


def _is_stale_runtime_machine_key(key):
    """True for BambuStudio GUI-persisted runtime nozzle/extruder/hardware-map keys tied to the source printer."""
    if not isinstance(key, str):
        return False
    if key.startswith(("extruder_nozzle_", "extruder_ams_", "print_extruder_")):
        return True
    if key.startswith("filament_map") and key != "filament_map_mode":
        return True
    if key.startswith("filament_") and key.endswith("_map"):
        return True
    return key in ("print_compatible_printers", "nozzle_type", "ams_nozzle_idx")


_PROTECTED_RETARGET_MACHINE_KEYS = (
    _core_profiles.PROTECTED_HARDWARE_KEYS
    | _MACHINE_CHAIN_SKIP_KEYS
    | frozenset({
        "printer_extruder_id", "printer_extruder_variant",
        "print_extruder_id", "print_extruder_variant",
        "nozzle_diameter", "nozzle_volume_type", "default_nozzle_volume_type",
        "physical_extruder_map", "extruder_type", "extruder_max_nozzle_count",
        "extruder_printable_height",
    })
)

_RETARGET_SKIP_PROCESS_KEYS = (
    _MACHINE_CHAIN_SKIP_KEYS
    | _core_profiles.PROTECTED_HARDWARE_KEYS
    | frozenset({
        "different_settings_to_system", "print_extruder_id", "print_extruder_variant",
        "filament_colour", "filament_type", "filament_vendor", "filament_ids",
        "filament_id", "filament_map", "filament_multi_colour",
        "filament_self_index", "filament_extruder_variant",
        "description", "version", "renamed_from",
    })
)

_RETARGET_SKIP_FILAMENT_KEYS = (
    _MACHINE_CHAIN_SKIP_KEYS
    | _core_profiles.PROTECTED_HARDWARE_KEYS
    | frozenset({
        "different_settings_to_system", "filament_settings_id", "filament_id",
        "filament_ids", "filament_colour", "default_filament_colour",
        "filament_type", "filament_vendor", "filament_map", "filament_multi_colour",
        "filament_self_index", "filament_extruder_variant",
        "description", "version", "renamed_from",
    })
)

_FALLBACK_FILAMENT_USER_KEYS = frozenset({
    "nozzle_temperature", "nozzle_temperature_initial_layer",
    "textured_plate_temp", "textured_plate_temp_initial_layer",
    "hot_plate_temp", "hot_plate_temp_initial_layer",
    "cool_plate_temp", "cool_plate_temp_initial_layer",
    "eng_plate_temp", "eng_plate_temp_initial_layer",
    "supertack_plate_temp", "supertack_plate_temp_initial_layer",
    "effect_plate_temp", "effect_plate_temp_initial_layer",
    "chamber_temperature", "filament_flow_ratio",
    "filament_max_volumetric_speed", "fan_min_speed", "fan_max_speed",
    "additional_cooling_fan_speed", "close_fan_the_first_x_layers",
    "slow_down_layer_time", "filament_start_gcode", "filament_end_gcode",
})


def _parse_diff_slot(diff_list, idx):
    """Parse a semicolon-delimited `different_settings_to_system` entry into a set of keys."""
    if not isinstance(diff_list, list) or not diff_list:
        return set()
    try:
        raw = diff_list[idx]
    except IndexError:
        return set()
    if not isinstance(raw, str):
        return set()
    return {tok.strip() for tok in raw.split(";") if tok.strip()}


_PORTABLE_RETARGET_MACHINE_PREFIXES = (
    "retraction_", "retract_", "deretraction_", "z_hop", "wipe",
)


def _is_portable_retarget_machine_key(mk):
    """True only for portable user-tuned machine keys safe to carry across different printer models."""
    if not isinstance(mk, str) or not mk:
        return False
    if mk in _PROTECTED_RETARGET_MACHINE_KEYS or _is_stale_runtime_machine_key(mk):
        return False
    low = mk.lower()
    if low.endswith("_gcode") or "gcode" in low:
        return False
    if low.startswith(("machine_max_", "extruder_", "printer_", "printable_", "bed_")):
        return False
    return low.startswith(_PORTABLE_RETARGET_MACHINE_PREFIXES)


def _filament_slot_values_equal(slot_slice, preset_val):
    """Compare a filament slot's full variant slice against a preset default (variant-aware)."""
    if isinstance(preset_val, list):
        pv = [str(x) for x in preset_val]
        if len(slot_slice) == len(pv):
            return slot_slice == pv
        if len(slot_slice) == 1:
            return bool(pv) and slot_slice[0] == pv[0]
        if len(pv) == 1:
            return bool(slot_slice) and all(x == pv[0] for x in slot_slice)
        if len(pv) >= len(slot_slice):
            return slot_slice == pv[:len(slot_slice)]
        return False
    ps = "" if preset_val is None else str(preset_val)
    return bool(slot_slice) and all(x == ps for x in slot_slice)


def _norm_setting_values_equal(a, b):
    """Compare two slicer config values treating scalar vs uniform list (Bambu 2.9+) as equal."""
    if a == b:
        return True
    if isinstance(a, list) and isinstance(b, list):
        return [str(x) for x in a] == [str(x) for x in b]
    if isinstance(a, list) and not isinstance(b, list):
        sa = [str(x) for x in a]
        return bool(sa) and all(x == str(b) for x in sa)
    if isinstance(b, list) and not isinstance(a, list):
        sb = [str(x) for x in b]
        return bool(sb) and all(x == str(a) for x in sb)
    return str(a) == str(b)


def _clamp_thermal_value(key, val, target_model):
    """Clamp thermal setting values to target printer's PRINTER_MODEL_CAPABILITIES limits."""
    caps = _core_printers.PRINTER_MODEL_CAPABILITIES.get(target_model) or {}
    if not caps or val is None:
        return val
    max_c = None
    if key.startswith("nozzle_temperature"):
        max_c = caps.get("max_nozzle_temp_c")
    elif ("_plate_temp" in key or key.startswith("bed_temperature")) and key != "bed_temperature_formula":
        max_c = caps.get("max_bed_temp_c")
    elif key.startswith("chamber_temperature"):
        max_c = caps.get("chamber_temp_max_c") if caps.get("chamber_heater") else 0
    if max_c is None:
        return val

    def _clamp_one(item):
        try:
            fv = float(str(item).strip())
            if fv > float(max_c):
                return str(int(max_c))
        except (TypeError, ValueError):
            pass
        return item

    if isinstance(val, list):
        return [_clamp_one(x) for x in val]
    return _clamp_one(val)


def _match_list_shape(val, target_template):
    """Align a user override's scalar/list shape to the target preset template's shape."""
    def _s(x):
        return ("1" if x else "0") if isinstance(x, bool) else str(x)
    if isinstance(target_template, list):
        n = max(1, len(target_template))
        if isinstance(val, list):
            if not val:
                return list(target_template)
            return [_s(val[i]) if i < len(val) else _s(val[-1]) for i in range(n)]
        return [_s(val)] * n
    if isinstance(val, list):
        return _s(val[0]) if val else ""
    if isinstance(val, bool):
        return "1" if val else "0"
    return str(val) if isinstance(val, (int, float)) else val


def _parse_printable_area_size(area):
    """Parse BambuStudio printable_area ['0x0', '256x0', '256x256', '0x256'] into (w_mm, h_mm)."""
    if not isinstance(area, list) or len(area) < 3:
        return None
    xs, ys = [], []
    for pt in area:
        parts = str(pt or "").lower().split("x")
        if len(parts) != 2:
            continue
        try:
            xs.append(float(parts[0]))
            ys.append(float(parts[1]))
        except ValueError:
            return None
    if not xs or not ys:
        return None
    return (max(xs) - min(xs), max(ys) - min(ys))


def _format_num_str(val):
    v = round(float(val), 3)
    return str(int(v)) if abs(v - round(v)) < 1e-6 else ("%g" % v)


def _clamp_tower_coord_list(raw, plate_idx, target_val, lo, hi):
    """Update plate_idx in a wipe_tower_x/y config field and clamp any out-of-bed entries."""
    def _clamp_one(v):
        try:
            fv = float(v)
        except (TypeError, ValueError):
            fv = target_val if target_val is not None else lo
        fv = max(lo, min(hi, fv))
        return "%.3f" % fv

    if isinstance(raw, list):
        out = [_clamp_one(v) for v in raw]
        if target_val is not None:
            while len(out) <= plate_idx:
                out.append("%.3f" % max(lo, min(hi, float(target_val))))
            out[plate_idx] = "%.3f" % max(lo, min(hi, float(target_val)))
        return out
    if target_val is not None:
        return ["%.3f" % max(lo, min(hi, float(target_val)))]
    if raw is not None:
        return [_clamp_one(raw)]
    return None


def _retarget_multiplate_model_xml(model_bytes, ms_bytes, old_bed, new_bed):
    """Adjust non-origin multi-plate `<build><item>` world XY translations when bed size changes.

    BambuStudio places multi-plate projects on a grid with stride `(1.2 * bed_w, 1.2 * bed_h)`.
    When retargeting a `.3mf` to a different bed size (e.g. P1S 256x256 -> H2D 350x320 or
    A1 mini 180x180), Plate 2+ objects must shift by `(col * (new_sx - old_sx), row * (new_sy - old_sy))`
    so their local build-plate coordinates remain bit-exact on the target printer.
    """
    if not model_bytes or not ms_bytes or not old_bed or not new_bed:
        return None
    old_bw, old_bh = float(old_bed[0]), float(old_bed[1])
    new_bw, new_bh = float(new_bed[0]), float(new_bed[1])
    if abs(new_bw - old_bw) <= 1.0 and abs(new_bh - old_bh) <= 1.0:
        return None
    old_sx, old_sy = old_bw * 1.2, old_bh * 1.2
    new_sx, new_sy = new_bw * 1.2, new_bh * 1.2
    if old_sx <= 1.0 or old_sy <= 1.0:
        return None

    try:
        ms_root = ET.fromstring(ms_bytes)
        # Preserve default 3MF namespace cleanly when serializing back
        m_root = ET.fromstring(model_bytes)
    except ET.ParseError:
        return None

    # Map each object_id -> plate_num from model_settings.config
    plate_oids = {}
    for idx, pl in enumerate(ms_root.findall("plate"), 1):
        pnum_el = next((m for m in pl.findall("metadata") if m.get("key") == "plater_id"), None)
        try:
            pnum = int(pnum_el.get("value")) if pnum_el is not None and pnum_el.get("value") else idx
        except ValueError:
            pnum = idx
        oids = []
        for mi in pl.findall("model_instance"):
            oe = next((m for m in mi.findall("metadata") if m.get("key") == "object_id"), None)
            if oe is not None and oe.get("value"):
                oids.append(str(oe.get("value")))
        if oids:
            plate_oids[pnum] = oids
    if len(plate_oids) <= 1:
        return None

    build_el = next((el for el in m_root if el.tag.endswith("}build") or el.tag == "build"), None)
    if build_el is None:
        return None

    # Group <item> elements by objectid
    items_by_oid = {}
    for it in build_el:
        if not (it.tag.endswith("}item") or it.tag == "item"):
            continue
        oid = str(it.get("objectid") or "")
        if oid:
            items_by_oid.setdefault(oid, []).append(it)

    changed = False
    for pnum, oids in plate_oids.items():
        if pnum == 1:
            continue
        xs, ys = [], []
        plate_items = []
        for oid in oids:
            for it in items_by_oid.get(oid, ()):
                toks = (it.get("transform") or "").split()
                if len(toks) == 12:
                    try:
                        xs.append(float(toks[9]))
                        ys.append(float(toks[10]))
                        plate_items.append((it, toks))
                    except ValueError:
                        pass
        if not xs or not ys:
            continue
        avg_x = sum(xs) / len(xs)
        avg_y = sum(ys) / len(ys)
        col = int(round((avg_x - old_bw * 0.5) / old_sx))
        row = int(round((avg_y - old_bh * 0.5) / old_sy))
        if col == 0 and row == 0:
            continue
        dx = col * (new_sx - old_sx)
        dy = row * (new_sy - old_sy)
        if abs(dx) < 1e-4 and abs(dy) < 1e-4:
            continue
        for it, toks in plate_items:
            toks[9] = "%.6g" % (float(toks[9]) + dx)
            toks[10] = "%.6g" % (float(toks[10]) + dy)
            it.set("transform", " ".join(toks))
            changed = True

    if not changed:
        return None
    # Register primary 3MF namespaces so serialized XML stays clean for BambuStudio
    ET.register_namespace("", "http://schemas.microsoft.com/3dmanufacturing/core/2015/02")
    ET.register_namespace("p", "http://schemas.microsoft.com/3dmanufacturing/production/2015/06")
    ET.register_namespace("BambuStudio", "http://schemas.bambulab.com/package/2021")
    return ET.tostring(m_root, encoding="utf-8", xml_declaration=True)


def _apply_target_printer_for_cli(path, cli_plate, out_dir, printer_model=None, bed_mm=None,
                                  exclude_mm=None, prime_tower=None, load_settings=None,
                                  effective_bed_type=None, slicer_engine=None):
    """Retarget a temp copy of a .3mf to the selected printer's bed/exclusion/machine profile.

    Crucial BambuStudio CLI behavior: passing `--load-settings <smaller machine>.json` against a
    .3mf whose embedded `printable_area` is larger (e.g. P1S 256x256 -> A1 mini 180x180) causes
    BambuStudio to translate all plate objects by -(old_w - new_w)/2 (e.g. -38mm), pushing parts
    off the plate! Rewriting `printable_area`, `bed_exclude_area`, `printable_height`, and
    `wipe_tower_x/y` in the temp CLI copy BEFORE loading the target machine preset keeps all
    Model-view coordinates exact and validates against the target printer's real bed & keep-out.
    """
    is_3mf = str(path).lower().endswith(".3mf") and os.path.isfile(path)
    if not is_3mf or (not printer_model and not bed_mm):
        return path, load_settings

    plate_bed_xml = None
    try:
        with zipfile.ZipFile(path, "r") as z:
            znames = set(z.namelist())
            if "Metadata/project_settings.config" not in znames:
                return path, load_settings
            cfg = json.loads(z.read("Metadata/project_settings.config").decode("utf-8", errors="replace"))
            if not effective_bed_type and "Metadata/model_settings.config" in znames:
                try:
                    ms_root = ET.fromstring(z.read("Metadata/model_settings.config"))
                    for idx_p, pl_el in enumerate(ms_root.findall("plate"), 1):
                        pid_m = next((m for m in pl_el.findall("metadata") if m.get("key") == "plater_id"), None)
                        p_id = int(pid_m.get("value")) if (pid_m is not None and pid_m.get("value")) else idx_p
                        if p_id == int(cli_plate or 1):
                            bt_m = next((m for m in pl_el.findall("metadata") if m.get("key") == "curr_bed_type"), None)
                            if bt_m is not None and (bt_m.get("value") or "").strip():
                                plate_bed_xml = bt_m.get("value").strip()
                            break
                except (ET.ParseError, ValueError):
                    pass
    except Exception:
        return path, load_settings
    if not isinstance(cfg, dict):
        return path, load_settings

    eff_bed = (str(effective_bed_type).strip() if effective_bed_type else "") or plate_bed_xml or None

    target_model = normalize_printer_model(printer_model)
    embedded_model = normalize_printer_model(cfg.get("printer_model") or cfg.get("printer_settings_id"))
    embedded_bed = _parse_printable_area_size(cfg.get("printable_area"))

    noz = "0.4"
    raw_noz = cfg.get("nozzle_diameter")
    if isinstance(raw_noz, list) and raw_noz:
        noz = str(raw_noz[0] or "0.4").strip()
    elif isinstance(raw_noz, str) and raw_noz.strip():
        noz = raw_noz.strip()

    sys_dir = _engine_system_profile_dir(slicer_engine)
    mach_name, mach_path = resolve_machine_preset_for_model(target_model, nozzle_mm=noz, sys_dir=sys_dir) if target_model else (None, None)
    if target_model and not mach_name:
        bs_sys_dir = _bambu_system_profile_dir()
        if bs_sys_dir and bs_sys_dir != sys_dir:
            mach_name, mach_path = resolve_machine_preset_for_model(target_model, nozzle_mm=noz, sys_dir=bs_sys_dir)
            if mach_name:
                sys_dir = bs_sys_dir
    mchain = _load_bambu_preset_chain(sys_dir, "machine", mach_name) if (sys_dir and mach_name) else {}
    preset_bed = _parse_printable_area_size(mchain.get("printable_area")) if mchain else None

    target_bed = None
    if bed_mm and len(bed_mm) >= 2:
        target_bed = (float(bed_mm[0]), float(bed_mm[1]))
    elif preset_bed:
        target_bed = preset_bed

    model_differs = bool(target_model and target_model != embedded_model)
    bed_differs = bool(
        target_bed and embedded_bed and (
            abs(embedded_bed[0] - target_bed[0]) > 1.0 or abs(embedded_bed[1] - target_bed[1]) > 1.0
        )
    )

    plate_idx = max(0, int(cli_plate or 1) - 1)
    pt_active_rect = None
    if isinstance(prime_tower, dict) and prime_tower.get("active"):
        r = prime_tower.get("rect_mm")
        if isinstance(r, (list, tuple)) and len(r) >= 4:
            pt_active_rect = [float(v) for v in r[:4]]

    tower_oob = False
    if target_bed:
        bw_chk, bh_chk = target_bed
        for key, lim in (("wipe_tower_x", bw_chk), ("wipe_tower_y", bh_chk)):
            rv = cfg.get(key)
            vals = rv if isinstance(rv, list) else ([rv] if rv is not None else [])
            for v in vals:
                try:
                    fv = float(v)
                    if fv < 0.0 or fv > lim - 10.0:
                        tower_oob = True
                except (TypeError, ValueError):
                    pass

    if not model_differs and not bed_differs and not tower_oob:
        return path, load_settings

    new_cfg = dict(cfg)
    bw, bh = target_bed or embedded_bed or (256.0, 256.0)

    proc_name = None
    proc_path = None
    m_ov = {}
    p_ov = {}
    if model_differs and target_model:
        # Schema-driven machine swap:
        # 1. Remove ALL machine-owned keys from ANY Bambu machine preset (so source-only keys
        #    like bed_heat_soak_area / aux_fan_independent_control / unprintable_filament_types
        #    never leak into a target printer that omits them) + all runtime nozzle/map arrays
        #    + ALL source printer G-code keys unconditionally (independent of catalog coverage).
        all_mach_keys = _all_bambu_machine_keys(sys_dir)
        for ak in all_mach_keys:
            new_cfg.pop(ak, None)
        for rk in [k for k in new_cfg.keys() if _is_stale_runtime_machine_key(k) or _is_source_machine_gcode_key(k)]:
            new_cfg.pop(rk, None)

        # 2. Apply the full resolved target machine preset chain.
        for mk, mv in mchain.items():
            if mk in _MACHINE_CHAIN_SKIP_KEYS:
                continue
            new_cfg[mk] = list(mv) if isinstance(mv, list) else mv

        if mchain.get("printer_model"):
            new_cfg["printer_model"] = mchain["printer_model"]
        elif _core_printers.slicer_machine_name_for_model(target_model):
            new_cfg["printer_model"] = _core_printers.slicer_machine_name_for_model(target_model)
        if mach_name:
            new_cfg["printer_settings_id"] = mach_name
        if mchain.get("printer_extruder_id"):
            new_cfg["print_extruder_id"] = list(mchain["printer_extruder_id"])
        if mchain.get("printer_extruder_variant"):
            new_cfg["print_extruder_variant"] = list(mchain["printer_extruder_variant"])
        target_nozzles = list(mchain.get("nozzle_diameter") or [noz])
        new_n_ext = max(1, len(target_nozzles))
        new_cfg["nozzle_diameter"] = target_nozzles
        if mchain.get("default_nozzle_volume_type"):
            new_cfg["nozzle_volume_type"] = list(mchain["default_nozzle_volume_type"])
        elif isinstance(new_cfg.get("nozzle_volume_type"), list):
            nvt = list(new_cfg["nozzle_volume_type"])
            if len(nvt) < new_n_ext:
                nvt.extend([nvt[-1] if nvt else "Standard"] * (new_n_ext - len(nvt)))
            elif len(nvt) > new_n_ext:
                nvt = nvt[:new_n_ext]
            new_cfg["nozzle_volume_type"] = nvt

        # Retarget print_settings_id (process preset) to target-compatible preset
        orig_proc_id = cfg.get("print_settings_id")
        proc_name, proc_path = resolve_process_preset_for_model(
            target_model, orig_print_id=orig_proc_id, nozzle_mm=noz, sys_dir=sys_dir,
        )
        if proc_name:
            new_cfg["print_settings_id"] = proc_name

        # Preserve ONLY portable user-tuned machine overrides from different_settings_to_system[-1]
        # (never carry source printer *_gcode or kinematic/hardware limits across printer models!)
        diff_list = cfg.get("different_settings_to_system") if isinstance(cfg.get("different_settings_to_system"), list) else []
        orig_fils = cfg.get("filament_settings_id")
        n_orig_fils = len(orig_fils) if isinstance(orig_fils, list) else 0
        if len(diff_list) >= 2 + n_orig_fils:
            for mk in sorted(_parse_diff_slot(diff_list, -1)):
                if not _is_portable_retarget_machine_key(mk) or mk not in cfg:
                    continue
                mv = _clamp_thermal_value(mk, cfg[mk], target_model)
                if mk in mchain:
                    mv = _match_list_shape(mv, mchain[mk])
                m_ov[mk] = list(mv) if isinstance(mv, list) else mv
                new_cfg[mk] = list(mv) if isinstance(mv, list) else mv

        # Carry over ALL user-modified process overrides (different_settings_to_system[0] + source preset diffs)
        src_pchain = _load_bambu_preset_chain(sys_dir, "process", orig_proc_id) if (sys_dir and orig_proc_id) else {}
        tgt_pchain = _load_bambu_preset_chain(sys_dir, "process", proc_name) if (sys_dir and proc_name) else {}
        proc_override_keys = set(_parse_diff_slot(diff_list, 0))
        for pk, src_v in src_pchain.items():
            if pk in cfg and not _norm_setting_values_equal(cfg[pk], src_v):
                proc_override_keys.add(pk)
        for pk in sorted(proc_override_keys):
            if (pk in _RETARGET_SKIP_PROCESS_KEYS or pk in all_mach_keys
                    or _is_stale_runtime_machine_key(pk) or _is_source_machine_gcode_key(pk)
                    or pk.startswith("filament_") or pk not in cfg):
                continue
            pv = _clamp_thermal_value(pk, cfg[pk], target_model)
            if pk in tgt_pchain:
                pv = _match_list_shape(pv, tgt_pchain[pk])
            p_ov[pk] = list(pv) if isinstance(pv, list) else pv
            new_cfg[pk] = list(pv) if isinstance(pv, list) else pv

        # Retarget filament_settings_id entries to target-compatible filament presets
        if isinstance(orig_fils, list) and orig_fils:
            orig_ftypes = cfg.get("filament_type") if isinstance(cfg.get("filament_type"), list) else []
            new_fil_ids = []
            for idx, orig_fid in enumerate(orig_fils):
                mat_i = orig_ftypes[idx] if idx < len(orig_ftypes) else None
                fnm, _ = resolve_filament_preset_for_model(
                    target_model, orig_fil_id=orig_fid, material=mat_i, nozzle_mm=noz, sys_dir=sys_dir,
                )
                new_fil_ids.append(fnm or orig_fid)
            new_cfg["filament_settings_id"] = new_fil_ids
            # Older BambuStudio 1.x .3mfs omit filament_extruder_variant and filament_self_index,
            # causing 2.x multi-nozzle printers (H2D/H3C/P3C/X2D) to fail parsing with RC 250.
            # Newer 2.x multi-variant .3mfs store K entries per filament (e.g. Standard + High Flow)
            # aligned with 40+ variant-indexed filament_* arrays, so preserve equal-length >= n_fils pairs!
            n_fils = len(new_fil_ids)
            valid_variants = [str(v) for v in (mchain.get("printer_extruder_variant") or ()) if v]
            def_variant = valid_variants[0] if valid_variants else "Direct Drive Standard"
            cur_fev = new_cfg.get("filament_extruder_variant")
            cur_fsi = new_cfg.get("filament_self_index")
            if (isinstance(cur_fev, list) and isinstance(cur_fsi, list)
                    and len(cur_fev) == len(cur_fsi) and len(cur_fev) >= n_fils):
                if valid_variants and any(str(v) not in valid_variants for v in cur_fev):
                    new_cfg["filament_extruder_variant"] = [
                        v if str(v) in valid_variants else def_variant for v in cur_fev
                    ]
            else:
                new_cfg["filament_extruder_variant"] = [def_variant] * n_fils
                new_cfg["filament_self_index"] = [str(i) for i in range(1, n_fils + 1)]

        # Clamp all thermal values in new_cfg against target printer capabilities
        for tk, tv in list(new_cfg.items()):
            if (tk.startswith("nozzle_temperature") or "_plate_temp" in tk
                    or tk.startswith("bed_temperature") or tk.startswith("chamber_temperature")):
                new_cfg[tk] = _clamp_thermal_value(tk, tv, target_model)

    if mchain.get("printable_area"):
        new_cfg["printable_area"] = list(mchain["printable_area"])
    else:
        sw, sh = _format_num_str(bw), _format_num_str(bh)
        new_cfg["printable_area"] = ["0x0", "%sx0" % sw, "%sx%s" % (sw, sh), "0x%s" % sh]

    if "bed_exclude_area" in mchain:
        new_cfg["bed_exclude_area"] = list(mchain["bed_exclude_area"])
    elif exclude_mm is not None:
        ex0, ey0, ex1, ey1 = _core_printers.resolve_exclude_mm(exclude_mm)
        if ex1 > ex0 + 0.1 and ey1 > ey0 + 0.1:
            sx0, sy0 = _format_num_str(ex0), _format_num_str(ey0)
            sx1, sy1 = _format_num_str(ex1), _format_num_str(ey1)
            new_cfg["bed_exclude_area"] = ["%sx%s" % (sx0, sy0), "%sx%s" % (sx1, sy0), "%sx%s" % (sx1, sy1), "%sx%s" % (sx0, sy1)]
        else:
            new_cfg["bed_exclude_area"] = []

    if mchain.get("printable_height"):
        new_cfg["printable_height"] = mchain["printable_height"]
    if mchain.get("default_wipe_tower_pos"):
        new_cfg["default_wipe_tower_pos"] = mchain["default_wipe_tower_pos"]

    pt_xy = prime_tower.get("wipe_tower_xy") if isinstance(prime_tower, dict) else None
    if isinstance(pt_xy, (list, tuple)) and len(pt_xy) >= 2:
        tx_val, ty_val = float(pt_xy[0]), float(pt_xy[1])
    else:
        tx_val = pt_active_rect[0] if pt_active_rect else None
        ty_val = pt_active_rect[1] if pt_active_rect else None
    pt_brim = float((prime_tower or {}).get("brim_mm") or 3.0) if isinstance(prime_tower, dict) else 3.0
    proc_pt_w = 0.0
    if proc_name and sys_dir:
        try:
            pchain = _load_bambu_preset_chain(sys_dir, "process", proc_name)
            pw = pchain.get("prime_tower_width")
            if isinstance(pw, list) and pw:
                pw = pw[0]
            if pw is not None:
                proc_pt_w = float(pw)
        except Exception:
            pass
    tw_w = max(12.0, proc_pt_w, (pt_active_rect[2] - pt_active_rect[0]) if pt_active_rect else 35.0)
    tw_d = max(12.0, (pt_active_rect[3] - pt_active_rect[1]) if pt_active_rect else 35.0)
    tw_margin = 2.0 + pt_brim
    new_wx = _clamp_tower_coord_list(new_cfg.get("wipe_tower_x"), plate_idx, tx_val, tw_margin, max(tw_margin, bw - tw_w - tw_margin))
    new_wy = _clamp_tower_coord_list(new_cfg.get("wipe_tower_y"), plate_idx, ty_val, tw_margin, max(tw_margin, bh - tw_d - tw_margin))
    if new_wx is not None:
        new_cfg["wipe_tower_x"] = new_wx
    if new_wy is not None:
        new_cfg["wipe_tower_y"] = new_wy

    if eff_bed:
        new_cfg["curr_bed_type"] = eff_bed

    retargeted_path = os.path.join(out_dir, "_cli_target_printer.3mf")
    cfg_bytes = json.dumps(new_cfg, indent=2).encode("utf-8")
    overrides = {"Metadata/project_settings.config": cfg_bytes}
    if bed_differs and embedded_bed and target_bed:
        try:
            with zipfile.ZipFile(path, "r") as zin:
                znames = set(zin.namelist())
                if "3D/3dmodel.model" in znames and "Metadata/model_settings.config" in znames:
                    new_mxml = _retarget_multiplate_model_xml(
                        zin.read("3D/3dmodel.model"),
                        zin.read("Metadata/model_settings.config"),
                        embedded_bed,
                        target_bed,
                    )
                    if new_mxml is not None:
                        overrides["3D/3dmodel.model"] = new_mxml
        except Exception:
            pass
    try:
        _core_threemf.atomic_rewrite_3mf(path, retargeted_path, overrides)
    except Exception:
        return path, load_settings

    settings_out = list(load_settings or [])
    if model_differs and mach_name and mach_path and os.path.isfile(mach_path):
        has_machine_setting = False
        has_process_setting = False
        for sp in settings_out:
            try:
                with open(sp, "r", encoding="utf-8") as sf:
                    sd = json.load(sf)
                if isinstance(sd, dict):
                    if sd.get("type") == "machine":
                        has_machine_setting = True
                    elif sd.get("type") == "process":
                        has_process_setting = True
            except Exception:
                pass
        if not has_machine_setting:
            flat_mach = os.path.join(out_dir, "_retarget_%s.json" % mach_name)
            written_m = _write_flattened_bambu_preset(
                sys_dir, "machine", mach_name, flat_mach, extra_overrides=(m_ov or None),
            )
            settings_out.insert(0, written_m or mach_path)
        if not has_process_setting and proc_name and proc_path and os.path.isfile(proc_path):
            flat_proc = os.path.join(out_dir, "_retarget_%s.json" % proc_name)
            proc_ov = dict(p_ov)
            final_bed = eff_bed or new_cfg.get("curr_bed_type")
            if final_bed:
                proc_ov["curr_bed_type"] = final_bed
            if new_cfg.get("enable_prime_tower") is not None:
                proc_ov["enable_prime_tower"] = str(new_cfg["enable_prime_tower"])
            written_p = _write_flattened_bambu_preset(
                sys_dir, "process", proc_name, flat_proc, extra_overrides=proc_ov,
            )
            settings_out.append(written_p or proc_path)

    return retargeted_path, (settings_out or None)


def _retarget_filaments_for_cli(path, out_dir, printer_model=None, load_filaments=None, source_path=None,
                                slicer_engine=None):
    """Supply flattened target-compatible filament JSON(s) preserving per-slot user overrides."""
    if load_filaments or not printer_model or not str(path).lower().endswith(".3mf") or not os.path.isfile(path):
        return load_filaments
    sys_dir = _engine_system_profile_dir(slicer_engine)
    if sys_dir and not os.path.isdir(os.path.join(sys_dir, "filament")):
        sys_dir = _bambu_system_profile_dir()
    if not sys_dir:
        return load_filaments
    try:
        with zipfile.ZipFile(path, "r") as z:
            if "Metadata/project_settings.config" not in z.namelist():
                return load_filaments
            cfg = json.loads(z.read("Metadata/project_settings.config").decode("utf-8", errors="replace"))
    except Exception:
        return load_filaments
    if not isinstance(cfg, dict):
        return load_filaments
    fil_ids = cfg.get("filament_settings_id")
    if not isinstance(fil_ids, list) or not fil_ids:
        return load_filaments

    scfg = None
    orig_fil_ids = None
    if source_path and source_path != path and os.path.isfile(source_path):
        try:
            with zipfile.ZipFile(source_path, "r") as zs:
                if "Metadata/project_settings.config" in zs.namelist():
                    loaded_scfg = json.loads(zs.read("Metadata/project_settings.config").decode("utf-8", errors="replace"))
                    if isinstance(loaded_scfg, dict):
                        scfg = loaded_scfg
                        if isinstance(scfg.get("filament_settings_id"), list):
                            orig_fil_ids = scfg["filament_settings_id"]
        except Exception:
            pass

    # Classify genuine user overrides against the original pre-clamped source project_settings.config
    # (when available), so thermal clamping applied during target-printer retargeting is never
    # mistaken for a user override against the source filament preset.
    src_cfg = scfg if isinstance(scfg, dict) else cfg
    target_model = normalize_printer_model(printer_model)
    # Same-printer rewrite (e.g. prime tower OOB clamp only): keep the .3mf's own filament config
    # intact so custom/third-party filament parameters are never overwritten by system fallbacks.
    if (
        isinstance(scfg, dict)
        and scfg.get("printer_model")
        and normalize_printer_model(scfg.get("printer_model")) == target_model
        and orig_fil_ids == fil_ids
    ):
        return load_filaments
    diff_list = src_cfg.get("different_settings_to_system") if isinstance(src_cfg.get("different_settings_to_system"), list) else []
    n_fils = len(fil_ids)
    fsi = cfg.get("filament_self_index")
    k_var = (len(fsi) // n_fils) if (n_fils > 0 and isinstance(fsi, list) and len(fsi) > n_fils and (len(fsi) % n_fils) == 0) else 1
    src_fsi = src_cfg.get("filament_self_index")
    src_k_var = (len(src_fsi) // n_fils) if (n_fils > 0 and isinstance(src_fsi, list) and len(src_fsi) > n_fils and (len(src_fsi) % n_fils) == 0) else 1

    def _slot_slice(raw_v, slot_i, kv=k_var):
        if isinstance(raw_v, list):
            if kv > 1 and len(raw_v) == n_fils * kv:
                return [str(x) for x in raw_v[slot_i * kv : (slot_i + 1) * kv]]
            if slot_i < len(raw_v):
                return [str(raw_v[slot_i])]
            return [str(raw_v[0])] if raw_v else [""]
        return ["" if raw_v is None else str(raw_v)]

    raw_cols = cfg.get("filament_colour") if isinstance(cfg.get("filament_colour"), list) else []
    raw_types = cfg.get("filament_type") if isinstance(cfg.get("filament_type"), list) else []
    out_paths = []
    for idx, fid in enumerate(fil_ids):
        mat_i = raw_types[idx] if idx < len(raw_types) else None
        slot_sys_dir = sys_dir
        fnm, _ = resolve_filament_preset_for_model(printer_model, orig_fil_id=fid, material=mat_i, sys_dir=slot_sys_dir)
        if not fnm:
            bs_sys_dir = _bambu_system_profile_dir()
            if bs_sys_dir and bs_sys_dir != slot_sys_dir:
                fnm, _ = resolve_filament_preset_for_model(printer_model, orig_fil_id=fid, material=mat_i, sys_dir=bs_sys_dir)
                if fnm:
                    slot_sys_dir = bs_sys_dir
        if not fnm:
            return load_filaments
        tgt_fchain = _load_bambu_preset_chain(slot_sys_dir, "filament", fnm)
        orig_fid = orig_fil_ids[idx] if (orig_fil_ids and idx < len(orig_fil_ids)) else None
        src_fchain = _load_bambu_preset_chain(slot_sys_dir, "filament", orig_fid) if orig_fid else {}
        if not src_fchain and orig_fid:
            src_fchain = _core_profiles.resolve_filament_preset(orig_fid)

        slot_keys = set(_parse_diff_slot(diff_list, 1 + idx))
        if src_fchain:
            for fk, src_v in src_fchain.items():
                if fk in _RETARGET_SKIP_FILAMENT_KEYS or fk not in src_cfg:
                    continue
                ss = _slot_slice(src_cfg[fk], idx, src_k_var)
                if not _filament_slot_values_equal(ss, src_v):
                    slot_keys.add(fk)
        else:
            for fk in _FALLBACK_FILAMENT_USER_KEYS:
                if fk in src_cfg and fk in tgt_fchain:
                    ss = _slot_slice(src_cfg[fk], idx, src_k_var)
                    if not _filament_slot_values_equal(ss, tgt_fchain[fk]):
                        slot_keys.add(fk)

        ov = {}
        for fk in sorted(slot_keys):
            if fk in _RETARGET_SKIP_FILAMENT_KEYS or _is_source_machine_gcode_key(fk):
                continue
            if fk in src_cfg:
                raw_val = src_cfg[fk]
                ss = _slot_slice(raw_val, idx, src_k_var)
            elif fk in cfg:
                raw_val = cfg[fk]
                ss = _slot_slice(raw_val, idx, k_var)
            else:
                continue
            sv_raw = ss if len(ss) > 1 else (ss[0] if ss else "")
            sv = _clamp_thermal_value(fk, sv_raw, target_model)
            if fk in tgt_fchain:
                ov[fk] = _match_list_shape(sv, tgt_fchain[fk])
            else:
                ov[fk] = (list(sv) if isinstance(sv, list) else [str(sv)]) if isinstance(raw_val, list) else sv
        if idx < len(raw_cols) and raw_cols[idx]:
            ov["default_filament_colour"] = [raw_cols[idx]]
            ov["filament_colour"] = [raw_cols[idx]]
        if len(fil_ids) > 1:
            ov["name"] = "%s #%d" % (fnm, idx + 1)
        fp = os.path.join(out_dir, "_retarget_fil_%d.json" % idx)
        written = _write_flattened_bambu_preset(slot_sys_dir, "filament", fnm, fp, extra_overrides=ov)
        if not written:
            return load_filaments
        out_paths.append(written)
    return out_paths or load_filaments


def _default_cli_presets_for_unconfigured_3mf(path, out_dir, load_settings=None, load_filaments=None,
                                              default_bed_type=None, printer_model=None, slicer_engine=None):
    """When a minimal/synthetic .3mf (or raw .stl) lacks BambuStudio machine/filament presets,
    promote it into a complete BambuStudio project .3mf (256x256 bed, full presets, Bambu headers)
    AND supply bundled system defaults so BambuStudio CLI slices with `--arrange 0` at exact
    Model-view coordinates without clipping outer parts or segfaulting.

    Returns `(effective_input_path, settings_paths, filament_paths, orig_colors)`.
    """
    cfg = {}
    model_xml = ""
    is_3mf = str(path).lower().endswith(".3mf") and os.path.isfile(path)
    if is_3mf:
        try:
            with zipfile.ZipFile(path, "r") as z:
                names = set(z.namelist())
                if "Metadata/project_settings.config" in names:
                    cfg = json.loads(z.read("Metadata/project_settings.config").decode("utf-8", errors="replace"))
                if "3D/3dmodel.model" in names:
                    model_xml = z.read("3D/3dmodel.model").decode("utf-8", errors="replace")
        except Exception:
            cfg = {}
            model_xml = ""

    has_machine = bool(cfg.get("printer_settings_id") and cfg.get("nozzle_diameter"))
    has_fil_profiles = bool(cfg.get("filament_settings_id"))
    has_bambu_hdr = "BambuStudio:3mfVersion" in model_xml
    if has_machine and has_fil_profiles and (not is_3mf or has_bambu_hdr):
        return path, load_settings, load_filaments, []

    sys_dir = _engine_system_profile_dir(slicer_engine)
    if sys_dir and not (
        os.path.isdir(os.path.join(sys_dir, "machine"))
        and os.path.isdir(os.path.join(sys_dir, "filament"))
    ):
        sys_dir = _bambu_system_profile_dir()
    if not sys_dir:
        return path, load_settings, load_filaments, []

    settings_out = list(load_settings or [])
    filaments_out = list(load_filaments or [])
    orig_colors = []

    eff_model = printer_model or "P1S"
    bambu_sys_dir = _bambu_system_profile_dir()
    if (
        bambu_sys_dir
        and sys_dir != bambu_sys_dir
        and resolve_machine_preset_for_model(eff_model, sys_dir=sys_dir) == (None, None)
        and resolve_machine_preset_for_model(eff_model, sys_dir=bambu_sys_dir) != (None, None)
    ):
        sys_dir = bambu_sys_dir
    mach_pair = None
    proc_pair = None
    fil_pair = None
    for cand_model in (eff_model, "P1S", "X1C", "A1"):
        if mach_pair is None:
            mn, mp = resolve_machine_preset_for_model(cand_model, sys_dir=sys_dir)
            if mn and mp:
                mach_pair = (mn, mp)
        if proc_pair is None:
            pn, pp = resolve_process_preset_for_model(cand_model, sys_dir=sys_dir)
            if pn and pp:
                proc_pair = (pn, pp)
        if fil_pair is None:
            fn, fp = resolve_filament_preset_for_model(cand_model, material="PLA", sys_dir=sys_dir)
            if fn and fp:
                fil_pair = (fn, fp)
        if mach_pair and proc_pair and fil_pair:
            break

    promoted_path = path
    promoted_full_cfg = False
    if is_3mf and mach_pair and proc_pair and fil_pair and (not has_machine or not has_bambu_hdr):
        try:
            # If the .3mf already has complete machine + filament profiles and only lacks the
            # BambuStudio:3mfVersion model XML header, preserve its embedded project_settings.config
            # verbatim instead of overwriting user/third-party presets with defaults.
            preserve_embedded_cfg = bool(has_machine and has_fil_profiles and cfg)
            full_cfg = None
            if not preserve_embedded_cfg:
                full_cfg, _ = _build_promoted_project_settings(
                    sys_dir, cfg, mach_pair[0], proc_pair[0], fil_pair[0], default_bed_type=default_bed_type,
                )
            new_model_xml = model_xml
            if new_model_xml and not has_bambu_hdr:
                m_start = new_model_xml.find("<model")
                m_end = new_model_xml.find(">", m_start) if m_start >= 0 else -1
                if m_end >= 0:
                    hdr = '\n  <metadata name="Application">BambuStudio-02.09.02.65</metadata>\n  <metadata name="BambuStudio:3mfVersion">1</metadata>'
                    new_model_xml = new_model_xml[:m_end + 1] + hdr + new_model_xml[m_end + 1:]
            tmp_promo = os.path.join(out_dir, "_cli_promoted_input.3mf")
            with zipfile.ZipFile(path, "r") as zin, zipfile.ZipFile(tmp_promo, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zout:
                wrote_cfg = False
                for info in zin.infolist():
                    if info.filename == "Metadata/project_settings.config" and full_cfg is not None:
                        zout.writestr(info.filename, json.dumps(full_cfg, indent=2).encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED, compresslevel=1)
                        wrote_cfg = True
                    elif info.filename == "3D/3dmodel.model" and new_model_xml:
                        zout.writestr(info.filename, new_model_xml.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED, compresslevel=1)
                    else:
                        if info.filename == "Metadata/project_settings.config":
                            wrote_cfg = True
                        zout.writestr(info.filename, zin.read(info.filename), compress_type=zipfile.ZIP_DEFLATED, compresslevel=1)
                if not wrote_cfg and full_cfg is not None:
                    zout.writestr("Metadata/project_settings.config", json.dumps(full_cfg, indent=2).encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED, compresslevel=1)
            promoted_path = tmp_promo
            promoted_full_cfg = bool(full_cfg is not None)
        except Exception:
            promoted_path = path

    if not settings_out and not has_machine and not promoted_full_cfg and mach_pair and proc_pair:
        flat_mach = os.path.join(out_dir, "_default_%s.json" % mach_pair[0])
        mach_p = _write_flattened_bambu_preset(sys_dir, "machine", mach_pair[0], flat_mach) or mach_pair[1]
        p_ov = {"enable_prime_tower": str(cfg.get("enable_prime_tower")) if cfg.get("enable_prime_tower") is not None else "1"}
        if cfg.get("curr_bed_type"):
            p_ov["curr_bed_type"] = cfg["curr_bed_type"]
        elif default_bed_type:
            p_ov["curr_bed_type"] = default_bed_type
        flat_proc = os.path.join(out_dir, "_default_process.json")
        proc_p = _write_flattened_bambu_preset(sys_dir, "process", proc_pair[0], flat_proc, extra_overrides=p_ov) or proc_pair[1]
        settings_out = [mach_p, proc_p]

    if not filaments_out and not has_fil_profiles and fil_pair:
        raw_cols = cfg.get("filament_colour") if isinstance(cfg.get("filament_colour"), list) else []
        raw_types = cfg.get("filament_type") if isinstance(cfg.get("filament_type"), list) else []
        n_slots = max(1, len(raw_cols), len(raw_types))
        if raw_cols:
            orig_colors = list(raw_cols)
        slot_paths = []
        for idx in range(n_slots):
            col = raw_cols[idx] if idx < len(raw_cols) and raw_cols[idx] else None
            ov = {}
            if col:
                ov["default_filament_colour"] = [col]
                ov["filament_colour"] = [col]
            if n_slots > 1:
                ov["name"] = "%s #%d" % (fil_pair[0], idx + 1)
            sp = os.path.join(out_dir, "_default_fil_%d.json" % idx)
            written = _write_flattened_bambu_preset(sys_dir, "filament", fil_pair[0], sp, extra_overrides=ov)
            slot_paths.append(written or fil_pair[1])
        filaments_out = slot_paths

    return promoted_path, (settings_out or None), (filaments_out or None), orig_colors


def _parse_cli_conflict(p_stdout, p_stderr, res=None):
    """Parse structured BambuStudio CLI gcode path conflict diagnostics (e.g. WipeTower collisions)."""
    blobs = [p_stderr or "", p_stdout or ""]
    if isinstance(res, dict) and res.get("error_string"):
        blobs.append(str(res["error_string"]))
    combined = "\n".join(blobs)
    m_wt = re.search(r"gcode path conflicts found between WipeTower and ([^\r\n]+)", combined, re.I)
    if m_wt:
        pname = m_wt.group(1).strip()
        return {
            "kind": "prime_tower_collision",
            "part_name": pname,
            "title": "%s · Collides with prime tower" % pname,
            "detail": "Collides with prime tower",
        }
    m_wt2 = re.search(r"gcode path conflicts found between ([^\r\n]+?) and WipeTower\b", combined, re.I)
    if m_wt2:
        pname = m_wt2.group(1).strip()
        return {
            "kind": "prime_tower_collision",
            "part_name": pname,
            "title": "%s · Collides with prime tower" % pname,
            "detail": "Collides with prime tower",
        }
    m_pair = re.search(r"gcode path conflicts found between ([^\r\n]+?) and ([^\r\n]+)", combined, re.I)
    if m_pair:
        pa, pb = m_pair.group(1).strip(), m_pair.group(2).strip()
        return {
            "kind": "part_collision",
            "part_name": pa,
            "other_name": pb,
            "title": "%s · Collides with %s" % (pa, pb),
            "detail": "G-code path conflicts with %s" % pb,
        }
    m_excl = re.search(r"got error when validate:\s*([^\r\n]+?)\s+is too close to exclusion area", combined, re.I)
    if m_excl:
        pname = m_excl.group(1).strip()
        return {
            "kind": "cutter_zone",
            "part_name": pname,
            "title": "%s · In exclusion zone" % pname,
            "detail": "Too close to bed exclusion area",
        }
    return None


def prepare_3mf_for_cli(path, plate, work_dir, expected_bed_type=None, load_settings=None, load_filaments=None,
                        printer_model=None, bed_mm=None, exclude_mm=None, prime_tower=None, slicer_engine=None):
    """Fail-closed gateway preparing an input .3mf/.stl for headless BambuStudio CLI slicing.

    1. Validates .3mf ZIP safety (zip-slip, symlinks, size bounds, 3D/3dmodel.model).
    2. Validates embedded `curr_bed_type` (and optional `expected_bed_type`) against canonical
       `bambu_core.bambu_profiles.BED_TYPES` so non-canonical UI labels fail closed (`exit_code=64`)
       instead of silently falling back to BambuStudio's 35 C Cool Plate.
    3. Sanitizes contiguous plate IDs and promotes minimal/generic .3mf files into full Bambu
       Studio projects inside `work_dir`.
    """
    path = os.path.abspath(os.path.expanduser(path))
    if not os.path.isfile(path):
        raise SlicerError("no such file: %s" % path, exit_code=64)

    valid_bed_types = set(_core_profiles.BED_TYPES) | CLI_EXTRA_BED_TYPES
    if expected_bed_type:
        _validate_bed_type_value(expected_bed_type, valid_bed_types, "expected_bed_type")

    effective_bed = expected_bed_type
    is_3mf = str(path).lower().endswith(".3mf")
    if is_3mf:
        try:
            _core_threemf.validate_3mf_zip(path)
        except (_core_threemf.Unsafe3MFError, zipfile.BadZipFile, OSError) as exc:
            raise SlicerError("invalid .3mf archive: %s" % exc, exit_code=64)

        try:
            with zipfile.ZipFile(path, "r") as zin:
                znames = set(zin.namelist())
                plate_bed = None
                if "Metadata/model_settings.config" in znames:
                    try:
                        ms_root = ET.fromstring(zin.read("Metadata/model_settings.config"))
                        for idx_p, pl_el in enumerate(ms_root.findall("plate"), 1):
                            pid_m = next((m for m in pl_el.findall("metadata") if m.get("key") == "plater_id"), None)
                            p_id = int(pid_m.get("value")) if (pid_m is not None and pid_m.get("value")) else idx_p
                            if p_id == int(plate or 1):
                                bt_m = next((m for m in pl_el.findall("metadata") if m.get("key") == "curr_bed_type"), None)
                                if bt_m is not None and (bt_m.get("value") or "").strip():
                                    plate_bed = bt_m.get("value").strip()
                                break
                    except (ET.ParseError, ValueError):
                        pass
                if plate_bed:
                    _validate_bed_type_value(plate_bed, valid_bed_types, "curr_bed_type")
                    if expected_bed_type and plate_bed != expected_bed_type:
                        raise SlicerError(
                            "embedded curr_bed_type %r does not match expected %r"
                            % (plate_bed, expected_bed_type),
                            exit_code=64,
                        )
                    effective_bed = plate_bed
                if "Metadata/project_settings.config" in znames:
                    raw_cfg = zin.read("Metadata/project_settings.config").decode("utf-8", errors="replace")
                    cfg = json.loads(raw_cfg)
                    if isinstance(cfg, dict):
                        embedded_bed = plate_bed or cfg.get("curr_bed_type")
                        if embedded_bed is not None and str(embedded_bed).strip() != "":
                            embedded_str = str(embedded_bed).strip()
                            _validate_bed_type_value(embedded_str, valid_bed_types, "curr_bed_type")
                            if expected_bed_type and embedded_str != expected_bed_type:
                                raise SlicerError(
                                    "embedded curr_bed_type %r does not match expected %r"
                                    % (embedded_str, expected_bed_type),
                                    exit_code=64,
                                )
                            effective_bed = embedded_str
        except SlicerError:
            raise
        except (ValueError, zipfile.BadZipFile, OSError) as exc:
            raise SlicerError("invalid Metadata/project_settings.config: %s" % exc, exit_code=64)

    cli_input_path, cli_plate, is_sanitized_copy = _sanitize_3mf_for_cli(path, plate, work_dir)
    cli_input_path, eff_settings, eff_filaments, orig_colors = _default_cli_presets_for_unconfigured_3mf(
        cli_input_path,
        work_dir,
        load_settings=load_settings,
        load_filaments=load_filaments,
        default_bed_type=effective_bed,
        printer_model=printer_model,
        slicer_engine=slicer_engine,
    )
    pre_retarget_path = cli_input_path
    cli_input_path, eff_settings = _apply_target_printer_for_cli(
        cli_input_path,
        cli_plate,
        work_dir,
        printer_model=printer_model,
        bed_mm=bed_mm,
        exclude_mm=exclude_mm,
        prime_tower=prime_tower,
        load_settings=eff_settings,
        effective_bed_type=effective_bed,
        slicer_engine=slicer_engine,
    )
    if cli_input_path != pre_retarget_path and not eff_filaments:
        eff_filaments = _retarget_filaments_for_cli(
            cli_input_path,
            work_dir,
            printer_model=printer_model,
            load_filaments=eff_filaments,
            source_path=pre_retarget_path,
            slicer_engine=slicer_engine,
        )
    return {
        "input_path": cli_input_path,
        "cli_plate": cli_plate,
        "is_sanitized_copy": bool(is_sanitized_copy),
        "load_settings": eff_settings,
        "load_filaments": eff_filaments,
        "orig_colors": orig_colors,
    }


def _validate_3mf_input(path):
    """Fail-closed .3mf ZIP safety check before reading any archive entries."""
    if not str(path).lower().endswith(".3mf"):
        return
    try:
        _core_threemf.validate_3mf_zip(path)
    except (_core_threemf.Unsafe3MFError, zipfile.BadZipFile, OSError) as exc:
        raise SlicerError("invalid .3mf archive: %s" % exc, exit_code=64)


def verify_sliced_bed_type(gcode_3mf_path, expected_bed_type, plate_num=1):
    """Fail closed (`exit_code=6`) if sliced G-code emitted a missing or different bed type than requested."""
    if not expected_bed_type:
        return None, None
    actual_bed, actual_temp = _core_threemf.read_gcode_bed_type(gcode_3mf_path, plate_num=plate_num)
    if not actual_bed:
        raise SlicerError(
            "Slicer output missing curr_bed_type metadata (requested %s)" % expected_bed_type,
            exit_code=6,
        )
    if actual_bed != expected_bed_type:
        temp_str = ("%dC" % actual_temp) if actual_temp is not None else "?C"
        raise SlicerError(
            "Slicer emitted %s (%s) instead of requested %s" % (actual_bed, temp_str, expected_bed_type),
            exit_code=6,
        )
    return actual_bed, actual_temp


def _format_cli_failure(res, p_stdout, p_stderr, res_err, p_rc):
    """Extract a concise, human-readable BambuStudio CLI failure reason (filtering macOS AppKit noise)."""
    conflict = _parse_cli_conflict(p_stdout, p_stderr, res=res)
    if conflict:
        if conflict["kind"] == "prime_tower_collision":
            return "Prime tower collides with %s" % conflict["part_name"]
        return conflict["title"]
    if res and res.get("error_string"):
        return str(res["error_string"]).strip()[:260]
    noise_tokens = (
        "ApplePersistenceIgnoreState",
        "savedState",
        "CoreText",
        "NSApplication",
        "Class ",
    )
    lines = []
    for blob in (p_stderr, p_stdout):
        for ln in (blob or "").splitlines():
            s = ln.strip()
            if not s or any(tok in s for tok in noise_tokens):
                continue
            lines.append(s)
    err_lines = [ln for ln in lines if "[error]" in ln.lower() or "error" in ln.lower() or "failed" in ln.lower()]
    if err_lines:
        msg = err_lines[-1]
    elif lines:
        msg = lines[-1]
    elif res_err:
        msg = res_err
    else:
        msg = ""
    sig_note = " (crashed/SIGSEGV)" if p_rc in (139, -11) else (f" (exit {p_rc})" if p_rc not in (0, None) else "")
    if msg:
        return (msg + sig_note)[:260]
    return ("exit %d%s" % (p_rc, sig_note)).strip()


def _restore_exported_filament_colours(out_abs, orig_colors):
    """Preserve input .3mf filament_colour palette when fallback system filaments were auto-injected."""
    if not orig_colors or not os.path.isfile(out_abs):
        return
    tmp_out = f"{out_abs}.col.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with zipfile.ZipFile(out_abs, "r") as zin:
            if "Metadata/project_settings.config" not in zin.namelist():
                return
            cfg = json.loads(zin.read("Metadata/project_settings.config").decode("utf-8", errors="replace"))
            cur_cols = cfg.get("filament_colour") if isinstance(cfg.get("filament_colour"), list) else []
            if len(cur_cols) >= len(orig_colors):
                return
            cfg["filament_colour"] = list(orig_colors)
            new_cfg = json.dumps(cfg, indent=2).encode("utf-8")
            with zipfile.ZipFile(tmp_out, "w", compression=zipfile.ZIP_DEFLATED) as zout:
                for info in zin.infolist():
                    if info.filename == "Metadata/project_settings.config":
                        zout.writestr(info.filename, new_cfg)
                    else:
                        zout.writestr(info, zin.read(info.filename))
        os.replace(tmp_out, out_abs)
    except Exception:
        try:
            if os.path.isfile(tmp_out):
                os.remove(tmp_out)
        except OSError:
            pass


def slice_file(path, plate=None, out_path=None, timelapse=False, min_save=True, skip_objects=None,
               load_filaments=None, load_settings=None, progress_cb=None, timeout=300, cancel_event=None,
               expected_bed_type=None, printer_model=None, bed_mm=None, exclude_mm=None, prime_tower=None,
               slicer_engine=None):
    """Slice one plate of `path` headlessly with BambuStudio, OrcaSlicer, or a custom fork CLI.

    Returns dict with output `file`, `plate`, `plate_name`, `layers`, `estimated_seconds`, `estimated_time`,
    `filaments`, `objects`, `warnings`, `slicer_engine`, and `temp_dir` (non-None only when caller did not provide `out_path`).
    """
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise SlicerError("no such file: %s" % path, exit_code=64)
    eng, cli_bin = _resolve_slice_engine(slicer_engine)
    if not os.path.isfile(cli_bin):
        raise SlicerError("%s CLI binary not found at %s" % (eng.get("name") or "Slicer", cli_bin), exit_code=3)

    if load_settings:
        for p in load_settings:
            if not p or not os.path.isfile(p):
                raise SlicerError("settings file not found: %r" % (p,), exit_code=64)
    if load_filaments:
        for p in load_filaments:
            if not p or not os.path.isfile(p):
                raise SlicerError("filament file not found: %r" % (p,), exit_code=64)

    _validate_3mf_input(path)
    names = plate_names(path)
    if len(names) > 1:
        if plate is None:
            raise SlicerError("the file has %d plates; say which (--plate N)" % len(names), exit_code=64)
        if plate not in names:
            raise SlicerError("the file has plates %s, not %d" % (sorted(names), plate), exit_code=64)
        target_plate = plate
    elif len(names) == 1:
        target_plate = sorted(names)[0]
    else:
        target_plate = plate or 1

    temp_dir = None
    if out_path:
        out_abs = os.path.abspath(os.path.expanduser(out_path))
        out_dir = os.path.dirname(out_abs) or "."
        os.makedirs(out_dir, exist_ok=True)
        out_name = os.path.basename(out_abs)
    else:
        temp_dir = tempfile.mkdtemp(prefix="bambuild-slice-")
        out_dir = temp_dir
        stem = re.sub(r"(\.gcode)?\.(3mf|stl)$", "", os.path.basename(path), flags=re.I)
        out_name = "%s.gcode.3mf" % stem
        out_abs = os.path.join(out_dir, out_name)

    try:
        with tempfile.TemporaryDirectory(prefix="bam-cli-work-") as work_dir:
            # Stage caller-supplied preset files into our private work_dir so temporary
            # presets cannot vanish mid-prep (fail closed if any requested preset cannot be copied).
            staged_settings = None
            if load_settings:
                staged_settings = []
                for idx, sp in enumerate(load_settings):
                    dst = os.path.join(work_dir, "_staged_setting_%d_%s" % (idx, os.path.basename(sp)))
                    try:
                        shutil.copy2(sp, dst)
                    except OSError as exc:
                        raise SlicerError("failed to stage settings file %r: %s" % (sp, exc), exit_code=64)
                    staged_settings.append(dst)
            staged_filaments = None
            if load_filaments:
                staged_filaments = []
                for idx, fp in enumerate(load_filaments):
                    dst = os.path.join(work_dir, "_staged_filament_%d_%s" % (idx, os.path.basename(fp)))
                    try:
                        shutil.copy2(fp, dst)
                    except OSError as exc:
                        raise SlicerError("failed to stage filament file %r: %s" % (fp, exc), exit_code=64)
                    staged_filaments.append(dst)
            prep = prepare_3mf_for_cli(
                path,
                target_plate,
                work_dir,
                expected_bed_type=expected_bed_type,
                load_settings=staged_settings,
                load_filaments=staged_filaments,
                printer_model=printer_model,
                bed_mm=bed_mm,
                exclude_mm=exclude_mm,
                prime_tower=prime_tower,
                slicer_engine=slicer_engine,
            )
            cli_input_path = prep["input_path"]
            cli_plate = prep["cli_plate"]
            eff_settings = prep["load_settings"]
            eff_filaments = prep["load_filaments"]
            orig_colors = prep["orig_colors"]
            if eng.get("family") == "orca":
                # Never mutate a caller's source .3mf in place when prepare_3mf_for_cli returned it directly.
                if (
                    str(cli_input_path).lower().endswith(".3mf")
                    and os.path.commonpath([os.path.abspath(work_dir), os.path.abspath(cli_input_path)])
                    != os.path.abspath(work_dir)
                ):
                    orca_staged = os.path.join(work_dir, "_orca_staged_input.3mf")
                    shutil.copy2(cli_input_path, orca_staged)
                    cli_input_path = orca_staged
                _sanitize_3mf_project_cfg_for_orca(cli_input_path)
                for sp in (eff_settings or ()):
                    try:
                        with open(sp, "r", encoding="utf-8") as sfh:
                            scfg = json.load(sfh)
                        sfixed = _sanitize_config_for_orca(scfg)
                        if sfixed is not scfg:
                            with open(sp, "w", encoding="utf-8") as sfh:
                                json.dump(sfixed, sfh, indent=2)
                    except Exception:
                        pass
            cmd = [cli_bin]
            # Preserve exact 3MF Model-view coordinates instead of letting BambuStudio CLI auto-repack parts
            if str(cli_input_path).lower().endswith(".3mf"):
                cmd += ["--arrange", "0"]
                # OrcaSlicer 2.4.x rejects Bambu Studio 2.5-2.9+ .3mf files (exit 232) without --allow-newer-file.
                if eng.get("family") == "orca":
                    cmd.append("--allow-newer-file")
            cmd += ["--slice", str(cli_plate), "--outputdir", work_dir, "--export-3mf", out_name]
            if min_save:
                cmd.append("--min-save")
            if timelapse:
                cmd.append("--enable-timelapse")
            if skip_objects:
                ids = ",".join(str(x).strip() for x in skip_objects if str(x).strip())
                if ids:
                    cmd += ["--skip-objects", ids]
            if eff_settings:
                s_paths = [os.path.abspath(x) for x in eff_settings if x]
                for p_chk in s_paths:
                    if not os.path.isfile(p_chk):
                        raise SlicerError("staged settings file missing: %r" % (p_chk,), exit_code=64)
                if s_paths:
                    cmd += ["--load-settings", ";".join(s_paths)]
            if eff_filaments:
                f_paths = [os.path.abspath(x) for x in eff_filaments if x]
                for p_chk in f_paths:
                    if not os.path.isfile(p_chk):
                        raise SlicerError("staged filament file missing: %r" % (p_chk,), exit_code=64)
                if f_paths:
                    cmd += ["--load-filaments", ";".join(f_paths)]
            cmd.append(cli_input_path)

            if cancel_event is not None and cancel_event.is_set():
                raise SliceCancelledError("Slice cancelled before start")
            # Prevent macOS AppKit from blocking headless slicer CLI inside glfwCreateWindow with an
            # invisible "Reopen windows?" crash-history NSAlert after any previously cancelled/killed slice.
            bundle_id = eng.get("bundle_id") or "com.bambulab.bambu-studio"
            disabled_bundles = getattr(slice_file, "_mac_persist_disabled_bundles", None)
            if disabled_bundles is None:
                disabled_bundles = set()
                slice_file._mac_persist_disabled_bundles = disabled_bundles
            if (
                sys.platform == "darwin"
                and slicer_engines.is_valid_bundle_id(bundle_id)
                and bundle_id not in disabled_bundles
            ):
                try:
                    subprocess.run(
                        ["defaults", "write", bundle_id, "ApplePersistenceIgnoreState", "-bool", "true"],
                        capture_output=True, timeout=3.0,
                    )
                    disabled_bundles.add(bundle_id)
                except Exception:
                    pass
            if progress_cb:
                progress_cb(10, "Preparing slicer")
            out_log = os.path.join(work_dir, "cli_stdout.log")
            err_log = os.path.join(work_dir, "cli_stderr.log")
            p_stdout, p_stderr, p_rc = "", "", -1
            with open(out_log, "wb") as f_out, open(err_log, "wb") as f_err:
                # Run slicer inside writable work_dir: OrcaSlicer writes relative log files (e.g. 00000.log)
                # to cwd, which aborts with SIGABRT/EIO when hosted under launchd (cwd="/").
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.DEVNULL, stdout=f_out, stderr=f_err, cwd=work_dir,
                    **platform_paths.popen_hidden_kwargs(),
                )
                deadline = time.monotonic() + float(timeout)
                while True:
                    rc = proc.poll()
                    if rc is not None:
                        p_rc = rc
                        break
                    if cancel_event is not None and cancel_event.is_set():
                        try:
                            proc.terminate()
                            proc.wait(timeout=2.0)
                        except Exception:
                            try:
                                proc.kill()
                                proc.wait(timeout=2.0)
                            except Exception:
                                pass
                        raise SliceCancelledError("Slice cancelled")
                    if time.monotonic() > deadline:
                        try:
                            proc.terminate()
                            proc.wait(timeout=2.0)
                        except Exception:
                            try:
                                proc.kill()
                                proc.wait(timeout=2.0)
                            except Exception:
                                pass
                        raise SlicerError("BambuStudio CLI slice timed out after %ds" % timeout, exit_code=6)
                    time.sleep(0.12)
            try:
                with open(out_log, "r", encoding="utf-8", errors="replace") as f:
                    p_stdout = f.read()
            except OSError:
                pass
            try:
                with open(err_log, "r", encoding="utf-8", errors="replace") as f:
                    p_stderr = f.read()
            except OSError:
                pass
            if cancel_event is not None and cancel_event.is_set():
                raise SliceCancelledError("Slice cancelled")
            if progress_cb:
                progress_cb(85, "Parsing slice output")

            res_path = os.path.join(work_dir, "result.json")
            res = {}
            res_err = None
            try:
                with open(res_path) as f:
                    res = json.load(f)
            except (OSError, ValueError) as e:
                res_err = str(e)

            work_out = os.path.join(work_dir, out_name)
            if p_rc != 0 or (res and res.get("return_code", 0) != 0) or not os.path.isfile(work_out):
                conflict = _parse_cli_conflict(p_stdout, p_stderr, res=res)
                err = _format_cli_failure(res, p_stdout, p_stderr, res_err, p_rc)
                raise SlicerError("CLI slice failed: %s" % err, exit_code=6, conflict=conflict)

            if orig_colors:
                _restore_exported_filament_colours(work_out, orig_colors)
            if cli_plate != target_plate:
                _remap_exported_plate_num(work_out, cli_plate, target_plate)
            if expected_bed_type:
                verify_sliced_bed_type(work_out, expected_bed_type, plate_num=target_plate)

            tmp_final = "%s.tmp.%d.%d" % (out_abs, os.getpid(), threading.get_ident())
            try:
                shutil.copy2(work_out, tmp_final)
                os.replace(tmp_final, out_abs)
            except Exception:
                try:
                    if os.path.isfile(tmp_final):
                        os.remove(tmp_final)
                except OSError:
                    pass
                raise
    except Exception:
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)
        raise

    sp = next((x for x in res.get("sliced_plates") or [] if x.get("id") in (cli_plate, target_plate)), None)
    if sp is None and res.get("sliced_plates"):
        sp = res["sliced_plates"][0]
    sp = sp or {}

    est_s = sp.get("total_predication")
    layers = sliced_plates(out_abs).get(target_plate)
    return {
        "file": out_abs,
        "source_file": path,
        "plate": target_plate,
        "plate_name": names.get(target_plate, ""),
        "layers": layers,
        "layer_height": res.get("layer_height"),
        "estimated_seconds": round(est_s, 1) if isinstance(est_s, (int, float)) else None,
        "estimated_time": _fmt_duration(est_s),
        "filaments": [
            {"id": fl.get("id"), "filament_id": fl.get("filament_id"),
             "used_g": round(fl["total_used_g"], 2) if isinstance(fl.get("total_used_g"), (int, float)) else None}
            for fl in sp.get("filaments") or []
        ],
        "objects": [
            {"id": o.get("id"), "name": o.get("name"), "bbox": o.get("bbox")}
            for o in sp.get("objects") or []
        ],
        "warnings": sp.get("warning_message") or "",
        "slicer_engine": eng.get("id") or slicer_engines.DEFAULT_ENGINE_ID,
        "slicer_name": eng.get("name") or "Bambu Studio",
        "slicer_version": eng.get("version"),
        "slicer_family": eng.get("family") or "bambu",
        "min_save": bool(min_save),
        "temp_dir": temp_dir,
    }


def arrange_file(path, out_path, timeout=120, slicer_engine=None):
    """Run slicer CLI `--arrange 1` as optional secondary consolidation engine."""
    path = os.path.abspath(path)
    out_abs = os.path.abspath(os.path.expanduser(out_path))
    if not os.path.isfile(path):
        raise SlicerError("no such file: %s" % path, exit_code=64)
    eng, cli_bin = _resolve_slice_engine(slicer_engine)
    if not cli_bin or not os.path.isfile(cli_bin):
        raise SlicerError("%s CLI binary not found at %s" % (eng.get("name") or "Slicer", cli_bin), exit_code=3)
    out_dir = os.path.dirname(out_abs) or "."
    os.makedirs(out_dir, exist_ok=True)
    cmd = [cli_bin, "--arrange", "1", "--outputdir", out_dir, "--export-3mf", os.path.basename(out_abs), path]
    try:
        p = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout,
            **platform_paths.popen_hidden_kwargs(),
        )
    except subprocess.TimeoutExpired:
        raise SlicerError("%s CLI arrange timed out after %ds" % (eng.get("name") or "Slicer", timeout), exit_code=6)
    if p.returncode != 0 or not os.path.isfile(out_abs):
        err = (p.stderr or p.stdout or "exit %d" % p.returncode).strip()[-300:]
        raise SlicerError("CLI arrange failed: %s" % err, exit_code=6)
    return {"ok": True, "file": out_abs}
