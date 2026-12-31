#!/usr/bin/env python3
"""Build a minimal signed macOS `.app` bundle wrapper for BamBuild LaunchAgents.

On macOS 14+/15+, background LaunchAgents running bare Homebrew CLI binaries (python/ffmpeg)
cannot trigger or appear in System Settings -> Privacy & Security -> Local Network (Apple TN3179).
Wrapping a service (e.g. `workspace/server.py` or `cloud/camera.py`) in a `.app` bundle with a
tiny native Mach-O launcher (compiling in the exact validated Python and script paths, staying
alive via posix_spawn + waitpid, and forwarding SIGTERM/SIGINT/SIGHUP atomically),
`CFBundleIdentifier`, `LSUIElement`, `LimitLoadToSessionType=Aqua`, and
`NSLocalNetworkUsageDescription` lets macOS attribute Local Network permissions properly.
"""
import argparse
import ctypes
import errno
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid

_LAUNCHER_C = r"""
#include <errno.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>

extern char **environ;

static volatile sig_atomic_t g_child = -1;

static void forward_signal(int sig) {
    pid_t c = (pid_t)g_child;
    if (c > 0) {
        kill(c, sig);
    }
}

static const char *kBootstrap =
    "import runpy, sys; "
    "repo, script = sys.argv[1], sys.argv[2]; "
    "sys.path.insert(0, repo); "
    "sys.argv = [script] + sys.argv[3:]; "
    "runpy.run_path(script, run_name='__main__')";

int main(int argc, char **argv) {
    const char *py = DEFAULT_PYTHON;
    const char *repo = DEFAULT_REPO;
    const char *script = DEFAULT_SCRIPT;

    // Filter out macOS Finder -psn_* launch arguments if double-clicked
    char **child_argv = (char **)calloc((size_t)argc + 8, sizeof(char *));
    if (!child_argv) {
        perror("calloc");
        return 1;
    }
    int out_idx = 0;
    child_argv[out_idx++] = (char *)py;
    child_argv[out_idx++] = (char *)"-I";
    child_argv[out_idx++] = (char *)"-c";
    child_argv[out_idx++] = (char *)kBootstrap;
    child_argv[out_idx++] = (char *)repo;
    child_argv[out_idx++] = (char *)script;
    for (int i = 1; i < argc; i++) {
        if (strncmp(argv[i], "-psn_", 5) == 0) {
            continue;
        }
        child_argv[out_idx++] = argv[i];
    }
    child_argv[out_idx] = NULL;

    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = forward_signal;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGHUP, &sa, NULL);

    sigset_t block_mask, old_mask;
    sigemptyset(&block_mask);
    sigaddset(&block_mask, SIGTERM);
    sigaddset(&block_mask, SIGINT);
    sigaddset(&block_mask, SIGHUP);
    if (sigprocmask(SIG_BLOCK, &block_mask, &old_mask) != 0) {
        perror("sigprocmask");
        free(child_argv);
        return 1;
    }

    posix_spawnattr_t attr;
    int attr_rc = posix_spawnattr_init(&attr);
    if (attr_rc != 0) {
        sigprocmask(SIG_SETMASK, &old_mask, NULL);
        free(child_argv);
        fprintf(stderr, "BamBuild launcher posix_spawnattr_init failed: %s\n", strerror(attr_rc));
        return 1;
    }
    posix_spawnattr_setsigmask(&attr, &old_mask);
    posix_spawnattr_setflags(&attr, POSIX_SPAWN_SETSIGMASK);

    pid_t pid = -1;
    int rc = posix_spawn(&pid, py, NULL, &attr, child_argv, environ);
    posix_spawnattr_destroy(&attr);
    free(child_argv);
    if (rc != 0) {
        sigprocmask(SIG_SETMASK, &old_mask, NULL);
        fprintf(stderr, "BamBuild launcher failed to spawn %s: %s\n", py, strerror(rc));
        return 127;
    }
    g_child = (sig_atomic_t)pid;
    sigprocmask(SIG_SETMASK, &old_mask, NULL);

    int status = 0;
    while (waitpid(pid, &status, 0) < 0) {
        if (errno == EINTR) {
            continue;
        }
        perror("waitpid");
        return 1;
    }
    g_child = -1;
    if (WIFEXITED(status)) {
        return WEXITSTATUS(status);
    }
    if (WIFSIGNALED(status)) {
        return 128 + WTERMSIG(status);
    }
    return 1;
}
"""

