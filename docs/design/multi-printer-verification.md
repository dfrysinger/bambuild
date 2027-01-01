# Design Work Order: Model-Agnostic Multi-Printer Telemetry SSOT & 3-Tier Verification Bridge

- **Lane:** `Critical` (alters fail-closed target-printer switching, persisted cloud telemetry isolation across printers, macOS app-clone isolation, and production merge/release verification gates)
- **Status:** Approved (Pass 1 + Pass 2 `constraint-challenge` and Round 1–3 + closure `dual-review` passed with 0 open findings)
- **Base Commit:** `0619039` (`fix(gui): support multi-printer switching and P3C/H3C Vortek filament popups` on top of `934bfc2`)
- **Decision Record:** `docs/design/multi-printer-verification-decisions.json` (Packet Revision `mpt-v1`, 0 unresolved decisions)
- **Evidence Packet:** `docs/design/multi-printer-verification-evidence-packet.md`
- **Challenge Record:** `docs/design/multi-printer-verification-challenge.md`
- **Reframe Status:** `CLEAR` — all recorded constraints have verified provenance, the APFS CoW clone + `libbambu_networking.dylib` spike passed empirically, and no revisit condition is active.

---

## 1. Objective & Non-Goals

**Objective:** Eliminate single-printer telemetry and switching blind spots across every `bsgui` pathway and close the testing gap with a model-agnostic 3-tier verification pipeline (fast commit CI, merge-to-production real-app gate using multiple simultaneous virtual printers in an isolated Bambu Studio clone, and nightly full-matrix coverage).

**Non-Goals (Explicitly Out of Scope):**
1. **No new daemon, IPC bridge, or SQLite/database telemetry store:** Persist multi-printer snapshots through the existing single writer (`cloud/bambu_cloud.py watch`) and existing `cloud/status_store.py` JSON store.
2. **No new printer or cloud simulator stack:** Reuse `sim/virtual_printer.py` (all 16 `MODEL_SPECS` derived from `bambu_core.printer_specs.PRINTER_SPECS`) and `sim/virtual_cloud.py` as-is.
3. **No $O(N^2)$ real-GUI Cartesian sweep:** Exhaustive ordered all-pairs across all 16 models ($16 \times 16 = 256$ ordered pairs including same-model distinct-identity pairs) and state transitions runs in headless Tier 1 (seconds) and Virtual Cloud E2E; real Bambu Studio runs a 3-model representative set in `--merge` and a linear all-16-model rotation chain (`M1 -> M2 -> ... -> M16 -> M1` + state flips) in nightly `daily-selftest`.
4. **No mutation of stock `/Applications/BambuStudio.app` or user's real `~/Library/Application Support/BambuStudio` profile** (including via symlinks, `open -n`, relaunch without `--datadir`, or writing to live `cloud-status.json`), and **no silent `sudo` execution** inside tests or hooks.
5. **No real-Bambu-Studio execution on GitHub-hosted runners or GitHub-side workflow-dispatch gating:** GitHub Actions runs Tier 1 + Playwright Virtual Cloud E2E on every push/PR; real-Bambu-Studio Tier 2 enforcement (`--merge` + `pre-push` hook) governs local macOS pushes/tags to `main` on the developer's Mac (a self-hosted macOS GitHub runner is outside this scope).
6. **No new parallel model tables or model-specific special cases** (zero hardcoded `"P1S"` branches in production logic or tests).
7. **No Linux/Windows GUI automation implementation** (remains Phase 2 per earlier architecture).

---

## 2. Classification, Security Boundaries & Rollback (`Critical`)

**Why `Critical`:**
- **Fail-closed target-printer boundary:** A wrong-printer selection or cross-printer telemetry bleed can send a print, temperature change, unload, or stop command to the wrong physical printer, or silently falsely confirm a print started on a powered-off/other printer.
- **Host isolation boundary:** Real-Studio testing runs on a developer Mac that also has a live Bambu Studio instance, a live `cloud-status.json` watcher, and real physical printers; misrouted `open`/`osascript`/PID lookup, symlink write-through, SSDP multicast leakage, or live status-file writes could disturb the live Studio window, mutate real presets, or pollute LAN discovery.
- **Public repository hygiene:** Repo is public on GitHub; zero personal paths, usernames, LAN IPs, serials, or tokens may leak into files or test fixtures.

**Actor & Authority Classification:**
- **Owner-approved local developer grants:** One-time `sudo ifconfig lo0 alias 127.0.0.2..17` on `lo0`, APFS CoW test clone in `~/.bambuild/sim-studio-app/` (`d-004`), and macOS Screen Recording + Accessibility TCC permissions on the terminal/host running Tier 2/3. No external policy forbids these local grants; the harness verifies prerequisites (loopback aliases, clone freshness, TCC permissions) and fails closed with exact copy-pasteable setup instructions when absent rather than escalating privileges silently.
- **Automated safety controls (prevent automation mistakes, not owner choices):** Fail-closed printer verification before any click, fail-closed `bambu_connect.py` cloud online/idle gate, `dry_run=True` on real bound printers during `daily-selftest`, APFS CoW profile copies (zero symlinks to live profile), `enable_ssdp=False` (loopback-only isolation), distinct `CFBundleIdentifier` + `BSGUI_PID`/`BSGUI_DATADIR` + `BAMBU_CLOUD_STATUS`/`BAMBUILD_HOME` isolation, and `tests/check_public_hygiene.py`.

