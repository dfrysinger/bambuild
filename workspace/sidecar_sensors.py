"""Generalized external sensor extension system for BamBuild printers.

Config-driven & hot-reloaded (no management UI needed):
- Humans or agents edit `~/.bambuild/sensors.json` (or `$BAM_SENSORS_CONFIG`)
  to attach external telemetry sources (starting with Home Assistant `sensor.*`
  and `binary_sensor.*` entities) to any printer ID or `"*"` (all printers).
- Changes are hot-reloaded automatically on file mtime change — no restart needed.
- Supports universal dashboard placements (`ribbon`, `tile`, `both`) and
  declarative native telemetry bindings (`chamber_temp`, `plug_power_w`).

Non-blocking & secret-safe:
- Provider credentials (Home Assistant URL & Bearer token) live strictly in
  environment (`BAM_HA_URL` / `BAM_HA_TOKEN` / `BAM_HA_CREDS`) or private `0600`
  files (`~/.bambuild/ha-creds.json`, `~/.config/bambu-printer/ha-creds.json`) —
  never in `sensors.json`, `printers.json`, or any API response. Target URLs
  stay bound to those trusted credential sources so `sensors.json` can never
  redirect a Bearer token.
- Authenticated HA HTTP requests refuse redirects so Bearer tokens can never be
  forwarded across origins, and only `http`/`https` schemes are permitted.
- Live printer status reads (`blocking=False`, the default for live HA reads)
  serve immediately from cache (stale-while-revalidate) and refresh expired
  entities in a bounded, deduplicated background worker pool with a per-provider
  circuit breaker so HA outages never block or degrade printer telemetry.
"""
import concurrent.futures
import copy
import http.client
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from bambu_core import platform_paths

DEFAULT_HA_URL = "http://127.0.0.1:8123"
_DEFAULT_SENSORS_CONFIG = os.path.join(platform_paths.bambuild_state_dir(), "sensors.json")
DEFAULT_SENSORS_CONFIG = _DEFAULT_SENSORS_CONFIG
_DEFAULT_CREDS_PATHS = (
    os.path.join(platform_paths.bambuild_state_dir(), "ha-creds.json"),
    os.path.expanduser("~/.config/bambu-printer/ha-creds.json"),
)
DEFAULT_CREDS_PATHS = _DEFAULT_CREDS_PATHS
DEFAULT_HA_DOMAINS = ("sensor", "binary_sensor")
ALLOWED_HA_DOMAINS = frozenset(DEFAULT_HA_DOMAINS)
VALID_PLACEMENTS = ("ribbon", "tile", "both")
_VALID_PLACEMENT_SET = frozenset(VALID_PLACEMENTS)
_SAFE_ENTITY_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}\.[a-z0-9_]{1,96}$")
_SAFE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_CACHE_TTL_S = 10.0
_STALE_GRACE_S = 120.0
_CACHE_ERR_TTL_S = 15.0
_MAX_CACHE_ENTRIES = 512
_MAX_INFLIGHT_ENTITIES = 64
_MAX_ENTITY_BYTES = 256 * 1024
_MAX_STATES_BYTES = 8 * 1024 * 1024

_cache_lock = threading.Lock()
_state_cache = {}           # (provider_id, base_url, entity_id) -> (done_mono_ts, parsed_dict)
_cfg_cache = {}             # path -> ((mtime_ns, size, ino, ctime_ns), parsed_dict)
_provider_err_until = {}    # (provider_id, base_url) -> mono_deadline
_inflight_entities = set()  # (provider_id, base_url, entity_id)
_half_open_probes = set()   # (provider_id, base_url) currently executing a single half-open probe
_refresh_executor = concurrent.futures.ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="ha-sidecar",
)


def _touch_cache_locked(cache_dict, key):
    if key in cache_dict:
        cache_dict[key] = cache_dict.pop(key)


def _prune_cache_locked(cache_dict, max_entries=_MAX_CACHE_ENTRIES):
    while len(cache_dict) > max_entries:
        cache_dict.pop(next(iter(cache_dict)), None)


