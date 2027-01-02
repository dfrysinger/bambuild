# Recent Recordings, Print History & Reload Navigation State Redesign

- **Approved Cumulative Prototype:** [`docs/prototypes/recordings-and-history-redesign.html`](../prototypes/recordings-and-history-redesign.html)
- **Status:** Approved for Implementation

## 1. Objective & Acceptance Criteria

1. **AC-1 (Recent Recordings Pushover Fix):** Dashboard Recent Recordings uses Variant A fixed `152px` horizontal carousel cards (`width: 152px; max-width: 152px; min-width: 0;`) with cleaned display titles (stripping noisy `*.gcode_` / `Plate N.gcode_` prefixes), 2-line clamping with `overflow-wrap: anywhere`, and a subtle `3D` badge when `.slice3d` exists. Ultra-long unbroken titles never stretch a card or push sibling thumbnails over.
2. **AC-2 (Print History List Cleanup):** Single-row scrollable printer filter chips with counts (0-count printers hidden unless active), All/Completed/Failed filter bar, cleaned 2-line rows, duration + `3D` badges on thumbnails, no repetitive `Telemetry Graph` pill tags, plus explicit Empty, Filtered-Empty (with Reset Filters button), and Loading states.
3. **AC-3 (Master-Detail Desktop & Split/Stack Mobile Detail):**
   - Desktop (`>= 960px`): Master-Detail workspace with left `310px` history rail and right live replay pane.
   - Mobile/Narrow (`< 960px`): Clean drill-in List → Detail with `‹ History` back button.
   - Header `Split | Stack` layout toggle (`localStorage`-persisted, defaulting to `split`) shown whenever both Video and 3D are present.
4. **AC-4 (Inline Synchronized 3D + Native Video FS + Standard Slicer View 3D FS):**
   - Backend persists compressed `<clip_id>.slice3d.gz` alongside new history recordings, prunes it with history entries, exposes `has_slice3d`, `slice3d_url`, `bed_type`, `bed_mm`, `plate_family` on history items, and serves `/api/history/<printer_id>/<clip_id>/slice3d` with `Content-Encoding: gzip` and strict path containment.
   - Inline 3D mounts BamBuild's shared `AssemblyView(..., { buildPlateMode: true })` bidirectionally synced to `<video>` playback, layer slider, and chart playhead, properly disposed on clip switch or close.
   - Video `⛶` uses native OS fullscreen (`video.webkitEnterFullscreen()` on iOS Safari / `requestFullscreen()` on desktop).
   - 3D `⛶ Slicer` opens the recording's `.slice3d` directly inside BamBuild's standard Slicer View (`printView`) with a top **`‹ Back to Recording`** bar + `✕` / `Esc` that restores the prior workspace view and returns to the exact History clip & timestamp.
5. **AC-5 (Unified Dual-Axis Temps & Fans Chart + Docked Readout + Tooltip):**
   - Replaces the 11 stacked readout pills, 4-tab chart switcher, and redundant bottom 3-stat card with a single dual-axis canvas chart: Temps (`°C` left solid: Nozzle, Nozzle R if present, Bed, Chamber) + Fans (`%` right dashed/tinted: Part, Aux, Chamber) with clickable series toggle chips.
   - AMS temp/RH, active slot, active toolhead, stage label (`st`), speed (`sp`), and HMS/swap events live in the sleek single-line docked readout bar and floating hover/drag playhead tooltip (with optional `Pin` toggle).
6. **AC-6 (Non-Happy-Path Edge States):**
   - Failed prints render an HMS alert banner (with jump-to-alert button when event samples exist) + red chart markers + alert row in tooltip.
   - Legacy clips without `.slice3d` hide Split/Stack, expand video full width, and show a subtle info banner.
   - Telemetry-only (no video) clips render 3D (if saved) + synced telemetry chart cleanly.
   - Loading shimmer and No-Telemetry fallback render cleanly without JS errors.
7. **AC-7 (Persistent UI Navigation State Across Reloads & Tab Switches):**
   - Active UI overlay/sheet state persists via URL hash (`history.replaceState`) for per-tab isolation + `localStorage` fallback (`bambuild_ui_nav_v1`) for iOS Safari/PWA reloads on bare `/`.
   - Covers: Print History (`#history`, `#history/<pr>/<clip>` + filters, scrub time, layout, tooltip pin), Standard Slicer View launched from History (`#history-slicer/<pr>/<clip>`), Printer Dashboard (`#dashboard/<pr>` + hero tab + maintenance), Print Drawer (`#print`), Printers List (`#printers` + mode), and mobile side drawers (`localStorage`).
   - Deleted/pruned clips or removed printers degrade gracefully to History list or main workspace without error.

## 2. Architecture & Ownership Boundaries

