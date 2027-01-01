"""Client helpers for starting and communicating with workspace/server.py."""
import http.client
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.realpath(__file__))
SERVER_SCRIPT = os.path.join(HERE, "server.py")
DEFAULT_PORT = int(os.environ.get("BAM_WORKSPACE_PORT") or 8012)


def _default_port():
    env_p = str(os.environ.get("BAM_WORKSPACE_PORT") or "").strip()
    if env_p:
        try:
            return int(env_p)
        except ValueError:
            pass
    try:
        from bambu_core import platform_paths
        return int(platform_paths.load_desktop_settings().get("port") or 8012)
    except Exception:
        return DEFAULT_PORT


def base_url(port=None):
    if port is None:
        env_url = str(os.environ.get("BAM_WORKSPACE_URL") or "").strip().rstrip("/")
        if env_url:
            return env_url
    return "http://127.0.0.1:%d" % (port or _default_port())


def _is_timeout_error(exc):
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, urllib.error.URLError):
        return isinstance(exc.reason, (TimeoutError, socket.timeout))
    return False


def req_json(method, path, body=None, port=None, timeout=15):
    url = base_url(port) + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    r = urllib.request.Request(url, data=data, method=method,
                               headers={"Content-Type": "application/json"} if data is not None else {})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            body_bytes = e.read()
        except (http.client.HTTPException, OSError):
            body_bytes = b""
        finally:
            e.close()
        try:
            return e.code, json.loads(body_bytes or b"{}")
        except ValueError:
            return e.code, {"ok": False, "error": "HTTP %d" % e.code}
    except (urllib.error.URLError, http.client.HTTPException, ConnectionError, TimeoutError, socket.timeout, OSError) as e:
        if _is_timeout_error(e):
            return None, {
                "ok": False,
                "timeout": True,
                "error": "workspace request timed out after %ss for %s %s" % (timeout, method, path),
            }
        return None, {
            "ok": False,
            "unreachable": True,
            "error": "workspace server unreachable for %s %s" % (method, path),
        }


def req_bytes(method, path, port=None, timeout=20):
    """Issue an HTTP request and return (status_code, body_bytes, headers_dict)."""
    url = base_url(port) + path
    r = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, resp.read(), hdrs
    except urllib.error.HTTPError as e:
        hdrs = {k.lower(): v for k, v in (e.headers.items() if e.headers else ())}
        try:
            raw = e.read()
        except (http.client.HTTPException, OSError):
            raw = b""
        finally:
            e.close()
        return e.code, raw, hdrs
    except (urllib.error.URLError, http.client.HTTPException, ConnectionError, TimeoutError, socket.timeout, OSError) as e:
        if _is_timeout_error(e):
            return None, b"", {"x-client-error": "timeout"}
        return None, b"", {"x-client-error": "unreachable"}


def is_running(port=None):
    code, data = req_json("GET", "/health", port=port, timeout=2)
    return code == 200 and isinstance(data, dict) and data.get("ok") is True


def ensure_running(port=None, wait_s=6.0):
    from bambu_core import platform_paths
    p = port or _default_port()
    if is_running(p):
        return base_url(p)
    log_dir = platform_paths.gateway_data_dir()
    os.makedirs(log_dir, exist_ok=True)
    with open(os.path.join(log_dir, "workspace.log"), "ab") as log_file:
        subprocess.Popen(
            [sys.executable, SERVER_SCRIPT, "--port", str(p)],
            stdout=log_file, stderr=log_file, stdin=subprocess.DEVNULL,
            **platform_paths.popen_detached_kwargs(),
        )
    deadline = time.time() + wait_s
    while time.time() < deadline:
        if is_running(p):
            return base_url(p)
        time.sleep(0.15)
    raise RuntimeError("workspace server failed to start on port %d" % p)


def open_browser(url):
    if sys.platform == "darwin":
        subprocess.Popen(["open", url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        import webbrowser
        webbrowser.open(url)
