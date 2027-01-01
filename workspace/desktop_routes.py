"""Desktop settings, OS helper, handoff download, and Bambu Cloud auth route handlers.

Extracted leaf module invoked by `workspace.http_routes.Handler`. Never imports
`workspace.http_routes` or `workspace.server`.
"""
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import weakref

from bambu_core import platform_paths
from cloud import bambu_cloud
from workspace import http_security, server_lifecycle

_FFMPEG_INSTALL_LOCK = threading.Lock()
_FIREWALL_LOCK = threading.Lock()
WINDOWS_FIREWALL_RULE_NAME = "BamBuild Local Server"
_CLOUD_PENDING_TTL_S = 600.0
_CLOUD_PENDING_LOCK = threading.Lock()
_CLOUD_PENDING_BY_HUB = weakref.WeakKeyDictionary()
_CLOUD_AUTH_GEN_BY_HUB = weakref.WeakKeyDictionary()


def _bump_cloud_auth_gen_locked(hub):
    nxt = int(_CLOUD_AUTH_GEN_BY_HUB.get(hub, 0)) + 1
    _CLOUD_AUTH_GEN_BY_HUB[hub] = nxt
    return nxt


def _get_cloud_auth_gen_locked(hub):
    return int(_CLOUD_AUTH_GEN_BY_HUB.get(hub, 0))


def _make_cloud_commit_guard(hub, expected_gen):
    def _commit_guard(write_fn):
        with _CLOUD_PENDING_LOCK:
            if _get_cloud_auth_gen_locked(hub) != expected_gen:
                return False
            write_fn()
            _CLOUD_PENDING_BY_HUB.pop(hub, None)
            return True

    return _commit_guard


def _get_pending_cloud_login(hub):
    """Return non-expired in-memory pending Bambu Cloud verification state for `hub`, or None."""
    with _CLOUD_PENDING_LOCK:
        st = _CLOUD_PENDING_BY_HUB.get(hub)
        if not isinstance(st, dict):
            return None
        if time.monotonic() >= float(st.get("expires_at") or 0.0):
            _CLOUD_PENDING_BY_HUB.pop(hub, None)
            return None
        return dict(st)


def _set_pending_cloud_login(hub, email, verification_type, tfa_key=None, auth_gen=None):
    """Hold pending 2FA/email verification metadata strictly in RAM with TTL (never written to disk)."""
    with _CLOUD_PENDING_LOCK:
        if auth_gen is not None and _get_cloud_auth_gen_locked(hub) != auth_gen:
            return False
        cur_gen = _get_cloud_auth_gen_locked(hub) if auth_gen is None else int(auth_gen)
        _CLOUD_PENDING_BY_HUB[hub] = {
            "email": str(email or "").strip(),
            "verification_type": str(verification_type or "email_code").strip().lower(),
            "tfa_key": tfa_key,
            "auth_gen": cur_gen,
            "expires_at": time.monotonic() + _CLOUD_PENDING_TTL_S,
        }
        return True


def _clear_pending_cloud_login(hub):
    with _CLOUD_PENDING_LOCK:
        _CLOUD_PENDING_BY_HUB.pop(hub, None)


