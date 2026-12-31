#!/usr/bin/env python3
"""Build a minimal signed macOS `.app` bundle wrapper for the BamBuild workspace LaunchAgent.

On macOS 15+, background LaunchAgents running bare Homebrew CLI binaries (python/ffmpeg)
cannot trigger or appear in System Settings -> Privacy & Security -> Local Network (Apple TN3179).
Wrapping the workspace launcher in a proper `.app` bundle with a native Mach-O parent executable
(that stays alive via posix_spawn + waitpid and forwards SIGTERM/SIGINT cleanly), `CFBundleIdentifier`,
`LSUIElement`, and `NSLocalNetworkUsageDescription` lets macOS attribute Local Network permissions
to `BamBuild.app` properly.
"""
import argparse
import os
import plistlib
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

static volatile pid_t g_child = -1;

static void forward_signal(int sig) {
    pid_t c = g_child;
    if (c > 0) {
        kill(c, sig);
    }
}

int main(int argc, char **argv) {
    const char *py = getenv("BAMBUILD_PYTHON");
    const char *repo = getenv("BAMBUILD_REPO");
    if (!py || !py[0]) {
        py = DEFAULT_PYTHON;
    }
    if (!repo || !repo[0]) {
        repo = DEFAULT_REPO;
    }

    size_t server_len = strlen(repo) + strlen("/workspace/server.py") + 1;
    char *server_path = (char *)malloc(server_len);
    if (!server_path) {
        perror("malloc");
        return 1;
    }
    snprintf(server_path, server_len, "%s/workspace/server.py", repo);

    // Filter out macOS Finder -psn_* launch arguments if double-clicked
    char **child_argv = (char **)calloc((size_t)argc + 4, sizeof(char *));
    if (!child_argv) {
        free(server_path);
        perror("calloc");
        return 1;
    }
    int out_idx = 0;
    child_argv[out_idx++] = (char *)py;
    child_argv[out_idx++] = server_path;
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

    pid_t pid = -1;
    int rc = posix_spawn(&pid, py, NULL, NULL, child_argv, environ);
    free(child_argv);
    free(server_path);
    if (rc != 0) {
        fprintf(stderr, "BamBuild launcher failed to spawn %s: %s\n", py, strerror(rc));
        return 127;
    }
    g_child = pid;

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


def _c_string_literal(s):
    escaped = str(s).replace("\\", "\\\\").replace('"', '\\"')
    return '"%s"' % escaped


def build_app(dest_app, python_bin, repo_dir, bundle_id="com.bambuild.workspace", sign_identity="-"):
    dest_app = os.path.abspath(os.path.expanduser(dest_app))
    python_bin = os.path.abspath(os.path.expanduser(python_bin))
    repo_dir = os.path.abspath(os.path.expanduser(repo_dir))
    if not os.path.isfile(python_bin):
        raise FileNotFoundError("Python binary not found: %s" % python_bin)
    if not os.path.isfile(os.path.join(repo_dir, "workspace", "server.py")):
        raise FileNotFoundError("workspace/server.py not found under: %s" % repo_dir)

    contents_dir = os.path.join(dest_app, "Contents")
    macos_dir = os.path.join(contents_dir, "MacOS")
    os.makedirs(macos_dir, exist_ok=True)

    exe_path = os.path.join(macos_dir, "BamBuild")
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
            "-o", exe_path,
            src_c,
        ]
        subprocess.run(cmd, check=True)
    os.chmod(exe_path, 0o755)

    info = {
        "CFBundleDevelopmentRegion": "en",
        "CFBundleDisplayName": "BamBuild",
        "CFBundleExecutable": "BamBuild",
        "CFBundleIdentifier": bundle_id,
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": "BamBuild",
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

    subprocess.run(
        ["/usr/bin/codesign", "--force", "--deep", "--sign", sign_identity, dest_app],
        check=True,
    )

    lsregister = (
        "/System/Library/Frameworks/CoreServices.framework/Frameworks/"
        "LaunchServices.framework/Support/lsregister"
    )
    if os.path.isfile(lsregister):
        subprocess.run([lsregister, "-f", dest_app], check=False)

    return {"app": dest_app, "executable": exe_path, "bundle_id": bundle_id}


def update_launchagent_plist(plist_path, app_exe, bundle_id, python_bin, repo_dir):
    plist_path = os.path.abspath(os.path.expanduser(plist_path))
    if not os.path.isfile(plist_path):
        raise FileNotFoundError("LaunchAgent plist not found: %s" % plist_path)
    with open(plist_path, "rb") as fh:
        data = plistlib.load(fh)

    old_args = list(data.get("ProgramArguments") or [])
    # Preserve CLI flags after workspace/server.py (e.g. --port 8012)
    extra_args = []
    for idx, arg in enumerate(old_args):
        if str(arg).endswith("workspace/server.py"):
            extra_args = old_args[idx + 1:]
            break
    if not extra_args and len(old_args) >= 1 and str(old_args[0]).endswith("/BamBuild"):
        extra_args = old_args[1:]
    if not extra_args:
        extra_args = ["--port", "8012"]

    data["ProgramArguments"] = [app_exe] + extra_args
    data["AssociatedBundleIdentifiers"] = [bundle_id]
    env = dict(data.get("EnvironmentVariables") or {})
    env["BAMBUILD_PYTHON"] = os.path.abspath(os.path.expanduser(python_bin))
    env["BAMBUILD_REPO"] = os.path.abspath(os.path.expanduser(repo_dir))
    env.setdefault("PYTHONPATH", env["BAMBUILD_REPO"])
    data["EnvironmentVariables"] = env

    tmp_path = "%s.tmp.%d.%d.%s" % (plist_path, os.getpid(), threading.get_ident(), uuid.uuid4().hex[:8])
    with open(tmp_path, "wb") as fh:
        plistlib.dump(data, fh)
    os.replace(tmp_path, plist_path)
    return plist_path


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dest", default="~/Applications/BamBuild.app", help="Target .app bundle path")
    ap.add_argument("--python", default=sys.executable, help="Python executable for workspace/server.py")
    ap.add_argument("--repo", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))), help="BamBuild repo root")
    ap.add_argument("--bundle-id", default="com.bambuild.workspace", help="CFBundleIdentifier")
    ap.add_argument("--sign", default="-", help="codesign identity (default ad-hoc '-')")
    ap.add_argument("--update-launchagent", default="", help="Optional LaunchAgent plist path to update")
    args = ap.parse_args()

    res = build_app(args.dest, args.python, args.repo, bundle_id=args.bundle_id, sign_identity=args.sign)
    print("Built:", res["app"])
    if args.update_launchagent:
        updated = update_launchagent_plist(
            args.update_launchagent, res["executable"], res["bundle_id"], args.python, args.repo,
        )
        print("Updated LaunchAgent:", updated)


if __name__ == "__main__":
    main()
