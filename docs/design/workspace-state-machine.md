# Workspace Navigation & Per-View State Machine — Design Work Order

- **Status:** Reviewed & Approved (Pass 2 constraint challenge `CONTINUE` + 3-round Opus/GPT dual design review complete; entering `development-loop` per `wsm-dec-04`)
- **Lane:** `systemic`
- **Decision Record:** `docs/design/workspace-state-machine-decisions.json` (revision 1; events `wsm-dec-01` .. `wsm-dec-04`)
- **Challenge Record:** `docs/design/workspace-state-machine-challenge.md` (`CONTINUE`)
- **Reframe Status:** `CLEAR` — all constraints trace directly to user decisions (`wsm-dec-01`..`wsm-dec-04`), existing API/CLI compatibility (`workspace/cli_bridge.py`, `tests/`), persisted `session.json` upgrade safety, or measured multi-writer races verified in code; no revisit condition has fired.

---

## 1. Objective & Non-Goals

**Objective:** Replace BamBuild's split workspace navigation and unscoped view state with one server-authoritative navigation state machine (`WorkspaceHub.navigate`) and one thin, revision- and load-generation-fenced frontend navigation controller (`workspace/web/shared/nav_store.js`) so every project, plate, assembly, and view renders its exact selected target with zero cross-view state leakage and zero background-slice view yanking.

### Non-Goals
- **No Printer Dashboard or Slicer Settings rewrite (`wsm-dec-03`):** `dashboard_ui.js`, `settings_ui.js`, `project_details.js`, `filament_studio.js`, and the print-job pipeline inside `print_ui.js` remain independent modules that read canonical navigation state via existing callbacks.
- **No standalone non-project assembly mode (`wsm-dec-01`):** `_explicit_assembly_file` and `loaded_assembly` are removed, not retained behind an "auto-clear" flag. Every opened `.3mf`, `.stl`, `.obj`, `.glb`, `.gltf`, or STL directory is a normal Project matching Bambu Studio's mental model.
- **No generic Redux/FSM library or parallel wire protocol:** Reuse existing `WorkspaceHub.lock`, `(server_boot_id, state_rev)`, `_select_seq`, `sse_sync.js` (`acceptRevision`), `createModeCoordinator`, `resetTransientCanvasUI`, `#autoslice-pill`, and `showToast`. Extend existing HTTP endpoints (`/api/plates/select`, `/api/state`, `/api/focus`) rather than inventing a parallel REST/SSE protocol.
- **No multi-node/distributed concurrency machinery:** BamBuild runs as a single-process local `WorkspaceHub`; no CRDTs, conflict-resolution UI, or cross-process locks are added.
- **No new slice-queue subsystem:** Background slicing stays owned by `workspace/print_pipeline.py`'s existing `slice_queue` and `slice_progress` events.

---

## 2. Lane Classification & Caller Ownership

- **Lane:** `systemic` (not `critical`: does not change authentication, authorization, credentials, or host path sandboxing; `http_routes._validate_hub_path` remains untouched).
- **Caller classification:** All writers (browser UI, background slice/lint workers, CLI/MCP via `workspace/cli_bridge.py`) are trusted owner-controlled callers operating through the existing local HTTP server (`127.0.0.1`). No new trust boundary or approval pipeline is introduced; existing deterministic state transitions are tightened inside the existing `WorkspaceHub` and browser coordinator.

---

## 3. Constraint Provenance & Reframe Gate

| # | Constraint | Provenance | Binding Evidence / Owner | Protected Invariant | Revisit Condition |
|---|---|---|---|---|---|
| C1 | Every opened `.3mf`/CAD model is a standard Project; no hidden global assembly slot | User outcome (`wsm-dec-01`) | Verbatim quote in `workspace-state-machine-decisions.json` | Selecting any project's Assembly always shows that exact project | User explicitly requests a non-project scratch assembly workspace |
| C2a | Background slicing never yanks the user's active view | User outcome (`wsm-dec-02`) | Verbatim quote (`"def no view yanking"`) in `workspace-state-machine-decisions.json` | User navigation sovereignty across concurrent slices | Never (core UX invariant) |
| C2b | Floating slicing pill remains globally visible and labeled with `<Project> · <Plate>` across all views (Option B over Option A) | Delegated design policy (`wsm-dec-02`) | User wrote `"im open to a or b, is b harder to maintain?"`; both options reuse the exact same `slice_queue` payload (`print_ui.js:480-508`), with zero extra server state and better mobile visibility when the sidebar drawer is closed | Users on mobile can see & cancel active slices without opening the drawer | User asks to hide `#autoslice-pill` when viewing another target (Option A) |
| C3 | Printer Dashboard & Slicer Settings remain independent modules | User outcome (`wsm-dec-03`) | Verbatim quote in `workspace-state-machine-decisions.json` | Bounded blast radius & module independence | User asks to unify printer/settings into workspace store |
| C4 | Existing HTTP/SSE top-level fields (`world`, `plate_view`, `active_plate_id`, `assembly_project_id`, `has_assembly_world`, `has_print_world`, `plates`, `projects`, `state_rev`, `server_boot_id`) and endpoints (`/api/state`, `/api/open`, `/api/plates/select`, `/api/focus`) stay backwards-compatible | Compatibility promise | `workspace/cli_bridge.py`, MCP tools, `tests/test_plate_transform_and_pins.py`, `tests/test_workspace_api_and_cli.py`, `scripts/slicer_verify/` | Zero regressions in CLI/MCP agent control and test suites | All callers migrated and old contract explicitly retired |
| C5 | Existing `session.json` files on disk (including legacy `"assembly_file"` keys) restore cleanly without hijacking projects or crashing | Persistence compatibility | `workspace/session_store.py`, live user sessions | Zero startup crashes or ghost assemblies after upgrade | Session schema major version migration |
| C6 | Five concurrent writers share `WorkspaceHub` / browser state: (1) browser clicks/nav, (2) 140 ms debounced browser view pushes, (3) background slice/lint threads, (4) external CLI/MCP calls, (5) 20–30 s async browser 3D mesh/slice loads | Measured architecture | Verified in `server.py:1442-1545, 2094-2160, 4962-5090`, `sse_sync.js:61-113`, `app.js:2010-2180`, `cli_bridge.py` | Newer user/agent target always wins; stale pushes, slice callbacks, or slow 3D loads never overwrite it | Fewer than two conflicting writers (not reachable in current architecture) |