def _prune_state_cache_locked(now_m):
    if len(_state_cache) <= _MAX_CACHE_ENTRIES:
        return
    expired = [k for k, (ts, _) in _state_cache.items() if (now_m - ts) >= _STALE_GRACE_S]
    for k in expired:
        _state_cache.pop(k, None)
    _prune_cache_locked(_state_cache)


def _prune_err_cache_locked(now_m):
    if len(_provider_err_until) <= _MAX_CACHE_ENTRIES:
        return
    expired = [k for k, dl in _provider_err_until.items() if dl <= now_m and k not in _half_open_probes]
    for k in expired:
        _provider_err_until.pop(k, None)
    _prune_cache_locked(_provider_err_until)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so Authorization Bearer headers are never forwarded across origins."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass
        raise urllib.error.URLError(
            "HTTP %s redirect disabled for authenticated Home Assistant requests" % code
        )


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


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
    """Convert a temperature reading to Celsius (auto-converting °F / ℉ -> °C)."""
    if value is None:
        return None
    u = str(unit or "").strip().upper()
    if u in ("°F", "\u2109", "F", "FAHRENHEIT", "DEG F"):
        res = round((float(value) - 32.0) * 5.0 / 9.0, 2)
    else:
        res = round(float(value), 2)
    return 0.0 if res == 0.0 else res


def normalize_power_w(value, unit):
    """Convert a power reading to Watts (auto-converting kW -> W)."""
    if value is None:
        return None
    u = str(unit or "").strip().lower()
    if u in ("kw", "kilowatt", "kilowatts"):
        res = round(float(value) * 1000.0, 1)
    else:
        res = round(float(value), 1)
    return 0.0 if res == 0.0 else res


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
    """Return JSON-serializable telemetry binding metadata."""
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


def resolve_sensors_config_path(config_path=None):
    if config_path:
        return os.path.expanduser(str(config_path))
    env_p = str(os.environ.get("BAM_SENSORS_CONFIG") or "").strip()
    if env_p:
        return os.path.expanduser(env_p)
    if DEFAULT_SENSORS_CONFIG != _DEFAULT_SENSORS_CONFIG:
        return os.path.expanduser(DEFAULT_SENSORS_CONFIG)
    return os.path.join(platform_paths.bambuild_state_dir(), "sensors.json")


def load_sensors_config(config_path=None):
    """Hot-reload `~/.bambuild/sensors.json` when its stat signature changes.

    Never raises on missing or malformed config so edits never break printer telemetry.
    Never caches `{}` on transient `OSError` or torn JSON reads.
    """
    path = resolve_sensors_config_path(config_path)
    try:
        st = os.stat(path)
    except OSError:
        with _cache_lock:
            _cfg_cache.pop(path, None)
        return {}

    sig = (st.st_mtime_ns, st.st_size, st.st_ino, st.st_ctime_ns)
    with _cache_lock:
        hit = _cfg_cache.get(path)
        if hit is not None and hit[0] == sig:
            _touch_cache_locked(_cfg_cache, path)
            return copy.deepcopy(hit[1])

    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        with _cache_lock:
            _cfg_cache.pop(path, None)
        return {}

    if not isinstance(data, dict):
        with _cache_lock:
            _cfg_cache.pop(path, None)
        return {}

    with _cache_lock:
        _cfg_cache.pop(path, None)
        _cfg_cache[path] = (sig, data)
        _prune_cache_locked(_cfg_cache)
    return copy.deepcopy(data)


