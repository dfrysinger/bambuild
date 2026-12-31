"""Generalized Home Assistant sidecar sensor augmentation for BamBuild printers.

Allows wiring optional external Home Assistant entities (e.g. an aftermarket chamber
thermometer/hygrometer taped inside a P1S, VOC/air-quality sensor, or power meter)
onto any printer to augment its native telemetry stream.

Public-repo clean & secret-safe:
- Home Assistant URL and Bearer token are loaded from environment (`BAM_HA_URL` /
  `BAM_HA_TOKEN`) or private credential files (`~/.bambuild/ha-creds.json` or
  `~/.config/bambu-printer/ha-creds.json`), kept in memory only, and never persisted
  to `printers.json` or returned by any API.
- Reads are TTL-cached per entity with short timeouts so HA hiccups never block or
  degrade live printer telemetry.
"""
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_HA_URL = "http://127.0.0.1:8123"
DEFAULT_CREDS_PATHS = (
    os.path.expanduser("~/.bambuild/ha-creds.json"),
    os.path.expanduser("~/.config/bambu-printer/ha-creds.json"),
)
VALID_ROLES = frozenset({"chamber_temp", "chamber_humidity", "custom"})
_SAFE_ENTITY_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}\.[a-z0-9_]{1,96}$")
_SAFE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_CACHE_TTL_S = 10.0
_CACHE_ERR_TTL_S = 15.0

_cache_lock = threading.Lock()
_state_cache = {}  # (base_url, entity_id) -> (mono_ts, parsed_dict)


