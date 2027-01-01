# Sealed Evidence Packet — Multi-Printer Telemetry & Verification Bridge

- **Packet Revision:** `mpt-v1`
- **Repository:** `bambuild` (HEAD `934bfc2` + completed P3C print-switching working-tree changes in `gui/cloud.py`, `gui/device.py`, `gui/ocr_ui.py`, `gui/printjob.py`, `tests/test_ocr_ui.py`)
- **Decision Record:** `docs/design/multi-printer-verification-decisions.json` (all 5 events resolved, 0 unresolved)

## 1. User's Job & Exact Statements
The user operates a multi-printer Bambu Lab fleet driven by BamBuild on macOS (plus cross-platform Linux/Windows support). Foundational multi-printer defects escaped an extensive offline and Virtual Cloud test suite and failed on physical hardware when dispatching a print to a second printer while another printer was powered off.

Exact user quotes:
- `d-001` (`top-level`): `"yes but im not sure this is far enough, it sounds like a lot of hard coded p1s states, then it will only be able to switch from a p1s to another printer but not from any printer to any printer. also while some testing can use screenshots i dont understand why we can use fake virtual printers that fool the actual Bambu Studio into thinking there are printers there (both offline and online ones) thay we can switch between for real in all the various states. seems like we could do all our bsgui testing with virtual printers in the real app, and secondary testing with screenshots, and then the fake cloud printers for the cloud integration testing of bambuild, is that fair? anything else we should add? what am i missing? is there a better plan?"`
- `d-002` (`top-level`): `"yes to all that but it seems like the fast ci for commits is good but for a merge to production we should run a larger real set of tests and then the full suite of all printers all combinations nightly, does that seem right? i want this to be very thurough"`
- `d-003` (`top-level`): `"and also bravo is done so you should be good to go\nand follow development loop please if you arent already"`
- `d-004` (`scoped`): `"a seems great"`
- `d-005` (`scoped`): `"A seems good, and this is in github right?"`

## 2. Observed Production Failures & Remaining Defects
1. **Completed working-tree fix (`gui/printjob.py`, `gui/device.py`, `gui/cloud.py`, `gui/ocr_ui.py`):**
   - `gui/printjob.py` previously called `d.show_device_tab()` without target printer before `verify_selected_printer()`, aborting on whichever powered-off printer Bambu Studio was parked on instead of switching.
   - `gui/cloud.py` gained `matches_printer(printer_name, printer_model)` to guard legacy single-printer `cloud-status.json` checks in `printjob.py`.
2. **Remaining defects in codebase today:**
   - `gui/server.py:106-111` (`ACTIONS` — all 10 non-print `bsgui` actions: `light`, `temp`, `speed`, `pause`, `resume`, `stop`, `load`, `unload`, `ams-get`, `ams-set`) still calls `d.show_device_tab()` with no target printer, then `d.verify_selected_printer(...)`.
   - `gui/device.py` still has 13 unguarded `cloud.read()` calls and 8 `self.show_device_tab()` calls without passing target printer identity; `Device` does not retain target printer identity.
   - `gui/bambu_connect.py:406, 446` still calls `cloud.read()` unconditionally without printer matching (and `:446` aborts if `cloud.read()` is `None`); `:567` scans raw single OCR words instead of grouped rows for printer dropdown selection.
   - `cloud/status_store.py` persists only a single printer in `cloud-status.json` written by `cloud/bambu_cloud.py watch`; `cloud/bambu_cloud.py:227` has a hardcoded `"P1S"` fallback tie-breaker.

## 3. Existing Test Infrastructure & Observed Coverage Gaps
- **GitHub Actions CI (`.github/workflows/ci.yml`):** 5 jobs (`test`, `test-windows`, `test-desktop-rust`, `macos-vision-ocr`, `playwright-e2e`).
- **Existing simulators:** `sim/virtual_printer.py` (16 `MODEL_SPECS` derived from `bambu_core.printer_specs.PRINTER_SPECS`, SSDP/Bind/TLS MQTT/FTPS/cameras/HTTP fault injection), `sim/virtual_cloud.py`, `bin/sim-studio`, `bin/sim-farm`, `bin/daily-selftest`, `bin/install-hooks`.
- **5 Observed Blind Spots:**
  1. `tests/test_cloud_multi_model_e2e.py:798` (`_MockBsguiServer`) stops at HTTP and never exercises real `gui/server.py -> printjob / bambu_connect / device / cloud`.
  2. `tests/test_ocr_ui.py` and `tests/test_gui_adversarial.py` test static single-frame PNGs, not stateful multi-step switching flows.
  3. `tests/test_printers_matrix.py:1642-1710` stubs `Device` and never injects poisoned non-target telemetry.
  4. `tests/test_arch_guards.py` has no AST guard blocking raw unguarded `cloud.read()` or missing target-printer forwarding across `gui/server.py`.
  5. Neither `bin/run-tests` nor `bin/daily-selftest` drives real Bambu Studio against multiple simultaneous virtual printers or runs multi-printer real-app `dry_run` checks across bound cloud printers.

## 4. Measured Platform Constraints (Verified by Spike)
- **Isolated Bambu Studio launch:** `BambuStudio --datadir <tmp>` launches a second independent Studio process alongside an active user Bambu Studio instance.
- **Code signature & APFS volume layout:** Stock `/Applications/BambuStudio.app` is Apple Developer ID signed (`flags=0x10000(runtime)`, 7,641 sealed resources including `printer.cer`, entitlements `com.apple.security.cs.disable-library-validation` and `com.apple.security.cs.allow-unsigned-executable-memory`). `/Applications` and home directories share the APFS volume (`/System/Volumes/Data`).
- **Verified APFS CoW clone spike:** Cloning `/Applications/BambuStudio.app` via `cp -cR`, patching only the clone's `printer.cer`, setting a distinct `CFBundleIdentifier`, and ad-hoc signing while preserving stock entitlements (`codesign --force --sign - --entitlements ...`) launches cleanly and loads `libbambu_networking.dylib` (`True`) without touching `/Applications/BambuStudio.app`.
- **Loopback networking on macOS:** `lo0` only has `127.0.0.1` by default (`127.0.0.2` returns `EADDRNOTAVAIL` until `ifconfig lo0 alias` is configured).
- **TCC & PID isolation:** macOS Screen Recording & Accessibility belong to the TCC-granted host/service process, not arbitrary ungranted subshells; `bsapp.process_pid()` currently returns `pids[0]` without PID/datadir filtering.
- **Public repo hygiene:** Repo is public; `tests/check_public_hygiene.py` enforces zero personal paths, usernames, LAN IPs, entity IDs, or tokens.