def resolve_ha_config(creds_paths=None):
    """Return `(base_url, token)` from env or local private creds file, or `(None, None)`.

    Target URLs stay strictly bound to trusted credential sources (`BAM_HA_URL` / `BAM_HA_TOKEN`
    or `0600` `ha-creds.json`), falling back only to `DEFAULT_HA_URL`. Lower-privilege config
    files such as `sensors.json` are never allowed to redirect an authenticated Bearer token.
    """
    env_tok = str(os.environ.get("BAM_HA_TOKEN") or "").strip()
    env_url = str(os.environ.get("BAM_HA_URL") or "").strip().rstrip("/")
    if env_tok:
        return (env_url or DEFAULT_HA_URL), env_tok

    paths = list(creds_paths) if creds_paths is not None else []
    env_creds = str(os.environ.get("BAM_HA_CREDS") or "").strip()
    if env_creds:
        paths.insert(0, os.path.expanduser(env_creds))
    if not paths:
        if tuple(DEFAULT_CREDS_PATHS) != _DEFAULT_CREDS_PATHS:
            paths = list(DEFAULT_CREDS_PATHS)
        else:
            paths = [
                os.path.join(platform_paths.bambuild_state_dir(), "ha-creds.json"),
                os.path.join(platform_paths.bambuild_config_dir(), "ha-creds.json"),
                os.path.expanduser("~/.config/bambu-printer/ha-creds.json"),
            ]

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
                file_url = str(data.get("url") or data.get("ha_url") or "").strip().rstrip("/")
                url = env_url or file_url or DEFAULT_HA_URL
                return url, tok
        except (OSError, ValueError):
            continue
    return None, None


def _ha_get_json(base_url, token, path, timeout=2.5, max_bytes=_MAX_ENTITY_BYTES):
    parsed = urllib.parse.urlparse(str(base_url or "").strip())
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError("invalid Home Assistant URL scheme or host")
    url = base_url.rstrip("/") + path
    req = urllib.request.Request(
        url,
        headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
        method="GET",
    )
    cap = max(1, int(max_bytes))
    with _NO_REDIRECT_OPENER.open(req, timeout=timeout) as resp:
        status = getattr(resp, "status", 200)
        if status != 200:
            raise ValueError("unexpected HTTP status %s" % status)
        body = resp.read(cap + 1)
        if len(body) > cap:
            raise ValueError("Home Assistant response exceeded %d bytes" % cap)
        return json.loads(body or b"null")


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
    if u in ("°C", "°F", "\u2103", "\u2109", "%"):
        iv = int(round(val))
        return "%d%s" % (0 if iv == 0 else iv, u)
    if abs(val) >= 100 or float(val).is_integer():
        iv = int(round(val))
        num_s = "%d" % (0 if iv == 0 else iv)
    else:
        rv = round(float(val), 1)
        if rv == 0.0:
            rv = 0.0
        num_s = "%.1f" % rv
    return ("%s %s" % (num_s, u)).strip()


