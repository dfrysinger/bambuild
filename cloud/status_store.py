"""Single source of truth for Bambu Cloud local state files and status reading.

Zero-dependency stdlib module shared by cloud/, gui/, workspace/, agentctl, and
bin/daily-selftest. Never logs or returns tokens or secrets.
"""
import json
import os
import sys
import time

try:
    from bambu_core import platform_paths as _platform_paths
except ImportError:
    _platform_paths = None


def _fallback_status_file():
    env_dir = str(os.environ.get("PRINTER_GATEWAY_DATA_DIR") or "").strip()
    if env_dir:
        return os.path.join(os.path.abspath(os.path.expanduser(env_dir)), "cloud-status.json")
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/printer-gateway/cloud-status.json")
    if sys.platform.startswith("win"):
        local_app = str(os.environ.get("LOCALAPPDATA") or "").strip()
        if local_app:
            return os.path.abspath(os.path.join(local_app, "BamBuild", "gateway", "cloud-status.json"))
    st_dir = str(os.environ.get("BAM_STATE_DIR") or "").strip()
    base = os.path.abspath(os.path.expanduser(st_dir)) if st_dir else os.path.expanduser("~/.bambuild")
    return os.path.join(base, "gateway", "cloud-status.json")


def _fallback_token_file():
    for env_key in ("BAMBU_CLOUD_TOKEN_FILE", "BAMBU_CLOUD_TOKEN"):
        env = str(os.environ.get(env_key) or "").strip()
        if env:
            return os.path.abspath(os.path.expanduser(env))
    legacy = os.path.expanduser("~/.config/bambu-printer/cloud-token.json")
    if sys.platform.startswith("win"):
        appdata = str(os.environ.get("APPDATA") or "").strip()
        base = os.path.abspath(os.path.join(appdata, "BamBuild")) if appdata else os.path.expanduser("~/AppData/Roaming/BamBuild")
        primary = os.path.join(base, "cloud-token.json")
        if not os.path.isfile(primary) and os.path.isfile(legacy):
            return legacy
        return primary
    return legacy


_DEFAULT_STATUS_FILE = (
    _platform_paths.default_cloud_status_file()
    if _platform_paths is not None
    else _fallback_status_file()
)
DEFAULT_STATUS_FILE = _DEFAULT_STATUS_FILE
_DEFAULT_TOKEN_FILE = (
    _platform_paths.bambu_cloud_token_path()
    if _platform_paths is not None
    else _fallback_token_file()
)
DEFAULT_TOKEN_FILE = _DEFAULT_TOKEN_FILE
DEFAULT_FRESH_S = 400


def status_file():
    """Return the active cloud-status.json path, honoring BAMBU_CLOUD_STATUS."""
    env = os.environ.get("BAMBU_CLOUD_STATUS")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    if DEFAULT_STATUS_FILE != _DEFAULT_STATUS_FILE:
        return os.path.abspath(os.path.expanduser(DEFAULT_STATUS_FILE))
    if _platform_paths is not None:
        return _platform_paths.default_cloud_status_file()
    return _fallback_status_file()


def pushall_trigger_file(status_path=None):
    """Return the want-pushall trigger file sibling to status_path (or status_file())."""
    return os.path.join(os.path.dirname(status_path or status_file()), "want-pushall")


def token_file():
    """Return the active cloud-token.json path, honoring BAMBU_CLOUD_TOKEN_FILE / BAMBU_CLOUD_TOKEN."""
    for env_key in ("BAMBU_CLOUD_TOKEN_FILE", "BAMBU_CLOUD_TOKEN"):
        env = str(os.environ.get(env_key) or "").strip()
        if env:
            return os.path.abspath(os.path.expanduser(env))
    if DEFAULT_TOKEN_FILE != _DEFAULT_TOKEN_FILE:
        return os.path.abspath(os.path.expanduser(DEFAULT_TOKEN_FILE))
    if _platform_paths is not None:
        return _platform_paths.bambu_cloud_token_path()
    return _fallback_token_file()


# Import-time path snapshots for backwards-compatible module attributes
STATUS_FILE = status_file()
TOKEN_FILE = token_file()


def num(v):
    """Parse an integer from numeric/string MQTT fields, returning None when invalid."""
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def read_status_json(path=None):
    """Read and decode cloud-status.json as a dict without freshness/connected filtering, or None."""
    p = path or status_file()
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def read_raw_status(path=None, max_age_s=DEFAULT_FRESH_S, now=None):
    """Read cloud-status.json and return the raw dict when connected, fresh, and carrying gcode_state.

    Returns None when missing, malformed, disconnected, stale (age > max_age_s), or missing print.gcode_state.
    """
    c = read_status_json(path)
    if c is None:
        return None
    p = c.get("print")
    if not isinstance(p, dict) or not c.get("connected") or not p.get("gcode_state"):
        return None
    t = now if now is not None else time.time()
    at = c.get("at") or 0
    if max_age_s is not None and (t - at) > max_age_s:
        return None
    return c


def load_token(path=None):
    """Read and decode cloud-token.json."""
    with open(path or token_file(), encoding="utf-8") as f:
        return json.load(f)


def request_pushall(status_path=None):
    """Touch want-pushall next to status_path so bambu_cloud.py watch sends an immediate pushall."""
    trigger = pushall_trigger_file(status_path)
    try:
        with open(trigger, "w", encoding="utf-8") as f:
            f.write(str(time.time()))
    except OSError:
        pass
