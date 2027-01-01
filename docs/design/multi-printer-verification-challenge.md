# Constraint Challenge Record — Multi-Printer Verification Bridge

- **Evidence Packet Revision:** `mpt-v1` (`docs/design/multi-printer-verification-evidence-packet.md`)
- **Decision Record:** `docs/design/multi-printer-verification-decisions.json`

## Pass 1 — Independent Minimum Justified Design (Recorded Before Proposal Exposure)

- **Challenger Conversation:** `5f1c9493-fa78-4e6c-b322-e601e10eef97` (read-only `research` subagent)
- **Status:** Complete

### Summary of Pass 1 Minimum Design
1. **Production defects (extend existing `gui/` + `cloud/` only — zero new daemons/databases):**
   - Add printer-scoped cloud read (`read_for_printer` / `wait_for_printer`) in `gui/cloud.py` failing closed on mismatch.
   - Store `(printer_name, printer_model)` on `gui/device.py:Device`, pass it from `gui/server.py:106-111` (`ACTIONS`) *before* `verify_selected_printer`, and route all 13 `cloud.read()` + 8 `show_device_tab()` calls in `gui/device.py` through it.
   - Fix `gui/bambu_connect.py` dropdown matching to reuse `device._group_ocr_rows()` + `device._printer_row_matches()`, and scope `cloud.read()` at `:406, :446` to the target printer.
   - Extend the **single existing writer** (`cloud/bambu_cloud.py watch`) to subscribe to all bound cloud devices on its already-open MQTT socket and persist per-serial snapshots via `cloud/status_store.py` (1 writer → 0 multi-writer locking needed); remove hardcoded `"P1S"` fallback at `cloud/bambu_cloud.py:227`.
2. **Real Bambu Studio + multi-virtual-printer harness (extend `bin/sim-studio` + `gui/bsapp.py`):**
   - Add `BSGUI_PID` / `BSGUI_DATADIR` targeting to `gui/bsapp.py` and prevent bundle-ID collision (`open`/`osascript`) using a distinct `CFBundleIdentifier` on the APFS CoW test clone.
   - Extend `bin/sim-studio` to spawn N `VirtualBambuPrinter` instances on `127.0.0.2..N`, prepare the APFS CoW clone with patched `printer.cer` + preserved entitlements, and fail with a copy-pasteable `sudo ifconfig lo0 alias ...` command if aliases are absent (never running `sudo` silently).
3. **Headless & structural blind spots:**
   - Stateful real-`gui/server.py` integration test (`tests/test_bsgui_multi_printer_e2e.py`) across arbitrary `(source_model, source_state) -> (target_model, target_state)` pairs + poisoned non-target telemetry.
   - AST guards in `tests/test_arch_guards.py` blocking raw `cloud.read()` / `cloud.wait()` in `gui/` and requiring target-printer forwarding on all `gui/server.py` routes.
4. **Three-tier cadence (extend existing runners only):**
   - Commit CI (`bin/run-tests` + `.github/workflows/ci.yml`), Merge gate (`bin/run-tests --merge` + `pre-push` hook on `main` in `bin/install-hooks`), Nightly (`bin/daily-selftest` linear 16-model rotation + multi-printer real-app `dry_run` canary).

### Top 3 Leverage Risks Surfaced by Pass 1
1. **APFS CoW clone hardened runtime / `libbambu_networking.dylib` loading:** Verified empirically right after Pass 1 — preserving stock entitlements (`com.apple.security.cs.disable-library-validation` + `com.apple.security.cs.allow-unsigned-executable-memory`) with ad-hoc `codesign --force --sign - --entitlements ...` launches cleanly and loads `libbambu_networking.dylib` (`True`).
2. **Dual-instance bundle-ID collision (`com.bambulab.bambu-studio`) & macOS TCC grant inheritance:** Addressed by giving the CoW clone a distinct `CFBundleIdentifier` (`com.bambulab.bambu-studio.simtest`), filtering `bsapp.process_pid()` by `BSGUI_PID`/`BSGUI_DATADIR` (Studio-only, no `NSWorkspace` fallback under isolation, single-instance check + `--args --datadir` on file delivery, no `open -n`), APFS CoW datadir copies (zero symlinks), and executing real-Studio GUI actions strictly **in-process** under the TCC-granted terminal/LaunchAgent with an explicit Screen Recording + Accessibility TCC preflight failing closed before any GUI click if ungranted.
3. **`gui/bambu_connect.py:446` aborts if `cloud.read()` is `None`:** Addressed by extending the single `bambu_cloud.py watch` writer to persist per-serial snapshots in `cloud/status_store.py` so every bound printer has real telemetry, AND ensuring `bambu_connect.py` falls back cleanly or fails closed without reading a different printer's telemetry.

### Pass 2 Verdict
- **Challenger Conversation:** `5f1c9493-fa78-4e6c-b322-e601e10eef97` (continued from Pass 1)
- **Verdict:** `NARROW` -> **Resolved & Cleared for `dual-review`**
- **Unresolved Facts:** `0`
- **Applied Narrowing Edits:**
  1. Restored existing fail-closed cloud gate in `gui/bambu_connect.py:send()` (`:447-448`) when `cloud.read_for_printer()` returns `None` for non-`dry_run` prints, and wired `(printer_name, printer_model)` into `_confirm_cloud_started()` (`:707`).
  2. Removed unrequested macOS LaunchDaemon plist template from `bin/sim-studio --loopback-setup-cmd` (keeps only copy-pasteable `sudo ifconfig lo0 alias ...`) and explicitly disabled both privileged `<1024` ports (`ftps_port=None, camera_rtsps_port=None`) in unprivileged `--farm` mode.
- **Security / Concurrency Attestations:** Deliberate owner grants allowed (`d-004`, no external policy); retained controls protect automation safety, not owner choice; `cloud-status.json` has 1 evidenced writer (`bambu_cloud.py watch`); `gui/server.py` has 1 `RLock`. Gate permits proceeding to `dual-review`.