def _empty_entity_state(eid):
    return {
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


def _parse_ha_state(eid, raw):
    if not isinstance(raw, dict):
        raise ValueError("unexpected HA response")
    raw_state = raw.get("state")
    attrs = raw.get("attributes") if isinstance(raw.get("attributes"), dict) else {}
    unit = str(attrs.get("unit_of_measurement") or "").strip()
    fname = str(attrs.get("friendly_name") or "").strip()
    dclass = str(attrs.get("device_class") or "").strip().lower()
    num = _coerce_numeric(raw_state)
    avail = raw_state is not None and str(raw_state).strip().lower() not in ("", "unknown", "unavailable")
    return {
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


class SensorProvider:
    """Minimal base interface for external sensor providers."""

    id = ""
    label = ""

    @classmethod
    def read_entity(cls, entity_id, *, timeout=2.5, fetcher=None, now_mono=None, blocking=True):
        raise NotImplementedError

    @classmethod
    def read_entities_batch(cls, entity_ids, *, timeout=2.5, fetcher=None, now_mono=None, blocking=False):
        """Read a batch of entities, honoring `blocking` consistently across providers."""
        return {
            eid: cls.read_entity(eid, timeout=timeout, fetcher=fetcher, now_mono=now_mono, blocking=blocking)
            for eid in entity_ids
        }


class HomeAssistantProvider(SensorProvider):
    """Home Assistant REST API extension provider (`sensor.*` and `binary_sensor.*`)."""

    id = "ha"
    label = "Home Assistant"

    @staticmethod
    def resolve_config(creds_paths=None):
        return resolve_ha_config(creds_paths=creds_paths)

    @staticmethod
    def _cache_lookup_locked(ckey, now_m):
        """Return `(cached_or_stale_dict_or_None, is_fresh)` while `_cache_lock` is held."""
        hit = _state_cache.get(ckey)
        if hit is None:
            return None, False
        ts, cached = hit
        ttl = _CACHE_TTL_S if cached.get("available") else _CACHE_ERR_TTL_S
        age = now_m - ts
        if age < ttl:
            _touch_cache_locked(_state_cache, ckey)
            return dict(cached), True
        if cached.get("available") and age < _STALE_GRACE_S:
            _touch_cache_locked(_state_cache, ckey)
            return dict(cached), False
        return None, False

    @classmethod
    def _refresh_entity_sync(
        cls,
        eid,
        base_url,
        token,
        timeout=2.5,
        fetcher=None,
        now_mono=None,
        _owns_half_open_probe=False,
    ):
        pkey = (cls.id, str(base_url or "custom"))
        ckey = (cls.id, str(base_url or "custom"), eid)
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        acquired_probe = False
        with _cache_lock:
            err_until = _provider_err_until.get(pkey)
            if fetcher is None and err_until is not None:
                if now_m < err_until or (not _owns_half_open_probe and pkey in _half_open_probes):
                    prev = _state_cache.get(ckey)
                    if prev is not None and prev[1].get("available") and (now_m - prev[0]) < _STALE_GRACE_S:
                        return dict(prev[1]), True
                    return _empty_entity_state(eid), True
                if not _owns_half_open_probe:
                    _half_open_probes.add(pkey)
                    acquired_probe = True

        transport_failed = False
        succeeded = False
        try:
            try:
                raw = fetcher(eid) if fetcher is not None else _ha_get_json(
                    base_url, token, "/api/states/" + urllib.parse.quote(eid, safe=""), timeout=timeout,
                )
                parsed = _parse_ha_state(eid, raw)
                succeeded = True
            except urllib.error.HTTPError as exc:
                code = getattr(exc, "code", 0)
                try:
                    exc.close()
                except Exception:
                    pass
                parsed = _empty_entity_state(eid)
                # Only auth (401/403), rate-limit (429), and server (5xx) errors indicate a provider-wide outage;
                # per-entity 4xx responses (e.g. 404 missing/renamed entity) must NOT trip the breaker.
                if code in (401, 403, 429) or code >= 500:
                    transport_failed = True
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError):
                parsed = _empty_entity_state(eid)
                transport_failed = True
            except Exception:
                parsed = _empty_entity_state(eid)

            done_m = time.monotonic() if now_mono is None else float(now_mono)
            with _cache_lock:
                prev = _state_cache.get(ckey)
                keep_stale = (
                    transport_failed
                    and prev is not None
                    and prev[1].get("available")
                    and (done_m - prev[0]) < _STALE_GRACE_S
                )
                if not keep_stale:
                    _state_cache.pop(ckey, None)
                    _state_cache[ckey] = (done_m, dict(parsed))
                    _prune_state_cache_locked(done_m)
                if transport_failed and fetcher is None:
                    _provider_err_until.pop(pkey, None)
                    _provider_err_until[pkey] = done_m + _CACHE_ERR_TTL_S
                    _prune_err_cache_locked(done_m)
                elif succeeded and fetcher is None:
                    _provider_err_until.pop(pkey, None)
            return (dict(prev[1]) if keep_stale else parsed), transport_failed
        finally:
            if acquired_probe:
                with _cache_lock:
                    _half_open_probes.discard(pkey)

    @classmethod
    def _schedule_background_refresh(cls, entity_ids, base_url, token, timeout=2.5):
        pkey = (cls.id, str(base_url or "custom"))
        now_m = time.monotonic()
        to_fetch = []
        owns_probe = False
        with _cache_lock:
            err_until = _provider_err_until.get(pkey)
            if err_until is not None:
                if now_m < err_until or pkey in _half_open_probes:
                    return
                # Half-open: permit at most ONE single-entity probe until it succeeds or re-trips.
                if len(_inflight_entities) < _MAX_INFLIGHT_ENTITIES:
                    for eid in entity_ids:
                        ckey = (cls.id, str(base_url or "custom"), eid)
                        if ckey in _inflight_entities:
                            continue
                        _inflight_entities.add(ckey)
                        _half_open_probes.add(pkey)
                        owns_probe = True
                        to_fetch.append(eid)
                        break
            else:
                for eid in entity_ids:
                    if len(_inflight_entities) >= _MAX_INFLIGHT_ENTITIES:
                        break
                    ckey = (cls.id, str(base_url or "custom"), eid)
                    if ckey in _inflight_entities:
                        continue
                    _inflight_entities.add(ckey)
                    to_fetch.append(eid)
        if not to_fetch:
            return

        def _worker():
            try:
                for eid in to_fetch:
                    _, failed = cls._refresh_entity_sync(
                        eid, base_url, token, timeout=timeout, _owns_half_open_probe=owns_probe,
                    )
                    if failed:
                        # Circuit breaker is now tripped for this provider; stop probing remaining entities.
                        break
            finally:
                with _cache_lock:
                    for eid in to_fetch:
                        _inflight_entities.discard((cls.id, str(base_url or "custom"), eid))
                    if owns_probe:
                        _half_open_probes.discard(pkey)

        try:
            _refresh_executor.submit(_worker)
        except Exception:
            with _cache_lock:
                for eid in to_fetch:
                    _inflight_entities.discard((cls.id, str(base_url or "custom"), eid))
                if owns_probe:
                    _half_open_probes.discard(pkey)

    @classmethod
    def read_entity(
        cls,
        entity_id,
        *,
        base_url=None,
        token=None,
        timeout=2.5,
        fetcher=None,
        now_mono=None,
        blocking=True,
    ):
        eid = str(entity_id or "").strip().lower()
        empty = _empty_entity_state(eid)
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
            cached, fresh = cls._cache_lookup_locked(ckey, now_m)
        if fresh:
            return cached

        if not blocking and fetcher is None:
            cls._schedule_background_refresh([eid], base_url, token, timeout=timeout)
            return cached if cached is not None else empty

        parsed, _ = cls._refresh_entity_sync(
            eid, base_url, token, timeout=timeout, fetcher=fetcher, now_mono=now_mono,
        )
        return parsed

    @classmethod
    def read_entities_batch(
        cls,
        entity_ids,
        *,
        base_url=None,
        token=None,
        timeout=2.5,
        fetcher=None,
        now_mono=None,
        blocking=False,
    ):
        """Read a batch of HA entities using the shared TTL/stale-grace cache and bounded worker pool.

        Returns `{entity_id: state_dict}`, or `None` when HA credentials are unconfigured (`fetcher is None`).
        """
        if not entity_ids:
            return {}
        if fetcher is None:
            if not base_url or not token:
                base_url, token = cls.resolve_config()
            if not base_url or not token:
                return None

        norm_map = []
        unique_eids = []
        seen_set = set()
        for raw_eid in entity_ids:
            eid = str(raw_eid or "").strip().lower()
            norm_map.append((raw_eid, eid))
            if _SAFE_ENTITY_RE.fullmatch(eid) and eid not in seen_set:
                seen_set.add(eid)
                unique_eids.append(eid)

        now_m = time.monotonic() if now_mono is None else float(now_mono)
        by_eid = {}
        if not blocking and fetcher is None:
            stale_eids = []
            with _cache_lock:
                for eid in unique_eids:
                    ckey = (cls.id, str(base_url), eid)
                    cached, fresh = cls._cache_lookup_locked(ckey, now_m)
                    if not fresh:
                        stale_eids.append(eid)
                    by_eid[eid] = cached if cached is not None else _empty_entity_state(eid)
            if stale_eids:
                cls._schedule_background_refresh(stale_eids, base_url, token, timeout=timeout)
        else:
            for eid in unique_eids:
                by_eid[eid] = cls.read_entity(
                    eid,
                    base_url=base_url,
                    token=token,
                    timeout=timeout,
                    fetcher=fetcher,
                    now_mono=now_mono,
                    blocking=True,
                )

        return {
            raw_eid: (dict(by_eid[eid]) if eid in by_eid else _empty_entity_state(eid))
            for raw_eid, eid in norm_map
        }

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
        config_path=None,
    ):
        meta = {
            "provider": {"id": cls.id, "label": cls.label},
            "config_path": resolve_sensors_config_path(config_path),
            "bindings": list_telemetry_bindings(),
            "placements": list(VALID_PLACEMENTS),
        }
        req_doms = {str(d).strip().lower() for d in (domains or DEFAULT_HA_DOMAINS) if str(d).strip()}
        dom_set = req_doms & ALLOWED_HA_DOMAINS
        if not dom_set:
            return {
                "ok": False,
                "configured": True,
                "error": "only sensor and binary_sensor domains are permitted",
                "entities": [],
                **meta,
            }

        if fetcher is None:
            if not base_url or not token:
                base_url, token = cls.resolve_config()
            if not base_url or not token:
                return {"ok": True, "configured": False, "entities": [], **meta}
            pkey = (cls.id, str(base_url))
            with _cache_lock:
                if time.monotonic() < _provider_err_until.get(pkey, 0.0):
                    return {
                        "ok": False,
                        "configured": True,
                        "error": "Home Assistant temporarily unavailable",
                        "entities": [],
                        **meta,
                    }
        try:
            states = fetcher() if fetcher is not None else _ha_get_json(
                base_url, token, "/api/states", timeout=timeout, max_bytes=_MAX_STATES_BYTES,
            )
        except urllib.error.HTTPError as e:
            try:
                e.close()
            except Exception:
                pass
            return {
                "ok": False,
                "configured": True,
                "error": "Home Assistant unreachable (%s)" % type(e).__name__,
                "entities": [],
                **meta,
            }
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


