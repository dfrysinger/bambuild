"""Generalized external sensor extension system for BamBuild printers.

Provides a provider-agnostic, declarative extension architecture so external
telemetry sources (starting with Home Assistant `sensor.*` and `binary_sensor.*`
entities) can be attached to any printer dashboard with universal placements
(`ribbon`, `tile`, `both`) and optional native telemetry bindings
(`chamber_temp`, `plug_power_w`, ...).

Public-repo clean & secret-safe:
- Provider credentials (e.g. Home Assistant URL and Bearer token) are loaded from
  environment (`BAM_HA_URL` / `BAM_HA_TOKEN` / `BAM_HA_CREDS`) or private `0600`
  credential files (`~/.bambuild/ha-creds.json`, `~/.config/bambu-printer/ha-creds.json`),
  kept in memory only, and never persisted to `printers.json` or returned by any API.
- Reads are TTL-cached per entity with short timeouts so external hiccups never
  block or degrade live printer telemetry.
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
DEFAULT_HA_DOMAINS = ("sensor", "binary_sensor")
VALID_PLACEMENTS = ("ribbon", "tile", "both")
_VALID_PLACEMENT_SET = frozenset(VALID_PLACEMENTS)
_SAFE_ENTITY_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}\.[a-z0-9_]{1,96}$")
_SAFE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_CACHE_TTL_S = 10.0
_CACHE_ERR_TTL_S = 15.0

_cache_lock = threading.Lock()
_state_cache = {}  # (provider_key, entity_id) -> (mono_ts, parsed_dict)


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


def normalize_power_w(value, unit):
    """Convert a power reading to Watts (auto-converting kW -> W)."""
    if value is None:
        return None
    u = str(unit or "").strip().lower()
    if u in ("kw", "kilowatt", "kilowatts"):
        return round(float(value) * 1000.0, 1)
    return round(float(value), 1)


# Declarative native telemetry augmentation bindings.
# Adding a new native binding requires only one entry here and one consumer check in printers.py.
TELEMETRY_BINDINGS = {
    "chamber_temp": {
        "id": "chamber_temp",
        "label": "Chamber Temp",
        "description": "Supplies printer chamber temperature when no built-in sensor is present",
        "device_classes": ("temperature",),
        "unit": "°C",
        "normalize": normalize_temp_c,
    },
    "plug_power_w": {
        "id": "plug_power_w",
        "label": "Printer Power (W)",
        "description": "Supplies live mains power draw in watts",
        "device_classes": ("power",),
        "unit": "W",
        "normalize": normalize_power_w,
    },
}


def list_telemetry_bindings():
    """Return JSON-serializable telemetry binding metadata for dashboard UIs."""
    return [
        {
            "id": spec["id"],
            "label": spec["label"],
            "description": spec["description"],
            "device_classes": list(spec["device_classes"]),
            "unit": spec["unit"],
        }
        for spec in TELEMETRY_BINDINGS.values()
    ]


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


def _ha_get_json(base_url, token, path, timeout=2.5):
    url = base_url.rstrip("/") + path
    req = urllib.request.Request(
        url,
        headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read() or b"null")


def _format_binary_state(raw_state, device_class):
    s = str(raw_state or "").strip().lower()
    if s not in ("on", "off"):
        return (str(raw_state or "").strip().title() or "—"), False
    is_on = s == "on"
    dc = str(device_class or "").strip().lower()
    if dc in ("door", "window", "garage_door", "opening"):
        return ("Open" if is_on else "Closed"), is_on
    if dc in ("smoke", "gas", "moisture", "problem", "safety", "heat", "tamper", "vibration", "carbon_monoxide"):
        return ("Detected" if is_on else "Clear"), is_on
    if dc == "connectivity":
        return ("Online" if is_on else "Offline"), (not is_on)
    if dc == "lock":
        return ("Unlocked" if is_on else "Locked"), is_on
    if dc in ("occupancy", "motion", "presence"):
        return ("Active" if is_on else "Clear"), False
    return ("On" if is_on else "Off"), False


def _format_numeric_display(val, unit):
    u = str(unit or "").strip()
    if u in ("°C", "°F", "%"):
        return "%d%s" % (int(round(val)), u)
    if abs(val) >= 100 or float(val).is_integer():
        num_s = "%d" % int(round(val))
    else:
        num_s = "%.1f" % val
    return ("%s %s" % (num_s, u)).strip()


class HomeAssistantProvider:
    """Home Assistant REST API extension provider (`sensor.*` and `binary_sensor.*`)."""

    id = "ha"
    label = "Home Assistant"

    @staticmethod
    def resolve_config(creds_paths=None):
        return resolve_ha_config(creds_paths=creds_paths)

    @classmethod
    def read_entity(cls, entity_id, *, base_url=None, token=None, timeout=2.5, fetcher=None, now_mono=None):
        eid = str(entity_id or "").strip().lower()
        empty = {
            "entity_id": eid,
            "domain": eid.split(".", 1)[0] if "." in eid else "",
            "device_class": "",
            "available": False,
            "value": None,
            "raw_state": None,
            "unit": "",
            "name": "",
            "updated_at": None,
        }
        if not _SAFE_ENTITY_RE.fullmatch(eid):
            return empty

        if fetcher is None:
            if not base_url or not token:
                base_url, token = cls.resolve_config()
            if not base_url or not token:
                return empty

        ckey = (cls.id, str(base_url or "custom"), eid)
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
            dclass = str(attrs.get("device_class") or "").strip().lower()
            num = _coerce_numeric(raw_state)
            avail = raw_state is not None and str(raw_state).strip().lower() not in ("", "unknown", "unavailable")
            parsed = {
                "entity_id": eid,
                "domain": eid.split(".", 1)[0],
                "device_class": dclass,
                "available": avail,
                "value": num,
                "raw_state": str(raw_state).strip() if avail else None,
                "unit": unit,
                "name": fname,
                "updated_at": raw.get("last_updated") or raw.get("last_changed"),
            }
        except Exception:
            parsed = dict(empty)

        with _cache_lock:
            _state_cache[ckey] = (now_m, dict(parsed))
        return parsed

    @classmethod
    def list_entities(
        cls,
        query=None,
        domains=DEFAULT_HA_DOMAINS,
        limit=200,
        *,
        base_url=None,
        token=None,
        timeout=5.0,
        fetcher=None,
    ):
        meta = {
            "provider": {"id": cls.id, "label": cls.label},
            "bindings": list_telemetry_bindings(),
            "placements": list(VALID_PLACEMENTS),
        }
        if fetcher is None:
            if not base_url or not token:
                base_url, token = cls.resolve_config()
            if not base_url or not token:
                return {"ok": True, "configured": False, "entities": [], **meta}
        try:
            states = fetcher() if fetcher is not None else _ha_get_json(base_url, token, "/api/states", timeout=timeout)
        except Exception as e:
            return {
                "ok": False,
                "configured": True,
                "error": "Home Assistant unreachable (%s)" % type(e).__name__,
                "entities": [],
                **meta,
            }

        if not isinstance(states, list):
            return {
                "ok": False,
                "configured": True,
                "error": "unexpected HA /api/states payload",
                "entities": [],
                **meta,
            }

        q = str(query or "").strip().lower()
        dom_set = {str(d).strip().lower() for d in (domains or DEFAULT_HA_DOMAINS)}
        out = []
        for s in states:
            if not isinstance(s, dict):
                continue
            eid = str(s.get("entity_id") or "").strip().lower()
            if "." not in eid:
                continue
            dom = eid.split(".", 1)[0]
            if dom not in dom_set:
                continue
            attrs = s.get("attributes") if isinstance(s.get("attributes"), dict) else {}
            fname = str(attrs.get("friendly_name") or eid).strip()
            unit = str(attrs.get("unit_of_measurement") or "").strip()
            dclass = str(attrs.get("device_class") or "").strip().lower()
            raw_state = str(s.get("state") or "").strip()
            if q and q not in eid and q not in fname.lower() and q not in dclass and q not in dom:
                continue
            if dom == "binary_sensor" and raw_state.lower() in ("on", "off"):
                disp, _ = _format_binary_state(raw_state, dclass)
            else:
                num = _coerce_numeric(raw_state)
                if num is not None:
                    disp = _format_numeric_display(num, unit)
                elif raw_state.lower() in ("", "unknown", "unavailable"):
                    disp = "—"
                else:
                    disp = ("%s %s" % (raw_state, unit)).strip()
            out.append({
                "provider": cls.id,
                "domain": dom,
                "entity_id": eid,
                "name": fname,
                "state": raw_state,
                "display": disp,
                "unit": unit,
                "device_class": dclass,
            })

        # Prioritize common enclosure/printer sensor classes first when browsing unfiltered
        _prio_classes = {
            "temperature": 0,
            "humidity": 1,
            "power": 2,
            "volatile_organic_compounds": 3,
            "pm25": 3,
            "aqi": 3,
            "door": 4,
            "smoke": 4,
            "moisture": 4,
        }

        def _sort_key(item):
            dc = item.get("device_class") or ""
            prio = _prio_classes.get(dc, 9)
            return (prio, item.get("name", "").lower(), item.get("entity_id", ""))

        out.sort(key=_sort_key)
        return {"ok": True, "configured": True, "entities": out[:max(1, int(limit))], **meta}


# Extensible provider registry: future providers (e.g. MQTT, HTTP, Shelly) register here.
PROVIDERS = {
    HomeAssistantProvider.id: HomeAssistantProvider,
}


def fetch_ha_entity_state(entity_id, *, base_url=None, token=None, timeout=2.5, fetcher=None, now_mono=None):
    """Fetch and TTL-cache a single Home Assistant entity state (never raises on HA error)."""
    return HomeAssistantProvider.read_entity(
        entity_id, base_url=base_url, token=token, timeout=timeout, fetcher=fetcher, now_mono=now_mono,
    )


def list_ha_sensors(query=None, domains=DEFAULT_HA_DOMAINS, limit=200, *, base_url=None, token=None, timeout=5.0, fetcher=None):
    """List Home Assistant entities and extension schema metadata for the dashboard picker."""
    return HomeAssistantProvider.list_entities(
        query=query, domains=domains, limit=limit, base_url=base_url, token=token, timeout=timeout, fetcher=fetcher,
    )


def sanitize_sidecar_sensors(raw_list):
    """Validate and normalize a printer's external sensor extension bindings."""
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
            raise ValueError("invalid entity_id: %r" % (item.get("entity_id"),))
        provider = str(item.get("provider") or "ha").strip().lower()
        if provider not in PROVIDERS:
            raise ValueError("unsupported sensor provider: %r" % provider)
        placement = str(item.get("placement") or "tile").strip().lower()
        if placement not in _VALID_PLACEMENT_SET:
            raise ValueError(
                "invalid placement: %r (expected one of %s)" % (placement, ", ".join(VALID_PLACEMENTS))
            )
        raw_bind = item.get("bind")
        bind = str(raw_bind).strip().lower() if raw_bind not in (None, "", "none") else None
        if bind is not None and bind not in TELEMETRY_BINDINGS:
            raise ValueError(
                "invalid telemetry bind: %r (expected one of %s)"
                % (bind, ", ".join(sorted(TELEMETRY_BINDINGS.keys())))
            )
        raw_id = str(item.get("id") or "").strip().lower()
        if not raw_id:
            raw_id = re.sub(r"[^a-z0-9_-]+", "-", entity_id.split(".", 1)[-1]).strip("-")[:40]
        if not raw_id or not _SAFE_ID_RE.fullmatch(raw_id):
            raw_id = "sensor-%d" % (idx + 1)
        sid = raw_id
        suffix = 2
        while sid in seen_ids:
            sid = "%s-%d" % (raw_id[:40], suffix)
            suffix += 1
        seen_ids.add(sid)
        default_label = (
            TELEMETRY_BINDINGS[bind]["label"].replace(" Temp", "")
            if bind == "chamber_temp"
            else entity_id.split(".", 1)[-1].replace("_", " ").title()
        )
        label = str(item.get("label") or default_label).strip()[:40] or default_label
        unit = str(item.get("unit") or "").strip()[:12]
        entry = {
            "id": sid,
            "provider": provider,
            "entity_id": entity_id,
            "label": label,
            "placement": placement,
            "bind": bind,
        }
        if unit:
            entry["unit"] = unit
        out.append(entry)
    return out