**Fail-Closed Evidence Required:**
1. Every `bsgui` command (`print` Studio, `print` Bambu Connect, all 10 `ACTIONS`) fails closed with exit code 4 when the target printer cannot be uniquely selected or is offline (including explicit `gcode_state == "OFFLINE"` in Bambu Connect), even when another printer is online or `IDLE` in `cloud-status.json`.
2. `gui/cloud.py:read_for_printer()` returns `None` whenever persisted status has no fresh entry uniquely matching `(serial, printer_name, printer_model)` — never silently returning another printer's telemetry, including when two configured printers share the same model.
3. Under isolation (`BSGUI_PID` or `BSGUI_DATADIR`), `gui/bsapp.py` refuses to fall back to `NSWorkspace`, refuses to touch stock `/Applications/BambuStudio.app` or another clone instance, never launches without `--datadir`, and `tests/e2e_bsgui_real_studio.py` refuses to seed telemetry if `BAMBU_CLOUD_STATUS` or `BAMBUILD_HOME` resolves to a live default path.
4. Before any real-Studio GUI interaction, `tests/e2e_bsgui_real_studio.py` runs an explicit macOS Screen Recording + Accessibility TCC preflight and fails closed with actionable grant instructions if ungranted.

**Rollback Path:**
- Every file change is isolated to `cloud/`, `gui/`, `bin/`, `tests/`, and `docs/design/` — standard `git revert` restores prior behavior cleanly.
- Persisted `cloud-status.json` remains 100% backwards-compatible: top-level legacy keys (`connected`, `at`, `device_id`, `print`, `token_expires_at`) remain pinned strictly to the token's primary `dev_id` alongside the new `"devices": {dev_id: snapshot}` map, so reverting code never breaks existing state files or identity-less readers.
- APFS CoW test clone lives strictly in `~/.bambuild/sim-studio-app/` and can be deleted with `rm -rf ~/.bambuild/sim-studio-app` without affecting `/Applications/BambuStudio.app`.
- Loopback aliases on `lo0` are cleanly removable via `sudo ifconfig lo0 -alias 127.0.0.X`.

---

## 3. Constraint Provenance & Reframe Gate

| Constraint | Provenance | Binding Owner / Evidence | Protected Invariant | Revisit Condition |
|---|---|---|---|---|
| Zero hardcoded P1S assumptions; any printer A → any printer B in all states (including same-model pairs) | User outcome (`d-001`) | Direct user quote `d-001` | Model-agnostic multi-printer correctness | Never unless user drops multi-printer support |
| Real Bambu Studio driven against multiple simultaneous virtual printers (online & offline) + screenshots secondary + Virtual Cloud for cloud stack | User outcome (`d-001`) | Direct user quote `d-001` | Real-app UI/OCR/dropdown parity | Revisit only if Bambu Studio replaces GUI automation with an official local API |
| 3-tier cadence: fast commit CI, merge-to-production real gate (`--merge` + `pre-push` on `main`), nightly full matrix | User outcome (`d-002`, `d-005`) | Direct user quotes `d-002`, `d-005` | Thoroughness without slowing commits | Revisit if self-hosted macOS GitHub runner is added later |
| Keep `/Applications/BambuStudio.app` and live profile untouched via APFS CoW clone + preserved entitlements + distinct bundle ID + CoW datadir copies (no symlinks) | Scoped approval (`d-004`) + platform behavior | Spike proved stock app has 7,641 sealed resources + hardened runtime; CoW clone with preserved entitlements loads `libbambu_networking.dylib` (`True`); `dismiss_startup_dialogs()` writes preset updates to `system/` | Stock app signature & live profile integrity | Revisit if a future macOS or Bambu Studio release rejects ad-hoc cloned bundles loading `libbambu_networking.dylib` |
| Loopback aliases `127.0.0.2..17` + `enable_ssdp=False` for N simultaneous virtual printers on standard ports (`8883`/`3000`/`3002`) | Platform behavior | Verified `127.0.0.2` raises `EADDRNOTAVAIL` on default macOS `lo0`; stock `libbambu_networking.dylib` hardcodes port `8883`; `sim/virtual_printer.py` SSDP sends to multicast `239.255.255.250:2021` on unbound UDP | Strictly host-local multi-printer isolation (zero LAN/live-Studio leakage) | Revisit if Bambu Studio adds per-printer custom LAN MQTT port config |
| macOS TCC Screen Recording / Accessibility required on the exact process driving GUI capture/clicks | Platform behavior | Spike proved ungranted subshell `bsapp.capture()` fails with Screen Recording error while TCC-granted host succeeds | Reliable real-Studio capture & deterministic fail-closed diagnostics | Revisit only if macOS removes TCC gating for WindowServer capture |
| Single writer (`bambu_cloud.py watch`) for persisted `cloud-status.json`; test harnesses write only to isolated `BAMBU_CLOUD_STATUS` | Existing architecture | Codebase audit: 1 production writer (`cloud/bambu_cloud.py:674`), multiple readers | Atomic persistence without multi-writer race conditions | Revisit only if a second independent production writer process is introduced |
| Exhaustive $16 \times 16$ ordered pairs in headless Tier 1; 3-model representative set in `--merge`; linear 16-model rotation in nightly real Studio | Measured capacity | Real-Studio switch takes ~5–15s per hop; $16 \times 16$ real GUI would take >45 min and flake on focus; headless $16 \times 16$ runs in <3s | Full model-pair coverage + bounded merge (~2–4 min) and nightly windows | Revisit if real-Studio switch latency drops below 1s |

