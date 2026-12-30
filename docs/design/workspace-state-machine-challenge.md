# Independent Constraint Challenge Record — Workspace State Machine

- **Work Order:** `docs/design/workspace-state-machine.md`
- **Decision Record:** `docs/design/workspace-state-machine-decisions.json` (revision 1; events `wsm-dec-01`..`wsm-dec-04`)
- **Final Gate Verdict:** `CONTINUE` (cleared for implementation)

## Pass 1 — Pre-Proposal Minimum Design (Fresh Context)
Run in a fresh read-only context before any proposal was revealed, using only the sealed pre-proposal evidence packet (`wsm-ep-v1`) and repository source files.

- **Derived Minimum Architecture:**
  1. Remove `_explicit_assembly_file` and `loaded_assembly` (`wsm-dec-01`); register every opened file as a normal Project in `WorkspaceHub.plates` and derive Assembly strictly from the active project.
  2. Maintain canonical navigation `(active_project_id, active_plate_id, world, plate_view)` under `WorkspaceHub.lock`, mirror per-plate `pl["view_state"]` with per-project `project_assembly_views[project_id]`, and route transitions through one atomic `navigate(...)` / `_commit_nav_locked(...)` path reusing existing HTTP endpoints (`/api/plates/select`, `/api/state`, `/api/focus`).
  3. Collapse the 11 duplicated navigation/pending flags across `app.js` and `plates_ui.js` into one small pure module (`workspace/web/shared/nav_store.js`) with monotonic `loadGen` + `AbortController` covering both `loadPrintWorld` and `loadAssemblyWorld`, plus an unconditional `onTargetChanged` cleanup hook invoking `createModeCoordinator`, `resetTransientCanvasUI`, and `cancelPendingPushState`.
  4. Reuse existing `slice_queue` + `#autoslice-pill` + `showToast` to prevent background-slice view yanking (`wsm-dec-02`) while keeping `dashboard_ui.js` and `settings_ui.js` independent (`wsm-dec-03`).
- **Three Highest-Leverage Watchpoints:**
  1. Reinventing state infrastructure instead of tightening existing primitives (`self.lock`, `(server_boot_id, state_rev)`, `_select_seq`, `acceptRevision`, `createModeCoordinator`).
  2. Retaining `_explicit_assembly_file` or two-step client navigation.
  3. Over-engineering server locking while missing unfenced `loadAssemblyWorld` and missing `for_project_id`/`for_world` stale-patch guards.

## Pass 2 — Reconciliation Against Final Work Order
- **Initial Pass 2 (`NARROW`):** Surfaced 4 codebase-verified corrections (separating `assembly_is_project` for `.3mf` XML capabilities from universal `assembly_project_id` + `.glb` default world; slicing-aware `plate_view` clamping; single-lock commit for combined `update_state`/`focus_view` payloads; always-labeled `#autoslice-pill` + 3-part slice completion gate). All 4 were incorporated.
- **Final Pass 2 Reconciliation (`CONTINUE`):** Verified all Round 1 & Round 2 dual-review refinements:
  - `C2a` (hard user constraint: zero view yanking, `wsm-dec-02`) cleanly split from `C2b` (delegated design policy: Option B globally visible labeled `#autoslice-pill`, reusing existing `slice_queue` with zero extra server state and explicit revisit condition back to Option A).
  - `open_file` resumes persisted `working.3mf` across every world and resolves `append_plate=None` from inferred `want_world` (including `/api/upload` when `X-Append-Plate` is omitted).
  - `_select_seq` bumps on every committed navigation changing/affirming the active target (excluding unrelated inactive closes/deletes) plus live plate-presence check.
  - Atomic `(project_id, cache_key, loaded)` binding + final active-project check under `hub.lock` returning HTTP `409 Conflict` / `Cache-Control: no-store` on mismatch across `/api/assembly/{meta,mesh,gltf}?project_id=...`.
  - `deferredServerState` boot-aware monotonic settlement in `nav_store.js` (new unretired `server_boot_id` always supersedes prior boot; numeric `state_rev` compared within a boot).
  - `for_world` scoping across all browser view keys (`_PLATE_VIEW_KEYS`, `_ASSEMBLY_VIEW_KEYS`, `camera_3d`) plus reverse `camera_3d` mirror on accepted `camera_print`/`camera_assembly` updates.
- **Material Lists:** `keep` = all reconciled components; `remove` = none; `unresolved` = none.
- **Security & Evidenced Writers:** No new trust boundary, credential path, or denied capability (`127.0.0.1` owner-controlled callers; `validate_host_path` untouched). Every retained fencing mechanism is justified by 2–5 evidenced conflicting writers (browser direct nav, 140 ms debounced browser view pushes, background slice/lint workers, CLI/MCP calls, and 20–30 s async browser 3D asset loads).