### Backend (`workspace/video_recorder.py`, `workspace/server.py`, `workspace/http_routes.py`)
- `VideoRecorderManager.__init__(..., slice3d_provider=None)`: optional callable `(printer_id) -> {"blob": bytes, "bed_type": str|None, "bed_mm": list|None, "plate_family": str|None} | None`.
- In `tick_printer`: when a print is active and `<ring_dir>/slice3d.gz` has not yet been captured for the current print (tried once per print start / name change, with one retry if the active print's slice was still settling), invoke `slice3d_provider(pid)` **outside `self._lock`** so HTTP/status readers never block. Compress via `gzip.compress(blob, compresslevel=6)` and write atomically to `<ring_dir>/slice3d.gz` plus bed metadata in `ring_meta.json`.
- In `_render_worker`: if `<stage_dir>/slice3d.gz` exists, copy/replace atomically to `<pdir>/<cid>.slice3d.gz` and record `has_slice3d: True`, `bed_type`, `bed_mm`, `plate_family` in `<cid>.json`.
- In `_prune_old`: remove `.slice3d.gz` alongside `.json` and `.telemetry.json` when pruning old history entries (`keep_history`).
- In `_load_meta_entry`: check `os.path.isfile(<cid>.slice3d.gz)` and populate `has_slice3d`, `slice3d_url: "/api/history/<safe_pr>/<cid>/slice3d"`.
- New method `resolve_slice3d_path(printer_id, clip_id)` enforcing `os.path.abspath(...).startswith(base + os.sep)` (identical fail-closed boundary as `resolve_clip_path`).
- New route in `workspace/http_routes.py`: `GET /api/history/<printer_id>/<clip_id>/slice3d` serving pre-gzipped bytes (`Content-Type: application/octet-stream`, `Content-Encoding: gzip` when client accepts gzip, or decompressed fallback if client doesn't accept gzip — using `_send_bytes(..., pre_gzip=raw_gz)` cleanly!).

### Frontend Modules
- `workspace/web/shared/utils.js`: export `cleanRecordingTitle(rawName)` stripping noisy leading `Plate N.gcode_`, `*.gcode_`, `.gcode.3mf`, `.3mf` suffixes while preserving readable names and falling back to the raw string if cleaning would empty it.
- `workspace/web/shared/ui_nav_state.js`: zero-dependency pure helper for encoding/decoding URL hash + `localStorage` (`bambuild_ui_nav_v1`) navigation snapshots with strict allowlisted routes (`history`, `history-slicer`, `dashboard`, `print`, `printers`, `mob-drawer`) and safe JSON parsing.
- `workspace/web/dashboard_ui.js` & `workspace/web/styles.css`: apply Variant A fixed `152px` Recent Recordings cards, cleaned titles, 2-line clamp, `3D` badge, and emit/restore dashboard nav state (`printerId`, `heroMode`, `maintOpen`).
- `workspace/web/history_ui.js` & `workspace/web/styles.css`:
  - Master-Detail (`>=960px`) + responsive `<960px` drill-in.
  - Inline `AssemblyView` mount/sync/dispose with request-sequence guard (`detailReqSeq`) and resize observer.
  - Native OS video fullscreen helper (`webkitEnterFullscreen` → `requestFullscreen`).
  - Unified dual-axis Temps & Fans chart, clickable series toggles, 1-line docked readout bar, floating hover/drag playhead tooltip + `Pin` button, HMS banner + jump-to-alert, and all edge states.
  - `onOpenInSlicer(ctx)` callback into `app.js` + `onStateChange(snapshot)` for nav persistence.
- `workspace/web/app.js`, `workspace/web/index.html`, `workspace/web/print_ui.js`:
  - Add `#history-slicer-banner` top bar in `index.html` (`‹ Back to Recording`, clip name/layer, `✕`).
  - Implement `openHistoryInSlicer({ printerId, clipId, name, slice3dUrl, layerNum, totalLayers, bedType, bedMm, plateFamily, resumeTime, layout })` and `closeHistorySlicer({ returnToHistory })` in `app.js`, saving & restoring the previous workspace plate/view cleanly on exit.
  - Wire `ui_nav_state.js` across History, History-Slicer, Dashboard, Print Drawer, Printers List, and Mobile Drawers, restoring safely once boot state & printer list initialize.

## 3. Invariants & Fail-Closed Boundaries

1. **Path Traversal Protection:** `resolve_slice3d_path` sanitizes IDs via `_safe_id` and verifies `abspath.startswith(base + os.sep)`.
2. **Non-Blocking Recorder Lock:** `slice3d_provider(pid)` runs strictly outside `VideoRecorderManager._lock`; exceptions are caught and never disrupt video or telemetry recording.
3. **WebGL Resource Hygiene:** `history_ui.js` disposes its inline `AssemblyView` whenever switching clips, switching to a non-3D legacy clip, opening Standard Slicer View, or closing History.
4. **Workspace Plate Integrity:** Entering History Slicer mode marks `historySlicerCtx` active and suppresses workspace `pushState` mutations so inspecting a historical recording never overwrites the user's live workspace layer/camera/plate state; exiting reloads/restores the workspace view cleanly.
5. **CSS Architecture Guards:** Every new `z-index` uses an existing `var(--z-*)` token from `styles.css`; zero raw `z-index` integers; zero `position: fixed` on `html`/`body`.

## 4. Check Contract

- `python3 tests/test_dashboard_automation.py` (new backend tests for `.slice3d.gz` capture, non-blocking lock, `/api/history/<pr>/<clip>/slice3d` serving, path-traversal rejection, and `_prune_old` cleanup).
- `python3 tests/test_arch_guards.py` (CSS z-index tokens, ES module import/export graph, zero undefs).
- `node` unit tests for `cleanRecordingTitle` and `ui_nav_state.js` hash/storage round-trip + malformed-input fallback.
- Live Playwright E2E test at `390x844` and `1280x900` verifying AC-1..AC-7 (including reload restoration of History, History-Slicer, Dashboard, Print Dialog, Printers List) + paired visual-proof screenshots + walkthrough video.
- `python3 tests/check_public_hygiene.py --self-test` and 3-family `multi-review`.