def list_ha_sensors(query=None, domains=DEFAULT_HA_DOMAINS, limit=200, *, base_url=None, token=None, timeout=5.0, fetcher=None, config_path=None):
    """Read-only Home Assistant entity discovery + schema metadata for agents & CLI tooling."""
    return HomeAssistantProvider.list_entities(
        query=query, domains=domains, limit=limit, base_url=base_url, token=token, timeout=timeout, fetcher=fetcher, config_path=config_path,
    )


def _sanitize_sidecar_sensors_impl(raw_list, *, strict=True):
    """Validate and normalize a printer's external sensor extension list, returning `(entries, explicit_ids)`."""
    if not raw_list:
        return [], set()
    if not isinstance(raw_list, list):
        if strict:
            raise ValueError("sidecar_sensors must be a list")
        return [], set()
    out = []
    seen_ids = set()
    explicit_ids = set()
    for idx, item in enumerate(raw_list):
        if not isinstance(item, dict):
            if strict:
                raise ValueError("each sidecar sensor must be an object")
            continue
        entity_id = str(item.get("entity_id") or "").strip().lower()
        if not _SAFE_ENTITY_RE.fullmatch(entity_id):
            if strict:
                raise ValueError("invalid entity_id: %r" % (item.get("entity_id"),))
            continue
        provider = str(item.get("provider") or "ha").strip().lower()
        if provider not in PROVIDERS:
            if strict:
                raise ValueError("unsupported sensor provider: %r" % provider)
            continue
        placement = str(item.get("placement") or "tile").strip().lower()
        if placement not in _VALID_PLACEMENT_SET:
            if strict:
                raise ValueError(
                    "invalid placement: %r (expected one of %s)" % (placement, ", ".join(VALID_PLACEMENTS))
                )
            placement = "tile"
        raw_bind = item.get("bind")
        bind = str(raw_bind).strip().lower() if raw_bind not in (None, "", "none") else None
        if bind is not None and bind not in TELEMETRY_BINDINGS:
            if strict:
                raise ValueError(
                    "invalid telemetry bind: %r (expected one of %s)"
                    % (bind, ", ".join(sorted(TELEMETRY_BINDINGS.keys())))
                )
            bind = None
        explicit_raw = str(item.get("id") or "").strip().lower()
        has_explicit_id = bool(explicit_raw and _SAFE_ID_RE.fullmatch(explicit_raw))
        raw_id = explicit_raw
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
        if has_explicit_id:
            explicit_ids.add(sid)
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
    return out, explicit_ids