**Reframe Gate:** Stop implementation and return to `design-doc` (`Reframe Status: OPEN`) if:
1. A future Bambu Studio update breaks ad-hoc CoW clone loading of `libbambu_networking.dylib` even with preserved entitlements.
2. Distinct `CFBundleIdentifier` + `BSGUI_PID`/`BSGUI_DATADIR` isolation still allows `open`/`osascript`/`ensure_running` to touch the user's running stock Bambu Studio instance.
3. A second production process needs to write live `cloud-status.json` concurrently with `bambu_cloud.py watch`.

**Current Reframe Status:** `CLEAR` (verified by spike + codebase audit on `0619039`).

---

## 4. Reuse Contract

| Need | Existing Owner Reused | Why Extension (Not New Component) |
|---|---|---|
| Per-printer persisted cloud telemetry & per-device `pushall` | `cloud/status_store.py` + `cloud/bambu_cloud.py watch` (reusing `fetch_bound_devices` and `BambuCloudMqttHub`'s per-serial `pushall` pattern) | Single existing writer already holds an open Cloud MQTT connection and atomic JSON writer; adding multi-device subscription + per-device `pushall` + `"devices"` map requires zero new daemons or locks. |
| Printer-scoped `bsgui` telemetry reads | `gui/cloud.py` (`matches_printer`, `read`, `wait`) | Already centralizes `bsgui`'s cloud reads; adding `read_for_printer` / `wait_for_printer` fixes all 17 raw call sites in one place. |
| Target-printer switching & row-grouped OCR matching | `gui/device.py` (`show_device_tab`, `select_printer`, `_group_ocr_rows`, `_printer_row_matches`) | Already landed in `0619039`; reusing in `gui/server.py:ACTIONS`, `Device` methods, and `gui/bambu_connect.py` eliminates divergent logic. |
| Virtual Bambu LAN printers & fault injection | `sim/virtual_printer.py` (`VirtualBambuPrinter`, `VirtualPrinterState`, `start_control_http`, `MODEL_SPECS`) | Already implements all 16 models, TLS MQTT, Bind, FTPS, cameras, and live `/fault` HTTP control. |
| Isolated Studio launcher | `bin/sim-studio` + `gui/bsapp.py` | Already manages `--datadir` and sim certs; extending with `--prepare-clone` and `--farm` keeps one launcher SSOT. |
| Virtual Cloud integration | `sim/virtual_cloud.py` + `tests/test_cloud_multi_model_e2e.py` | Already tests multi-model loopback Cloud HTTPS + TLS MQTT. |
| Offline test runner, hooks & nightly check | `bin/run-tests`, `bin/install-hooks`, `bin/daily-selftest`, `tests/test_arch_guards.py` | Extending existing entry points avoids fragmented scripts and guarantees GitHub CI + local hooks share one runner. |

---

## 5. Affected Data Flow & Implementation Specification

```text
User / Workspace / Agent
        │
        ▼
  gui/server.py (_run_action: single RLock, ALWAYS binds printer_name + printer_model)
   ├── cmd == "print" (Studio) ──────► gui/printjob.py ──► Device(name, model) ──► show_device_tab() [switch BEFORE offline check]
   ├── cmd == "print" (Connect) ─────► gui/bambu_connect.py ──► grouped-row switch + full-label readback + fail-closed cloud online/idle gate
   └── cmd in ACTIONS (10 cmds) ─────► Device(name, model) ──► show_device_tab() [switch BEFORE offline check]
                                              │
                                              ▼
                                    gui/cloud.py:read_for_printer(name, model)
                                              │
                                              ▼
                                    cloud/status_store.py:read_raw_status_for_device(dev_id)
                                              ▲
                                              │ (1 writer, atomic write, pinned primary top-level mirror)
                                    cloud/bambu_cloud.py watch (subscribes + initial/periodic/trigger pushall for ALL bound serials)
```

### Slice 1 — Per-Printer Cloud Telemetry SSOT, Multi-Device `watch`, & Sibling `gui/` Bug Fixes
1. **`cloud/status_store.py`:**
   - Keep existing `read_raw_status()` backwards-compatible.
   - Add `read_raw_status_for_device(dev_id, path=None, max_age_s=DEFAULT_FRESH_S, now=None)`:
     - Checks `data.get("devices", {}).get(dev_id)` first (validating `connected`, freshness `age <= max_age_s`, and `print.gcode_state`).
     - Falls back to legacy top-level `data` **only if** `(data.get("device_id") or data.get("print", {}).get("dev_id")) == dev_id`.
     - Returns `None` (fail closed) whenever `dev_id` does not match or entry is stale/disconnected.
   - Add `list_fresh_devices(path=None, max_age_s=DEFAULT_FRESH_S, now=None)` for multi-printer health checks in `bin/daily-selftest`.
2. **`cloud/bambu_cloud.py`:**
   - Remove hardcoded `"P1S"` fallback tie-breaker at `_finalize_login_token` (`:227`) — pick the first online bound printer (or first bound printer if none online) without model favoritism.
   - Extend `watch` (`:691-795`) to:
     - Discover all bound cloud serials via existing `fetch_bound_devices()` (falling back to `[primary_dev]` if bind fetch is unavailable).
     - Subscribe to `device/<dev_id>/report` for **every** bound serial on its single MQTT socket.
     - Send `pushall` to `device/<dev_id>/request` for **every** subscribed serial: (a) immediately on initial connect and reconnect, (b) periodically every 300s, and (c) whenever `want-pushall` is triggered (supporting optional target serial in trigger file or refreshing all subscribed serials).
     - Maintain per-device merged snapshots in `state["devices"][dev_id]` (each carrying its own `connected`, `at`, `device_id`, `print`, and marking `gcode_state == "OFFLINE"` / `connected = False` when a device reports offline or bind refresh marks it offline).
     - **Pin the legacy top-level projection** (`device_id`, `connected`, `at`, `print`, `token_expires_at`) **strictly to the token's configured primary `dev_id`** — NEVER rotate top-level fields on reports from secondary devices, so identity-less legacy readers (`agentctl`, `workspace/filaments.py`, `workspace/printers.py:1841`) remain 100% stable.
3. **`gui/cloud.py`:**
   - Add `_resolve_device_serial(printer_name=None, printer_model=None)` reading `printers.json` (never logging serials) with **strict disambiguation**:
     1. Exact normalized `name` or `id` match first (if uniquely matched, return its serial).
     2. Canonical model equivalence (`normalize_printer_model`) **only when no exact name/id matched AND exactly one configured printer has that model** (if 2+ printers share the same model and exact name didn't match, return `None` — fail closed!).
   - Add `read_for_printer(printer_name=None, printer_model=None, serial=None, now=None)`:
     - When any target identity (`serial`, `printer_name`, or `printer_model`) is provided, resolves `dev_id` via `_resolve_device_serial`, reads strictly that device's snapshot via `status_store.read_raw_status_for_device(dev_id, ...)`, and returns `None` if absent/mismatched/stale.
     - Only when *no* target identity is provided does it fall back to legacy `read(now=now)`.
   - Add `wait_for_printer(pred, timeout, printer_name=None, printer_model=None, serial=None, every=0.5)` using `read_for_printer(...)`.
   - Keep `read()` and `wait()` only for callers explicitly outside `gui/` (blocked inside `gui/` by AST guard).
4. **`gui/device.py`:**
   - Update `Device.__init__(self, printer_name=None, printer_model=None)` to store `self.printer_name` and `self.printer_model`.
   - Update `show_device_tab(self, printer_name=None, printer_model=None)` to default to `self.printer_name` / `self.printer_model` so all 8 internal `self.show_device_tab()` calls automatically preserve target printer identity.
   - Tighten `_printer_row_matches()` / `select_printer()` so when multiple visible dropdown rows share the same model (e.g. `"Workshop P3C"` and `"Garage P3C"`), exact custom-name matching takes strict precedence over model-only equivalence and fails closed if ambiguous.
   - Replace all 13 raw `cloud.read()` calls and `cloud.wait()` calls in `gui/device.py` with `cloud.read_for_printer(self.printer_name, self.printer_model)` / `cloud.wait_for_printer(...)`.
5. **`gui/server.py`:**
   - In `_run_action` (`:106-111`, `ACTIONS`): construct `d = device.Device(printer_name=printer_name, printer_model=printer_model)` and when `printer_name` or `printer_model` is provided, call `d.show_device_tab(printer_name=printer_name, printer_model=printer_model)` *before* `d.verify_selected_printer(printer_name, expected_model=printer_model)`.
   - Keep `printjob.send` and `bambu_connect.send` forwarding `(printer_name, printer_model)` (enforced by AST guard).
6. **`gui/printjob.py` & `gui/bambu_connect.py`:**
   - In `gui/printjob.py`: replace remaining `cloud.read()` calls **and** the legacy top-level `cloud.matches_printer(...)` gates (`:331, :414`) directly with `cloud.read_for_printer(printer_name, printer_model)` so every bound printer (not just the primary) uses per-device cloud telemetry, and construct `Device(printer_name=printer_name, printer_model=printer_model)`.
   - In `gui/bambu_connect.py`:
     - Replace single-token dropdown loop (`:567`) with `device._group_ocr_rows(dd_words)` + exact-first `_printer_row_matches(printer_name, row_txt, expected_model=printer_model)`.
     - Fix `read_send_modal()` (`:270-284, :364-369`) to **preserve the full selected printer label** (stripping only status suffixes like `"Idle"` / `"(Online)"`, NOT collapsing `"Workshop P3C"` down to `"P3C"`), so final readback distinguishes two custom-named printers of the same model and catches failed dropdown clicks.
     - Replace `cloud.read()` at `:406` (`_confirm_cloud_started`) and `:446` (`send`) with `cloud.read_for_printer(printer_name, printer_model)` and pass `(printer_name, printer_model)` into `_confirm_cloud_started(...)` at `:707`.
     - Preserve the existing **fail-closed** non-`dry_run` gate (`:447-448`: refuse blind Bambu Connect print when `read_for_printer` is `None`), **and** explicitly reject `str(c.get("state") or "").upper() == "OFFLINE"` with exit code 4 (before any Send click, and also fail closed on explicit `OFFLINE` during `dry_run` after target selection readback!).
7. **`gui/bsapp.py` & `gui/printjob.py` (Strict Clone Process Isolation):**
   - Resolve `APP_PATH` dynamically via helper `_app_path(app_path=None)` honoring `os.environ.get("BSGUI_APP")` (not frozen only at import time) and resolve bundle ID dynamically from `<app_path>/Contents/Info.plist`.
   - Honor `BSGUI_PID` (exact PID pin) and `BSGUI_DATADIR` (exact `--datadir <path>` argv match) in `_filter_gui_pids()` / `process_pid()` / `app_pid()` **only when targeting Bambu Studio / the clone** (never applying Studio pins to Bambu Connect `app_path`).
   - **Fail-closed lookup under isolation:** When `BSGUI_PID` or `BSGUI_DATADIR` is set for Studio, `app_pid()` **MUST NOT** fall back to `NSWorkspace` bundle-path lookup — if the pinned process is absent, return `None` immediately!
   - **Safe file open & launch under isolation:**
     - **Do NOT use `open -n`** for opening `.gcode.3mf` files. Every isolated clone run (`e2e_bsgui_real_studio.py`) holds an exclusive non-blocking `fcntl.flock` lock (`~/.bambuild/sim-studio-app/.lock`) across clone launch, validation, file delivery, and teardown so no concurrent merge/nightly run can ever spawn a sibling from the same clone bundle. Before invoking `open -g -a <clone_app_path> <file> --args --datadir <BSGUI_DATADIR>`, `open_file()` verifies `len(bundle_pids) == 1 and bundle_pids[0] == pinned_pid` (refusing immediately with `GuiError` if the pinned PID disappeared or a sibling exists), and immediately after `open` re-verifies that `bundle_pids` is STILL `[pinned_pid]` (failing closed and killing any rogue extra PID if a launch race occurred). Passing `--args --datadir <BSGUI_DATADIR>` ensures that even a crash-race fallback could never touch the live profile.
     - In `ensure_running()`: when `BSGUI_DATADIR` is set, launch `<clone_exe> --datadir <BSGUI_DATADIR>` directly via `subprocess.Popen` (never `open -g -a` without `--datadir`). When `BSGUI_PID` is pinned and that process is dead, fail closed (`GuiError`) rather than silently launching or attaching to another instance.

### Slice 2 — Tier 1 Fast Commit/PR CI: Exhaustive Headless Stateful `bsgui` Matrix + AST Guards
1. **`tests/test_bsgui_multi_printer_e2e.py`** (runs automatically inside `bin/run-tests` and GitHub CI):
   - Builds a **stateful fake Bambu Studio + Bambu Connect window simulator** where clicking dropdowns mutates active printer, offline banner, Wi-Fi icon color, and Send dialog state.
   - **Exhaustive $16 \times 16$ ordered model-pair matrix** derived directly from `bambu_core.printer_specs.PRINTER_SPECS`:
     - Iterates **every ordered pair `(src_model, dst_model)`** across all 16 models ($256$ ordered pairs — including all 16 same-model distinct-identity pairs like `"Workshop P3C"` vs `"Garage P3C"`) across source states (`offline`, `idle`, `running`) with a third printer C seeding poisoned `RUNNING` telemetry in `cloud-status.json`, asserting the executed pair count equals `len(PRINTER_SPECS) ** 2` (runs in <3s in pure Python!).
   - **All `bsgui` entry points parity sweep:** Exercises Studio `print` (`dry_run=True` and `dry_run=False` with `confirm_sent`), Bambu Connect `print` (multi-word & status-suffixed rows + same-model custom-name readback + failed-click detection), and **all 10 non-print `ACTIONS`** (`light`, `temp`, `speed`, `pause`, `resume`, `stop`, `load`, `unload`, `ams-get`, `ams-set`) under "parked on offline/busy A + poisoned C `RUNNING`".
   - **Fail-closed negative cases:** Target B offline (exit 4 even when A is online and C is `IDLE`), Bambu Connect fresh explicit `gcode_state="OFFLINE"` (exit 4, zero Send clicks), Bambu Connect stale/missing target status (fail closed), same-model ambiguous serial resolution (returns `None`), and `bsapp.app_pid()` refusal when pinned `BSGUI_PID` is dead while a sibling clone instance is running on another datadir.
   - **Multi-device `bambu_cloud.py watch` integration test against `sim/virtual_cloud.py`:** Runs the real `watch` loop against Virtual Cloud with 2 quiet online bound printers A and B, proving initial + periodic/trigger `pushall` populates both `devices[A]` and `devices[B]` with fresh `gcode_state` while top-level legacy fields stay pinned strictly to primary A!
2. **`tests/test_arch_guards.py` (New AST Fitness Guards):**
   - **Guard 35 — No raw `cloud.read()` / `cloud.wait()` in `gui/` outside `gui/cloud.py`:** AST-scans all `gui/*.py` (excluding `gui/cloud.py`) and fails if any call invokes `cloud.read(` or `cloud.wait(`.
   - **Guard 36 — Every `gui/server.py` action dispatch binds target printer identity:** AST-verifies `_run_action` forwards `printer_name` and `printer_model` into `printjob.send`, `bambu_connect.send`, and `device.Device(...)` / `show_device_tab(...)` before `verify_selected_printer(...)`.
   - **Guard 37 — No hardcoded `"P1S"` fallback tie-breaker in `cloud/bambu_cloud.py`:** Verifies `_finalize_login_token` has no `"P1S"` literal preference.

### Slice 3 — Tier 2 & Tier 3 Real Bambu Studio Multi-Virtual-Printer Farm
1. **`bin/sim-studio` (Extended):**
   - `--prepare-clone`: Idempotently creates/refreshes `~/.bambuild/sim-studio-app/BambuStudioSim.app` via `cp -cR /Applications/BambuStudio.app ...` (auto-refreshes when stock `CFBundleShortVersionString`/`CFBundleVersion` changes), appends local sim CA to **only** the clone's `Contents/Resources/cert/printer.cer`, sets `CFBundleIdentifier = com.bambulab.bambu-studio.simtest`, preserves stock entitlements (`codesign --display --entitlements :-`), and ad-hoc signs with `--entitlements`. Never touches `/Applications/BambuStudio.app`.
   - `--check-loopback` / `--loopback-setup-cmd`: Checks whether `127.0.0.2..127.0.0.17` can be bound; if not, prints only the exact copy-pasteable one-time `sudo ifconfig lo0 alias ...` command. Never runs `sudo` silently.
   - `--farm <models>` (e.g., `--farm P1S,P3C,H2D` or `--farm all`):
     - Spawns N simultaneous `VirtualBambuPrinter` instances on `127.0.0.2..(1+N)` with unprivileged ports `8883`, `3000`, `3002`, explicitly passing `ftps_port=None, camera_rtsps_port=None, enable_ssdp=False` (zero privileged `<1024` binds and zero UDP multicast LAN/live-Studio discovery leakage!), plus HTTP fault-injection control endpoints on `127.0.0.1:18910..`.
     - Seeds isolated `--datadir` using **APFS CoW copies (`cp -cR`)** of `plugins`, `system`, `printers`, `hms` (ZERO symlinks into `~/Library/Application Support/BambuStudio`!) and writes a clean `BambuStudio.conf` with all N printers (`ip_address`, `access_code`, `user_access_code`, `models`, `single_instance: False`, `user_last_selected_machine` parked on printer 0). Live proof must confirm the clone's Device dropdown lists all N farm printers with `enable_ssdp=False`; if Studio does not populate them without SSDP, stop and trigger the Reframe Gate rather than re-enabling LAN multicast.
     - Emits a generated isolated `printers.json` and isolated `cloud-status.json` path inside the farm's temp directory.
2. **`tests/e2e_bsgui_real_studio.py`:**
   - Supports `--mode merge` (3 contrasting models: `P1S` 4-slot AMS, `P3C` 7-slot rack AMS, `H2D` dual-nozzle + HT) and `--mode nightly` (all 16 `MODEL_SPECS` in linear rotation chain `M1 -> M2 -> ... -> M16 -> M1` with state transitions).
   - **Strict isolation & TCC preflight before any GUI action:**
     - Sets `BSGUI_APP=<clone>`, `BSGUI_DATADIR=<tmp_datadir>`, `BSGUI_PID=<clone_pid>`, `BAMBUILD_HOME=<tmp_home>`, and `BAMBU_CLOUD_STATUS=<tmp_home>/cloud-status.json` — and **refuses to run or seed** if `BAMBU_CLOUD_STATUS` or `BAMBUILD_HOME` resolves to any live default path or if any symlink in `--datadir` resolves into `~/Library/Application Support/BambuStudio`!
     - Runs strictly **in-process** (no external `--bsgui-url` indirection) so the exact same process owns the clone PID, datadir, `BAMBU_CLOUD_STATUS`, `BAMBUILD_HOME`, and TCC preflight. Executes an explicit **TCC preflight** (`AXIsProcessTrusted()` + non-blank `bsapp.capture()` on the clone window) before any GUI click; if Screen Recording or Accessibility is missing on the invoking terminal/LaunchAgent, fails closed immediately with exact macOS Privacy & Security grant instructions.
   - Exercises live virtual printers via HTTP `/fault`:
     1. Printer 0 `offline=True`, Printer 1 `online + IDLE`, Printer 2 `online + RUNNING` (poisoned isolated `cloud-status.json` seeded for Printer 2): clone starts parked on offline Printer 0 → switches to Printer 1 → runs `dry_run` print + non-print control (`ams-get` / `light`) on Printer 1.
     2. Switches Printer 1 → Printer 2 → verifies busy/state readback on Printer 2.
     3. Flips Printer 1 `offline=True` via `/fault` → proves fail-closed refusal (exit 4) when targeting Printer 1 even while Printer 2 is online.
     4. Brings Printer 0 `online=True` → switches back to Printer 0 → proves symmetric switching in every direction.
   - Always terminates the cloned process and cleans up temporary dirs in `finally`.

### Slice 4 — Three-Tier Runners, Merge Gate Hook & Nightly Full Matrix
1. **`bin/run-tests`:**
   - Default (`bin/run-tests` — Tier 1 Commit/PR CI): All offline Python suites (including exhaustive `tests/test_bsgui_multi_printer_e2e.py` and updated `tests/test_arch_guards.py`), `check_public_hygiene.py --self-test`, `test_*.mjs`, and `cargo test --locked`.
   - `--merge` (Tier 2 Merge-to-Production Gate): Runs Tier 1 **plus**:
     - Live CLI slice matrix (`tests/test_filament_profiles.py` with `BAM_REQUIRE_LIVE_CLI=1` when slicer binary present),
     - Playwright Virtual Cloud & user-journey suites (`tests/e2e_cloud_multi_model.mjs`, `tests/e2e_user_journeys.mjs` when Playwright available),
     - Real Bambu Studio multi-virtual-printer gate (`tests/e2e_bsgui_real_studio.py --mode merge` on macOS — fails closed with actionable setup/TCC message if prerequisites are missing; skippable *only* via explicit `BAM_SKIP_REAL_STUDIO=1` on headless CI).
     - **Stamp eligibility:** Writes `.git/bambuild-merge-gate.json` (gitignored inside `.git/`) **only when** the git tree is clean **and** every Tier 2 suite actually executed and passed (never writes a reusable stamp when `BAM_SKIP_REAL_STUDIO=1` or any Tier 2 suite was skipped).
   - `--plan-only`: prints the resolved suite list without executing (for deterministic unit testing of Tier 1 vs Tier 2 plans).
2. **`bin/install-hooks`:**
   - Installs fast `pre-commit` hook (`test_arch_guards.py` + `check_public_hygiene.py`).
   - Installs `pre-push` hook: when pushing refs targeting `refs/heads/main` or `refs/tags/v*`, unsets `BAM_SKIP_REAL_STUDIO` (so an inherited skip env var can never silently bypass Tier 2), verifies the exact outgoing commit SHA matches `HEAD`, and requires either a valid `.git/bambuild-merge-gate.json` stamp for that exact SHA or an actual full `bin/run-tests --merge` pass (with explicit `BAM_SKIP_MERGE_GATE=1` as the sole intentional escape hatch). Feature-branch pushes stay instant.
3. **`bin/daily-selftest`:**
   - Checks multi-device cloud telemetry & token expiry across all fresh devices via `status_store.list_fresh_devices()`.
   - Adds `--full-matrix` (enabled by default in nightly runs when Mac is idle):
     - Runs `tests/e2e_bsgui_real_studio.py --mode nightly` (all 16 models linear chain + fault-injected transitions) when loopback aliases, clone, and TCC are ready.
     - Runs a safe multi-printer real-app `dry_run=True` canary across **every** online bound cloud printer configured in `printers.json` (in both real Bambu Studio and Bambu Connect when available — verifies switching & Send dialog readback, clicks Cancel, never prints).

---

## 6. Realistic Failure Model

| Production Failure Scenario | How Design Prevents / Catches It |
|---|---|
| Studio parked on powered-off printer A when user sends print or `light`/`temp`/`ams-get` to printer B | `Device` + `server.py:ACTIONS` + `printjob.py` switch to B inside `show_device_tab()` *before* checking `printer_offline()`. Caught by Tier 1 exhaustive matrix, Tier 2 `--merge`, and Tier 3 nightly. |
| Secondary idle printer B never receives `pushall` or goes stale in `cloud-status.json` | Multi-device `bambu_cloud.py watch` sends initial, periodic (300s), and trigger-driven `pushall` per bound serial; tested live against `sim/virtual_cloud.py`. |
| Two printers of the same model (`"Workshop P3C"` vs `"Garage P3C"`) collide in telemetry or Bambu Connect readback | Exact-name-first `_resolve_device_serial` + full-label readback in `bambu_connect.py` + uniqueness disambiguation; fails closed on ambiguity. |
| Secondary printer report rotates legacy top-level `cloud-status.json` and confuses identity-less readers | Top-level legacy projection stays strictly pinned to token's primary `dev_id`. |
| Real-Studio test clone writes preset updates through symlinks, escapes via `open -n`, leaks SSDP to LAN, or seeds live `cloud-status.json` | CoW `cp -cR` datadir copies (zero symlinks), no `open -n`, `ensure_running` uses `--datadir`, `enable_ssdp=False`, isolated `BAMBU_CLOUD_STATUS` + `BAMBUILD_HOME`, and strict fail-closed refusal checks. |
| Future PR adds a new `bsgui` action forgetting printer switching or using raw `cloud.read()` | Fails immediately in `pre-commit` and GitHub CI via `tests/test_arch_guards.py` AST guards 35–37. |

---

## 7. Deterministic Check Contract

| # | Acceptance Criterion (Observable) | Owning Check | Input / State Transition | Expected Pass vs. Fail Signal |
|---|---|---|---|---|
| AC-1 | `status_store`, multi-device `watch`, and `gui/cloud.py` isolate telemetry per serial, send per-device `pushall`, keep legacy top-level pinned to primary `dev_id`, and disambiguate same-model printers | `tests/test_cloud.py` + `tests/test_bsgui_multi_printer_e2e.py` | (a) Real `watch` against `sim/virtual_cloud.py` with 2 quiet bound devices A & B; (b) multi-device `cloud-status.json` with A `RUNNING`, B `IDLE`, C missing; (c) two same-model printers (`"Workshop P3C"`, `"Garage P3C"`) | Both `devices[A]` and `devices[B]` populate fresh `gcode_state`; B reports leave top-level `device_id`/`print` pinned to A; `read_for_printer(B)` returns B; `read_for_printer(C)` returns `None`; ambiguous same-model query returns `None`. |
| AC-2 | Every `bsgui` command (`print` Studio, `print` Connect, all 10 `ACTIONS`) switches away from offline/busy A to B before checking online state across the **full** $16 \times 16$ model product | `tests/test_bsgui_multi_printer_e2e.py` | Full product of all `PRINTER_SPECS` ordered pairs (`16 × 16 = 256`, including same-model distinct-identity pairs) × source states (`offline`, `idle`, `running`) + poisoned C `RUNNING` + all 12 `bsgui` commands | Executed pair count == `len(PRINTER_SPECS) ** 2`; every command switches to B and succeeds; fails if any pair is skipped, offline check fires on A, or poisoned C leaks. |
| AC-3 | Every `bsgui` command fails closed (exit 4, zero Send clicks) when target B is offline — including Bambu Connect fresh explicit `gcode_state="OFFLINE"` and missing/stale status | `tests/test_bsgui_multi_printer_e2e.py` | Parked on online A targeting offline B with poisoned C `IDLE`; Bambu Connect with fresh `OFFLINE` report and with disconnected/stale B | Returns `ok=False`, `exit_code=4`, 0 Send clicks; fails if A is used or C's `IDLE` clears B. |
| AC-4 | Bambu Connect matches multi-word/status-suffixed rows (`"Workshop P3C Idle"`) AND preserves full label at final readback to catch failed switches between two same-model printers | `tests/test_bsgui_multi_printer_e2e.py` + `tests/test_ocr_ui.py` | Multi-row dropdown with `"Workshop P3C Idle"` and `"Garage P3C Idle"`, including negative case where click leaves `"Garage P3C"` selected | Valid click selects and verifies `"Workshop P3C"`; stalled click fails closed instead of matching `"P3C"` model token. |
| AC-5 | Zero raw `cloud.read()`/`cloud.wait()` in `gui/` outside `gui/cloud.py`; all `gui/server.py` routes bind `(printer_name, printer_model)`; zero hardcoded `"P1S"` fallback in `bambu_cloud.py` | `tests/test_arch_guards.py` (Guards 35–37) | AST scan of `gui/*.py` and `cloud/bambu_cloud.py` | Red on deliberate raw `cloud.read()` injection; green on compliant code. |
| AC-6 | `bsapp` honors `BSGUI_PID`/`BSGUI_DATADIR`/`BSGUI_APP` (Studio only), skips `NSWorkspace` fallback under isolation, holds exclusive clone lock + pre/post single-PID checks on file delivery, never uses `open -n`, and launches with `--datadir` | `tests/test_bsgui_multi_printer_e2e.py` | Synthetic `ps` tables (valid pin, absent pinned PID with live sibling clone, pre-delivery missing pin/sibling, **post-delivery pin exit / sibling spawn race**, and concurrent clone-lock contention) + launch/open argv assertions | Valid pin returns only target clone PID; absent pin returns `None`; concurrent clone lock fails closed; file delivery refuses on pre- or post-delivery pin loss or sibling presence, never uses `-n`, and passes `--args --datadir`; relaunch uses `--datadir`. |
| AC-7 | `bin/sim-studio --prepare-clone` & `--farm` keep stock `/Applications/BambuStudio.app` untouched, use CoW copies (zero symlinks to real profile), seed `user_access_code` + `access_code` + `ip_address`, disable SSDP (`enable_ssdp=False`) and privileged ports (`ftps_port=None, camera_rtsps_port=None`), isolate `BAMBU_CLOUD_STATUS`/`BAMBUILD_HOME`, and populate all N farm printers in the clone's Device dropdown | `tests/test_virtual_printer.py` + live macOS proof | Clone + farm fixture checks + live macOS stock SHA-256 & dropdown listing verification | Stock `printer.cer` SHA-256 unchanged; clone has sim CA + `com.bambulab.bambu-studio.simtest` + preserved entitlements; 0 symlinks into real profile; `enable_ssdp=False`; `user_access_code` seeded; harness refuses live `BAMBU_CLOUD_STATUS`/`BAMBUILD_HOME`; live clone lists all N printers without SSDP (or triggers Reframe Gate). |
| AC-8 | `bin/run-tests --merge` executes Tier 1 + merge-gate suites (strictly in-process TCC preflight + real-Studio gate on macOS), stamps only unskipped clean runs, and `bin/install-hooks` installs commit-bound `pre-push` hook on `main`/`v*` that refuses `BAM_SKIP_REAL_STUDIO=1` bypass | `tests/test_daily_selftest.py` + `tests/test_bsgui_multi_printer_e2e.py` | `--plan-only` verification + temp git repo `pre-push` test (feature branch, `main` with/without verified SHA stamp, and `BAM_SKIP_REAL_STUDIO=1` skipped run) | Feature pushes pass immediately; `main` push enforces unskipped `--merge` for exact outgoing SHA; skipped run writes no stamp and cannot authorize `main` push; missing TCC/loopback fails closed with actionable instructions. |
| AC-9 | `bin/daily-selftest` monitors all fresh bound devices and runs nightly 16-model real-Studio chain + multi-printer bound `dry_run=True` canary when idle | `tests/test_daily_selftest.py` | Mocked multi-printer `printers.json` + multi-device `cloud-status.json` | Exercises every online bound printer with `dry_run=True` only (never `dry_run=False`) and checks all devices. |
| AC-10 | Public repository hygiene remains spotless | `tests/check_public_hygiene.py --self-test` | Full repo scan | Zero personal paths, usernames, IPs, serials, or tokens. |

---

## Definition of Done — Multi-Printer Verification Bridge

This work is done when **all** of the following are verified on one frozen candidate:
1. All Slice 1–4 production, harness, guard, and runner changes are implemented cleanly on top of `0619039` with zero hardcoded P1S assumptions.
2. AST architecture guards (Guards 35–37 in `tests/test_arch_guards.py`) are proven red on a deliberate violation and green on the candidate.
3. Full Tier 1 offline test suite (`bin/run-tests`, including exhaustive $16 \times 16$ `tests/test_bsgui_multi_printer_e2e.py`, `tests/test_cloud_multi_model_e2e.py`, `tests/test_arch_guards.py`, `tests/check_public_hygiene.py --self-test`, JS suites, and `cargo test --locked`) passes 100%.
4. Live macOS proof verifies:
   - APFS CoW test clone creation + launch + `libbambu_networking.dylib` load leaving `/Applications/BambuStudio.app` untouched (`printer.cer` SHA-256 unchanged, zero symlinks into live profile).
   - Multi-virtual-printer farm startup (`bin/sim-studio --farm`), TCC preflight behavior, and `e2e_bsgui_real_studio.py --mode merge` (or, if one-time `sudo` loopback aliases / TCC grants have not yet been authorized by the user, proves clean fail-closed setup instructions and pauses only for that one-time owner grant before final Tier 2 live sign-off).
   - `bin/run-tests --merge --plan-only`, `bin/install-hooks` `pre-push` SHA binding, and `bin/daily-selftest --skip-gui` verified cleanly.
5. Independent `constraint-challenge` (Pass 1 + Pass 2) and bounded `dual-review` (latest Claude Opus + latest full GPT) pass with zero unresolved `must-fix` findings on both the design work order and the final implementation diff.
6. All changes are cleanly committed on `main`.
