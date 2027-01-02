#!/usr/bin/env bash
# BamBuild one-command installer (idempotent, cross-platform, macOS LaunchAgents aware).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

DRY_RUN=0
SKIP_LAUNCHAGENTS=0
FORCE=0
VENV_DIR="${HOME}/.bambuild/venv"

usage() {
  cat <<'EOF'
Usage: scripts/install.sh [options]

Options:
  --dry-run             Print planned actions without modifying the filesystem
  --venv <dir>          Path to Python virtual environment (default: ~/.bambuild/venv)
  --skip-launchagents   Skip rendering macOS launchd/*.plist.in templates
  --force               Overwrite existing ~/Library/LaunchAgents/com.bambuild.*.plist files
  -h, --help            Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --venv)
      if [[ $# -lt 2 ]]; then
        echo "Error: --venv requires a directory argument" >&2
        exit 2
      fi
      VENV_DIR="$2"
      shift 2
      ;;
    --venv=*)
      VENV_DIR="${1#*=}"
      shift
      ;;
    --skip-launchagents)
      SKIP_LAUNCHAGENTS=1
      shift
      ;;
    --force)
      FORCE=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

# Expand leading tilde if passed unexpanded
if [[ "${VENV_DIR}" == "~"* ]]; then
  VENV_DIR="${HOME}${VENV_DIR#\~}"
fi

log() {
  printf '%s\n' "$*"
}

run_cmd() {
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    printf '[dry-run]'
    printf ' %q' "$@"
    printf '\n'
  else
    "$@"
  fi
}

# 1. Validate python3 >= 3.10
PYTHON_BIN="$(command -v python3 || true)"
if [[ -z "${PYTHON_BIN}" ]]; then
  echo "Error: python3 not found in PATH. Please install Python 3.10+ first." >&2
  exit 1
fi

if ! "${PYTHON_BIN}" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
  PY_VER="$("${PYTHON_BIN}" -c 'import sys; print(".".join(map(str, sys.version_info[:3])))')"
  echo "Error: Python 3.10+ is required (found ${PY_VER} at ${PYTHON_BIN})." >&2
  exit 1
fi

PY_VER="$("${PYTHON_BIN}" -c 'import sys; print(".".join(map(str, sys.version_info[:3])))')"
OS_NAME="$(uname -s)"

log "BamBuild Installer"
log "  Repo:   ${REPO_ROOT}"
log "  OS:     ${OS_NAME}"
log "  Python: ${PYTHON_BIN} (${PY_VER})"
log "  Venv:   ${VENV_DIR}"
if [[ "${DRY_RUN}" -eq 1 ]]; then
  log "  Mode:   DRY RUN (no files will be modified)"
fi

# 2. Create state and config directories with secure permissions
STATE_DIR="${HOME}/.bambuild"
CONFIG_DIR="${HOME}/.config/bambuild"
run_cmd mkdir -p "${STATE_DIR}" "${CONFIG_DIR}"
run_cmd chmod 700 "${CONFIG_DIR}"

# 3. Create or update virtual environment and install dependencies
VENV_PYTHON="${VENV_DIR}/bin/python"
VENV_PIP="${VENV_DIR}/bin/pip"

if [[ ! -x "${VENV_PYTHON}" ]]; then
  log "Creating Python virtual environment at ${VENV_DIR}..."
  run_cmd "${PYTHON_BIN}" -m venv "${VENV_DIR}"
elif ! "${VENV_PYTHON}" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
  OLD_VENV_VER="$("${VENV_PYTHON}" -c 'import sys; print(".".join(map(str, sys.version_info[:3])))' 2>/dev/null || echo "unknown")"
  log "Existing virtual environment at ${VENV_DIR} uses Python ${OLD_VENV_VER} (< 3.10); rebuilding with ${PYTHON_BIN} (${PY_VER})..."
  run_cmd "${PYTHON_BIN}" -m venv --clear "${VENV_DIR}"
else
  log "Using existing virtual environment at ${VENV_DIR}"
fi

REQ_FILE="${REPO_ROOT}/requirements.txt"
if [[ -f "${REQ_FILE}" ]]; then
  log "Installing Python dependencies from requirements.txt..."
  run_cmd "${VENV_PIP}" install --upgrade pip
  run_cmd "${VENV_PIP}" install -r "${REQ_FILE}"
else
  echo "Warning: requirements.txt not found at ${REQ_FILE}; skipping pip install" >&2
fi

# 4. macOS LaunchAgents template rendering
if [[ "${OS_NAME}" == "Darwin" && "${SKIP_LAUNCHAGENTS}" -eq 0 ]]; then
  LAUNCH_SRC_DIR="${REPO_ROOT}/launchd"
  LAUNCH_DST_DIR="${HOME}/Library/LaunchAgents"
  LOGS_DIR="${HOME}/Library/Logs"

  if [[ -d "${LAUNCH_SRC_DIR}" ]]; then
    run_cmd mkdir -p "${LAUNCH_DST_DIR}" "${LOGS_DIR}"

    if [[ -x "${VENV_PYTHON}" ]]; then
      PROBE_PY="${VENV_PYTHON}"
    else
      PROBE_PY="${PYTHON_BIN}"
    fi

    VENV_SITE_PACKAGES="$("${PROBE_PY}" -c '
import os, sys, sysconfig
venv = sys.argv[1]
ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
cand = os.path.join(venv, "lib", ver, "site-packages")
print(sysconfig.get_paths().get("purelib") if os.path.abspath(sys.prefix) == os.path.abspath(venv) else cand)
' "${VENV_DIR}")"

    PYTHON_APP_EXECUTABLE="$("${PROBE_PY}" -c '
import os, sys
base = os.path.realpath(sys.base_prefix)
cands = [
    os.path.join(base, "Resources", "Python.app", "Contents", "MacOS", "Python"),
    os.path.join(os.path.dirname(base), "Resources", "Python.app", "Contents", "MacOS", "Python"),
]
for c in cands:
    if os.path.isfile(c) and os.access(c, os.X_OK):
        print(c)
        sys.exit(0)
print(sys.argv[1])
' "${VENV_PYTHON}")"

    log "Rendering macOS LaunchAgents into ${LAUNCH_DST_DIR}..."
    CHANGED_SVCS=" "
    for tpl in "${LAUNCH_SRC_DIR}"/*.plist.in; do
      [[ -f "${tpl}" ]] || continue
      base="$(basename "${tpl}" .plist.in)"
      dest="${LAUNCH_DST_DIR}/com.bambuild.${base}.plist"

      if [[ -e "${dest}" && "${FORCE}" -eq 0 ]]; then
        if [[ "${base}" == "workspace" ]] \
          && grep -qF "${HOME}/Applications/BamBuild.app/Contents/MacOS/BamBuild" "${dest}" 2>/dev/null \
          && grep -qF "<string>com.bambuild.workspace</string>" "${dest}" 2>/dev/null; then
          if [[ "${DRY_RUN}" -eq 1 ]]; then
            log "  [dry-run] migrate legacy ${dest} (BamBuild.app -> BamBuildWorkspace.app)"
            continue
          fi
          log "  [migrate] ${dest} (updating legacy BamBuild.app -> BamBuildWorkspace.app)"
        elif "${PYTHON_BIN}" - "${dest}" <<'PYEOF'
import os, plistlib, subprocess, sys

dest = sys.argv[1]
try:
    with open(dest, "rb") as fh:
        data = plistlib.load(fh)
    prog = data.get("ProgramArguments") or []
    exe = str(prog[0]) if prog else ""
    base_name = os.path.basename(exe).lower()
    if exe and ("python" in base_name) and os.path.isfile(exe) and os.access(exe, os.X_OK):
        r = subprocess.run(
            [exe, "-c", "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        if r.returncode != 0:
            sys.exit(0)  # Needs automatic upgrade from Python < 3.10
except Exception:
    pass
sys.exit(1)
PYEOF
        then
          if [[ "${DRY_RUN}" -eq 1 ]]; then
            log "  [dry-run] upgrade ${dest} (Python < 3.10 -> ${VENV_PYTHON})"
            continue
          fi
          log "  [upgrade] ${dest} (upgrading Python < 3.10 -> ${VENV_PYTHON})"
        else
          log "  [keep]   ${dest} (already exists; pass --force to overwrite)"
          continue
        fi
      fi

      if [[ "${DRY_RUN}" -eq 1 ]]; then
        log "  [dry-run] render ${tpl} -> ${dest}"
        if [[ "${base}" == "workspace" || "${base}" == "camera" ]]; then
          if [[ "${base}" == "workspace" ]]; then
            APP_DEST="${HOME}/Applications/BamBuildWorkspace.app"
            APP_BUNDLE_ID="com.bambuild.workspace"
          else
            APP_DEST="${HOME}/Applications/BamBuildCamera.app"
            APP_BUNDLE_ID="com.bambuild.camera"
          fi
          if /usr/bin/xcrun --find clang >/dev/null 2>&1 && [[ -x "/usr/bin/codesign" && -f "${REPO_ROOT}/scripts/build_macos_app.py" ]]; then
            log "  [dry-run] build ${APP_DEST} (${APP_BUNDLE_ID}) and update ${dest}"
          fi
        fi
        continue
      fi

      tmp_plist="$(mktemp "${LAUNCH_DST_DIR}/.com.bambuild.${base}.plist.XXXXXX")"
      if ! "${PYTHON_BIN}" - "${tpl}" "${tmp_plist}" "${VENV_PYTHON}" "${REPO_ROOT}" "${HOME}" "${VENV_SITE_PACKAGES}" "${PYTHON_APP_EXECUTABLE}" <<'PYEOF'
import plistlib, re, sys
from xml.sax.saxutils import escape as xml_escape

src, tmp_dst, venv_py, repo, home, site_pkgs, py_app = sys.argv[1:8]
with open(src, "r", encoding="utf-8") as fh:
    text = fh.read()

replacements = {
    "@@PYTHON@@": xml_escape(venv_py),
    "@@VENV_PYTHON@@": xml_escape(venv_py),
    "@@REPO@@": xml_escape(repo),
    "@@HOME@@": xml_escape(home),
    "@@VENV_SITE_PACKAGES@@": xml_escape(site_pkgs),
    "@@PYTHON_APP_EXECUTABLE@@": xml_escape(py_app),
}
for k, v in replacements.items():
    text = text.replace(k, v)

leftover = re.findall(r"@@[A-Z0-9_]+@@", text)
if leftover:
    raise SystemExit(f"Unrendered template placeholders in {src}: {sorted(set(leftover))}")

try:
    plistlib.loads(text.encode("utf-8"))
except Exception as exc:
    raise SystemExit(f"Rendered plist {src} is invalid XML/plist: {exc}")

with open(tmp_dst, "w", encoding="utf-8") as fh:
    fh.write(text)
PYEOF
      then
        rm -f "${tmp_plist}"
        exit 1
      fi

      if [[ "${base}" == "workspace" || "${base}" == "camera" ]]; then
        if [[ "${base}" == "workspace" ]]; then
          # Use BamBuildWorkspace.app (not BamBuild.app) so the LaunchAgent wrapper
          # never collides with the Tauri desktop app installed at /Applications/BamBuild.app.
          APP_DEST="${HOME}/Applications/BamBuildWorkspace.app"
          APP_NAME="BamBuildWorkspace"
          APP_BUNDLE_ID="com.bambuild.workspace"
          APP_SCRIPT="workspace/server.py"
        else
          APP_DEST="${HOME}/Applications/BamBuildCamera.app"
          APP_NAME="BamBuildCamera"
          APP_BUNDLE_ID="com.bambuild.camera"
          APP_SCRIPT="cloud/camera.py"
        fi
        printf -v RETRY_CMD '%q %q --dest %q --name %q --python %q --repo %q --script %q --bundle-id %q --update-launchagent %q' \
          "${PYTHON_BIN}" "${REPO_ROOT}/scripts/build_macos_app.py" "${APP_DEST}" "${APP_NAME}" "${VENV_PYTHON}" "${REPO_ROOT}" "${APP_SCRIPT}" "${APP_BUNDLE_ID}" "${dest}"
        if /usr/bin/xcrun --find clang >/dev/null 2>&1 && [[ -x "/usr/bin/codesign" && -f "${REPO_ROOT}/scripts/build_macos_app.py" ]]; then
          if "${PYTHON_BIN}" "${REPO_ROOT}/scripts/build_macos_app.py" \
            --dest "${APP_DEST}" \
            --name "${APP_NAME}" \
            --python "${VENV_PYTHON}" \
            --repo "${REPO_ROOT}" \
            --script "${APP_SCRIPT}" \
            --bundle-id "${APP_BUNDLE_ID}" \
            --update-launchagent "${tmp_plist}"; then
            mv -f "${tmp_plist}" "${dest}"
            CHANGED_SVCS="${CHANGED_SVCS}${base} "
            log "  [wrap]   ${dest} -> ${APP_DEST}"
          else
            if [[ -e "${dest}" ]] && grep -q '\.app/Contents/MacOS/' "${dest}" 2>/dev/null; then
              rm -f "${tmp_plist}"
              echo "Warning: failed to build/sign ${APP_DEST}; preserving existing wrapped ${dest}. Retry with: ${RETRY_CMD}" >&2
            else
              mv -f "${tmp_plist}" "${dest}"
              CHANGED_SVCS="${CHANGED_SVCS}${base} "
              echo "Warning: failed to build/sign ${APP_DEST}; installed plain ${dest}. Retry with: ${RETRY_CMD}" >&2
            fi
          fi
        else
          if [[ -e "${dest}" ]] && grep -q '\.app/Contents/MacOS/' "${dest}" 2>/dev/null; then
            rm -f "${tmp_plist}"
            echo "Warning: clang/codesign unavailable; preserving existing wrapped ${dest}. Retry with: ${RETRY_CMD}" >&2
          else
            mv -f "${tmp_plist}" "${dest}"
            CHANGED_SVCS="${CHANGED_SVCS}${base} "
            echo "Warning: clang/codesign unavailable; installed plain ${dest}. Retry with: ${RETRY_CMD}" >&2
          fi
        fi
      else
        mv -f "${tmp_plist}" "${dest}"
        CHANGED_SVCS="${CHANGED_SVCS}${base} "
        log "  [write]  ${dest}"
      fi
    done

    for svc in workspace bsgui cloud-status camera sim-farm daily-selftest; do
      plist="${LAUNCH_DST_DIR}/com.bambuild.${svc}.plist"
      label="gui/${UID}/com.bambuild.${svc}"
      if [[ "${DRY_RUN}" -eq 1 ]]; then
        log "  [dry-run] ensure ${label} loaded (${plist})"
      elif [[ -f "${plist}" ]]; then
        svc_loaded=0
        if launchctl print "${label}" >/dev/null 2>&1; then
          svc_loaded=1
        fi
        if [[ "${svc_loaded}" -eq 1 && "${CHANGED_SVCS}" != *" ${svc} "* ]]; then
          log "  [running] ${plist} (unchanged; leaving active agent running)"
          continue
        fi
        if [[ "${svc_loaded}" -eq 1 ]]; then
          log "  [reload] ${plist}"
          launchctl bootout "${label}" 2>/dev/null || launchctl bootout "gui/${UID}" "${plist}" 2>/dev/null || true
          # Wait up to 10s for graceful service teardown before re-bootstrapping
          waited=0
          while launchctl print "${label}" >/dev/null 2>&1 && [[ "${waited}" -lt 50 ]]; do
            sleep 0.2
            waited=$((waited + 1))
          done
        else
          log "  [load]   ${plist}"
        fi
        bootstrapped=0
        for attempt in 1 2 3 4 5; do
          if launchctl bootstrap "gui/${UID}" "${plist}" 2>/dev/null; then
            bootstrapped=1
            break
          fi
          sleep 0.4
        done
        if [[ "${bootstrapped}" -ne 1 ]]; then
          echo "Warning: launchctl bootstrap failed for ${plist} (retry manually: launchctl bootstrap gui/\${UID} ${plist})" >&2
        fi
      fi
    done
  fi
fi

# 5. Post-install summary
log ""
log "BamBuild installation complete!"
log "  Workspace URL:  http://127.0.0.1:8012"
log "  First-run setup: Open http://127.0.0.1:8012 -> Printers -> '+ Add Printer'"
log "  Start manually: ${VENV_PYTHON} ${REPO_ROOT}/workspace/server.py --port 8012"
if [[ "${OS_NAME}" == "Darwin" && "${SKIP_LAUNCHAGENTS}" -eq 0 ]]; then
  log ""
  log "macOS LaunchAgents (CLI/agent background services):"
  log "  Start Workspace service (127.0.0.1:8012):"
  log "    launchctl bootstrap gui/\$UID ~/Library/LaunchAgents/com.bambuild.workspace.plist"
  log "  Start Bambu Studio GUI bridge (bsgui, 127.0.0.1:8011 — one-click printing on macOS):"
  log "    launchctl bootstrap gui/\$UID ~/Library/LaunchAgents/com.bambuild.bsgui.plist"
  log "    Note: Grant Accessibility & Screen Recording (TCC) permission to Python.app in"
  log "    System Settings -> Privacy & Security so bsgui can drive Bambu Studio."
  if [[ -d "/Applications/BamBuild.app" ]]; then
    log "  Desktop app detected at /Applications/BamBuild.app:"
    log "    BamBuild.app will automatically attach to running LaunchAgents (workspace & bsgui)."
  fi
fi