def sanitize_sidecar_sensors(raw_list, *, strict=True):
    """Validate and normalize a printer's external sensor extension list."""
    out, _ = _sanitize_sidecar_sensors_impl(raw_list, strict=strict)
    return out


def get_printer_sensors(printer, *, config_path=None):
    """Return normalized sensor extension list for a printer strictly from `sensors.json` (hot-reloaded).

    Combines `printers["*"]` shared sensors with `printers[<printer_id>]` overrides.
    """
    pid = str((printer or {}).get("id") or "").strip() if isinstance(printer, dict) else str(printer or "").strip()
    cfg = load_sensors_config(config_path=config_path)
    pmap = cfg.get("printers") if isinstance(cfg.get("printers"), dict) else {}
    raw_global = pmap.get("*") if isinstance(pmap.get("*"), list) else []
    raw_printer = pmap.get(pid) if (pid and isinstance(pmap.get(pid), list)) else []
    if not raw_global and not raw_printer:
        return []

    # Sanitize printer-specific and shared "*" entries first so canonical IDs are derived
    # and invalid printer-specific entries never clobber valid "*" entries.
    san_printer, explicit_pr_ids = _sanitize_sidecar_sensors_impl(raw_printer, strict=False)
    san_global, _ = _sanitize_sidecar_sensors_impl(raw_global, strict=False)
    if not san_printer:
        return san_global
    if not san_global:
        return san_printer
    pr_entities = {(s["provider"], s["entity_id"]) for s in san_printer}
    used_ids = {s["id"] for s in san_printer}
    merged = list(san_printer)
    for g in san_global:
        if g["id"] in explicit_pr_ids or (g["provider"], g["entity_id"]) in pr_entities:
            continue
        item = dict(g)
        base_id = item["id"]
        sid = base_id
        suffix = 2
        while sid in used_ids:
            sid = "%s-%d" % (base_id[:40], suffix)
            suffix += 1
        item["id"] = sid
        used_ids.add(sid)
        merged.append(item)
    return merged