_IDENTITY_LINE_RE = re.compile(r'^\s*\d+\)\s+[0-9A-Fa-f]{40}\s+"([^"]+)"\s*$')


_RENAME_SWAP = 0x00000002


def _atomic_swap_darwin(stage_path, dest_path):
    """Atomically exchange two paths on macOS via renamex_np(..., RENAME_SWAP).

    Returns True when swapped (leaving the old bundle at stage_path), or False when
    the platform/filesystem does not support RENAME_SWAP (ENOTSUP/EXDEV/EINVAL/ENOSYS).
    """
    if sys.platform != "darwin":
        return False
    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        renamex_np = libc.renamex_np
        renamex_np.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        renamex_np.restype = ctypes.c_int
    except (OSError, AttributeError):
        return False
    rc = renamex_np(os.fsencode(stage_path), os.fsencode(dest_path), _RENAME_SWAP)
    if rc == 0:
        return True
    err = ctypes.get_errno()
    if err in (
        errno.ENOTSUP,
        errno.EXDEV,
        errno.EINVAL,
        errno.ENOSYS,
        getattr(errno, "EOPNOTSUPP", errno.ENOTSUP),
    ):
        return False
    raise OSError(err, os.strerror(err), stage_path, None, dest_path)


def _c_string_literal(s):
    text = str(s)
    for ch in text:
        code = ord(ch)
        if code < 0x20 or code == 0x7F:
            raise ValueError(
                "Control character U+%04X not allowed in C string literal: %r" % (code, text)
            )
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    while "??" in escaped:
        escaped = escaped.replace("??", "?\\?")
    return '"%s"' % escaped


def resolve_default_python():
    """Prefer canonical BamBuild venvs before falling back to sys.executable."""
    candidates = (
        os.path.expanduser("~/.bambuild/venv/bin/python"),
        os.path.expanduser("~/venvs/bsgui/bin/python"),
    )
    for cand in candidates:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return os.path.abspath(cand)
    return os.path.abspath(sys.executable)


