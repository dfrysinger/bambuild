"""Read the printer's own cloud MQTT report (written by bambu_cloud.py watch).

Actions verify their outcome against this report in addition to what Studio draws on screen, and use it for
preconditions (e.g. refusing pause/speed during the start sequence at layer 0).
Never logs or returns secrets (cloud-status.json holds only printer telemetry).
"""
import json
import os
import sys
import time

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)
try:
    from cloud import status_store
except ImportError:
    _cloud_dir = os.path.join(_REPO, "cloud")
    if _cloud_dir not in sys.path:
        sys.path.append(_cloud_dir)
    import status_store  # noqa: E402

from bambu_core.printer_specs import BUSY_STATES

_DEFAULT_STATUS_FILE = status_store.status_file()
STATUS_FILE = _DEFAULT_STATUS_FILE
FRESH_S = status_store.DEFAULT_FRESH_S           # bambu_cloud.py asks for a full report every 300 s
IDLE_STATES = ("IDLE", "FINISH", "FAILED")

_num = status_store.num


def _status_path():
    return STATUS_FILE if STATUS_FILE != _DEFAULT_STATUS_FILE else status_store.status_file()


def _printers_config_path():
    env_home = os.environ.get("BAMBUILD_HOME")
    if env_home:
        return os.path.join(os.path.abspath(os.path.expanduser(env_home)), "printers.json")
    return os.path.expanduser("~/.bambuild/printers.json")