def _reveal_file_in_os(file_path):
    """Open the OS file manager highlighting `file_path` (non-blocking, shell=False)."""
    plat = str(sys.platform).lower()
    if plat == "darwin":
        subprocess.Popen(
            ["open", "-R", file_path],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    if plat.startswith("win"):
        subprocess.Popen(
            ["explorer.exe", "/select," + file_path],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **platform_paths.popen_detached_kwargs("win32"),
        )
        return True
    opener = shutil.which("xdg-open")
    if opener:
        subprocess.Popen(
            [opener, os.path.dirname(file_path) or "."],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **platform_paths.popen_detached_kwargs("linux"),
        )
        return True
    return False


def _add_windows_firewall_rule(program_path):
    """Trigger a one-time elevated `netsh advfirewall` allow rule for `program_path` on Private networks.

    Uses full `%SystemRoot%\\System32` paths and `shell=False` (never unqualified executable lookup).
    """
    if not program_path or not str(program_path).strip():
        return False, "Python executable path is unavailable."
    prog = os.path.abspath(str(program_path))
    if any(ch in prog for ch in ('"', "'", "`", "$", "\r", "\n", ";", "|", "&")):
        return False, "Refusing to pass unexpected characters in executable path to netsh."
    sys_root = os.environ.get("SystemRoot") or r"C:\Windows"
    ps_exe = os.path.join(sys_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    netsh_exe = os.path.join(sys_root, "System32", "netsh.exe")
    # Pass netsh arguments safely via Start-Process -Verb RunAs -Wait -PassThru and propagate ExitCode
    ps_cmd = (
        f"$p = Start-Process -FilePath '{netsh_exe}' -Verb RunAs -Wait -PassThru "
        f"-ArgumentList @('advfirewall','firewall','add','rule',"
        f"'name=\"{WINDOWS_FIREWALL_RULE_NAME}\"',"
        f"'dir=in','action=allow','program=\"{prog}\"','profile=private','enable=yes'); "
        f"exit $p.ExitCode"
    )
    try:
        proc = subprocess.run(
            [ps_exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except OSError as exc:
        return False, f"Could not invoke Windows PowerShell: {exc}"
    except subprocess.TimeoutExpired:
        return False, "Timed out waiting for Windows Administrator firewall prompt."
    if proc.returncode == 0:
        return True, f'Added Windows Defender Firewall rule "{WINDOWS_FIREWALL_RULE_NAME}" for Private networks.'
    detail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()[-500:]
    if detail:
        return False, f"Windows Firewall prompt failed or was canceled (exit {proc.returncode}): {detail}"
    return False, f"Windows Firewall prompt failed or was canceled (exit {proc.returncode})."


def handle_get_desktop_network(handler, hub, *, detect_lan_ipv4s_fn=None):
    sec_site = str(handler.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sec_site == "cross-site":
        handler._send_json(403, {"ok": False, "error": "forbidden cross-site request"})
        return
    cfg = platform_paths.load_desktop_settings()
    live_host = getattr(hub, "bind_host", cfg["bind_host"])
    live_port = int(getattr(hub, "bind_port", cfg["port"]) or platform_paths.DEFAULT_WORKSPACE_PORT)
    managed_by = getattr(hub, "managed_by", "external")
    direct_local = handler._is_direct_loopback()
    ipv4_fn = http_security._detect_lan_ipv4s if detect_lan_ipv4s_fn is None else detect_lan_ipv4s_fn
    lan_urls = (
        ["http://%s:%d" % (ip, live_port) for ip in ipv4_fn()]
        if direct_local
        else []
    )
    handler._send_json(200, {
        "ok": True,
        "bind_host": live_host,
        "configured_bind_host": cfg["bind_host"],
        "port": live_port,
        "lan_warning_acknowledged": bool(cfg["lan_warning_acknowledged"]),
        "managed_by": managed_by,
        "lan_urls": lan_urls,
        "local_url": "http://127.0.0.1:%d" % live_port,
        "tailscale_cmd": "tailscale serve --bg %d" % live_port,
        "can_edit": direct_local,
        "is_remote": not direct_local,
        "active_print_job": bool(hub.orchestrator.has_active_job()),
        "restart_required": bool(cfg["bind_host"] != live_host),
    })


def handle_get_cloud_status(handler, hub):
    auth_st = bambu_cloud.cloud_auth_status()
    pending = _get_pending_cloud_login(hub)
    handler._send_json(200, {
        "ok": True,
        "signed_in": bool(auth_st.get("signed_in")),
        "email": auth_st.get("email"),
        "has_token": bool(auth_st.get("has_token")),
        "pending_verification": pending is not None,
        "verification_type": pending.get("verification_type") if pending else None,
    })


def handle_get_desktop_capabilities(handler, hub):
    sec_site = str(handler.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sec_site == "cross-site":
        handler._send_json(403, {"ok": False, "error": "forbidden cross-site request"})
        return
    ff_path = platform_paths.find_ffmpeg()
    method, _argv = platform_paths.detect_ffmpeg_install_method()
    direct_local = handler._is_direct_loopback()
    os_name = (
        "windows"
        if str(sys.platform).lower().startswith("win")
        else ("macos" if sys.platform == "darwin" else "linux")
    )
    handler._send_json(200, {
        "ok": True,
        "os": os_name,
        "platform": sys.platform,
        "ffmpeg_installed": bool(ff_path),
        "ffmpeg_path": ff_path if direct_local else None,
        "install_method": method,
        "manual_hint": platform_paths.ffmpeg_manual_install_hint(),
        "can_install_ffmpeg": bool(direct_local and method in ("brew", "winget")),
        "is_remote": not direct_local,
    })


def handle_get_desktop_handoff(handler, path):
    raw_seg = path[len("/api/desktop/handoff/"):]
    fname = urllib.parse.unquote(raw_seg)
    if (
        not raw_seg
        or not fname
        or fname in (".", "..")
        or "/" in raw_seg
        or "\\" in raw_seg
        or "/" in fname
        or "\\" in fname
        or "\x00" in fname
        or os.path.basename(fname) != fname
        or platform_paths.is_unc_or_device_path(fname)
    ):
        handler._send_json(403, {"ok": False, "error": "invalid handoff filename"})
        return
    if not fname.lower().endswith(".3mf"):
        handler._send_json(400, {"ok": False, "error": "handoff file must end with .3mf"})
        return
    handoff_root = os.path.realpath(platform_paths.bambuild_handoff_dir())
    target_fp = os.path.realpath(os.path.join(handoff_root, fname))
    is_win = os.name == "nt" or str(sys.platform).lower().startswith("win")
    if not http_security.is_within_root(target_fp, handoff_root, case_insensitive=is_win) or target_fp == handoff_root:
        handler._send_json(403, {"ok": False, "error": "handoff file outside allowed directory"})
        return
    if not os.path.isfile(target_fp):
        handler._send_json(404, {"ok": False, "error": "handoff file not found"})
        return
    with open(target_fp, "rb") as fh:
        blob = fh.read()
    safe_fn = fname.replace('"', "").replace("\r", "").replace("\n", "")
    handler.send_response(200)
    handler.send_header("Content-Type", "application/octet-stream")
    handler.send_header("Content-Disposition", f'attachment; filename="{safe_fn}"')
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Content-Length", str(len(blob)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(blob)


def handle_post_desktop_network(handler, hub):
    body = handler._read_json()
    raw_host = str((body or {}).get("bind_host") or "").strip()
    if raw_host not in ("127.0.0.1", "0.0.0.0"):
        handler._send_json(400, {"ok": False, "error": "bind_host must be '127.0.0.1' or '0.0.0.0'"})
        return
    ack = (body or {}).get("lan_warning_acknowledged") is True
    if raw_host == "0.0.0.0" and not ack:
        handler._send_json(400, {"ok": False, "error": "lan_warning_acknowledged must be true to enable LAN access"})
        return
    cur_cfg = platform_paths.load_desktop_settings()
    raw_port = (body or {}).get("port")
    if raw_port is None:
        port = int(getattr(hub, "bind_port", cur_cfg["port"]) or platform_paths.DEFAULT_WORKSPACE_PORT)
    else:
        if isinstance(raw_port, bool) or not isinstance(raw_port, int):
            handler._send_json(400, {"ok": False, "error": "port must be an integer between 1024 and 65535"})
            return
        port = raw_port
        if not (1024 <= port <= 65535):
            handler._send_json(400, {"ok": False, "error": "port must be between 1024 and 65535"})
            return
    new_cfg = {
        "bind_host": raw_host,
        "port": port,
        "lan_warning_acknowledged": ack if raw_host == "0.0.0.0" else bool(cur_cfg.get("lan_warning_acknowledged", False)),
        "allowed_hosts": list(cur_cfg.get("allowed_hosts") or ()),
    }
    managed_tauri = getattr(hub, "managed_by", "external") == "tauri"
    if managed_tauri:
        if not hub.orchestrator.begin_restart_gate():
            err_code = "print_job_active" if hub.orchestrator.has_active_job() else "server_restarting"
            handler._send_json(409, {"ok": False, "error": err_code})
            return
        try:
            saved = platform_paths.save_desktop_settings(new_cfg)
        except Exception:
            hub.orchestrator.release_restart_gate()
            raise
        try:
            handler._send_json(200, {
                "ok": True,
                "restarting": True,
                "managed_externally": False,
                "restart_required": False,
                "bind_host": saved["bind_host"],
                "port": saved["port"],
                "lan_warning_acknowledged": saved["lan_warning_acknowledged"],
            })
        finally:
            req_restart = getattr(hub, "request_restart", None)
            if callable(req_restart):
                req_restart(exit_code=server_lifecycle.RESTART_EXIT_CODE)
        return
    # Externally managed (e.g. launchd): write settings WITHOUT holding restart gate
    # so subsequent print admissions continue working until the service restarts.
    saved = platform_paths.save_desktop_settings(new_cfg)
    live_host = getattr(hub, "bind_host", "127.0.0.1")
    handler._send_json(200, {
        "ok": True,
        "restarting": False,
        "managed_externally": True,
        "restart_required": bool(saved["bind_host"] != live_host),
        "bind_host": saved["bind_host"],
        "port": saved["port"],
        "lan_warning_acknowledged": saved["lan_warning_acknowledged"],
    })


def handle_post_cloud_login(handler, hub):
    body = handler._read_json()
    email = str((body or {}).get("email") or "").strip()
    password = str((body or {}).get("password") or "")
    if not email or not password:
        handler._send_json(400, {"ok": False, "error": "email and password are required"})
        return
    with _CLOUD_PENDING_LOCK:
        auth_gen = _bump_cloud_auth_gen_locked(hub)
        _CLOUD_PENDING_BY_HUB.pop(hub, None)
    res = bambu_cloud.start_login(
        email,
        password,
        commit_guard=_make_cloud_commit_guard(hub, auth_gen),
    )
    password = None
    if not res.get("ok"):
        with _CLOUD_PENDING_LOCK:
            if _get_cloud_auth_gen_locked(hub) == auth_gen:
                _CLOUD_PENDING_BY_HUB.pop(hub, None)
        status_code = 409 if res.get("aborted") else 401
        handler._send_json(status_code, {"ok": False, "signed_in": False, "error": res.get("error") or "Bambu Cloud login failed"})
        return
    if res.get("needs_verification"):
        vtype = res.get("verification_type") or "email_code"
        if not _set_pending_cloud_login(
            hub,
            email=email,
            verification_type=vtype,
            tfa_key=res.get("tfa_key"),
            auth_gen=auth_gen,
        ):
            handler._send_json(409, {"ok": False, "signed_in": False, "error": "Sign-in was superseded or signed out before completion"})
            return
        handler._send_json(200, {
            "ok": True,
            "signed_in": False,
            "needs_verification": True,
            "verification_type": vtype,
            "message": res.get("message") or "Verification code required.",
        })
        return
    with _CLOUD_PENDING_LOCK:
        if _get_cloud_auth_gen_locked(hub) != auth_gen:
            handler._send_json(409, {"ok": False, "signed_in": False, "error": "Sign-in was superseded or signed out before completion"})
            return
        _CLOUD_PENDING_BY_HUB.pop(hub, None)
    hub.cloud_sync_enabled = True
    synced_count = 0
    try:
        sync_res = hub.sync_cloud_printers(force=True)
        synced_count = int((sync_res or {}).get("cloud_count") or 0)
    except Exception:
        synced_count = 0
    handler._send_json(200, {
        "ok": True,
        "signed_in": True,
        "email": res.get("email") or email,
        "synced_count": synced_count,
        "printers": hub.printer_mgr.list_public(),
    })


def handle_post_cloud_verify(handler, hub):
    body = handler._read_json()
    code = str((body or {}).get("code") or "").strip()
    if not code:
        handler._send_json(400, {"ok": False, "error": "verification code is required"})
        return
    pending = _get_pending_cloud_login(hub)
    if pending is None:
        handler._send_json(400, {"ok": False, "error": "No pending verification session — please sign in again"})
        return
    with _CLOUD_PENDING_LOCK:
        auth_gen = pending.get("auth_gen")
        if auth_gen is None:
            auth_gen = _get_cloud_auth_gen_locked(hub)
    email = str(pending.get("email") or (body or {}).get("email") or "").strip()
    vtype = pending.get("verification_type") or "email_code"
    tfa_key = pending.get("tfa_key")
    res = bambu_cloud.complete_login_verification(
        email,
        code,
        tfa_key=tfa_key,
        verification_type=vtype,
        commit_guard=_make_cloud_commit_guard(hub, auth_gen),
    )
    code = None
    if not res.get("ok"):
        status_code = 409 if res.get("aborted") else 401
        handler._send_json(status_code, {"ok": False, "signed_in": False, "error": res.get("error") or "Verification failed"})
        return
    with _CLOUD_PENDING_LOCK:
        if _get_cloud_auth_gen_locked(hub) != auth_gen:
            handler._send_json(409, {"ok": False, "signed_in": False, "error": "Sign-in was superseded or signed out before completion"})
            return
        _CLOUD_PENDING_BY_HUB.pop(hub, None)
    hub.cloud_sync_enabled = True
    synced_count = 0
    try:
        sync_res = hub.sync_cloud_printers(force=True)
        synced_count = int((sync_res or {}).get("cloud_count") or 0)
    except Exception:
        synced_count = 0
    handler._send_json(200, {
        "ok": True,
        "signed_in": True,
        "email": res.get("email") or email,
        "synced_count": synced_count,
        "printers": hub.printer_mgr.list_public(),
    })


def handle_post_cloud_logout(handler, hub):
    handler._read_json()
    with _CLOUD_PENDING_LOCK:
        _bump_cloud_auth_gen_locked(hub)
        _CLOUD_PENDING_BY_HUB.pop(hub, None)
        bambu_cloud.logout()
    if hasattr(hub, "printer_mgr") and hasattr(hub.printer_mgr, "close_cloud_hub"):
        hub.printer_mgr.close_cloud_hub()
    handler._send_json(200, {"ok": True, "signed_in": False})


def handle_post_desktop_install_ffmpeg(handler, hub, *, install_lock=None):
    handler._read_json()
    method, argv = platform_paths.detect_ffmpeg_install_method()
    if method not in ("brew", "winget") or not argv:
        handler._send_json(400, {
            "ok": False,
            "error": "automatic_install_unavailable",
            "install_method": method,
            "manual_hint": platform_paths.ffmpeg_manual_install_hint(),
        })
        return
    lock = _FFMPEG_INSTALL_LOCK if install_lock is None else install_lock
    if not lock.acquire(blocking=False):
        handler._send_json(409, {"ok": False, "error": "ffmpeg_install_in_progress"})
        return
    try:
        proc = subprocess.run(
            list(argv),
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=300,
            **platform_paths.popen_hidden_kwargs(),
        )
        ff_path = platform_paths.find_ffmpeg()
        if ff_path and hasattr(hub, "video_mgr"):
            if hasattr(hub.video_mgr, "on_ffmpeg_installed"):
                hub.video_mgr.on_ffmpeg_installed(ff_path)
            else:
                hub.video_mgr.ffmpeg = ff_path
        ok = proc.returncode == 0 and bool(ff_path)
        out_tail = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-1000:]
        payload = {
            "ok": ok,
            "install_method": method,
            "ffmpeg_installed": bool(ff_path),
            "ffmpeg_path": ff_path,
            "returncode": proc.returncode,
            "output": out_tail,
        }
        if not ok:
            if proc.returncode != 0:
                payload["error"] = (
                    f"ffmpeg install failed (exit {proc.returncode}): {out_tail}"
                    if out_tail
                    else f"ffmpeg install failed (exit {proc.returncode})"
                )
            else:
                payload["error"] = (
                    "ffmpeg install finished, but ffmpeg binary was not found on this system"
                )
        handler._send_json(200 if ok else 500, payload)
    finally:
        lock.release()


def handle_post_desktop_firewall(handler, hub, *, add_firewall_rule_fn=None, firewall_lock=None):
    handler._read_json()
    if not str(sys.platform).lower().startswith("win"):
        handler._send_json(400, {
            "ok": False,
            "error": "Windows Defender Firewall helper is only available on Windows.",
        })
        return
    lock = _FIREWALL_LOCK if firewall_lock is None else firewall_lock
    if not lock.acquire(blocking=False):
        handler._send_json(409, {"ok": False, "error": "firewall_update_in_progress"})
        return
    try:
        fw_fn = _add_windows_firewall_rule if add_firewall_rule_fn is None else add_firewall_rule_fn
        ok, msg = fw_fn(sys.executable)
        if ok:
            handler._send_json(200, {
                "ok": True,
                "rule_name": WINDOWS_FIREWALL_RULE_NAME,
                "program": sys.executable,
                "message": msg or "Windows Defender Firewall rule added.",
            })
        else:
            handler._send_json(500, {
                "ok": False,
                "error": msg or "Failed to add Windows Defender Firewall rule.",
            })
    finally:
        lock.release()


def handle_post_desktop_reveal_handoff(handler, hub, *, reveal_file_fn=None):
    body = handler._read_json()
    raw_fp = str((body or {}).get("path") or "").strip()
    if not raw_fp:
        handler._send_json(400, {"ok": False, "error": "path is required"})
        return
    if platform_paths.is_unc_or_device_path(raw_fp):
        handler._send_json(403, {"ok": False, "error": "UNC and device paths are denied"})
        return
    handoff_root = os.path.realpath(platform_paths.bambuild_handoff_dir())
    target_fp = os.path.realpath(os.path.abspath(os.path.expanduser(raw_fp)))
    is_win = os.name == "nt" or str(sys.platform).lower().startswith("win")
    if not http_security.is_within_root(target_fp, handoff_root, case_insensitive=is_win) or not os.path.isfile(target_fp):
        handler._send_json(403, {"ok": False, "error": "file must be inside ~/.bambuild/handoff"})
        return
    reveal_fn = _reveal_file_in_os if reveal_file_fn is None else reveal_file_fn
    opened = reveal_fn(target_fp)
    if not opened:
        handler._send_json(500, {
            "ok": False,
            "error": "Could not open file manager on this system",
            "path": target_fp,
        })
        return
    handler._send_json(200, {"ok": True, "path": target_fp})
