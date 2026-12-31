# Pre-Proposal Evidence Packet: Cross-Platform Port & Tauri Desktop App

- **Packet revision:** `pkt-rev-2`
- **Decision record:** [cross-platform-tauri-decisions.json](file:///Users/dfrysinger/code/bambuild/docs/design/cross-platform-tauri-decisions.json) (`rev-2`)
- **Repository:** `/Users/dfrysinger/code/bambuild` (branch `main`, HEAD `98b19c9`)
- **Status:** Sealed architecture-neutral evidence packet (contains zero proposed mechanisms)

---

## 1. Direct User Statements & Authority Classification

All statements below are exact quotes from the user:

1. **`ev-000` (top-level):**
   > "lets do all that except the gui automation for linux or windows yet. tauri app sounds great, but lets oreserve the web view for remote access for mobile and desktops"
   - Context: Follow-up to the repository porting/packaging estimate. User asked to port BamBuild to Linux and Windows, wrap it in a Tauri desktop app with installers, preserve the web UI for remote mobile and desktop browser access, and defer GUI automation for Linux and Windows.

2. **`ev-001` (scoped):**
   - Question: How should the Tauri app expose the web server for remote mobile/desktop browser access? (Recommended: Default to `127.0.0.1:8012` with an in-app toggle to enable LAN access `0.0.0.0:8012`.)
   > "1 but with instructions or recommendations for running tailscale and warnings about other kinds of access"

3. **`ev-002` (scoped):**
   - Question: Window close & background behavior when closing the BamBuild desktop window? (Recommended: Keep running in the system tray when the window closes so mobile/remote access stays live until you click Quit in the tray.)
   > "(Recommended) Keep running in the system tray when the window closes so mobile/remote access stays live until you click Quit in the tray"

4. **`ev-003` (scoped):**
   - Question: Cloud print sending on Windows & Linux without GUI automation yet?
   > "(Recommended) Slice normally, save the .gcode.3mf, and open it in Bambu Studio / Bambu Connect with a clear prompt to click Send there (LAN-mode printers still print directly)"

5. **`ev-004` (scoped):**
   - Question: Installers, ffmpeg, and signing for cross-platform GitHub Actions release builds? (Recommended: Unsigned CI installers now with ready-to-enable signing hooks, and detect system ffmpeg instead of inflating installers by ~40 MB.)
   > "couldnt we do 1 but also the installer installs ffmpeg if needed?"

6. **`ev-005` (top-level):**
   - Context: Follow-up clarification on workflow and Phase 2 GUI automation:
   > "please use development loop skill for this work
   > also to be clear i want to add gui automation for linux and windows soon this is just phase 1 so lets not close that door with this architecture"

---

## 2. End User's Job & Observable Success Outcomes

- **End user:** A 3D-printing owner running macOS, Windows, or Linux who wants to install BamBuild as a normal desktop application (via an OS installer), work in the desktop window, and also open the same BamBuild web UI remotely from their phone or another desktop browser (especially over Tailscale, with an opt-in LAN mode if they choose).
- **Observable capabilities required across macOS, Windows, and Linux:**
  1. Install and launch BamBuild from a native OS installer without manually creating Python virtualenvs or `launchd` plists.
  2. Discover and invoke Bambu Studio, OrcaSlicer, and custom slicer forks for headless CLI slicing and profile/filament introspection on macOS, Windows, and Linux.
  3. Keep the local BamBuild web UI reachable from mobile/desktop browsers after closing the desktop window (tray-resident until explicit Quit), defaulting to `127.0.0.1:8012` with Tailscale guidance and an opt-in LAN toggle (`0.0.0.0:8012`) carrying explicit security warnings.
  4. Print directly to LAN-mode Bambu printers on all three OSes; on macOS keep existing unattended `gui/` automation for cloud-mode printers; on Windows and Linux slice and hand off `.gcode.3mf` to Bambu Studio or Bambu Connect with a clear user prompt to click Send.
  5. Stream LAN `:6000` TLS JPEG and `:322` RTSPS cameras (with `ffmpeg` installed automatically when the installer supports it, or guided/installed on demand if missing).
  6. Keep all existing macOS behavior (including existing `launchd` services, Apple Vision OCR/GUI automation, and `bin/run-tests`) working with zero regressions.

---

## 3. Existing Repository Evidence & Hard Boundaries

### 3.1 Runtime dependencies (`requirements.txt`)
- Cross-platform Python deps: **Python stdlib + `Pillow>=10.0`** (`requirements.txt:1`).
- macOS-only deps: `pyobjc-framework-Quartz`, `pyobjc-framework-Cocoa`, `pyobjc-framework-ApplicationServices`, `pyobjc-framework-Vision` (`requirements.txt:2-5`, already gated on `sys_platform == "darwin"`).
- External tools used at runtime:
  - Bambu Studio and/or OrcaSlicer CLI binary (user-installed).
  - `ffmpeg` binary (required for `:322` RTSPS camera decoding on X1/H2/P3 printers; `:6000` TLS JPEG on P1S/A1 uses pure Python sockets).
- Local build environment verified on host Mac: `rustc 1.100.1`, `cargo`, `node v26.15.0`, `npm`, `npx`, `uv`, `python3`, `ffmpeg`.

### 3.2 Existing cross-platform CI (`/.github/workflows/ci.yml`)
- `test` job already runs `python bin/run-tests` (`BAM_SKIP_LIVE_CLI=1`) on `ubuntu-latest` (Python 3.12, Node 22, Deno 2).
- `playwright-e2e` job already runs `tests/e2e_cloud_multi_model.mjs` and `tests/e2e_user_journeys.mjs` on `ubuntu-latest` with `ffmpeg`.
- `macos-vision-ocr` job runs `tests/test_arch_guards.py`, `tests/test_build_macos_app.py`, `tests/test_ocr_ui.py`, `tests/test_screens.py`, and `tests/test_gui_adversarial.py` on `macos-latest`.

### 3.3 Observed macOS-coupled code sites in the repository
1. **Slicer discovery & paths:**
   - `bambu_core/slicer_engines.py`: hardcodes `/Applications/OrcaSlicer.app`, `~/Applications`, `.app/Contents/MacOS`, and `plistlib` `Info.plist` lookup.
   - `bambu_core/bambu_profiles.py:13`: `DEFAULT_APP_PATH = os.environ.get("BSGUI_APP") or "/Applications/BambuStudio.app"`.
   - `gui/slicer.py:28-29`: hardcodes `/Applications/BambuStudio.app` and `Contents/MacOS/BambuStudio`.
   - `workspace/filaments.py:379-385`: hardcodes `~/Library/Application Support/BambuStudio` and `/Applications/BambuStudio.app/Contents/Resources/profiles/BBL/filament`.
   - `workspace/cli_bridge.py:532`: `--app-path` help assumes macOS `.app` bundle.
2. **State, logs, and camera cache paths:**
   - Most state already uses `~/.bambuild/...` and `~/.config/bambuild/...` (cross-platform via `os.path.expanduser`), **except**:
     - `workspace/client.py:101`: `~/Library/Application Support/printer-gateway`
     - `cloud/camera.py:51-53`: `~/Library/Application Support/printer-gateway/camera`
     - `cloud/status_store.py`: check for macOS-specific default paths.
3. **Security & filesystem boundaries:**
   - `workspace/http_routes.py:47-128`: path-traversal & sensitive-file containment allowlist (`~/.bambuild` restricted subdirs, blocks reading `~/.bambuild/printers.json`, `ha-creds.json`, etc.).
   - `workspace/printers.py:1241-1243`, `workspace/sidecar_sensors.py`: writes credential/config files with `os.chmod(..., 0o600)` (no-op for owner-only ACL enforcement on Windows NTFS).
   - `workspace/server.py`: HTTP server has **no authentication layer** today; relies on `--host 127.0.0.1` binding (plus Tailscale Serve for remote HTTPS). Exposing `0.0.0.0:8012` makes the full API (including file browsing within allowed roots, slicing, printer controls, and print dispatch) accessible to any device on the local network.
   - `bambu_core/slicer_engines.py:45-90`: security boundary (`_allowed_slicer_roots`, `_is_safe_exe_basename`, realpath containment) prevents arbitrary binary execution when registering custom slicer engines via REST/CLI/MCP.
4. **macOS-only GUI automation & packaging:**
   - `gui/ax.py`, `gui/bsapp.py`, `gui/device.py`, `gui/bambu_connect.py`, `gui/printjob.py`, `gui/i18n.py`, `gui/ocr_ui.py`, `gui/server.py`: use `Quartz`, `ApplicationServices`, `Vision`, `AppKit`, and `/usr/bin/osascript`.
   - `workspace/print_pipeline.py`: routes LAN-mode printers to `cloud/lan_printer.py` and cloud-mode printers to `bsgui` (`gui/printjob.py` / `gui/bambu_connect.py`).
   - `scripts/build_macos_app.py`, `scripts/install.sh`, `launchd/*.plist.in`: macOS-only LaunchAgent + `.app` Local Network wrapper (TN3179).
5. **Process/signal handling:**
   - `workspace/server.py:4073`: already guards `getattr(signal, "SIGHUP", None)`, handles `SIGTERM`/`SIGINT`.
   - `workspace/server.py:65`: `DEFAULT_PORT = 8012`, `--host` defaults to `127.0.0.1`.

### 3.4 Known platform constraints
- **WebView rendering engines under Tauri v2:** macOS uses WKWebView, Windows uses Chromium-based WebView2, Linux uses WebKitGTK (which can have WebGL2 / DMA-BUF driver sensitivity on some NVIDIA/Wayland setups unless tested or configured).
- **Installer capabilities for `ffmpeg`:**
  - Linux `.deb` supports package metadata (`Recommends:` / `Depends: ffmpeg`) handled natively by `apt`.
  - Linux `.AppImage` is a self-contained single file and cannot invoke `apt`/`dnf` during "install".
  - Windows NSIS `.exe` supports custom installer hooks (can check `PATH` and run `winget` or optional download step during install); `.msi` (WiX) is more restricted for interactive network downloads.
  - macOS drag-to-Applications `.dmg` cannot run arbitrary install scripts (Apple security restriction); runtime detection + in-app guided/one-click install is required if `ffmpeg` is absent.
- **OS signing & SmartScreen/Gatekeeper:** Unsigned installers work for direct distribution/testing but trigger macOS Gatekeeper and Windows SmartScreen prompts until Developer ID / Windows code-signing secrets are configured in CI.
- **Existing macOS `launchd` coexistence:** Existing macOS users (including the developer's Mac) may already have `com.bambuild.workspace` running via `launchd` on `127.0.0.1:8012`.

---

## 4. Open Unknowns to Verify Before / During Design
- Does `cloud/status_store.py` or `cloud/bambu_cloud.py` or `cloud/lan_printer.py` have any macOS-only paths, POSIX-only `fcntl`/`termios`/socket options, or `openssl` subprocess calls?
- How does `workspace/print_pipeline.py` currently guard non-darwin imports of `gui/` modules?
- What is the cleanest way to bundle Python + `Pillow` + BamBuild source with Tauri v2 across macOS, Windows, and Linux without breaking `bin/run-tests` or `scripts/build_macos_app.py`?