def _load_printer_entries():
    cfg_path = _printers_config_path()
    if not os.path.isfile(cfg_path):
        return []
    try:
        with open(cfg_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        entries = data.get("printers") if isinstance(data, dict) else data
        return [p for p in entries if isinstance(p, dict)] if isinstance(entries, list) else []
    except Exception:
        return []


def _resolve_device_serial(printer_name=None, printer_model=None, serial=None):
    """Resolve a target printer's serial from printers.json with strict same-model disambiguation.

    Precedence:
      1. Explicit `serial` if supplied.
      2. Exact normalized `name` or `id` match (must be unique).
      3. Canonical model equivalence ONLY when no exact name/id matched AND exactly one configured
         printer has that model (fail closed -> None when two same-model printers are ambiguous).
    Never logs or exposes device serials.
    """
    if serial:
        return str(serial).strip() or None
    if not printer_name and not printer_model:
        return None
    entries = _load_printer_entries()
    if not entries:
        return None

    req_n = str(printer_name or "").strip().lower()
    if req_n:
        exact = [
            p for p in entries
            if str(p.get("serial") or "").strip()
            and req_n in (
                str(p.get("name") or "").strip().lower(),
                str(p.get("id") or "").strip().lower(),
            )
        ]
        if len(exact) == 1:
            cand = exact[0]
            # Fail closed if caller supplied a conflicting recognized model alongside the exact name
            if printer_model:
                try:
                    from bambu_core import printer_specs as _ps_chk
                    req_m_chk = _ps_chk.canonical_bambu_model(printer_model)
                    cfg_m_chk = _ps_chk.canonical_bambu_model(cand.get("model"))
                    if req_m_chk and cfg_m_chk and req_m_chk != cfg_m_chk:
                        return None
                except Exception:
                    pass
            return str(cand.get("serial")).strip()
        if len(exact) > 1:
            return None

    # Canonical model fallback — allowed ONLY when exactly one configured printer has that model
    try:
        from bambu_core import printer_specs as _ps
    except Exception:
        _ps = None
    if _ps is None:
        return None

    req_m = _ps.normalize_printer_model(printer_model) if printer_model else None
    if not req_m and printer_name:
        # Only infer model from canonical model-like name (e.g. "Bambu Lab P3C" or "P3C")
        req_m = _ps.normalize_printer_model(printer_name)
    if not req_m:
        return None

    model_matches = [
        p for p in entries
        if str(p.get("serial") or "").strip()
        and _ps.normalize_printer_model(p.get("model")) == req_m
    ]
    if len(model_matches) != 1:
        return None
    # If the caller supplied a distinct custom name (not matching the unique entry's name/model),
    # verify printer_names_match so an unrelated custom name doesn't match a different printer.
    cand = model_matches[0]
    if printer_name:
        # If caller supplied a distinct custom name (not a canonical model label like "H2D"),
        # require it to match the unique entry so an unrelated custom name never cross-matches.
        if _ps.canonical_bambu_model(printer_name) is None and not _ps.printer_names_match(
            printer_name, cand.get("name"), expected_model=req_m
        ):
            return None
    return str(cand.get("serial")).strip()


def resolve_unique_printer_name_for_model(printer_model):
    """Resolve a model-only request to a unique configured printer's display name, or None if 0 or >1 match.

    Also fails closed (`None`) if the matched name normalizes to empty (e.g. '.') or collides with
    another configured printer's normalized label (so UI matching remains unambiguous).
    """
    if not printer_model:
        return None
    try:
        from bambu_core import printer_specs as _ps
    except Exception:
        return None
    req_m = _ps.canonical_bambu_model(printer_model)
    if not req_m:
        return None
    entries = _load_printer_entries()
    matches = [
        p for p in entries
        if _ps.canonical_bambu_model(p.get("model")) == req_m and str(p.get("name") or "").strip()
    ]
    if len(matches) != 1:
        return None
    cand_name = str(matches[0]["name"]).strip()
    cand_norm = _ps.norm_printer_label(cand_name)
    if not cand_norm:
        return None
    same_label_count = sum(
        1 for p in entries if _ps.norm_printer_label(p.get("name")) == cand_norm
    )
    if same_label_count != 1:
        return None
    return cand_name


def is_printer_explicitly_offline(printer_name=None, printer_model=None, serial=None, now=None):
    """True when cloud-status.json has a fresh explicit OFFLINE state for the target printer (even if connected=False)."""
    if not printer_name and not printer_model and not serial:
        return False
    dev_id = _resolve_device_serial(printer_name=printer_name, printer_model=printer_model, serial=serial)
    if not dev_id:
        return False
    t = now if now is not None else time.time()
    return status_store.is_device_explicitly_offline(dev_id, path=_status_path(), max_age_s=FRESH_S, now=t)


def matches_printer(printer_name=None, printer_model=None, serial=None):
    """True if cloud-status.json holds a fresh report matching `(printer_name, printer_model, serial)`.

    Returns True when no printer identity is given (legacy single-printer callers).
    Never logs or exposes device serials/dev_ids.
    """
    if not printer_name and not printer_model and not serial:
        return True
    dev_id = _resolve_device_serial(printer_name=printer_name, printer_model=printer_model, serial=serial)
    if not dev_id:
        return False
    return status_store.read_raw_status_for_device(dev_id, path=_status_path(), max_age_s=FRESH_S) is not None


def _normalize_report(c, now=None):
    """Normalize a raw status_store dict into the standard gui/cloud report dict."""
    if c is None:
        return None
    t = now if now is not None else time.time()
    p = c["print"]
    at = c.get("at") or 0
    lights = {x.get("node"): x.get("mode") for x in p.get("lights_report") or [] if isinstance(x, dict)}
    ams = p.get("ams") if isinstance(p.get("ams"), dict) else {}
    tn = _num(ams.get("tray_now"))
    trays = {}
    units = ams.get("ams") or []
    try:
        from bambu_core import printer_specs as _printers
    except ImportError:
        _printers = None
    has_regular_unit0 = _printers._ams_topology(units)[0] if _printers else False
    for u_idx, u in enumerate(units):
        if not isinstance(u, dict):
            continue
        uid = _num(u.get("id"))
        uid_int = uid if uid is not None else u_idx
        atype = _printers.parse_ams_type(u) if _printers else None
        for tr in u.get("tray") or []:
            if not isinstance(tr, dict):
                continue
            tid = _num(tr.get("id"))
            if tid is not None:
                entry = {
                    "exists": bool(tr.get("tray_type")),
                    "type": tr.get("tray_type") or "",
                    "colour": (tr.get("tray_color") or "")[:6].upper(),
                    "brand": tr.get("tray_sub_brands") or "",
                    "info_idx": tr.get("tray_info_idx") or "",
                }
                if u_idx == 0:
                    trays[tid] = entry
                if _printers is not None:
                    lbl = _printers.format_ams_slot(uid_int, tid, ams_type=atype, has_regular_unit0=has_regular_unit0)
                    trays[lbl] = entry
    exp = c.get("token_expires_at")
    return {
        "at": at,
        "age_s": round(t - at, 1),
        "token_days_left": round((exp - t) / 86400.0, 1) if isinstance(exp, (int, float)) else None,
        "state": p.get("gcode_state"),
        "subtask_name": p.get("subtask_name") or "",
        "layer_num": _num(p.get("layer_num")) or 0,
        "total_layers": _num(p.get("total_layer_num")) or 0,
        "nozzle": _num(p.get("nozzle_temper")),
        "nozzle_target": _num(p.get("nozzle_target_temper")),
        "bed": _num(p.get("bed_temper")),
        "bed_target": _num(p.get("bed_target_temper")),
        "chamber_light": lights.get("chamber_light") == "on" if "chamber_light" in lights else None,
        "speed_pct": _num(p.get("spd_mag")),
        "speed_level": _num(p.get("spd_lvl")),
        "tray_now": tn if tn is not None and tn not in (254, 255) else None,
        "ams_trays": trays,
    }


def read(now=None):
    """Normalized legacy top-level cloud report dict, or None when missing, disconnected or stale.

    Callers inside `gui/` MUST use `read_for_printer(...)` instead (enforced by AST architecture guard).
    """
    t = now if now is not None else time.time()
    c = status_store.read_raw_status(path=_status_path(), max_age_s=FRESH_S, now=t)
    return _normalize_report(c, now=t)


def read_for_printer(printer_name=None, printer_model=None, serial=None, now=None):
    """Normalized cloud report strictly for `(printer_name, printer_model, serial)`.

    Fail-closed: when any target printer identity is supplied, returns None if no unique matching
    serial exists or if cloud-status.json has no fresh report for that exact serial (never returns
    another printer's telemetry). Falls back to top-level `read()` only when no target identity is
    provided (identity-less legacy CLI callers).
    """
    if not printer_name and not printer_model and not serial:
        return read() if now is None else read(now=now)
    t = now if now is not None else time.time()
    dev_id = _resolve_device_serial(printer_name=printer_name, printer_model=printer_model, serial=serial)
    if not dev_id:
        return None
    c = status_store.read_raw_status_for_device(dev_id, path=_status_path(), max_age_s=FRESH_S, now=t)
    return _normalize_report(c, now=t)


def request_refresh():
    """Ask bambu_cloud.py watch to send a read-only pushall so changes that don't emit deltas (e.g. lamp) land fast."""
    status_store.request_pushall(_status_path())


def wait(pred, timeout, every=0.5):
    """Poll the legacy top-level cloud report until pred(c) is truthy or timeout expires."""
    return wait_for_printer(pred, timeout, every=every)


def wait_for_printer(pred, timeout, printer_name=None, printer_model=None, serial=None, every=0.5):
    """Poll the target printer's cloud report until pred(c) is truthy or timeout expires. Returns (ok, last_report)."""
    end = time.time() + timeout
    c = read_for_printer(printer_name=printer_name, printer_model=printer_model, serial=serial)
    if c is not None and pred(c):
        return True, c
    last_req = 0.0
    while time.time() < end:
        now = time.time()
        if now - last_req >= 4.0:
            request_refresh()
            last_req = now
        time.sleep(every)
        c = read_for_printer(printer_name=printer_name, printer_model=printer_model, serial=serial)
        if c is not None and pred(c):
            return True, c
    return False, c


def in_start_sequence(c):
    """True while a print is in its start sequence (layer 0), when printers ignore pause and speed."""
    return c is not None and c.get("state") in ("PREPARE", "RUNNING") and (c.get("layer_num") or 0) == 0
