# Constraint Challenge Record: Cross-Platform Port & Tauri Desktop App

- **Evidence packet:** [cross-platform-tauri-evidence-packet.md](file:///Users/dfrysinger/code/bambuild/docs/design/cross-platform-tauri-evidence-packet.md) (`pkt-rev-2`)
- **Decision record:** [cross-platform-tauri-decisions.json](file:///Users/dfrysinger/code/bambuild/docs/design/cross-platform-tauri-decisions.json) (`rev-2`)
- **Challenger conversation:** `76427b26-865f-41aa-a9ec-81b2e4ef68f5` (`research`, fresh read-only context)

---

## Pass 1 — Independent Minimum Justified Design (Pre-Proposal)

*Completed before revealing the design proposal (`2026-12-31T23:35:40Z`).*

### Verified Repo Findings
1. `cloud/lan_printer.py` and `cloud/bambu_cloud.py` are pure stdlib networking with zero `fcntl`/`termios`/`osascript`/`openssl` dependencies; only macOS default paths exist (`cloud/status_store.py:11`, `cloud/camera.py:52`, `workspace/client.py:101`).
2. Hidden Windows startup crashes identified in `workspace/`:
   - `workspace/server.py:4047` calls POSIX-only `os.set_blocking(_w_fd, False)` (`AttributeError` on Windows).
   - `workspace/client.py:107` passes POSIX-only `start_new_session=True` to `subprocess.Popen` (`ValueError` on Windows), and `open_browser()` (`:118`) handles `darwin` only.
3. `workspace/print_pipeline.py` already decouples GUI automation via HTTP (`workspace/printers.py:send_print()` -> `POST <bsgui_url>/action`), not direct `gui/` imports; `gui/slicer.py` is pure stdlib with only macOS default path strings on lines 28–29.
4. `workspace/http_routes.py:_check_origin()` (`:153-220`) preserves CSRF protection automatically when Tauri loads `http://127.0.0.1:8012` directly (no `tauri://localhost` CORS widening or frontend split).

### Minimum Justified Scope
1. **Cross-platform Python core (`ev-000`):** Guard `os.set_blocking` & `start_new_session`; add small cross-platform path helper (`darwin` keeps `~/Library/Application Support/printer-gateway`, Linux/Windows use `~/.bambuild/...`); add OS-aware slicer discovery & profile roots across `bambu_core/slicer_engines.py`, `bambu_core/bambu_profiles.py`, `gui/slicer.py`, `workspace/filaments.py`, `workspace/slicer_catalog.py`.
2. **Cloud print handoff + Phase 2 GUI seam (`ev-003`, `ev-005`):** Preserve `bsgui_url` HTTP contract untouched for Phase 2 Windows/Linux GUI drivers. When no `bsgui_url` is active for a cloud printer on non-macOS, copy sliced `.gcode.3mf` to a durable user folder before `stage_dir` cleanup, launch it in Bambu Studio / Bambu Connect, release preheat holds, and report `handoff_ready` (`transport: "manual_handoff"`).
3. **Thin Tauri v2 desktop wrapper + tray + remote web access (`ev-000`, `ev-001`, `ev-002`):** Probe `GET http://127.0.0.1:8012/health` (attach with `owns_server=false` if macOS `launchd` is already running, else spawn bundled Python `workspace/server.py`); point WebView directly at `http://127.0.0.1:8012`; hide to tray on window close; persist bind-host (`127.0.0.1` default + opt-in `0.0.0.0` toggle with Tailscale setup guide and explicit LAN security warnings).
4. **Packaging, unsigned CI installers & `ffmpeg` (`ev-004`):** Bundle relocatable CPython (`python-build-standalone` + `Pillow` wheel) + repo source as Tauri resources; build unsigned CI installers (`.dmg`, Windows NSIS `.exe`, Linux `.deb` + `.AppImage`) with env-gated signing hooks; install/detect `ffmpeg` without 40 MB installer bloat (Linux `.deb` `Recommends: ffmpeg`, Windows NSIS optional `winget` hook, macOS `.dmg` & `.AppImage` runtime detection + guided/one-click in-app install).

### Top 3 Over-Engineering Traps Identified
1. Frontend split (`tauri://localhost` / Vite rewrite) or brittle PyInstaller freezing breaking `sys.executable` / Phase 2 `gui/` loading.
2. Inventing unasked auth/TLS/proxy layers for `0.0.0.0` LAN mode OR weakening `_check_origin()` / `validate_host_path()` / `_allowed_slicer_roots()` on Windows/Linux.
3. Custom unverified cross-OS `ffmpeg` downloaders or complex `launchd` takeover machinery instead of `/health` attach + OS package managers.

### Trust Boundaries & `UNKNOWN` Deciding Facts
- Deliberate owner grants are **ALLOWED** (no external policy ceiling); LAN `0.0.0.0` bind is an explicit owner grant (`ev-001`), while `validate_host_path()`, `_allowed_slicer_roots()`, `_check_origin()`, and `ffmpeg` install verification govern untrusted actors.
- Single writer (`workspace/server.py`) enforced by `/health` attach-if-running on macOS.
- Four `UNKNOWN` platform facts recorded for verification in target-OS tests/CI: (1) Windows/Linux headless slicer CLI parity without `$DISPLAY`, (2) Bambu Connect CLI/file-association handoff on Windows/Linux, (3) Linux WebKitGTK WebGL2 rendering without `WEBKIT_DISABLE_DMABUF_RENDERER=1`, (4) Windows default NTFS ACLs on `%USERPROFILE%\.bambuild`.

---

## Pass 2 — Proposal Review & Gate Verdict

### Round 1 (`design-rev-1`, `2026-12-31T23:39:11Z`): **`NARROW`**
Challenger caught 5 concrete Critical-lane security & simplicity gaps in `design-rev-1`:
1. Removed `POST /api/desktop/shutdown`, `--parent-pid` polling, Windows Job Object FFI, HTTP-writable `ffmpeg_path`, unprivileged Linux `apt` one-click, and `/api/health` duplicate; replaced with `--exit-on-stdin-eof` + extended `GET /health`.
2. Added fail-closed `_require_direct_loopback()` (loopback peer + no `X-Forwarded-For`/`X-Forwarded-Host`/`Forwarded`) to `POST /api/desktop/network` and `POST /api/desktop/install-ffmpeg` (hardcoded `brew`/`winget` argv + single-flight lock).
3. Tightened Linux/Windows `slicer_engines.py` to enforce slicer binary/bundle matching in addition to allowed roots (blocking `/usr/bin/sh`, `cmd.exe`, etc.) and specified Windows case-insensitive root checking in `validate_host_path()`.
4. Specified deterministic exit-code-`75` Tauri respawn protocol for `bind_host` toggles and added `"handoff_ready"` to `TERMINAL_STATES` in `workspace/print_pipeline.py`.
5. Added negative security assertions in `T1` and `T2`.

### Round 2 (`design-rev-2`, `2026-12-31T23:41:15Z`): **`CONTINUE`** *(Gate cleared for `dual-review`)*
All 5 narrowing requirements verified in `design-rev-2`:
1. Removed `POST /api/desktop/shutdown`, `--parent-pid`, Win32 Job Object FFI, HTTP-writable `ffmpeg_path`, unprivileged Linux `apt`, and `/api/health`; replaced with `--exit-on-stdin-eof` + extended `GET /health`.
2. Direct-loopback guard (`_require_direct_loopback()`) enforced on `POST /api/desktop/network` and `POST /api/desktop/install-ffmpeg` (hardcoded `brew`/`winget` argv + single-flight lock).
3. Cross-OS `slicer_engines.py` requires both allowed roots and strict slicer binary/bundle identity matching (rejecting shells/interpreters); `validate_host_path()` enforces `case_insensitive=(os.name == "nt")`.
4. Deterministic exit-code-`75` Tauri respawn vs external `restart_required: true`; `"handoff_ready"` added to `TERMINAL_STATES`.
5. Negative security checks verified in `T1`–`T3`. No unsupported scope introduced.