### Reframe Gate
Stop implementation and reopen this design doc before adding new machinery if:
1. A non-`.3mf` CAD file (`.glb`, `.gltf`, `.stl`, `.obj`, STL folder) cannot cleanly live in `self.plates` as a 1-plate project (revisit C1).
2. Extending `POST /api/plates/select` + `POST /api/state` breaks any existing CLI/MCP or test caller (revisit C4).
3. Consolidating client nav state into `nav_store.js` still leaves a reachable path where sidebar selection and rendered 3D viewport diverge (revisit client-store boundary).

**Durable Reframe Status:** `CLEAR` (verified against current codebase, `docs/design/workspace-state-machine-challenge.md` Pass 1 & Pass 2 `CONTINUE` gate, and Opus/GPT dual design review).

---

## 4. Reuse Contract

Before adding any new file or helper, we audited `workspace/` and `workspace/web/`:

| Capability Needed | Existing Owner Reused | Why Any New Code Is Needed |
|---|---|---|
| Server mutual exclusion & revision ordering | `WorkspaceHub.lock`, `_bump_state_rev_locked()`, `(server_boot_id, state_rev)`, `_select_seq` (`workspace/server.py`) | Extend with one canonical `navigate(...)` method and `project_assembly_views` dict; delete `_explicit_assembly_file` / `loaded_assembly` |
| Stale browser patch rejection | `for_plate_id` + `_PLATE_VIEW_KEYS` in `update_state` (`workspace/server.py:2109-2118`) | Extend with `for_project_id`, `for_world`, and `_ASSEMBLY_VIEW_KEYS` (`camera_assembly`, `explode`, `hidden_parts`, `palette`); browser camera emitters send only scoped `camera_print` / `camera_assembly` (never ambiguous `camera_3d`), and `camera_3d` is dropped on any plate, project, or world mismatch |
| Monotonic client SSE/HTTP revision fencing | `acceptRevision` (`workspace/web/shared/utils.js`) + `acceptFullStateRevision` / `advanceContiguousStateRev` (`workspace/web/sse_sync.js`) | Keep as sole revision authority; remove duplicate `lastHandledLoadedVersion` in `app.js` |
| Mutually exclusive interactive canvas tools | `createModeCoordinator` (`workspace/web/shared/utils.js:269`) + `resetTransientCanvasUI` (`app.js`) | Trigger unconditionally from the single navigation transition hook on every target change |
| Background slice progress & jump pill | `slice_queue` (`workspace/print_pipeline.py`) + `#autoslice-pill` / `#as-jump` (`workspace/web/print_ui.js:480-508`) + `showToast` (`shared/utils.js:320`) | Fix pill label condition to include world check, remove `app.js:4078` view yank, add completion toast when viewing another target |
| Thin frontend navigation & load fencing | None unified (11 scattered flags across `app.js` and `plates_ui.js`; `loadAssemblyWorld` has zero abort/gen fencing) | Add one small pure module `workspace/web/shared/nav_store.js` (~120 LOC, zero DOM/Three.js imports so it is directly Node unit-tested in `tests/test_web_modules.mjs`) |

---

## 5. Architecture & Concrete End-to-End Journeys

### 5.1 Server-Side Canonical State Machine (`workspace/server.py`, `assembly_service.py`, `session_store.py`)

#### Canonical Navigation Tuple & Invariants
Under `self.lock`, the authoritative workspace target is:
- `world`: `"print" | "assembly"`
- `active_project_id`: `str | None`
- `active_plate_id`: `str | None`
- `plate_view`: `"3d_model" | "3d_sliced" | "overlay" | "2d"`

**Hard Server Invariants (enforced after every mutation by `_enforce_nav_invariants_locked()`):**
1. **No ghost assembly:** `self._explicit_assembly_file` and `self.loaded_assembly` do not exist. `_active_assembly_source_locked()` resolves strictly from `active_plate_id` (or `plates[0]` fallback) → `(file, project_id, project_name)` for any mesh-bearing project file (`.3mf`, `.stl`, `.obj`, `.glb`, `.gltf`, STL dir).
2. **Project/plate coherence & `.3mf` vs non-`.3mf` capability separation:**
   - If `self.plates` is non-empty: `active_plate_id` MUST exist in `self.plates`; `active_project_id == _plate_project_id_locked(active_plate)`; `assembly_project_id == active_project_id` whenever the project has a mesh (otherwise `None` and `world` clamps to `"print"`).
   - `assembly_is_project` strictly denotes **".3mf project backed by a `PlateWorkingSession` XML file"** (`bool(asm_f and asm_f.lower().endswith(".3mf"))`), preserving palette recoloring, assembly transforms, and undo on `.stl`/`.obj`/`.glb`/`.gltf` projects while `assembly_project_id` is always populated for every mesh-bearing project.
   - Opening a `.glb`/`.gltf` file with `world=None` registers it as a 1-plate Project in `self.plates` (real `project_id`) and defaults to `world="assembly"` (since only `assembly_view.js` mounts `GLTFLoader`).
   - If `self.plates` is empty: `active_project_id = active_plate_id = assembly_project_id = None`, `has_assembly_world = False`, `has_print_world = False`, `assembly_is_project = False`.
