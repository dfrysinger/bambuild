# Design Work Order: Cross-Platform Linux/Windows Port & Tauri v2 Desktop App (Phase 1)

- **Document revision:** `design-rev-5` *(final closure of `R2-02` externally-managed gate release & `R2-03` line-194 consistency)*
- **Lane:** **Critical** *(crosses network-exposure boundary via opt-in `0.0.0.0:8012` binding on an unauthenticated local HTTP server, host path/slicer-root containment across OSes, and optional `ffmpeg` installation)*
- **Decision record:** [cross-platform-tauri-decisions.json](file:///Users/dfrysinger/code/bambuild/docs/design/cross-platform-tauri-decisions.json) (`rev-2`, events `ev-000`–`ev-005`)
- **Pre-proposal evidence packet:** [cross-platform-tauri-evidence-packet.md](file:///Users/dfrysinger/code/bambuild/docs/design/cross-platform-tauri-evidence-packet.md) (`pkt-rev-2`)
- **Constraint challenge record:** [cross-platform-tauri-challenge.md](file:///Users/dfrysinger/code/bambuild/docs/design/cross-platform-tauri-challenge.md)
- **Reframe status:** `CLEAR` *(evidence: Pass 1 independent challenger verified `cloud/`, `bambu_core/`, `workspace/`, and `gui/slicer.py` are pure Python stdlib + `Pillow`, `workspace/printers.py:send_print()` already isolates GUI automation behind HTTP `bsgui_url`, and Tauri v2 can point directly at `http://127.0.0.1:8012` without duplicating the frontend or widening CSRF)*

---

## 1. Objective & Non-Goals

### Objective
Port BamBuild's workspace server, slicer discovery, LAN printing, camera streaming, and cloud print handoff to run cleanly on Windows, Linux, and macOS, wrapped in a tray-resident Tauri v2 desktop application with native installers that preserves remote mobile/desktop web access and keeps the existing `bsgui` HTTP contract ready for Phase 2 Windows/Linux GUI automation.

### Non-Goals
- **No Windows or Linux unattended GUI automation in Phase 1** (`ev-000`, `ev-005`): We do **not** implement Windows UI Automation (`pywinauto`/Win32 OCR) or Linux X11/Wayland automation in this change. Phase 1 preserves the existing `bsgui_url` HTTP `POST /action` seam untouched so Phase 2 GUI drivers drop right in.
- **No frontend framework rewrite or Tauri IPC API mirror:** We do **not** rewrite `workspace/web/` into React/Vite/TypeScript, serve the UI from `tauri://localhost`, or duplicate REST/SSE endpoints as Tauri commands. Both the desktop window and remote mobile/desktop browsers load the exact same web UI from `workspace/server.py`.
- **No built-in user-account, OAuth, mTLS, or reverse-proxy layer:** Safe remote access uses Tailscale Serve over loopback (`127.0.0.1:8012`). The opt-in `0.0.0.0:8012` LAN toggle is a deliberate owner grant accompanied by explicit security warnings (`ev-001`), not a new auth server.
- **No bundled `ffmpeg` binary inside installers** (`ev-004`): Installers stay lean by using OS-native installation paths (`.deb` `Recommends: ffmpeg`, Windows NSIS optional `winget` hook, and runtime detection + guided/one-click install for macOS/AppImage) instead of bundling ~40 MB static `ffmpeg` binaries.
- **No live paid code-signing certificates wired in today** (`ev-004`): CI builds unsigned installers with clean environment-variable hooks ready for Apple Developer ID and Windows signing certificates when supplied later.
- **No replacement of macOS `launchd` or `scripts/build_macos_app.py`:** Existing macOS headless LaunchAgent setups (`com.bambuild.workspace`, `bsgui`, `camera`) keep working identically; Tauri attaches to an already-running local server instead of taking over or migrating `launchd` plists.

---

## 2. Classification, Trust Boundaries, Rollback & Fail-Closed Evidence

**Lane:** **Critical** (systemic cross-component port + security/fail-closed boundaries).

### Caller & Trust-Boundary Classification
- **Deliberate owner grants are allowed** (no external policy prohibits the machine owner from exposing BamBuild on their own LAN).
- **Trusted owner actions vs untrusted actors (classified per operation):**
  1. **Bind host (`127.0.0.1` vs `0.0.0.0`)** — *Owner-controlled setting (`ev-001`), direct-loopback-only mutation.* Default is fail-closed to `127.0.0.1:8012`. Switching to `0.0.0.0:8012` requires an explicit local toggle (`POST /api/desktop/network`) guarded by `_require_direct_loopback()` checking **all three**: (a) `client_address[0] in ("127.0.0.1", "::1")`, (b) no `X-Forwarded-For` / `X-Forwarded-Host` / `Forwarded` headers, and (c) parsed `Host` header hostname strictly in `("127.0.0.1", "localhost", "::1")` (returning HTTP `403` otherwise — blocking LAN peers, Tailscale Serve proxied browsers, and DNS-rebinding web pages). Also requires explicit acknowledgement of the LAN security warning and rejects with HTTP `409 Conflict` if `HUB.print_orch.has_active_job()` is `True`.
  2. **Host filesystem routes (`workspace/http_routes.py:validate_host_path` & `fs_list`)** — *Untrusted actor boundary* (remote LAN/proxied callers or malformed HTTP/browser/agent requests). Protected assets: SSH/AWS/cloud keys, `~/.netrc`, `~/.git-credentials`, `~/.kube`, `~/.docker`, `~/.bambuild/printers.json`, `ha-creds.json`, Bambu Cloud tokens, and OS credential/system folders (`%APPDATA%\Microsoft\Credentials`, `%LOCALAPPDATA%\Microsoft`, `C:\Windows`, `/etc`, `/proc`). Must remain fail-closed (HTTP `403`) on all OSes using `os.path.realpath` + `os.path.commonpath` with `case_insensitive=(os.name == "nt")` in `_is_within_root`. **Unified remote caller classification:** treat a caller as remote whenever `client_address[0] not in ("127.0.0.1", "::1")` **or** any proxy forwarding header (`X-Forwarded-For`, `X-Forwarded-Host`, `Forwarded`) is present. For remote callers: (a) restrict `validate_host_path` strictly to `~/.bambuild/work`, `~/.bambuild/uploads`, `~/.bambuild/downloads`, `~/.bambuild/handoff`, explicit `BAM_ALLOWED_ROOTS`, and the exact loaded project/plate files (a loaded project's parent directory is admitted only if it is strictly deeper than `$HOME`, never `$HOME` itself — so opening `~/part.3mf` never exposes sibling home files via `/api/project/aux`), and (b) in `fs_list`, validate the default target for remote callers (falling back to `~/.bambuild/uploads` instead of `$HOME`, and omitting `$HOME` browse presets).
  3. **Custom slicer registration (`bambu_core/slicer_engines.py`)** — *Untrusted actor boundary* (remote HTTP/LAN/MCP callers). Protected asset: arbitrary host binary execution. Disallowed operation: registering arbitrary executables or system shells/interpreters as a "custom slicer". Must enforce **both**: (a) OS-allowed slicer roots (`darwin`: `/Applications`, `~/Applications`; `win32`: `%ProgramFiles%`, `%ProgramFiles(x86)%`, `%LOCALAPPDATA%\Programs`; `linux`: `/usr/bin`, `/usr/local/bin`, `/opt`, `/var/lib/flatpak`, `~/.local/bin`, `~/Applications`; plus explicit `BAMBUILD_ALLOWED_SLICER_ROOTS` env override) with realpath containment, **and** (b) strict slicer executable/bundle identity matching (on macOS `.app/Contents/MacOS/<exe>`; on Linux/Windows require basename/bundle match for Bambu/Orca slicer binaries such as `bambu-studio`, `orca-slicer`, `*bambu*`, `*orca*`, `*slicer*`, or `.AppImage`/Flatpak slicer IDs, explicitly rejecting shells/interpreters like `sh`, `bash`, `zsh`, `python*`, `cmd.exe`, `powershell.exe`, `pwsh.exe`, `perl`, `node`).
  4. **Same-origin CSRF guard (`workspace/http_routes.py:_check_origin`)** — *Untrusted web origin boundary.* Because Tauri loads `http://127.0.0.1:8012` directly, `_check_origin()` remains active with zero wildcard CORS widening.
  5. **Optional `ffmpeg` installation (`ev-004`)** — *Untrusted network/supply-chain & remote-actor boundary.* `POST /api/desktop/install-ffmpeg` is guarded by `_require_direct_loopback()` (peer + no forwarding headers + loopback `Host` header -> HTTP `403` to LAN, proxied, or DNS-rebound callers), uses a single-flight lock, and executes **only** hardcoded constant argv tuples (`shell=False`, `stdin=subprocess.DEVNULL`, zero user-supplied arguments) for non-root package managers (`["brew", "install", "ffmpeg"]` on macOS, `["winget", "install", "--id", "Gyan.FFmpeg", "-e", "--accept-package-agreements", "--accept-source-agreements"]` on Windows). On Linux `.AppImage` (where `apt` requires root), BamBuild shows exact copyable commands (`sudo apt install ffmpeg`, etc.) instead of attempting unprivileged `apt`. Arbitrary `ffmpeg_path` is **never** writable over HTTP (only local-owner `BAMBUILD_FFMPEG` env var + standard `find_ffmpeg()` discovery).
  6. **Printer physical safety (`workspace/print_pipeline.py`)** — When a print resolves to `manual_handoff`, BamBuild **skips BamBuild-managed bed preheat up front** (because Bambu Studio / Bambu Connect owns heating once the user clicks Send, avoiding leaving an unattended heated bed if the user delays/abandons Send) and defensively runs `_cleanup_after_heat()` (`set_bed_temp(0)` before deleting any hold) if `heater_commanded` was ever true. `manual_handoff` cleans up `stage_dir`, retains the durable handoff `.gcode.3mf`, and reports `state="handoff_ready"` (added to `TERMINAL_STATES` in `workspace/print_pipeline.py:28` so `PrintOrchestrator.has_active_job()` returns `False`).

### Fail-Closed Evidence Required Before Landing
- Automated unit tests proving `validate_host_path()` rejects traversal (`..\..`, symlink escape, sensitive credential files, Windows case-insensitive root mismatch, Windows/Linux sensitive dirs, AND arbitrary `$HOME` reads/attachments from non-loopback LAN callers) with `403`.
- Automated unit tests proving `slicer_engines.py` rejects executables outside OS-allowed roots AND rejects shells/interpreters (`/usr/bin/sh`, `/usr/bin/python3`, `cmd.exe`, `powershell.exe`) inside allowed roots on simulated `darwin`, `win32`, and `linux` platforms.
- Automated unit tests proving `workspace/server.py` defaults to `127.0.0.1` on missing/corrupt `desktop_settings.json`, rejects `POST /api/desktop/network` with `409` while a print job is active, AND proving `POST /api/desktop/network` and `POST /api/desktop/install-ffmpeg` reject non-loopback peers, proxied requests (`X-Forwarded-For`/`X-Forwarded-Host`/`Forwarded`), and DNS-rebound `Host` headers (`evil.example:8012` from loopback) with HTTP `403`.
- Automated unit tests proving `manual_handoff` works through real cloud printer discovery (`_build_cloud_printer_entry_locked` + config reload on simulated `win32`/`linux`), skips BamBuild bed preheat (final bed target `0°C` / no heater left on even without a gateway hold), copies `.gcode.3mf` to durable `~/.bambuild/handoff/` before `stage_dir` removal, sets `state="handoff_ready"`, and returns `PrintOrchestrator.has_active_job() is False`.

### Rollback Path
- **Code/desktop rollback:** All new desktop wrapper code lives in an isolated top-level `desktop/` (Tauri v2 crate + packaging scripts) and new CI release workflow `.github/workflows/release.yml`. Reverting those commits leaves macOS `launchd`, `scripts/build_macos_app.py`, `bin/run-tests`, and all existing Python/web flows 100% intact.
- **Runtime rollback:** Desktop users who enable `0.0.0.0` LAN mode can toggle back to `127.0.0.1` in one click (automatically respawns the Tauri-managed server on `127.0.0.1:8012`), or delete `~/.bambuild/desktop_settings.json`, **Quit and relaunch BamBuild** (or restart the external `launchd` service), and verify `GET http://127.0.0.1:8012/health` reports `"bind_host": "127.0.0.1"`. *(Deleting the file alone does not rebind a live socket until restart.)*

---

## 3. Constraint Provenance & Reframe Gate

| Hard Constraint | Provenance | Binding Evidence / Owner | Protected Invariant | Revisit Condition |
|---|---|---|---|---|
| **C1: Wrap BamBuild in Tauri v2 with installers for macOS, Windows, and Linux** | User outcome (`ev-000`, `ev-004`) | Direct user quotes `ev-000`, `ev-004` | Single installable desktop experience without manual Python setup | If Linux WebKitGTK fails WebGL2 rendering of the Three.js slice canvas even with `WEBKIT_DISABLE_DMABUF_RENDERER=1` (triggers Reframe Gate to evaluate Electron on Linux or globally) |
| **C2: Preserve the exact web UI for remote mobile & desktop browsers** | User outcome (`ev-000`) | Direct user quote `ev-000` | Zero feature drift between desktop window and mobile/desktop browsers; single UI codebase | Never within Phase 1 |
| **C3: Default `127.0.0.1:8012` + opt-in `0.0.0.0:8012` toggle with Tailscale instructions & LAN warnings** | User outcome (`ev-001`) + security boundary | Direct user quote `ev-001`; `workspace/server.py:4105` unauthenticated HTTP API | No unintended LAN exposure on install while keeping Tailscale Serve one step away | If BamBuild later adds built-in authentication for LAN access |
| **C4: Close-to-tray background persistence until explicit Quit** | User outcome (`ev-002`) | Direct user quote `ev-002` | Closing desktop window does not drop active mobile sessions, camera streams, or print monitoring | Never within Phase 1 |
| **C5: Phase 1 cloud print handoff on Windows/Linux; keep Phase 2 GUI automation door open** | User outcome (`ev-003`, `ev-005`) | Direct user quotes `ev-003`, `ev-005`; `workspace/printers.py:2564` HTTP `bsgui_url` contract | Cloud printers remain usable on Windows/Linux today without blocking Phase 2 unattended drivers | When Phase 2 Windows/Linux `bsgui` automation ships (replaces `manual_handoff` default when `bsgui_url` is active) |
| **C6: Unsigned CI installers with signing hooks + OS-native `ffmpeg` install without 40 MB bloat** | User outcome (`ev-004`) + platform behavior | Direct user quote `ev-004`; `.dmg` cannot run install scripts; `.deb` supports `Recommends`; NSIS supports optional hooks | Lean installers + frictionless RTSPS camera setup without unverified binary execution | If Apple/Windows signing certs are provided or if users require offline-only RTSPS camera install |
| **C7: Keep `bin/run-tests`, `tests/test_arch_guards.py`, and macOS `launchd` coexistence green** | Compatibility promise | Existing CI (`.github/workflows/ci.yml`) and developer's active macOS `com.bambuild.workspace` service | Zero regressions for existing macOS setup and automated guardrails | Never |
| **C8: Bounded handoff cache (max 20 files in `~/.bambuild/handoff/`)** | Measured capacity / disk hygiene | Typical `.gcode.3mf` is 5–40 MB; 20 files caps disk usage to ~100–800 MB while preserving recent prints for reopening | Prevents unbounded disk growth from durable handoff copies | If users report needing longer handoff history |

### Reframe Gate
Implementation must **stop and reframe** (setting `Reframe status: OPEN` and answering all 5 `design-doc` reframe questions) if:
1. Linux WebKitGTK cannot render BamBuild's Three.js WebGL2 slice viewer (`fwidth()`, instanced bead shaders) reliably even with `WEBKIT_DISABLE_DMABUF_RENDERER=1`.
2. Headless CLI slicing (`--slice <plate> --min-save --export-3mf`) on Linux requires a virtual X display (`xvfb-run`) that breaks plain desktop/headless usage without a clean wrapper.
3. Bundling `python-build-standalone` + `Pillow` hits an OS packaging/signing failure that cannot be resolved cleanly within Tauri v2's `resources` mechanism.

**Current durable reframe status:** `CLEAR` *(none of the revisit conditions have fired; Pass 1 verified pure-stdlib Python core, zero `gui/` import coupling in `workspace/`, and local Rust 1.100.1 / Node 26 / Python 3.12+ toolchains are ready).*

### Top 3 Load-Bearing Assumptions (Ranked by Scope & Risk Leverage)
1. **Linux WebKitGTK renders BamBuild's Three.js WebGL2 slice viewer** *(highest leverage — if false, fires Reframe Gate #1 to switch desktop shell on Linux).*
2. **Headless CLI slicing (`--slice <plate> --min-save --export-3mf`) works on Windows and Linux without an active GUI window** *(high leverage — if false on headless Linux, requires `xvfb-run` wrapper under Reframe Gate #2).*
3. **Relocatable `python-build-standalone` + `Pillow` wheel runs `workspace/server.py` cleanly inside Tauri v2 `resources/` on all 3 OSes** *(medium-high leverage — verified locally on macOS in Slice 3 and on Windows/Linux CI release runners in Stage 2).*

---

## 4. Reuse Contract (What Exists vs What Is New)

| Component | Existing Owner Reused | Why Anything New Is Required |
|---|---|---|
| **Web UI & 3D Engine** | `workspace/web/` (served by `workspace/server.py`) | **Zero new frontend.** Only add a small "Remote Access & Desktop" section inside the existing Settings drawer (`workspace/web/settings_ui.js` or `index.html`) showing current bind address, Tailscale Serve instructions, LAN toggle + security warning, and `ffmpeg`/slicer status. |
| **Cross-platform paths** | `~/.bambuild` & `~/.config/bambuild` already work on all OSes via `os.path.expanduser` | Add one small leaf helper `bambu_core/platform_paths.py` (~70 lines) to replace the 5 hardcoded `~/Library/Application Support/...` and `/Applications/...` lookups across `cloud/status_store.py`, `cloud/camera.py`, `workspace/client.py`, `workspace/filaments.py`, and `bambu_core/bambu_profiles.py` — preserving exact legacy paths on `darwin`. |
| **Slicer engine discovery** | `bambu_core/slicer_engines.py` + `gui/slicer.py` | Extend existing registry with OS-aware discovery (`darwin` `.app` bundles, `win32` `Program Files` `.exe`, `linux` `/usr/bin`, `/opt`, Flatpak, AppImage) and OS-aware `_allowed_slicer_roots()` security check. |
| **Print dispatch & Phase 2 seam** | `workspace/printers.py:send_print()` + `workspace/print_pipeline.py` | Keep `cloud/lan_printer.py` (LAN) and `POST <bsgui_url>/action` (macOS + future Phase 2 Windows/Linux GUI bot) untouched. Add a bounded `manual_handoff` branch (~60 lines) when a cloud printer has no `bsgui_url`: copy `.gcode.3mf` to durable `~/.bambuild/handoff/`, open in Bambu Connect/Bambu Studio/OS default opener, release preheat hold, set `state="handoff_ready"`. |
| **Cross-platform process/signal safety** | `workspace/server.py`, `workspace/client.py` | Guard POSIX-only `os.set_blocking` (`workspace/server.py:4047`) and `start_new_session` (`workspace/client.py:107`); add Windows/Linux branches to `open_browser()` (`webbrowser.open`) and `ffmpeg` lookup (`cloud/camera.py`, `workspace/video_recorder.py`). |
| **Desktop window, tray & Python lifecycle** | None exists for cross-platform desktop (`scripts/build_macos_app.py` is macOS TN3179 LaunchAgent wrapper only) | Add thin Tauri v2 shell under `desktop/` (~250 lines Rust) that owns: (a) `/health` attach-or-spawn of bundled Python `workspace/server.py`, (b) pointing WebView directly at `http://127.0.0.1:8012`, (c) close-to-tray + tray menu, (d) reading/restarting owned server when bind-host setting changes. |
| **Bundled Python + CI installers** | `.github/workflows/ci.yml` (existing Ubuntu + macOS test jobs) | Add `scripts/stage_python_runtime.py` (~120 lines) to fetch/verify `python-build-standalone` + `Pillow` wheel + repo files into Tauri's `resources/` bundle, and `.github/workflows/release.yml` to build `.dmg`, Windows NSIS `.exe`, and Linux `.deb`/`.AppImage` (with optional `ffmpeg` installer integration & env-gated signing hooks). |

---

## 5. How It Works: Architecture & Concrete End-to-End Journeys

### System Architecture
```text
┌─────────────────────────────────────────────────────────────────────────┐
│  Tauri v2 Desktop App (desktop/src-tauri)                               │
│  ┌───────────────────────────────────┐  ┌────────────────────────────┐  │
│  │ Native WebView                    │  │ System Tray (Menu Bar /    │  │
│  │ Loads http://127.0.0.1:8012       │  │ Taskbar Tray)              │  │
│  │ (after tiny splash waits /health) │  │ • Show BamBuild            │  │
│  │ Closing window -> hides to tray   │  │ • Copy Local / LAN URL     │  │
│  └─────────────────┬─────────────────┘  │ • Remote Access Settings   │  │
│                    │                    │ • Quit BamBuild            │  │
│                    │ HTTP / SSE         └─────────────┬──────────────┘  │
└────────────────────┼──────────────────────────────────┼─────────────────┘
                     │                                  │ spawns (unless /health
                     ▼                                  │ already live on :8012)
┌─────────────────────────────────────────────────────────────────────────┐
│  Bundled Python Runtime -> workspace/server.py (port 8012)              │
│  Bind host: 127.0.0.1 (default) OR 0.0.0.0 (opt-in via desktop_settings)│
│  ┌─────────────────────┐  ┌────────────────────┐  ┌──────────────────┐  │
│  │ workspace/web/      │  │ bambu_core/        │  │ cloud/           │  │
│  │ Same UI for desktop │  │ • platform_paths   │  │ • bambu_cloud    │  │
│  │ & remote mobile/PC  │  │ • slicer_engines   │  │ • lan_printer    │  │
│  │ browsers (Tailscale │  │   (mac/Win/Linux)  │  │ • camera (ffmpeg)│  │
│  │ or opt-in LAN)      │  └────────────────────┘  └──────────────────┘  │
│  └─────────────────────┘                                                │
│  Print Dispatch (workspace/printers.py:send_print):                     │
│   1. LAN printer           -> cloud/lan_printer.py (direct FTPS+MQTT)   │
│   2. Cloud + bsgui_url     -> POST <bsgui_url>/action (macOS + Phase 2) │
│   3. Cloud + no bsgui_url  -> manual_handoff (~/.bambuild/handoff/*.3mf │
│                               opened in Bambu Studio / Bambu Connect)   │
└─────────────────────────────────────────────────────────────────────────┘
```

### Key Runtime Contracts
1. **Desktop settings file (`~/.bambuild/desktop_settings.json`):**
   ```json
   {
     "bind_host": "127.0.0.1",
     "port": 8012,
     "lan_warning_acknowledged": false
   }
   ```
   - Fail-closed parsing: missing/corrupt file or any `bind_host` other than `"0.0.0.0"` with `"lan_warning_acknowledged": true` resolves strictly to `"127.0.0.1"`. When `workspace/server.py` starts without an explicit `--host` flag (including existing macOS `launchd` plists that pass only `--port 8012`), it reads `bind_host` from `desktop_settings.json` (defaulting to `127.0.0.1`). (`ffmpeg_path` is intentionally excluded from HTTP-writable settings; local owners may set `BAMBUILD_FFMPEG` env var.)
   - Single writer & deterministic restart protocol: `workspace/server.py` exposes `GET /api/desktop/network` and `POST /api/desktop/network` (guarded by `_check_origin()` **and** `_require_direct_loopback()` including loopback `Host` header validation).
     - **Atomic active-job & restart admission gate:** Serialize Tauri-managed restart admission and final print job registration under the **same** `PrintOrchestrator.lock` (preserving existing lock order).
       - When `BAM_MANAGED_BY=tauri`: `POST /api/desktop/network` calls `HUB.print_orch.begin_restart_gate()`: under `self.lock`, if `has_active_job()` is `True`, return `False` -> HTTP `409 Conflict` (`{"ok": false, "error": "print_job_active"}`); otherwise set `self._restarting = True` and return `True`. Inside `PrintOrchestrator.start_print()`, under that same `self.lock` at final job registration, reject new jobs with `server_restarting` whenever `self._restarting` is `True`. If writing `desktop_settings.json` fails, `except` calls `HUB.print_orch.release_restart_gate()` to clear `self._restarting`. On write success, flush HTTP `200` `{"ok": true, "restarting": true, "bind_host": ...}`, shut down cleanly, and exit with dedicated restart exit code **`75`**. Tauri's supervisor detects exit code `75`, re-reads `desktop_settings.json`, and respawns `workspace/server.py` on the new `--host` (reloading the WebView once `GET /health` responds). For unexpected non-`75` exits while running, Tauri does **not** infinite-loop respawn — it surfaces a clear crash banner with "Restart Server" and "View Logs".
       - When managed externally (e.g. macOS `launchd`, `BAM_MANAGED_BY` unset): `POST /api/desktop/network` writes `desktop_settings.json` **without holding the restart gate** (since the process stays running — subsequent print admissions continue normally), returns `{"ok": true, "managed_externally": true, "restart_required": true, "bind_host": ...}`, and the UI shows a clear banner explaining that the running listener stays unchanged until the service restarts.
2. **Health, single-instance ownership & clean shutdown contract (`GET /health`, `server.lock`, `--exit-on-stdin-eof`):**
   - Extend the existing `GET /health` endpoint (`workspace/http_routes.py:532`) in place to include `{"ok": true, "app": "bambuild", "pid": ..., "bind_host": "...", "port": 8012, "platform": "...", "managed_by": "tauri"|"external"}` (no duplicate `/api/health` route).
   - **Legacy `launchd` compatibility + single-instance state lock:** On launch, Tauri probes `GET http://127.0.0.1:<port>/health`. Tauri recognizes **both** `"app": "bambuild"` **and** the legacy BamBuild `/health` shape (`ok == true` with keys `pid`, `clients`, `mode`, `file`) as an existing BamBuild server, attaches with `owns_server = false`, and **never** offers a port switch for an existing BamBuild server. Additionally, `workspace/server.py` acquires a non-blocking OS advisory lock (`~/.bambuild/server.lock` via `fcntl.flock` on POSIX / `msvcrt.locking` on Windows) before binding any port, failing closed if another lock-participating BamBuild server already owns `~/.bambuild` (even on a different port). *(Compatibility boundary: coexistence with a pre-port legacy `launchd` server that predates `server.lock` is supported on the configured/default port `8012` via legacy `/health` detection; running a pre-port legacy server on an unrelated custom port against the same `~/.bambuild` requires upgrading that service first.)*
   - **Windows-safe, zero-HTTP-surface shutdown & orphan prevention (`--exit-on-stdin-eof`):** When `--exit-on-stdin-eof` is passed, `workspace/server.py` immediately moves the lifecycle pipe **off inherited fd 0** BEFORE starting any subprocesses: duplicate fd 0 to a private non-inheritable descriptor (`priv_fd = os.dup(0); os.set_inheritable(priv_fd, False)`), repoint fd 0 to `os.devnull`, and start a daemon thread performing **unbuffered** `os.read(priv_fd, 1)` (NOT `sys.stdin.buffer.read(1)`!). All server-side subprocess spawns (`gui/slicer.py`, `cloud/camera.py`, `workspace/video_recorder.py`) also pass `stdin=subprocess.DEVNULL`. This simultaneously:
     1. Prevents Windows child processes (`slicer`, `ffmpeg`) from hanging on inherited synchronous stdin pipe handles (`GetFileType` deadlock),
     2. Prevents CPython shutdown abort on `BufferedReader` lock so exit code `75` is always delivered cleanly when Tauri still holds the pipe open, and
     3. Ensures that closing stdin on Quit (or OS kernel pipe close on Tauri crash/SIGKILL) triggers `srv.shutdown()` -> `HUB.flush_all_sessions()` cleanly on macOS, Linux, and Windows with zero HTTP shutdown surface and zero Win32 FFI (with a 3s hard-kill fallback in Tauri).
3. **Remote Access UI & Tailscale Guidance (`ev-001`):**
   - Accessible from both the web Settings menu and the system tray ("Remote Access…").
   - Shows:
     - **Status badge:** `Local Only (127.0.0.1:8012)` or `LAN Exposed (0.0.0.0:8012)`.
     - **Recommended: Tailscale Serve** card with copyable 1-line command (`tailscale serve --bg 8012`), explaining that Tailscale keeps BamBuild off your Wi-Fi/internet and adds HTTPS + Tailscale login automatically for your phone and other computers.
     - **Opt-in LAN Access toggle (`0.0.0.0:8012`):** only editable from direct localhost (disabled with an explanation when viewed remotely over LAN/Tailscale); requires acknowledging an explicit warning box accurately matching enforced policy: *"Warning: BamBuild has no login password. Enabling LAN access lets any device on your Wi-Fi/network view cameras, browse and slice files in your loaded/allowed project folders, and control connected printers. Never enable this on public or shared networks — use Tailscale instead."* When enabled, displays detected LAN IP URL(s) like `http://192.168.1.42:8012` with a Copy button.
4. **`ffmpeg` Detection & Installation (`ev-004`):**
   - Unified resolver `bambu_core.platform_paths.find_ffmpeg()` used by both `cloud/camera.py` and `workspace/video_recorder.py`: checks `BAMBUILD_FFMPEG`, `~/.bambuild/bin/ffmpeg(.exe)`, `shutil.which("ffmpeg")`, and common OS locations (`/opt/homebrew/bin/ffmpeg`, `/usr/local/bin/ffmpeg`, `%LOCALAPPDATA%\Microsoft\WinGet\Links\ffmpeg.exe`, `C:\ffmpeg\bin\ffmpeg.exe`).
   - **Installer hooks:**
     - Linux `.deb`: `bundle.linux.deb.recommends: ["ffmpeg"]` in `tauri.conf.json` so `apt install ./BamBuild_*.deb` installs `ffmpeg` automatically.
     - Windows NSIS `.exe`: custom NSIS `NSIS_HOOK_POSTINSTALL` checks if `ffmpeg.exe` is in `PATH`; if missing, offers an opt-in install step calling `winget install --id Gyan.FFmpeg -e --accept-package-agreements --accept-source-agreements` (non-fatal if offline or `winget` unavailable).
     - macOS `.dmg` & Linux `.AppImage` (plus fallback on all OSes): `GET /api/desktop/capabilities` reports `ffmpeg_installed: bool`, `install_method: "brew"|"winget"|"manual"`. When missing, camera views and Settings show a clear banner: on macOS (`brew`) and Windows (`winget`), a one-click **"Install ffmpeg"** button calls direct-loopback-only `POST /api/desktop/install-ffmpeg` (hardcoded constant argv, `shell=False`, `stdin=subprocess.DEVNULL`, single-flight lock); on Linux `.AppImage` (where `apt` needs root) or when no supported package manager is present, BamBuild displays exact copyable manual install commands (`sudo apt install ffmpeg`, etc.).
5. **Cloud Printer `bsgui_url` Resolution & `manual_handoff` Dispatch (`ev-003`, `ev-005`):**
   - Fix the existing macOS-only default in `workspace/printers.py` (`_build_cloud_printer_entry_locked:713-731`, `add_printer:1319-1323`, `default_printer_config:224`): on non-macOS (`sys.platform != "darwin"`), do **not** synthesize `"http://127.0.0.1:8011"` when `BSGUI_URL` is unset — store `""` unless `BSGUI_URL` or an explicit custom URL was configured, and treat any previously persisted default `"http://127.0.0.1:8011"` on non-macOS as unset unless `BSGUI_URL` is explicitly set.
   - On macOS, preserve the existing `"http://127.0.0.1:8011"` default so existing `launchd` `bsgui` setups work unchanged; if a fresh macOS `.dmg` user has no `bsgui` service listening (connection refused on loopback `:8011` and `BSGUI_URL` not explicitly overridden), fall back cleanly to `manual_handoff` instead of failing with a dead-port error.
   - When `print_pipeline.py` resolves that a cloud printer will use `manual_handoff`, it **skips BamBuild-managed bed preheat up front** (no unattended heated bed!) and routes `send_print()` through `manual_handoff` (`~/.bambuild/handoff/` durable copy, max 20 files, open in Bambu Connect/Bambu Studio/OS default opener, `state="handoff_ready"` in `TERMINAL_STATES`).
   - Whenever a Windows/Linux Phase 2 `bsgui` service sets `BSGUI_URL` (or per-printer `bsgui_url`), `send_print()` routes automatically to `POST <bsgui_url>/action` with zero pipeline/UI/Tauri changes!

### Worked End-to-End Journeys

**Journey 1 — Windows first-run install, desktop use, close to tray, and remote iPhone check:**
1. User downloads `BamBuild_x64-setup.exe` from GitHub Releases and runs the NSIS installer.
2. Installer installs BamBuild into `%LOCALAPPDATA%\BamBuild`, sees `ffmpeg.exe` is missing, and runs the opted-in `winget install --id Gyan.FFmpeg -e` step.
3. User launches BamBuild. Tauri probes `http://127.0.0.1:8012/health` (not running), reads `~/.bambuild/desktop_settings.json` (absent -> fail-closed `127.0.0.1:8012`), spawns bundled Python `workspace/server.py --host 127.0.0.1 --port 8012`, waits for `/health`, and opens the native WebView2 window directly onto `http://127.0.0.1:8012`.
4. `bambu_core/slicer_engines.py` auto-discovers `C:\Program Files\Bambu Studio\bambu-studio.exe` and `C:\Program Files\OrcaSlicer\orca-slicer.exe`. User opens a `.3mf`, slices it via CLI, and inspects the 3D sliced layers.
5. User opens **Remote Access** in Settings, sees the recommended `tailscale serve --bg 8012` instruction, runs it once, and closes the BamBuild desktop window. Tauri intercepts the close event and hides the window to the Windows taskbar tray — the Python server stays alive.
6. User walks to their printer, opens the Tailscale HTTPS URL on their iPhone, and sees the exact same BamBuild dashboard, live RTSPS camera feed, and 3D slice view.

**Journey 2 — Cloud print on Windows/Linux (Phase 1 handoff) vs Phase 2 GUI bot:**
1. User signs in to Bambu Cloud on Windows; `_build_cloud_printer_entry_locked()` syncs their cloud P3C with `bsgui_url = ""` (no macOS-only `:8011` default synthesized). User clicks **Print**.
2. `workspace/print_pipeline.py` recognizes the resolved transport is `manual_handoff`, skips BamBuild-managed bed preheat up front (no unattended heated bed), runs preflight checks, slices the plate into `stage_dir`, and calls `workspace/printers.py:send_print()`.
3. `send_print()` invokes the `manual_handoff` branch: copies the `.gcode.3mf` to `%USERPROFILE%\.bambuild\handoff\20261231_163000_plate1.gcode.3mf` (pruning oldest files beyond 20), opens it via `Bambu Connect` (if Orca-sliced and installed) or `Bambu Studio` (else `os.startfile`), and returns `{"ok": true, "transport": "manual_handoff", "handoff_file": "...", "handoff_app": "Bambu Studio"}`.
4. `print_pipeline.py` cleans up `stage_dir` (the durable handoff copy stays intact), ensures no heater target or preheat hold remains active, and transitions the job to `state="handoff_ready"` (`TERMINAL_STATES`, `has_active_job() == False`) with UI banner *"Opened in Bambu Studio — click Send there to start printing"* + a button to reveal the file.
5. Later in **Phase 2**, when the Windows/Linux `bsgui` automation service runs and sets `BSGUI_URL` (or per-printer `bsgui_url`), the exact same `send_print()` call routes automatically to `POST <bsgui_url>/action` without touching `print_pipeline.py`, Tauri, or the web UI.

---

## 6. Realistic Failure Model & Where This Design Is Weak

### Realistic Production Failure Modes
1. **Windows `os.set_blocking` / `start_new_session` crashes:** Fixed explicitly before any Windows test runs (`workspace/server.py:4047` guards `os.set_blocking` on `nt` and supports `--exit-on-stdin-eof` + `SIGINT`/`SIGTERM`; `workspace/client.py:107` uses `CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS` on `nt`).
2. **Staged `.gcode.3mf` deleted before Bambu Studio opens it:** Fixed by copying into durable `~/.bambuild/handoff/` before `print_pipeline.py`'s `finally: shutil.rmtree(stage_dir)`.
3. **Orphaned Python process / Windows pipe deadlock / shutdown abort:** Fixed uniformly across macOS, Linux, and Windows by duplicating fd 0 to a private non-inheritable descriptor (`os.dup(0)` + `os.set_inheritable(False)`), repointing fd 0 to `os.devnull`, reading via unbuffered `os.read(priv_fd, 1)`, and passing `stdin=subprocess.DEVNULL` to child slicer/`ffmpeg` calls — eliminating Windows child pipe deadlocks, eliminating CPython `BufferedReader` lock aborts on exit code `75`, and guaranteeing OS-kernel pipe EOF shutdown on Quit or crash/SIGKILL.
4. **Port 8012 already occupied by another non-BamBuild app:** `/health` checks `"app": "bambuild"` OR the legacy BamBuild shape (`ok`, `pid`, `clients`, `mode`, `file`). Only for a genuinely foreign non-BamBuild listener does Tauri offer switching port in `desktop_settings.json` — and `workspace/server.py` holds `~/.bambuild/server.lock` so two lock-participating BamBuild servers can never share the same state directory on any port *(running a pre-port legacy `launchd` server on an unrelated custom port against `~/.bambuild` requires upgrading that service first, per §5.2)*.
5. **macOS `launchd` coexistence:** If an existing or legacy `com.bambuild.workspace` is already running on `:8012`, `/health` matches BamBuild -> Tauri attaches (`owns_server = false`) and never kills `launchd` on Quit.

### Where It Is Weak (Candid Disclosure)
- **Four target-OS runtime unknowns remain until verified on real Windows & Linux runners** (from Pass 1):
  1. Linux WebKitGTK WebGL2 rendering of Three.js custom shaders (mitigation: support `BAMBUILD_WEBKIT_DISABLE_DMABUF=1` fallback and verify in CI/Linux smoke test; Reframe Gate fires if WebKitGTK cannot render WebGL2).
  2. Linux headless slicer CLI (`bambu-studio` / `orca-slicer`) behavior without `$DISPLAY` (mitigation: detect headless display failure and document/wrap `xvfb-run` only if observed).
  3. Bambu Connect CLI/file-association handoff on Windows/Linux (mitigation: prefer Bambu Connect for Orca `.gcode.3mf` only when its binary is detected, otherwise fall back cleanly to Bambu Studio / OS file opener + "Reveal file" button).
  4. Windows default NTFS ACLs on `%USERPROFILE%\.bambuild` (mitigation: verify standard Windows user-profile ACLs and document/apply `icacls` restriction on `printers.json`/`ha-creds.json` if needed).
- **Unsigned installers trigger SmartScreen / Gatekeeper prompts** until code-signing secrets are added to `.github/workflows/release.yml` (explicitly accepted in `ev-004`).
- **No automated macOS-style unattended cloud print on Windows/Linux in Phase 1** (explicitly deferred to Phase 2 per `ev-000`, `ev-003`, `ev-005`).

---

## 7. Hard Invariants & Observable Acceptance Criteria

### Hard Invariants
- **I1 (Loopback fail-closed default):** Fresh install or corrupt `desktop_settings.json` binds `127.0.0.1:8012` — never `0.0.0.0`.
- **I2 (Cross-OS path & slicer containment):** `validate_host_path()` rejects sensitive OS credential dirs and traversal on `darwin`, `win32`, and `linux`; `slicer_engines.py` rejects registering executables outside OS-allowed slicer roots.
- **I3 (Truthful handoff & physical safety):** `manual_handoff` skips BamBuild-managed bed preheat up front (and runs `_cleanup_after_heat()` if `heater_commanded` was ever set so bed target is `0°C`), writes a durable `.gcode.3mf` surviving `stage_dir` deletion, and reports `state="handoff_ready"` in `TERMINAL_STATES` (`has_active_job() == False`).
- **I4 (Phase 2 seam preservation):** `workspace/printers.py:send_print()` continues routing any printer with an active `bsgui_url` to `POST <bsgui_url>/action` identically on all OSes, while non-macOS cloud discovery never synthesizes a dead `127.0.0.1:8011` default.
- **I5 (Single writer / `launchd` coexistence):** Tauri recognizes both new and legacy BamBuild `/health` payloads on the configured port and attaches (`owns_server = false`) without ever switching ports for an existing BamBuild instance; `workspace/server.py` enforces `~/.bambuild/server.lock` across all new-version servers so two new servers can never share `~/.bambuild` even on different ports.
- **I6 (No frontend split):** Tauri loads the live `http://127.0.0.1:<port>` UI served by `workspace/server.py`; `_check_origin()` stays enforced without wildcard CORS.

### Observable Acceptance Criteria
- **AC1 (Cross-platform Python core):** `workspace/server.py`, `bambu_core/`, `cloud/`, and `workspace/` import cleanly and pass full offline unit tests (`bin/run-tests`) on Ubuntu Linux, macOS, and Windows (GitHub Actions CI matrix) with zero POSIX-only crashes (`os.set_blocking`, `start_new_session`).
- **AC2 (OS-aware paths & slicer discovery):** On simulated/live `darwin`, `win32`, and `linux` environments, `platform_paths.py` resolves valid data/cache/camera/filament/ffmpeg paths (preserving legacy `~/Library/Application Support/printer-gateway` on `darwin`), and `slicer_engines.py` discovers Bambu Studio and OrcaSlicer installs while rejecting executables outside allowed roots.
- **AC3 (Cloud print handoff + Phase 2 seam):** On non-macOS without explicit `BSGUI_URL`, cloud discovery (`_build_cloud_printer_entry_locked`) + config reload + `print_pipeline` + `send_print()` skips BamBuild bed preheat (no heater left on even without a gateway hold), copies `.gcode.3mf` into `~/.bambuild/handoff/` (pruning beyond 20 files), invokes the handoff opener (skipping launch on `dry_run=True`), deletes `stage_dir` without deleting the handoff copy, sets `state="handoff_ready"`, and returns `has_active_job() is False`. When `bsgui_url` IS explicitly set, it still posts to `<bsgui_url>/action`.
- **AC4 (Remote Access API & UI):** `GET /api/desktop/network` and `POST /api/desktop/network` enforce fail-closed loopback default, require `lan_warning_acknowledged: true` to enable `0.0.0.0`, reject active-job restarts with `409`, reject non-loopback/proxied/DNS-rebound requests with `403`, restrict non-loopback `validate_host_path` callers to explicit project roots (not `$HOME`), and render Tailscale Serve instructions (`tailscale serve --bg 8012`), the LAN toggle with truthful warning, and `ffmpeg` status.
- **AC5 (Tauri v2 desktop build & live macOS proof):** `desktop/src-tauri` compiles cleanly with `cargo check`/`cargo tauri build`, launches BamBuild on this Mac (attaching cleanly to running new or legacy `:8012` OR spawning bundled Python on an isolated test port with `server.lock`), hides to system tray on window close while remote HTTP/mobile requests continue succeeding, cleanly respawns on exit code `75` when toggling bind host, and terminates an owned child server via stdin EOF on explicit Quit.
- **AC6 (Cross-platform CI release workflow & packaged smoke checks):** `.github/workflows/release.yml` builds installers for macOS `.dmg`, Windows NSIS `.exe` (with optional `winget` `ffmpeg` post-install hook), and Linux `.deb` (`Recommends: ffmpeg`) + `.AppImage` with env-gated signing hooks, `scripts/stage_python_runtime.py` staging relocatable Python + `Pillow`, and a per-OS packaged launch smoke step on `macos-latest`, `windows-latest`, and `ubuntu-latest` (including a Linux WebKitGTK slice-viewer WebGL2 check so Reframe Gate #1 produces an observable pass/fail result before release).
- **AC7 (Zero regressions):** Existing `bin/run-tests`, `tests/test_arch_guards.py`, `tests/test_web_modules.mjs`, `tests/check_public_hygiene.py --self-test`, and live Playwright E2E pass with zero new failures.

---

## 8. Deterministic Check Contract

| Check | Invariant / AC Protected | Setup / Input | Expected Pass & Failure Signal | Why Failure Proves the Contract |
|---|---|---|---|---|
| **T1: `tests/test_platform_paths.py`** *(behavioral)* | AC1, AC2, AC4, I2 | Monkeypatch `sys.platform` (`darwin`, `win32`, `linux`) + temp dirs; test `platform_paths`, `find_ffmpeg()`, `slicer_engines` discovery & disallowed-root/shell rejection (`/usr/bin/sh`, `/usr/bin/python3`, `cmd.exe`, `powershell.exe`), and `validate_host_path` / `fs_list` traversal/Windows-case/credential denials PLUS remote callers (both non-loopback peer AND loopback peer with `X-Forwarded-For`) blocked from arbitrary `$HOME` files (`~/notes.txt`, `~/.netrc`), from sibling home files when a project is opened directly in `$HOME`, and from `$HOME` default listing on `GET /api/fs/list` with no path | Pass: all OS paths resolve, `darwin` keeps legacy paths, disallowed executables/shells, credential paths, forwarded/LAN `$HOME` reads & `fs_list` fallbacks raise/return 403 or allowed-root only. Fail: any cross-OS path mismatch, shell registration bypass, or `$HOME` leak to LAN/proxied callers | Proves cross-platform path & security boundaries cannot silently break on Windows/Linux or leak `$HOME` over LAN or Tailscale |
| **T2: `tests/test_desktop_network_and_handoff.py`** *(behavioral)* | AC3, AC4, I1, I3, I4 | (a) Corrupt/missing `desktop_settings.json` -> `127.0.0.1`; `POST /api/desktop/network` with `0.0.0.0` unacked -> 400; active print job -> 409; atomic gate race (`begin_restart_gate()` rejects concurrent `start_print()` under `PrintOrchestrator.lock`, failed settings write releases the gate via `release_restart_gate()`, and externally managed settings write does not hold the gate so subsequent `start_print()` succeeds); non-loopback peer, `X-Forwarded-*`/`Forwarded` header, OR loopback peer with DNS-rebound `Host`/`Origin` (`evil.example:8012`) on `POST /api/desktop/network` and `POST /api/desktop/install-ffmpeg` -> 403. (b) Real cloud-sync (`_build_cloud_printer_entry_locked` + config reload) on simulated `win32`/`linux` with no `BSGUI_URL` and no `gateway_url` -> verify preheat skipped (bed target stays `0`), durable handoff file survives `stage_dir` cleanup, pruning >20 files, `state == "handoff_ready"`, `has_active_job() is False`, and explicit `BSGUI_URL` still calls `POST /action` | Pass: exact status codes (`403` remote/DNS-rebound, `400` unacked, `409` active job, `200` local), atomic restart/print gate + error release + externally-managed print admission, `bsgui_url` unset on non-macOS cloud sync, bed heater never left on, file survival, `has_active_job() is False`, and `bsgui_url` dispatch. Fail: any bypass, race, leaked gate, dead `:8011` call, hot bed left on, or stuck active job | Directly exercises every Critical security, DNS-rebinding, heater-safety, concurrency, and Phase 2 seam invariant |
| **T3: `tests/test_server_windows_compat.py`** *(behavioral)* | AC1, I5 | Test `workspace/server.py` without `os.set_blocking` (simulated Windows), private non-inheritable stdin-EOF watcher (`os.read(priv_fd, 1)`) spawning a child with captured output while watcher is blocked (no Windows pipe deadlock), restart exit code `75` delivered cleanly while stdin pipe remains open (no `BufferedReader` abort), `server.lock` single-instance enforcement, extended `GET /health`, and `workspace/client.py` spawn args on simulated `nt` | Pass: child completes without hang, exact exit code `75` with open pipe, clean EOF shutdown, duplicate state-dir instance refused, `/health` valid. Fail: Windows deadlock, abort status instead of `75`, or dual writers allowed | Proves exact Windows pipe/shutdown/concurrency correctness on real `windows-latest` CI |
| **T4: `tests/test_web_modules.mjs` + `tests/test_arch_guards.py` + `check_public_hygiene.py`** *(guard + behavioral)* | AC4, AC7, I6 | Run existing suites plus new arch guard asserting `workspace/` never imports `Quartz`/`Vision`/`AppKit`/`ApplicationServices` at top level and `_check_origin()` remains enabled | Pass: all tests & guards pass, zero hygiene violations. Fail: macOS framework import leaks into cross-platform `workspace/` or CSRF weakened | Prevents future edits from re-introducing macOS lock-in or breaking CSRF |
| **T5: Rust / Tauri unit, build & live macOS proof (`cargo test` + `cargo tauri build`)** *(type + build + live proof)* | AC5, I5 | Compile `desktop/src-tauri`, run Rust unit tests for new + legacy `/health` parsing, `owns_server` state machine, and exit-code-`75` respawn logic; launch built Tauri app on macOS against isolated port + against running legacy/new `:8012`, verify remote HTTP access persists after hide-to-tray, verify owned child exits cleanly on Quit | Pass: clean build, green Rust tests, legacy `/health` attaches without port switch, live visual screenshot + HTTP receipt after hide-to-tray, clean child exit. Fail: compile error, dual writers, orphaned child, or broken remote access | Proves actual packaged Tauri binary + tray + legacy `launchd` coexistence + remote web access end-to-end |
| **T6: Cross-OS CI matrix (`ci.yml` + `release.yml` packaged smoke checks)** *(CI + release acceptance)* | AC1, AC6 | **Stage 1 (source PR):** `windows-latest`, `ubuntu-latest`, and `macos-latest` run full offline test suite (`T1`–`T4`) + `scripts/stage_python_runtime.py` verification. **Stage 2 (release workflow `release.yml`):** each OS job builds its native installer (`.dmg`, NSIS `.exe`, `.deb`/`.AppImage`) and runs a packaged launch smoke check verifying `/health` startup + clean exit (plus Linux WebKitGTK/Xvfb slice-viewer WebGL2 render check for Reframe Gate #1) | Pass: all 3 OS test jobs green in `ci.yml`; all 3 OS installer artifacts built and pass packaged launch smoke in `release.yml`. Fail: Windows/Linux test failure, broken installer, or Linux WebKitGTK WebGL2 failure (fires Reframe Gate #1) | Prevents green-on-syntax release pipelines and provides an observable gate for Linux WebKitGTK and Windows runtime parity |

*(Pre-implementation guard note: No standalone pre-build guard must land before coding; T4's macOS-import guard lands alongside Phase 1 Python changes.)*

---

## 9. Implementation Slices (for `development-loop`)

1. **Slice 1 — Cross-Platform Python Core & Security Boundaries:** `bambu_core/platform_paths.py`, Windows `os.set_blocking`/`start_new_session` fixes + `--exit-on-stdin-eof`, OS-aware `slicer_engines.py` (with strict slicer binary/bundle allowlist)/`bambu_profiles.py`/`gui/slicer.py`/`filaments.py`/`camera.py`/`video_recorder.py`, cross-OS case-safe `validate_host_path()`, extended `GET /health`, and `T1`+`T3`.
2. **Slice 2 — Cloud Print Handoff, Desktop Network Settings & Remote Access UI:** `manual_handoff` in `printers.py` + `print_pipeline.py` (including `"handoff_ready"` in `TERMINAL_STATES` and preserving `bsgui_url` seam), direct-loopback-only `POST /api/desktop/network` (exit code `75` respawn contract) + `GET /api/desktop/network` + `GET /api/desktop/capabilities` + direct-loopback-only `POST /api/desktop/install-ffmpeg`, Remote Access + `ffmpeg` UI in `workspace/web/`, and `T2`+`T4`.
3. **Slice 3 — Tauri v2 Desktop Shell, Relocatable Python Staging & Installers:** `desktop/` (Tauri v2 crate with `/health` attach-or-spawn, exit-code-`75` respawn supervisor, stdin-EOF shutdown, tray-resident window lifecycle, NSIS `winget` `ffmpeg` hook, `.deb` `Recommends: ffmpeg`), `scripts/stage_python_runtime.py`, `.github/workflows/release.yml`, `windows-latest` job in `.github/workflows/ci.yml`, and `T5`+`T6` live proof + dual code review.

---

## Definition of Done: Cross-Platform Port & Tauri Desktop App (Phase 1)

This work is done when:
1. All 7 Acceptance Criteria (`AC1`–`AC7`) and all 6 Hard Invariants (`I1`–`I6`) are implemented and verified with passing checks `T1`–`T6`.
2. Live proof on this Mac demonstrates the built Tauri v2 desktop app loading BamBuild's web UI, keeping remote HTTP access live when hidden to the system tray, coexisting cleanly with an already-running `:8012` server, and cleanly terminating an owned server on Quit, with inspected visual proof (`visual-proof`) of the desktop window and Remote Access settings UI.
3. Dual code review (`dual-review`) passes with zero remaining `must-fix` findings across the implementation diff.
4. `bin/run-tests`, `tests/test_arch_guards.py`, `tests/test_web_modules.mjs`, and `tests/check_public_hygiene.py --self-test` all pass on the final frozen commit with zero personal data or regressions.