def read_printer_sidecar_sensors(printer, *, fetcher=None, timeout=2.5, config_path=None, blocking=None):
    """Evaluate all configured extension sensors for a printer.

    When `fetcher is None` and `blocking` is not explicitly True, reads strictly
    from cache (stale-while-revalidate) and refreshes expired entities in a
    deduplicated background worker pool so HA outages never block `get_status()`.

    Returns:
      {
        "bindings": { "<bind_id>": <normalized_value>, ... },
        "readings": [ {id, provider, provider_label, entity_id, label, placement, bind,
                       domain, device_class, value, unit, display, available, alert, updated_at}, ... ]
      }
    """
    cfgs = get_printer_sensors(printer, config_path=config_path)
    if not cfgs:
        return {"bindings": {}, "readings": []}

    do_block = (fetcher is not None) if blocking is None else bool(blocking)

    # Batch reads per provider so every provider owns its cache/refresh SSOT and honors `blocking`.
    eids_by_prov = {}
    for cfg in cfgs:
        prov_id = cfg["provider"]
        if prov_id in PROVIDERS:
            eids_by_prov.setdefault(prov_id, []).append(cfg["entity_id"])

    states_by_prov = {}
    for prov_id, eids in eids_by_prov.items():
        prov = PROVIDERS[prov_id]
        states_by_prov[prov_id] = prov.read_entities_batch(
            eids, timeout=timeout, fetcher=fetcher, blocking=do_block,
        )

    bindings = {}
    readings = []

    for cfg in cfgs:
        prov_id = cfg["provider"]
        prov = PROVIDERS.get(prov_id)
        if prov is None:
            continue
        batch = states_by_prov.get(prov_id)
        if batch is None:
            continue
        eid = cfg["entity_id"]
        placement = cfg["placement"]
        bind = cfg.get("bind")
        st = batch.get(eid) or _empty_entity_state(eid)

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
            "id": cfg["id"],
            "provider": prov.id,
            "provider_label": prov.label,
            "entity_id": eid,
            "label": cfg["label"],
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
        _cfg_cache.clear()
        _provider_err_until.clear()
        _inflight_entities.clear()
        _half_open_probes.clear()