3. **Slicing-aware view capability clamping:**
   - `plate_view == "3d_sliced"` is permitted whenever the active plate has G-code (`has_gcode`), **OR** `self.orchestrator` currently has a running/queued slice job for `active_plate_id`, **OR** the caller explicitly requested `plate_view="3d_sliced"` on a mesh-bearing plate (entering the Sliced tab to trigger auto-slice or jumping via `#as-jump`).
   - Otherwise, when activating or reverting an unsliced plate that is *not* actively slicing/queued and did not explicitly request `3d_sliced`, `plate_view` in `("3d_sliced", "overlay", "2d")` clamps to `"3d_model"`.
   - Conversely, if a plate has G-code only (`not has_mesh`), `world` clamps to `"print"` and `plate_view` clamps to `"3d_sliced"`.
4. **Canonical `nav` block + backwards-compatible top-level mirror:** `snapshot_state()` includes a canonical `"nav": { "world", "project_id", "plate_id", "plate_view" }` object alongside the existing top-level fields (`world`, `plate_view`, `active_plate_id`, `active_project_id`, `assembly_project_id`, `assembly_project_name`, `assembly_is_project`, `assembly_file`, `has_assembly_world`, `has_print_world`, `file`, `mode`, `view_3d`) all derived in one pass by `_sync_active_world_fields()` (never mutated independently).

#### Per-Target View State Isolation
- **Per-Plate (`pl["view_state"]`, existing):** `{ layer, seg_in_layer, camera_print, top_2d, plate_view, below_mode, color_mode, show_seams, gcode_open }`. Captured on plate leave via `_capture_active_plate_view_locked()`, rebuilt from defaults + saved dict on plate enter.
- **Per-Project Assembly (`self.project_assembly_views[project_id]`, new mirror):** `{ camera_assembly, explode, hidden_parts, palette }`. Captured via `_capture_active_assembly_view_locked()` whenever leaving a project (or saving session), rebuilt from canonical defaults (`explode=0.0`, `hidden_parts=[]`, default camera/palette) + saved dict when entering another project. Persisted in `session.json` under `"project_assembly_views"` and pruned when a project is closed.
- **Transient selection cleared on target change:** Switching `project_id`, `plate_id`, or `world` always resets `self.state["selection"] = {"part_id": None, "finding_id": None, "point_mm": None}`.

#### Opening Files as Projects (`open_file` & `POST /api/open`)
- **Working-copy resume across every world (data-integrity invariant):** Remove the `(world or "").lower() != "assembly"` exclusion at `server.py:1721` so `open_file(..., resume_working=True)` **always** resumes any persisted `working.3mf` (and crash-recovery journal + undo history) regardless of whether `world` is `"assembly"` or `"print"`. Otherwise, registering an assembly-opened `.3mf` in `self.plates` with its raw source path would cause the first edit to overwrite `working.3mf` and delete undo history.
- **Preserving open projects on assembly opens (`append_plate` default):** Change `open_file`, `POST /api/open`, and `POST /api/upload` (when `X-Append-Plate` header is absent) so `append_plate` defaults to `None`. Resolve `append_plate=None` **after** world inference from the effective `want_world`: `True` when effective `want_world == "assembly"` (preserving existing open projects for both explicit `world="assembly"` and inferred assembly opens such as unsliced single-plate `.3mf`/`.stl`/`.glb`), and `False` when effective `want_world == "print"` unless `append_plate=True` is explicitly passed; an explicit `append_plate=False` still replaces if requested. Reconcile `tests/test_workspace.py:292` to reflect that the opened assembly `.3mf` is now a real Project in `plates` alongside the existing projects.