def read_printer_sidecar_sensors(printer, *, fetcher=None, timeout=2.5):
    """Evaluate all configured extension sensors on a printer.

    Returns:
      {
        "bindings": { "<bind_id>": <normalized_value>, ... },
        "readings": [ {id, provider, provider_label, entity_id, label, placement, bind,
                       domain, device_class, value, unit, display, available, alert, updated_at}, ... ]
      }
    """
    raw_cfgs = (printer or {}).get("sidecar_sensors")
    if not isinstance(raw_cfgs, list) or not raw_cfgs:
        return {"bindings": {}, "readings": []}

    bindings = {}
    readings = []
    ha_cfg = None

    for cfg in raw_cfgs:
        if not isinstance(cfg, dict) or not cfg.get("entity_id"):
            continue
        prov_id = str(cfg.get("provider") or "ha").strip().lower()
        prov = PROVIDERS.get(prov_id)
        if prov is None:
            continue
        eid = str(cfg.get("entity_id") or "").strip().lower()
        placement = str(cfg.get("placement") or "tile").strip().lower()
        if placement not in _VALID_PLACEMENT_SET:
            placement = "tile"
        raw_bind = cfg.get("bind")
        bind = str(raw_bind).strip().lower() if raw_bind not in (None, "", "none") else None
        if bind not in TELEMETRY_BINDINGS:
            bind = None

        if fetcher is None and prov_id == "ha":
            if ha_cfg is None:
                ha_cfg = prov.resolve_config()
            base_url, token = ha_cfg
            if not base_url or not token:
                continue
            st = prov.read_entity(eid, base_url=base_url, token=token, timeout=timeout)
        else:
            st = prov.read_entity(eid, timeout=timeout, fetcher=fetcher)

        dom = st.get("domain") or (eid.split(".", 1)[0] if "." in eid else "")
        dclass = st.get("device_class") or ""
        unit = str(cfg.get("unit") or st.get("unit") or "").strip()
        val = st.get("value")
        disp_val = val
        disp_unit = unit
        alert = False

        if bind and val is not None:
            bspec = TELEMETRY_BINDINGS[bind]
            norm_val = bspec["normalize"](val, st.get("unit") or unit)
            if norm_val is not None:
                if bind not in bindings:
                    bindings[bind] = norm_val
                disp_val = norm_val
                disp_unit = bspec["unit"]

        if dom == "binary_sensor":
            if st.get("available"):
                display, alert = _format_binary_state(st.get("raw_state"), dclass)
            else:
                display = "—"
        elif disp_val is not None:
            display = _format_numeric_display(disp_val, disp_unit)
        elif st.get("raw_state"):
            raw_s = str(st["raw_state"]).strip()
            display = ("%s %s" % (raw_s.title() if raw_s.islower() else raw_s, disp_unit)).strip()
        else:
            display = "—"

        readings.append({
            "id": str(cfg.get("id") or eid),
            "provider": prov.id,
            "provider_label": prov.label,
            "entity_id": eid,
            "label": str(cfg.get("label") or st.get("name") or eid),
            "placement": placement,
            "bind": bind,
            "domain": dom,
            "device_class": dclass,
            "value": disp_val,
            "unit": disp_unit,
            "display": display,
            "available": bool(st.get("available")),
            "alert": alert,
            "updated_at": st.get("updated_at"),
        })

    return {
        "bindings": bindings,
        "readings": readings,
    }


def clear_cache():
    with _cache_lock:
        _state_cache.clear()