def discover_signing_identity(explicit_identity=None):
    """Select the most stable macOS codesigning identity available.

    Preference order:
      1. Explicit caller-provided identity (when non-empty).
      2. Installed ``Developer ID Application:`` certificate.
      3. Installed ``BamBuild Local Signing`` certificate.
      4. Installed ``Apple Development:`` certificate.
      5. Ad-hoc ``-`` fallback (with a stderr warning about CDHash/TCC resets).
    """
    if explicit_identity is not None and str(explicit_identity).strip():
        return str(explicit_identity).strip()

    identities = []
    try:
        proc = subprocess.run(
            ["/usr/bin/security", "find-identity", "-v", "-p", "codesigning"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            for line in (proc.stdout or "").splitlines():
                m = _IDENTITY_LINE_RE.match(line)
                if m:
                    identities.append(m.group(1))
    except OSError:
        identities = []

    for ident in identities:
        if ident.startswith("Developer ID Application:"):
            return ident
    for ident in identities:
        if ident == "BamBuild Local Signing":
            return ident
    for ident in identities:
        if ident.startswith("Apple Development:"):
            return ident

    print(
        "Warning: No stable codesigning certificate found; falling back to ad-hoc signing ('-'). "
        "Ad-hoc signing changes CDHash on rebuild and resets macOS 15+ Local Network TCC grants. "
        "Hint: create a self-signed Code Signing certificate named 'BamBuild Local Signing' in "
        "Keychain Access -> Certificate Assistant -> Create a Certificate.",
        file=sys.stderr,
    )
    return "-"


def build_app(
    dest_app,
    python_bin=None,
    repo_dir=None,
    bundle_id="com.bambuild.workspace",
    sign_identity=None,
    script_rel="workspace/server.py",
    app_name=None,
):
    dest_app = os.path.abspath(os.path.expanduser(dest_app))
    python_bin = os.path.abspath(os.path.expanduser(python_bin or resolve_default_python()))
    repo_dir = os.path.abspath(
        os.path.expanduser(repo_dir or os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    )
    if not os.path.isfile(python_bin):
        raise FileNotFoundError("Python binary not found: %s" % python_bin)
    if not os.access(python_bin, os.X_OK):
        raise PermissionError("Python binary is not executable: %s" % python_bin)

    script_str = os.path.expanduser(str(script_rel))
    script_path = (
        os.path.abspath(script_str)
        if os.path.isabs(script_str)
        else os.path.abspath(os.path.join(repo_dir, script_str))
    )
    if not os.path.isfile(script_path):
        raise FileNotFoundError("Target script not found: %s" % script_path)

    if not app_name:
        base = os.path.basename(dest_app.rstrip("/"))
        app_name = base[:-4] if base.endswith(".app") else (base or "BamBuild")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", app_name):
        raise ValueError("Invalid app bundle executable name: %r" % (app_name,))

    identity = discover_signing_identity(sign_identity)

    parent_dir = os.path.dirname(dest_app)
    os.makedirs(parent_dir, exist_ok=True)
    tag = "%d.%d.%s" % (os.getpid(), threading.get_ident(), uuid.uuid4().hex[:8])
    stage_app = "%s.%s.stage" % (dest_app, tag)
    old_app = "%s.%s.old" % (dest_app, tag)

    try:
        contents_dir = os.path.join(stage_app, "Contents")
        macos_dir = os.path.join(contents_dir, "MacOS")
        os.makedirs(macos_dir, exist_ok=True)

        stage_exe = os.path.join(macos_dir, app_name)
        with tempfile.TemporaryDirectory() as td:
            src_c = os.path.join(td, "launcher.c")
            with open(src_c, "w", encoding="utf-8") as fh:
                fh.write(_LAUNCHER_C)
            cmd = [
                "/usr/bin/clang",
                "-O2",
                "-Wall",
                "-Wextra",
                "-DDEFAULT_PYTHON=%s" % _c_string_literal(python_bin),
                "-DDEFAULT_REPO=%s" % _c_string_literal(repo_dir),
                "-DDEFAULT_SCRIPT=%s" % _c_string_literal(script_path),
                "-o",
                stage_exe,
                src_c,
            ]
            subprocess.run(cmd, check=True)
        os.chmod(stage_exe, 0o755)

        info = {
            "CFBundleDevelopmentRegion": "en",
            "CFBundleDisplayName": app_name,
            "CFBundleExecutable": app_name,
            "CFBundleIdentifier": bundle_id,
            "CFBundleInfoDictionaryVersion": "6.0",
            "CFBundleName": app_name,
            "CFBundlePackageType": "APPL",
            "CFBundleShortVersionString": "1.0.0",
            "CFBundleVersion": "1",
            "LSMinimumSystemVersion": "14.0",
            "LSUIElement": True,
            "NSLocalNetworkUsageDescription": (
                "BamBuild connects to your local Bambu Lab printers for live camera feeds, "
                "LAN discovery, and printer monitoring."
            ),
        }
        info_path = os.path.join(contents_dir, "Info.plist")
        with open(info_path, "wb") as fh:
            plistlib.dump(info, fh)

        codesign_cmd = ["/usr/bin/codesign", "--force", "--sign", identity]
        if identity != "-":
            codesign_cmd.extend(["--options", "runtime"])
        codesign_cmd.append(stage_app)
        subprocess.run(codesign_cmd, check=True)
        subprocess.run(
            ["/usr/bin/codesign", "--verify", "--strict", stage_app],
            check=True,
        )

        if os.path.lexists(dest_app):
            if _atomic_swap_darwin(stage_app, dest_app):
                # stage_app now holds the previous bundle; remove it cleanly
                shutil.rmtree(stage_app, ignore_errors=True)
            else:
                os.rename(dest_app, old_app)
                try:
                    os.rename(stage_app, dest_app)
                except Exception:
                    if os.path.lexists(old_app) and not os.path.lexists(dest_app):
                        os.rename(old_app, dest_app)
                    raise
                if os.path.lexists(old_app):
                    shutil.rmtree(old_app, ignore_errors=True)
        else:
            os.rename(stage_app, dest_app)
    except Exception:
        if os.path.lexists(stage_app):
            shutil.rmtree(stage_app, ignore_errors=True)
        raise

    lsregister = (
        "/System/Library/Frameworks/CoreServices.framework/Frameworks/"
        "LaunchServices.framework/Support/lsregister"
    )
    if os.path.isfile(lsregister):
        subprocess.run([lsregister, "-f", dest_app], check=False)

    exe_path = os.path.join(dest_app, "Contents", "MacOS", app_name)
    return {
        "app": dest_app,
        "executable": exe_path,
        "bundle_id": bundle_id,
        "sign_identity": identity,
        "script": script_path,
    }


def update_launchagent_plist(
    plist_path,
    app_exe,
    bundle_id,
    repo_dir,
    *,
    script_rel="workspace/server.py",
    default_args=None,
):
    plist_path = os.path.abspath(os.path.expanduser(plist_path))
    if not os.path.isfile(plist_path):
        raise FileNotFoundError("LaunchAgent plist not found: %s" % plist_path)
    with open(plist_path, "rb") as fh:
        data = plistlib.load(fh)

    app_exe_abs = os.path.abspath(os.path.expanduser(app_exe))
    app_basename = os.path.basename(app_exe_abs)
    norm_script = str(script_rel).replace("\\", "/").lstrip("/")
    old_args = list(data.get("ProgramArguments") or [])

    # Preserve all CLI flags after the script path (workspace/server.py or cloud/camera.py)
    extra_args = None
    script_suffixes = tuple(dict.fromkeys([norm_script, "workspace/server.py", "cloud/camera.py"]))
    for idx, arg in enumerate(old_args):
        norm_arg = str(arg).replace("\\", "/")
        if any(norm_arg == suf or norm_arg.endswith("/" + suf) for suf in script_suffixes):
            extra_args = old_args[idx + 1:]
            break
    if extra_args is None and len(old_args) >= 1:
        first = str(old_args[0]).replace("\\", "/")
        if first == app_exe_abs or first.endswith("/" + app_basename) or ".app/Contents/MacOS/" in first:
            extra_args = old_args[1:]
    if extra_args is None:
        if default_args is not None:
            extra_args = list(default_args)
        elif norm_script.endswith("cloud/camera.py"):
            extra_args = ["watch"]
        else:
            extra_args = ["--port", "8012"]

    data["ProgramArguments"] = [app_exe_abs] + list(extra_args)
    data["AssociatedBundleIdentifiers"] = [bundle_id]
    data["LimitLoadToSessionType"] = "Aqua"

    env = dict(data.get("EnvironmentVariables") or {})
    env.pop("BAMBUILD_PYTHON", None)
    env.pop("BAMBUILD_REPO", None)
    env["PYTHONPATH"] = os.path.abspath(os.path.expanduser(repo_dir))
    data["EnvironmentVariables"] = env

    tmp_path = "%s.tmp.%d.%d.%s" % (
        plist_path,
        os.getpid(),
        threading.get_ident(),
        uuid.uuid4().hex[:8],
    )
    try:
        with open(tmp_path, "wb") as fh:
            plistlib.dump(data, fh)
        os.replace(tmp_path, plist_path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return plist_path


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dest", default="~/Applications/BamBuild.app", help="Target .app bundle path")
    ap.add_argument("--name", default="", help="Executable/bundle display name (defaults to .app stem)")
    ap.add_argument("--python", default="", help="Python executable (defaults to canonical BamBuild venv)")
    ap.add_argument(
        "--repo",
        default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        help="BamBuild repo root",
    )
    ap.add_argument(
        "--script",
        default="workspace/server.py",
        help="Target Python script relative to --repo (e.g. workspace/server.py or cloud/camera.py)",
    )
    ap.add_argument("--bundle-id", default="com.bambuild.workspace", help="CFBundleIdentifier")
    ap.add_argument("--sign", default="", help="codesign identity (empty auto-discovers stable cert)")
    ap.add_argument("--update-launchagent", default="", help="Optional LaunchAgent plist path to update")
    args = ap.parse_args()

    python_bin = args.python or resolve_default_python()
    res = build_app(
        args.dest,
        python_bin=python_bin,
        repo_dir=args.repo,
        bundle_id=args.bundle_id,
        sign_identity=args.sign or None,
        script_rel=args.script,
        app_name=args.name or None,
    )
    print("Built:", res["app"])
    if args.update_launchagent:
        updated = update_launchagent_plist(
            args.update_launchagent,
            res["executable"],
            res["bundle_id"],
            args.repo,
            script_rel=args.script,
        )
        print("Updated LaunchAgent:", updated)


if __name__ == "__main__":
    main()