#### Single Atomic Transition Entrypoint: `WorkspaceHub.navigate(...)`
```python
def navigate(
    self,
    *,
    project_id=None,
    plate_id=None,
    world=None,
    plate_view=None,
    source="browser",
    sync_printer=True,
) -> dict
```
All navigation callers (`POST /api/plates/select`, `POST /api/state`, `POST /api/focus`, `open_file`, `delete_plate(s)`, `close_project`) share one atomic transition core (`_preload_plate_off_lock` + `_commit_nav_locked`):
1. **Compatibility default at `POST /api/plates/select`:** When a caller sends `{"plate_id": "..."}` with `world` omitted (e.g. legacy CLI `cli_bridge.py:1260`), default `world="print"` (matching prior `select_plate` behavior). When `world` is explicitly supplied (e.g. `{ project_id, world: "assembly" }` or `{ plate_id, world: "assembly" }`), honor it verbatim.
2. **Resolve target plate:** If `plate_id` is given, look it up (raising `KeyError` if missing). Else if `project_id` is given and differs from current `active_project_id`, pick the first live plate belonging to `project_id` (or an unpersisted live-validated `_project_last_plate_id.get(project_id)` if still present in `self.plates`). Else keep current `active_plate_id`.
3. **Universal `_select_seq` fencing & off-lock preload:**
   - **Every** committed navigation that changes or affirms the active target — whether or not it performs an off-lock preload, including same-plate `world`/`plate_view` switches, `update_state` nav patches, `focus_view`, `open_file`, and `delete_plate(s)` / `close_project` **when the removal changes the active target via fallback selection** — increments `self._select_seq` under `self.lock`. Closing or deleting an *unrelated* inactive project/plate does **not** bump `self._select_seq` (if the pending preload's own target plate was deleted, the plate-presence check below discards it).
   - When a target plate needs off-lock preloading (`_ensure_plate_loaded(pl)`), capture `my_seq = self._select_seq` after bumping under `self.lock`, preload off-lock, then re-acquire `self.lock` and verify BOTH `my_seq == self._select_seq` AND `pl` is still present in `self.plates`. If superseded or deleted while preloading, keep any warmed cache on `pl` (if still live) without committing stale nav state or focus patches, and return current `snapshot_state()`.
4. **Single atomic commit under `self.lock`:**
   - Capture outgoing plate view (`_capture_active_plate_view_locked()`) if plate changed.
   - Capture outgoing assembly view (`_capture_active_assembly_view_locked()`) if project changed.
   - Switch active plate / active project, restore incoming plate view & incoming project assembly view from defaults + saved dicts, apply requested `world` and `plate_view`, and re-derive `self.state["camera_3d"]` from the incoming target's scoped camera (`camera_print` when `world == "print"`, `camera_assembly` when `world == "assembly"`).
   - When called from `update_state` or `focus_view` with combined nav + view/focus fields (e.g., `plate_id` + `world` + `layer` + `focus`), apply `_commit_nav_locked(...)` **and** all remaining view/focus patch keys inside the **same** `with self.lock:` block before running `_enforce_nav_invariants_locked()` + `_sync_active_world_fields()` and bumping `state_rev` **exactly once** (zero intermediate lock release or double broadcast).
5. **Broadcast once:** Broadcast `"loaded"` when `project_id` or `plate_id` changed, or `"state"` when only `world`/`plate_view`/view fields changed (skip echoing back to `"browser"` only for non-structural camera/slider patches via `update_state`; structural `navigate` returns `{ok: True, state: st}` and broadcasts SSE so other tabs/agents stay in sync).

#### Project-Scoped Assembly Asset Endpoints (`http_routes.py`, `assembly_service.py`)
- Add optional `project_id` query parameter to `GET /api/assembly/meta`, `GET /api/assembly/mesh/<part_id>`, and `GET /api/assembly/gltf` (mirroring `plate_id` on `/api/print/meta` and `/api/print/mesh/<part_id>`).
- `ensure_project_assembly(hub, expected_project_id=None)` captures `(asm_f, active_proj_id, cache_key, loaded)` atomically from the same load record so source, project identity, and returned metadata/bytes/GLTF path are strictly bound together (zero TOCTOU window across `_assembly_load_lock`). When `expected_project_id` is supplied, verify both that the captured record's `project_id == expected_project_id` AND (under `hub.lock` after any off-lock load) that `expected_project_id` is still the active assembly project; on mismatch or missing project, return `None` → HTTP `409 Conflict` with `Cache-Control: no-store` across all three endpoints (`/api/assembly/meta`, `/api/assembly/mesh/<part_id>`, `/api/assembly/gltf`), never serving mismatched bytes or `immutable` cache headers. Include `"project_id"` in `/api/assembly/meta` JSON so the browser verifies `data.project_id === targetProjectId` before writing to `blobCache` or rendering.

#### Background Slicing Decoupling (`workspace/server.py`, `print_pipeline.py`)
- When a background slice finishes in `server.py`, it updates that plate's `_parsed_slice`, `has_gcode`, `slice_version`, and `lint_report` (and `self.parsed_slice` / `self.state["has_slice"]` ONLY if `pl["id"] == self.state["active_plate_id"]`), and **never** mutates `self.state["world"]`, `self.state["active_plate_id"]`, or `self.state["plate_view"]`.
- `slice_queue.running` already carries `plate_id`, `plate_num`, `plate_label`, `pct`, `stage`; enrich it with `project_name` so the floating pill can always display `"Slicing <Project> · <Plate>…"`.

#### Session Persistence & Legacy Upgrade (`workspace/session_store.py`)
- Stop writing `"assembly_file"`. Write `"project_assembly_views"` and `"active_project_id"` alongside existing `plates`, `active_plate_file`, `active_plate_num`, `world`, `plate_view`.
- On `restore_session`:
  - Restore `project_assembly_views` first.
  - Restore `plates` normally.
  - If legacy `"assembly_file"` is present in an old `session.json` alongside non-empty `plates`: **ignore `"assembly_file"` AND discard legacy top-level `explode`, `hidden_parts`, `camera_assembly`, and assembly-world `camera_3d`** (using the active project's own defaults or `project_assembly_views` entry so ghost assembly state never pollutes the active project!).
  - If `plates` is empty and legacy `"assembly_file"` points to an existing file, open it once via `open_file(..., world="assembly")` as a normal Project.

---

### 5.2 Frontend Thin Navigation Store & Load Fencing (`workspace/web/shared/nav_store.js`, `app.js`, `plates_ui.js`, `sse_sync.js`, `print_ui.js`)

#### Pure Module: `workspace/web/shared/nav_store.js` (~120 LOC)
Replaces the 11 scattered navigation/pending flags across `app.js` and `plates_ui.js` with one deterministic pure state controller:
```js
// Canonical NavTarget shape:
// { world: 'print' | 'assembly', projectId: string | null, plateId: string | null, plateView: '3d_model' | '3d_sliced' | 'overlay' | '2d' }
```
Owns:
- `committed`: latest accepted server `NavTarget` + revision (`{ bootId, rev }`), updated ONLY through `sseSync.acceptFullStateRevision(st)`.
- `inFlightToken` / `desired` / `deferredServerState`: token-bound optimistic local intent `{ token, target, showUi, nonBlocking } | null` while a user navigation request is in flight (plus an optional `queued` next intent if the user taps again before the active HTTP call returns, coalescing A → B → C to only the latest target C).
  - **Settlement & monotonic SSE reconciliation (never stuck, never loses newer agent nav):** Every `request(partialTarget)` returns a monotonic `token`. Partial targets match server state by the fields explicitly requested (e.g. `{ projectId, world: 'assembly' }` matches any state with that `project_id` and `world === 'assembly'`). If an SSE snapshot with a newer `(server_boot_id, state_rev)` arrives while `desired` is in flight and does not match `desired`, `navStore` **retains it** in `deferredServerState` (keeping the highest-revision snapshot seen) rather than discarding it. When the HTTP request for `token` settles:
    - If a newer `queued` intent exists, immediately dispatch the latest `queued` intent instead of applying the superseded response.
    - Otherwise (this `token` is the latest): **always** clear `desired` (`desired = null`), then reconcile against `deferredServerState`:
      - On HTTP success, compare the returned snapshot against `deferredServerState` using `acceptRevision`'s boot-aware ordering (a new unretired `server_boot_id` always supersedes any prior-boot snapshot regardless of numeric `state_rev`; numeric `state_rev` is compared only within the same `server_boot_id`, and retired-boot snapshots are always discarded) and commit the winner (clearing `deferredServerState`), even if clamped or agent-superseded! Thus if CLI/MCP moved to Project B at `rev N+1` (or a restarted server sent a new boot at `rev 0`) before the browser's `rev N` response for Project A returned, settlement commits the newer server state instead of reverting to A.
      - On HTTP/network failure, if `deferredServerState` exists commit it; otherwise revert UI highlight to `committed`, clear any loading overlay, and invoke the failure toast/redraw hook.
- `effectiveTarget()`: returns `desired?.target || committed`. Every UI highlight (`plates_ui.js` project/assembly/plate active states, topbar Model/Sliced toggle, floating slice pill label) reads **only** `effectiveTarget()` — deleting the broken `!curSt.assembly_project_id` fallback in `plates_ui.js:1804`.
- `loadGen` + `beginLoad(kind)`: single monotonic generation counter + `AbortController` manager covering **both** `loadPrintWorld` and `loadAssemblyWorld`. Starting any new load for a changed target aborts prior in-flight fetches and invalidates prior `myGen` checks before mutating `asmMeta`, `printMeta`, `sliceMeta`, 3D scene meshes, or camera. `loadAssemblyWorld` always appends `?project_id=<targetProjectId>` to `/api/assembly/meta`, `/api/assembly/mesh/<pid>`, and `/api/assembly/gltf`, and rejects/never caches any response whose `project_id` mismatches `targetProjectId` (or returns HTTP 409).
- `shouldAcceptServerState(st)`: returns `false` only while a strictly newer local `desired` request (or queued intent) is actively in flight and `st` does not match it — and in that case records `st` into `deferredServerState` if its `(bootId, rev)` is newer; once the latest request settles, `desired` is cleared and the highest-revision state is committed.
- `onTargetChanged(prev, next)` callback hook: fires synchronously whenever `(projectId, plateId, world, plateView)` changes, unconditionally invoking:
  1. `sseSync.cancelPendingPushState()` (so debounced 140 ms pushes from the old target never fire after switch)
  2. `canvasMode.exit()` (`createModeCoordinator`, clearing rotate gizmo, sub-part drill, pin drop, measure tool)
  3. `resetTransientCanvasUI(...)` (closing popovers, clearing selection toolbars/highlights)

#### Atomic Navigation & Slice-Completion Rules in `app.js` / `plates_ui.js` / `sse_sync.js` / `print_ui.js`
- `onSwitchToAssembly(projId)` (`app.js`): sends **one** atomic `POST /api/plates/select` with `{ project_id: projId, world: 'assembly' }` (replacing the broken `if (projId && curProjId && ...)` guard and 2-request sequence).
- `plates_ui.js`: `selectPlateById(plateId)` sends `POST /api/plates/select` with `{ plate_id: plateId, world: 'print' }`, delegating queuing/coalescing and failure rollback to `navStore` instead of maintaining its own `pendingPlateId`/`desiredPlateId`/`selectInFlight`.
- **World- & target-scoped browser pushes + `camera_3d` compatibility mirror (`app.js`, `sse_sync.js`, `server.py`):**
  - Browser camera emitters in `app.js` send **only** the explicit scoped key (`{ camera_assembly: cam }` from Assembly view, `{ camera_print: cam }` from Print view — never the ambiguous `camera_3d` alias, which remains supported solely for legacy CLI/agent callers).
  - `sse_sync.js` `pushState` attaches `for_plate_id`, `for_project_id`, and `for_world` from `navStore.committed`.
  - `server.py` `update_state` enforces world + target scoping on ALL browser view keys:
    - Drops `_PLATE_VIEW_KEYS` (`layer`, `seg_in_layer`, `camera_print`, `top_2d`, `below_mode`, `color_mode`, `show_seams`, `gcode_open`) whenever `for_plate_id` mismatches `active_plate_id` **or** (`for_world` is present and `for_world != self.state["world"]`).
    - Drops `_ASSEMBLY_VIEW_KEYS` (`camera_assembly`, `explode`, `hidden_parts`, `palette`) whenever `for_project_id` mismatches `active_project_id` **or** (`for_world` is present and `for_world != self.state["world"]`).
    - Drops `camera_3d` whenever `for_plate_id`, `for_project_id`, **or** `for_world` mismatches.
  - **Reverse `camera_3d` mirror (prevents stale camera snap-back):** Under `self.lock`, whenever an accepted `camera_print` update commits while `world == "print"` (or an accepted `camera_assembly` update commits while `world == "assembly"`), `update_state` ALSO updates `self.state["camera_3d"]` with that camera so subsequent same-target SSE broadcasts (pin add, lint finish, agent patch) and headless `/api/see` renders (`server.py:3484`) always reflect the user's latest live camera.
- `print_ui.js` (`updateAutoSlicePill`): **always** label `#as-jump` with `Slicing <Project> · <Plate>…` whenever `#autoslice-pill` is visible (removing the conditional bare `"Slicing…"` branch that fired in Model & Assembly views), and tapping it navigates atomically to `{ plate_id: runPid, world: 'print', plate_view: '3d_sliced' }`.
- `print_ui.js` (`onSliceProgressEvent('done')`) & `app.js` (`onOpenPlateEditRefresh`): remove the unconditional `setPlateView('3d_sliced', false)` yank at `app.js:4078` and replace `isActivePlate = (pid === active_plate_id)` at `print_ui.js:2401` with the explicit 3-part check `eff.world === 'print' && eff.plateId === pid && eff.plateView === '3d_sliced'`.
  - Only when all 3 match does completion hydrate 3D toolpaths in-place.
  - In every other case (including Assembly view or Model view of the *same* plate/project, or any other plate/project), clear the pill progress without downloading 3D toolpaths, leave the active view completely untouched, update sidebar badges, and show a non-intrusive toast (`"Sliced <Project> · <Plate>"` with a tap-to-view action via `showToast`).

---

### 5.3 Concrete End-to-End Journeys

#### Journey 1: Selecting Majora's Mask Assembly while Stormtrooper Helmet is Slicing (Repro of Reported Bug)
1. **Start:** User is viewing `Stormtrooper Helmet → Plate 1 (Model)` while it slices (`47%`). `nav = { world: "print", project_id: "proj_helmet", plate_id: "pl_helmet", plate_view: "3d_model" }`. Legacy `session.json` originally contained `"assembly_file": ".../crane_base_test.3mf"`, which `restore_session` ignored because `plates` was non-empty.
2. **User taps `Majora's Mask → Assembly` in the left drawer:**
   - `navStore.request({ world: "assembly", projectId: "proj_mask" })` immediately sets `desired`, fires `onTargetChanged` (cancels pending pushes, exits active rotate/sub-part tools, clears selection), highlights **Majora's Mask → Assembly** (and unhighlights Stormtrooper), and sends **one** atomic `POST /api/plates/select` with `{ project_id: "proj_mask", world: "assembly" }`.
3. **Server `WorkspaceHub.navigate`:**
   - Captures Stormtrooper's `view_state` and `project_assembly_views["proj_helmet"]`.
   - Resolves Majora's Mask's active plate, sets `world = "assembly"`, restores `project_assembly_views["proj_mask"]` (its own `explode`, `hidden_parts`, `camera_assembly`), derives `assembly_project_id = "proj_mask"` and `assembly_file = <Majora's Mask working.3mf>`, bumps `state_rev` once, broadcasts one `"loaded"` SSE event, and returns `{ ok: true, state }`.
4. **Browser commits & renders:**
   - `navStore` commits `state`, aborts any in-flight Stormtrooper loads via `loadGen`, and calls `loadAssemblyWorld` fenced by `myGen`. Majora's Mask renders in Assembly World.
   - Floating `#autoslice-pill` shows `"Slicing Stormtrooper Helmet · Plate 1 · 47%"`.
5. **Stormtrooper finishes slicing 10 seconds later:**
   - Server updates `pl_helmet["_parsed_slice"]` without touching `world` or `active_plate_id`.
   - Browser receives `slice_progress(done, pl_helmet)`: sees `effectiveTarget().plateId !== "pl_helmet"`, keeps Majora's Mask Assembly completely undisturbed, updates Stormtrooper's sidebar badge to ready, and shows a toast `"Stormtrooper Helmet · Plate 1 sliced"` with a View action.

#### Journey 2: Rapid Assembly Clicks (Slow 59 MB Helmet → Fast Small Project)
1. User taps `Stormtrooper Helmet → Assembly` (starts 15 s mesh download with `loadGen = 7`), then 1 second later taps `GEAR 15pc → Assembly` (`loadGen = 8`).
2. `navStore.beginLoad('assembly')` immediately aborts the `loadGen = 7` `AbortController`.
3. `GEAR 15pc` finishes loading under `loadGen = 8` and renders. Even if an already-resolved promise from `loadGen = 7` resumes on the microtask queue, `navStore.isCurrentLoad(7)` returns `false` and it exits without touching `asmMeta`, `asmView`, or camera.

---

## 6. Realistic Failure Model

| Failure Scenario | How It Happens in Production | Guard in This Design |
|---|---|---|
| **Legacy `session.json` with ghost `"assembly_file"`** | Upgrading from current `main` where `session.json` has `"assembly_file": ".../crane_base_test.3mf"` alongside 28 plates | `restore_session` ignores legacy `"assembly_file"` whenever `plates` is non-empty; `save_session` stops writing it |
| **Rapid multi-tap switching (A → B → C) while server preloads A off-lock** | 59 MB Stormtrooper preload finishes after user already tapped Gears | Server `_select_seq` discards stale commit (keeping warmed cache on `pl`); client `navStore.desired` + `loadGen` ignores superseded responses & SSE frames |
| **Late 140 ms debounced camera/explode push after project switch** | User drags explode slider on Project A, immediately switches to Project B | Client `cancelPendingPushState()` cancels unsent timer; server `for_project_id` / `for_plate_id` drops any in-flight push whose target no longer matches |
| **Opening a standalone `.glb` / `.stl` / `.3mf` via CLI `POST /api/open {world: "assembly"}`** | Agent or user opens a CAD file directly into Assembly world (possibly while other projects are already open, or reopening a `.3mf` with saved `working.3mf` edits) | `open_file` always resumes persisted `working.3mf` for every world, preserves existing open projects when `append_plate` is omitted on `world="assembly"`, registers the file as a Project in `self.plates` with a real `project_id`, and calls `navigate(project_id=..., world="assembly")` |
| **Closing active project or deleting active plate** | User closes the project they are currently viewing in Assembly or Print world | `close_project` / `delete_plate(s)` delegates fallback selection to `_enforce_nav_invariants_locked()` + `navigate(...)`, cleanly restoring the fallback project's assembly/plate view or empty state |
| **External agent `POST /api/focus` while user is on another plate/world** | Agent directs user view to a lint finding or assembly part | `focus_view` routes target switches through `navigate(..., source="agent")`, updating `nav` atomically in one `state_rev` bump and broadcasting to browser |
| **Server restart mid-session** | `launchctl kickstart` resets `state_rev` to `0` with a new `server_boot_id` | Existing `acceptRevision` detects `bootChanged`, resets `navStore.committed`, and rehydrates from restored `session.json` without stale rev drops |

---

## 7. Hard Invariants & Observable Acceptance Criteria

- **AC-1 (No ghost standalone assembly):** Opening a file with `world="assembly"` creates a real Project entry in `state.projects` with a non-null `assembly_project_id == active_project_id`; selecting any other project's Assembly renders *that* project's geometry and metadata (never a previously opened file).
- **AC-2 (Legacy `session.json` upgrade safety):** Restoring a `session.json` that contains both `"assembly_file": "/path/to/old.3mf"` and non-empty `"plates"` ignores `"assembly_file"` and binds Assembly World to the active plate's project.
- **AC-3 (Atomic single-request project assembly switch):** Tapping Project B's Assembly row while viewing Project A (Print or Assembly) issues **one** HTTP navigation request (`POST /api/plates/select` with `{ project_id, world: "assembly" }`), bumps `state_rev` once, renders Project B's Assembly mesh, and highlights Project B's Assembly row in the sidebar.
- **AC-4 (Per-project assembly view isolation):** Setting `explode = 0.5`, hiding a part, and moving `camera_assembly` on Project A, then switching to Project B's Assembly, resets Project B to its own defaults (`explode = 0.0`, `hidden_parts = []`, Project B's camera); returning to Project A restores Project A's `explode = 0.5`, hidden part, and camera.
- **AC-5 (Stale browser push rejection):** Sending `POST /api/state` with `source="browser"`, `for_project_id=proj_A`, and `explode=0.8` after the server has navigated to `proj_B` leaves `proj_B`'s `explode` untouched (and same for `for_plate_id` on plate keys).
- **AC-6 (Async load generation fencing):** Starting `loadAssemblyWorld` for Project A (slow/delayed) followed by Project B (fast) discards Project A's late resolution so Project B remains rendered and `asmMeta` matches Project B.
- **AC-7 (Zero cross-target canvas tool leakage):** Switching `project_id`, `plate_id`, `world`, or `plate_view` unconditionally exits active `createModeCoordinator` modes (rotate gizmo, sub-part selection, pin/measure) and clears stale selection highlights.
- **AC-8 (Zero view yanking + labeled background slicing pill):** While Plate A is slicing, switching to Project B's Assembly (or Plate B) shows Plate A's project/plate name on `#autoslice-pill`; when Plate A's slice completes, the active viewport stays on Project B's Assembly (never switches to Plate A or `3d_sliced`) and shows a toast.
- **AC-9 (CLI/MCP backwards compatibility):** Existing `POST /api/open`, `POST /api/plates/select`, `POST /api/state`, `POST /api/focus`, and `GET /api/state` contracts continue passing all existing Python + JS tests without caller changes.

---

## 8. Check Contract

| Check | Invariant / AC Protected | Setup / Transition Exercised | Expected Pass & Failure Signal | Why Failure Proves the Contract |
|---|---|---|---|---|
| **Server invariant & transition unit tests** (`tests/test_workspace_state_machine.py`) | AC-1, AC-2, AC-3, AC-4, AC-5, AC-8 (server side), AC-9 | (1) Open Project A (`.3mf` with `world="assembly"`, plus a `world=None` `.stl`/`.glb` open AND `/api/upload` without `X-Append-Plate`), verify prior projects survive AND reopening an edited `.3mf` with `world="assembly"` preserves `working.3mf` edits + undo history; open Project B, call `navigate(project_id=proj_B, world="assembly")` and verify `assembly_project_id == proj_B`, `assembly_file == proj_B_file`, `state_rev` increments by 1; (2) Legacy `POST /api/plates/select {"plate_id": pid}` from Assembly world defaults `world="print"`; (3) Blocked off-lock preload of Plate A superseded by a same-plate Assembly switch or loaded Plate B switch discards A's stale commit, while closing an *unrelated* Project C during Plate A's preload still commits Plate A; (4) `/api/assembly/meta`, `/api/assembly/mesh/<pid>`, and `/api/assembly/gltf` with `?project_id=proj_A` return HTTP `409` with `Cache-Control: no-store` when server has moved to `proj_B` (including mid-lookup switch); (5) Mutate `explode`/`hidden_parts`/`camera_assembly` on A, switch to B, verify reset, switch back to A, verify restore; (6) Push scoped `camera_print` on Print world, trigger same-target state broadcast, assert `camera_3d` mirrors the new `camera_print`; send stale `update_state` with `{explode, camera_assembly, camera_3d}` + `for_project_id=proj_A, for_plate_id=pl_A, for_world="assembly"` after switching to Print on the *same* project+plate, verify `camera_assembly`, `camera_print`, `camera_3d`, and `explode` are untouched; (7) Restore synthetic legacy `session.json` with `"assembly_file"`, non-empty `plates`, and non-default ghost `explode`/`hidden_parts`/`camera_assembly`, verify ghost file AND ghost view fields are discarded; (8) Complete background slice on Plate A while active target is Project B Assembly, verify `nav` unchanged; (9) Close active project / delete active plate, verify invariants hold. | Pass: all assertions green. Fail: any mismatch in `nav`, `assembly_project_id`, working-copy edits, `explode`/`hidden_parts`/cameras, `409`/`no-store` asset guard, `state_rev`, or leaked legacy state. | Directly exercises `WorkspaceHub`, `http_routes`, & `session_store` state transitions without mocks around state ownership. |
| **Pure JS `nav_store.js` unit tests** (`tests/test_web_modules.mjs`) | AC-3, AC-6, AC-7 | (1) Rapid `request(A) -> request(B) -> request(C)` coalescing + verifying `effectiveTarget()` equals C and late response for A is rejected; (2) Settlement on HTTP failure (reverts `desired` to `committed`), server clamping (commits clamped authoritative state and clears `desired`), agent supersession, `rev N+1` SSE arriving *before* the browser's `rev N` HTTP response (both success and failure paths reconcile to `rev N+1` via `deferredServerState`), AND a lower-rev new-`server_boot_id` SSE snapshot winning over a higher-rev prior-boot HTTP response; (3) Partial target matching (`{projectId, world}`) and `beginLoad('assembly')` gen 1 aborted & invalidated when gen 2 begins; (4) Every target transition (`projectId`, `plateId`, `world`, `plateView`) invokes `onTargetChanged` cleanup callback exactly once; (5) `shouldAcceptServerState` respects `(bootId, rev)` and active `desired` token. | Pass: `WEB_MODULES_TESTS_PASS`. Fail: stuck `desired`, lost `rev N+1` or new-boot SSE, stale load accepted, missed cleanup callback, or wrong `effectiveTarget()`. | Proves the frontend state machine's determinism, boot-aware monotonic settlement, and load-generation fencing directly in Node. |
| **Static regression & architecture guard** (`tests/test_arch_guards.py` & `tests/test_web_modules.mjs`) | AC-1, AC-7, AC-8 | Assert `_explicit_assembly_file` and `loaded_assembly` do not appear anywhere in `workspace/`; assert `plates_ui.js` contains no `!curSt.assembly_project_id` fallback highlight; assert `app.js` does not call `setPlateView('3d_sliced'` inside `onOpenPlateEditRefresh`. | Pass: 0 forbidden patterns. Fail: any reintroduced ghost-assembly or view-yank pattern. | Ratchets the eliminated split-SSOT patterns so future edits cannot silently reintroduce them. |
| **Live Playwright end-to-end proof** (`development-loop` visual & runtime receipt) | AC-1, AC-3, AC-4, AC-6, AC-7, AC-8 | Boot ephemeral `workspace.server` with two multi-plate `.3mf` projects (plus legacy `session.json` test); start a slice on Project A Plate 1; tap Project B Assembly; inspect live DOM sidebar highlight, `#autoslice-pill` label, rendered 3D `asmMeta` project match, screenshot capture, and verify Project B Assembly stays undisturbed when Project A's slice completes. | Pass: machine-validated receipt + inspected screenshots showing exact highlight, rendered mesh, labeled pill, and toast without yanking. | Proves the real browser + SSE + server integration end-to-end on the candidate build. |
| **Existing regression suites + hygiene** | AC-9 | Run `tests.test_plate_transform_and_pins`, `tests.test_workspace_api_and_cli`, `tests.test_arch_guards`, `node tests/test_web_modules.mjs`, `tests/check_public_hygiene.py --self-test`. | Pass: 100% green, 0 hygiene violations. | Confirms zero regressions across existing CLI/MCP/plate/pin/slicer contracts. |

---

## 9. Definition of Done — Workspace State Machine

This work order (`workspace-state-machine`) is complete when all of the following hold on one frozen candidate:
1. `_explicit_assembly_file` and `loaded_assembly` are removed from `workspace/server.py`, `workspace/assembly_service.py`, and `workspace/session_store.py`; every opened file is represented as a standard Project with deterministic `project_id`, and legacy `session.json` files with `"assembly_file"` restore cleanly without overriding project assemblies.
2. `WorkspaceHub.navigate(...)` is the single atomic server transition path enforcing all navigation invariants, per-project `project_assembly_views` isolation, per-plate `view_state` isolation, reverse `camera_3d` mirroring, and `for_project_id` + `for_plate_id` + `for_world` stale-patch rejection.
3. `workspace/web/shared/nav_store.js` replaces the scattered navigation/pending flags across `app.js` and `plates_ui.js`, fences both `loadPrintWorld` and `loadAssemblyWorld` with monotonic `loadGen` + `AbortController`, unconditionally resets `createModeCoordinator` canvas tools and pending pushes on every target change, and drives sidebar/topbar active state exclusively from `effectiveTarget()`.
4. Background slicing never mutates `world`, `active_plate_id`, or `plate_view` on completion; `#autoslice-pill` always labels the slicing plate when viewing another target; completion shows a toast without yanking the viewport.
5. Printer Dashboard (`dashboard_ui.js`) and Slicer Settings (`settings_ui.js`) remain independent modules (`wsm-dec-03`).
6. All checks in Section 8 pass on the frozen candidate, live Playwright end-to-end visual proof is captured and inspected, bounded `dual-review` passes with zero unresolved `must-fix` findings, and `tests/check_public_hygiene.py --self-test` passes with zero violations.