def resolve_ha_config(creds_paths=None):
    """Return `(base_url, token)` from env or local private creds file, or `(None, None)`."""
    env_tok = str(os.environ.get("BAM_HA_TOKEN") or "").strip()
    env_url = str(os.environ.get("BAM_HA_URL") or "").strip().rstrip("/")
    if env_tok:
        return (env_url or DEFAULT_HA_URL), env_tok

    paths = list(creds_paths) if creds_paths is not None else []
    env_creds = str(os.environ.get("BAM_HA_CREDS") or "").strip()
    if env_creds:
        paths.insert(0, os.path.expanduser(env_creds))
    if not paths:
        paths = list(DEFAULT_CREDS_PATHS)

    for p in paths:
        if not p or not os.path.isfile(p):
            continue
        try:
            with open(p, encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                continue
            tok = str(data.get("token") or data.get("ha_token") or "").strip()
            if tok:
                url = env_url or str(data.get("url") or data.get("ha_url") or DEFAULT_HA_URL).strip().rstrip("/")
                return (url or DEFAULT_HA_URL), tok
        except (OSError, ValueError):
            continue
    return None, None


def sanitize_sidecar_sensors(raw_list):
    """Validate and normalize a printer's `sidecar_sensors` config list."""
    if not raw_list:
        return []
    if not isinstance(raw_list, list):
        raise ValueError("sidecar_sensors must be a list")
    out = []
    seen_ids = set()
    for idx, item in enumerate(raw_list):
        if not isinstance(item, dict):
            raise ValueError("each sidecar sensor must be an object")
        entity_id = str(item.get("entity_id") or "").strip().lower()
        if not _SAFE_ENTITY_RE.fullmatch(entity_id):
            raise ValueError("invalid Home Assistant entity_id: %r" % (item.get("entity_id"),))
        role = str(item.get("role") or "custom").strip().lower()
        if role not in VALID_ROLES:
            raise ValueError("invalid sidecar sensor role: %r (expected chamber_temp, chamber_humidity, or custom)" % role)
        source = str(item.get("source") or "ha").strip().lower()
        if source != "ha":
            raise ValueError("unsupported sidecar sensor source: %r" % source)
        raw_id = str(item.get("id") or "").strip().lower()
        if not raw_id:
            raw_id = role if role != "custom" else re.sub(r"[^a-z0-9_-]+", "-", entity_id.split(".", 1)[-1]).strip("-")
        if not raw_id or not _SAFE_ID_RE.fullmatch(raw_id):
            raw_id = "sensor-%d" % (idx + 1)
        sid = raw_id
        suffix = 2
        while sid in seen_ids:
            sid = "%s-%d" % (raw_id[:40], suffix)
            suffix += 1
        seen_ids.add(sid)
        default_label = {
            "chamber_temp": "Chamber",
            "chamber_humidity": "Chamber RH",
        }.get(role) or entity_id.split(".", 1)[-1].replace("_", " ").title()
        label = str(item.get("label") or default_label).strip()[:40] or default_label
        unit = str(item.get("unit") or "").strip()[:12]
        entry = {
            "id": sid,
            "role": role,
            "label": label,
            "source": "ha",
            "entity_id": entity_id,
        }
        if unit:
            entry["unit"] = unit
        out.append(entry)
    return out


def _coerce_numeric(raw_state):
    if raw_state is None or isinstance(raw_state, bool):
        return None
    s = str(raw_state).strip()
    if not s or s.lower() in ("unknown", "unavailable", "none", "null"):
        return None
    try:
        v = float(s)
        return v if math.isfinite(v) else None
    except ValueError:
        return None


def normalize_temp_c(value, unit):
    """Convert a temperature reading to Celsius (auto-converting °F -> °C)."""
    if value is None:
        return None
    u = str(unit or "").strip().upper()
    if u in ("°F", "F", "FAHRENHEIT", "DEG F"):
        return round((float(value) - 32.0) * 5.0 / 9.0, 2)
    return round(float(value), 2)


def _ha_get_json(base_url, token, path, timeout=2.5):
    url = base_url.rstrip("/") + path
    req = urllib.request.Request(
        url,
        headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read() or b"null")


def fetch_ha_entity_state(entity_id, *, base_url=None, token=None, timeout=2.5, fetcher=None, now_mono=None):
    """Fetch and TTL-cache a single Home Assistant entity state (never raises on HA error)."""
    eid = str(entity_id or "").strip().lower()
    if not _SAFE_ENTITY_RE.fullmatch(eid):
        return {"entity_id": eid, "available": False, "value": None, "raw_state": None, "unit": "", "name": ""}

    if fetcher is None:
        if not base_url or not token:
            base_url, token = resolve_ha_config()
        if not base_url or not token:
            return {"entity_id": eid, "available": False, "value": None, "raw_state": None, "unit": "", "name": ""}

    ckey = (str(base_url or "custom"), eid)
    now_m = time.monotonic() if now_mono is None else float(now_mono)
    with _cache_lock:
        hit = _state_cache.get(ckey)
        if hit is not None:
            ts, cached = hit
            ttl = _CACHE_TTL_S if cached.get("available") else _CACHE_ERR_TTL_S
            if (now_m - ts) < ttl:
                return dict(cached)

    try:
        raw = fetcher(eid) if fetcher is not None else _ha_get_json(
            base_url, token, "/api/states/" + urllib.parse.quote(eid, safe=""), timeout=timeout,
        )
        if not isinstance(raw, dict):
            raise ValueError("unexpected HA response")
        raw_state = raw.get("state")
        attrs = raw.get("attributes") if isinstance(raw.get("attributes"), dict) else {}
        unit = str(attrs.get("unit_of_measurement") or "").strip()
        fname = str(attrs.get("friendly_name") or "").strip()
        num = _coerce_numeric(raw_state)
        avail = raw_state is not None and str(raw_state).strip().lower() not in ("", "unknown", "unavailable")
        parsed = {
            "entity_id": eid,
            "available": avail,
            "value": num,
            "raw_state": str(raw_state).strip() if avail else None,
            "unit": unit,
            "name": fname,
            "updated_at": raw.get("last_updated") or raw.get("last_changed"),
        }
    except Exception:
        parsed = {
            "entity_id": eid,
            "available": False,
            "value": None,
            "raw_state": None,
            "unit": "",
            "name": "",
            "updated_at": None,
        }

    with _cache_lock:
        _state_cache[ckey] = (now_m, dict(parsed))
    return parsed


def list_ha_sensors(query=None, domains=("sensor",), limit=120, *, base_url=None, token=None, timeout=5.0, fetcher=None):
    """List Home Assistant sensor entities for the dashboard picker (never leaks token)."""
    if fetcher is None:
        if not base_url or not token:
            base_url, token = resolve_ha_config()
        if not base_url or not token:
            return {"ok": True, "configured": False, "entities": []}
    try:
        states = fetcher() if fetcher is not None else _ha_get_json(base_url, token, "/api/states", timeout=timeout)
    except Exception as e:
        return {"ok": False, "configured": True, "error": "Home Assistant unreachable (%s)" % type(e).__name__, "entities": []}

    if not isinstance(states, list):
        return {"ok": False, "configured": True, "error": "unexpected HA /api/states payload", "entities": []}

    q = str(query or "").strip().lower()
    dom_set = {str(d).strip().lower() for d in (domains or ("sensor",))}
    out = []
    for s in states:
        if not isinstance(s, dict):
            continue
        eid = str(s.get("entity_id") or "").strip().lower()
        if "." not in eid or eid.split(".", 1)[0] not in dom_set:
            continue
        attrs = s.get("attributes") if isinstance(s.get("attributes"), dict) else {}
        fname = str(attrs.get("friendly_name") or eid).strip()
        unit = str(attrs.get("unit_of_measurement") or "").strip()
        dclass = str(attrs.get("device_class") or "").strip()
        raw_state = str(s.get("state") or "").strip()
        if q and q not in eid and q not in fname.lower() and q not in dclass.lower():
            continue
        out.append({
            "entity_id": eid,
            "name": fname,
            "state": raw_state,
            "unit": unit,
            "device_class": dclass,
        })

    # Prioritize temperature/humidity sensors first when no query is entered
    def _sort_key(item):
        dc = item.get("device_class") or ""
        prio = 0 if dc in ("temperature", "humidity") else 1
        return (prio, item.get("name", "").lower(), item.get("entity_id", ""))

    out.sort(key=_sort_key)
    return {"ok": True, "configured": True, "entities": out[:max(1, int(limit))]}


def read_printer_sidecar_sensors(printer, *, fetcher=None, timeout=2.5):
    """Evaluate all configured `sidecar_sensors` on a printer and return augmentation dict.

    Returns:
      {
        "chamber_temp_c": float | None,
        "chamber_humidity_pct": float | None,
        "readings": [ {id, role, label, entity_id, value, unit, display, available, updated_at}, ... ]
      }
    """
    raw_cfgs = (printer or {}).get("sidecar_sensors")
    if not isinstance(raw_cfgs, list) or not raw_cfgs:
        return {"chamber_temp_c": None, "chamber_humidity_pct": None, "readings": []}

    base_url, token = (None, None)
    if fetcher is None:
        base_url, token = resolve_ha_config()
        if not base_url or not token:
            return {"chamber_temp_c": None, "chamber_humidity_pct": None, "readings": []}

    chamber_temp_c = None
    chamber_humidity_pct = None
    readings = []
    for cfg in raw_cfgs:
        if not isinstance(cfg, dict) or not cfg.get("entity_id"):
            continue
        role = str(cfg.get("role") or "custom").strip().lower()
        eid = str(cfg.get("entity_id") or "").strip().lower()
        st = fetch_ha_entity_state(eid, base_url=base_url, token=token, timeout=timeout, fetcher=fetcher)
        unit = str(cfg.get("unit") or st.get("unit") or "").strip()
        val = st.get("value")
        disp_val = val
        disp_unit = unit
        if role == "chamber_temp" and val is not None:
            c_val = normalize_temp_c(val, st.get("unit") or unit)
            if c_val is not None:
                if chamber_temp_c is None:
                    chamber_temp_c = c_val
                disp_val = c_val
                disp_unit = "°C"
        elif role == "chamber_humidity" and val is not None:
            h_val = round(float(val), 1)
            if chamber_humidity_pct is None:
                chamber_humidity_pct = h_val
            disp_val = h_val
            disp_unit = disp_unit or "%"

        if disp_val is not None:
            if disp_unit in ("°C", "°F", "%"):
                display = "%s%s" % (int(round(disp_val)), disp_unit)
            else:
                num_s = ("%d" % int(disp_val)) if float(disp_val).is_integer() else ("%.1f" % disp_val)
                display = ("%s %s" % (num_s, disp_unit)).strip()
        elif st.get("raw_state"):
            display = ("%s %s" % (st["raw_state"], disp_unit)).strip()
        else:
            display = "—"

        readings.append({
            "id": str(cfg.get("id") or role),
            "role": role,
            "label": str(cfg.get("label") or st.get("name") or eid),
            "source": str(cfg.get("source") or "ha"),
            "entity_id": eid,
            "value": disp_val,
            "unit": disp_unit,
            "display": display,
            "available": bool(st.get("available")),
            "updated_at": st.get("updated_at"),
        })

    return {
        "chamber_temp_c": chamber_temp_c,
        "chamber_humidity_pct": chamber_humidity_pct,
        "readings": readings,
    }


def clear_cache():
    with _cache_lock:
        _state_cache.clear()
