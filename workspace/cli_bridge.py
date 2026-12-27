"""Modular CLI-to-HTTP bridge for bam-studio workspace and multi-printer fleet commands.

Keeps `agentctl` thin and provides a single source of truth for CLI argument parsing
and HTTP dispatch against `workspace/server.py` (`127.0.0.1:8012`).
"""
import json
import os
import urllib.parse

from workspace import client as ws_client


def _parse_json_arg(raw, label="payload"):
    """Parse an inline JSON string or path to a JSON file."""
    if raw is None:
        return None
    if isinstance(raw, (dict, list)):
        return raw
    s = str(raw).strip()
    if not s:
        return None
    exp = os.path.expanduser(s)
    if os.path.isfile(exp):
        with open(exp, "r", encoding="utf-8") as fh:
            return json.load(fh)
    try:
        return json.loads(s)
    except ValueError as e:
        raise ValueError("invalid JSON for %s: %s" % (label, e))


def _ensure_ws(port=None, auto_start=False):
    if ws_client.is_running(port=port):
        return None
    if auto_start:
        try:
            ws_client.ensure_running(port=port)
            return None
        except RuntimeError as e:
            return {"ok": False, "error": str(e), "exit_code": 6}
    return {
        "ok": False,
        "error": "workspace server is not running (call `agentctl workspace open FILE` or pass --start)",
        "exit_code": 4,
    }


def _call_json(method, path, body=None, port=None, timeout=30, auto_start=False):
    err = _ensure_ws(port=port, auto_start=auto_start)
    if err:
        return err
    code, res = ws_client.req_json(method, path, body=body, port=port, timeout=timeout)
    if code is None:
        return {"ok": False, "error": "workspace server unreachable for %s %s" % (method, path), "exit_code": 6}
    if not isinstance(res, dict):
        res = {"ok": code == 200, "data": res}
    if code != 200:
        res.setdefault("ok", False)
        res.setdefault("error", "HTTP %d on %s %s" % (code, method, path))
        res["exit_code"] = 4 if 400 <= code < 500 else 6
        return res
    res.setdefault("ok", True)
    res["exit_code"] = 0
    return res


def _qs(params):
    clean = {k: str(v) for k, v in params.items() if v is not None and str(v) != ""}
    return ("?" + urllib.parse.urlencode(clean)) if clean else ""


def _split_csv(raw):
    if not raw:
        return []
    return [x.strip() for x in str(raw).split(",") if x.strip()]


# ==================== ARGUMENT PARSERS ====================

def register_workspace_subcommands(wsub):
    """Attach `project`, `assembly`, `plate`, and `pins` subcommands onto `agentctl workspace`."""

    # --- workspace project ---
    pr = wsub.add_parser("project", help="project details, attachments, recent list, lifecycle, and filesystem")
    psub = pr.add_subparsers(dest="proj_cmd", required=True)

    p = psub.add_parser("details", help="read MakerWorld/3MF project description, BOM, images, and summary")
    p.add_argument("--project-id", help="optional project ID (defaults to active project)")
    p.add_argument("--port", type=int)

    p = psub.add_parser("aux", help="download an embedded Auxiliaries/ or Metadata/ attachment or image")
    p.add_argument("path", help="relative path inside 3MF (from `project details`)")
    p.add_argument("--project-id", help="optional project ID")
    p.add_argument("--out", required=True, help="destination file path")
    p.add_argument("--port", type=int)

    p = psub.add_parser("recent", help="list recently opened projects")
    p.add_argument("--port", type=int)
    p.add_argument("--start", action="store_true", help="auto-start workspace server if stopped")

    p = psub.add_parser("open", help="open a project (.3mf/.stl/.obj/.glb) into the workspace")
    p.add_argument("path", help="local file path")
    p.add_argument("--world", choices=["print", "assembly"], default="print")
    p.add_argument("--no-append", action="store_true", help="replace current plates instead of appending")
    p.add_argument("--fresh", action="store_true", help="ignore existing working copy and open fresh")
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--port", type=int)

    p = psub.add_parser("close", help="close an open project")
    p.add_argument("--project-id", help="project ID to close (defaults to active project)")
    p.add_argument("--port", type=int)

    p = psub.add_parser("rename", help="rename an open project")
    p.add_argument("name", help="new display name")
    p.add_argument("--project-id", help="project ID to rename")
    p.add_argument("--port", type=int)

    p = psub.add_parser("revert", help="revert a project's working edits back to its source .3mf")
    p.add_argument("--project-id", help="project ID to revert")
    p.add_argument("--port", type=int)

    p = psub.add_parser("fs-list", help="list 3D files and folders in a local directory")
    p.add_argument("--path", help="directory path (defaults to workspace default)")
    p.add_argument("--port", type=int)

    p = psub.add_parser("fs-favorites", help="list, add, or remove favorite project folders")
    p.add_argument("--add", help="folder path to bookmark")
    p.add_argument("--label", help="optional label when using --add")
    p.add_argument("--remove", help="folder path to remove from favorites")
    p.add_argument("--port", type=int)

    # --- workspace assembly ---
    asm = wsub.add_parser("assembly", help="3D Assembly View metadata, transforms, rigid groups, sub-parts, and colors")
    asub = asm.add_subparsers(dest="asm_cmd", required=True)

    p = asub.add_parser("meta", help="read full assembly part graph, bounding boxes, poses, groups, and hidden subregions")
    p.add_argument("--port", type=int)

    p = asub.add_parser("subparts", help="decompose assembly part(s) into connected triangle shells for semantic hiding")
    p.add_argument("--part-id", help="specific part ID or name (omit for all assembly parts)")
    p.add_argument("--port", type=int)

    p = asub.add_parser("transform", help="move, rotate, or reset parts in Assembly View (.3mf <assemble> poses)")
    p.add_argument("--transforms", help="JSON array (or path) of transform objects [{object_id, instance_id?, dx_mm?, dy_mm?, dz_mm?, quat?, pivot?, reset?}]")
    p.add_argument("--plate-id", help="optional plate ID")
    p.add_argument("--reset-all", action="store_true", help="reset all assembly part poses back to defaults")
    p.add_argument("--port", type=int)

    p = asub.add_parser("groups", help="read or persist Assembly View rigid groups (.3mf bam_assembly_groups)")
    p.add_argument("--set", dest="set_groups", help="JSON array (or path) of group objects [{id?, name, members:[{oid, iid?}]}]; pass '[]' to clear")
    p.add_argument("--plate-id", help="optional plate ID")
    p.add_argument("--port", type=int)

    p = asub.add_parser("hidden-subregions", help="read or persist hidden sub-parts/support shells (.3mf bam_hidden_subregions)")
    p.add_argument("--set", dest="set_items", help="JSON array (or path) of hide_item objects [{oid, iid, seed_tri, n_tris, part_id}]; pass '[]' to show all")
    p.add_argument("--plate-id", help="optional plate ID")
    p.add_argument("--port", type=int)

    p = asub.add_parser("color", help="change filament color/material on part(s) (persisted to .3mf across Model & Assembly)")
    p.add_argument("--part-ids", required=True, help="comma-separated part IDs or JSON array of target specs")
    p.add_argument("--hex", required=True, help="hex color (e.g. #E03C31)")
    p.add_argument("--material", help="material type (e.g. PLA, PETG, TPU)")
    p.add_argument("--filament", help="filament profile/name")
    p.add_argument("--finish", help="surface finish (matte, gloss, silk, tpu)")
    p.add_argument("--plate-id", help="optional plate ID")
    p.add_argument("--port", type=int)

    # --- workspace plate ---
    pl = wsub.add_parser("plate", help="print plate layout, transforms, auto-fix, violations, undo/redo, and background slicing")
    plsub = pl.add_subparsers(dest="pl_cmd", required=True)

    p = plsub.add_parser("list", help="list all open plates, active plate, and save/queue status")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("meta", help="read loaded 3D mesh metadata & parts for a plate")
    p.add_argument("--plate-id", help="plate ID (defaults to active plate)")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("select", help="activate a plate in the workspace")
    p.add_argument("plate_id", help="plate ID (e.g. pl_1)")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("create", help="create a new blank plate in the active project")
    p.add_argument("--name", help="optional plate name")
    p.add_argument("--plate-id", help="anchor plate ID")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("delete", help="delete one or more plates")
    p.add_argument("plate_ids", help="comma-separated plate ID(s) to delete")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("merge", help="merge source plate into target plate and auto-pack")
    p.add_argument("source_plate_id", help="source plate ID")
    p.add_argument("target_plate_id", help="target plate ID")
    p.add_argument("--spacing", type=float, default=4.0)
    p.add_argument("--brim", action="store_true")
    p.add_argument("--no-rotate", action="store_true")
    p.add_argument("--split-color", action="store_true")
    p.add_argument("--no-split-material", action="store_true")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("consolidate", help="pack/consolidate parts across selected plates")
    p.add_argument("--plate-ids", help="comma-separated plate IDs (omit for all)")
    p.add_argument("--part-ids", help="optional comma-separated part IDs")
    p.add_argument("--engine", choices=["outline_2d", "bambu_cli"], default="outline_2d")
    p.add_argument("--spacing", type=float, default=4.0)
    p.add_argument("--brim", action="store_true")
    p.add_argument("--no-rotate", action="store_true")
    p.add_argument("--split-color", action="store_true")
    p.add_argument("--no-split-material", action="store_true")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("transform", help="move or rotate parts on a print plate")
    p.add_argument("--transforms", required=True, help="JSON array (or path) of transform objects")
    p.add_argument("--plate-id", help="plate ID")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("duplicate", help="duplicate part(s) on a plate with auto-packing")
    p.add_argument("--part-ids", required=True, help="comma-separated part IDs")
    p.add_argument("--count", type=int, default=2, help="total desired copies (default 2)")
    p.add_argument("--plate-id", help="plate ID")
    p.add_argument("--no-pack", action="store_true")
    p.add_argument("--spacing", type=float, default=4.0)
    p.add_argument("--brim", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("move-parts", help="move part(s) to another plate (or 'new')")
    p.add_argument("--part-ids", required=True, help="comma-separated part IDs")
    p.add_argument("--target-plate-id", required=True, help="target plate ID or 'new'")
    p.add_argument("--plate-id", help="source plate ID")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("visibility", help="hide or show part(s) on a print plate")
    p.add_argument("--part-ids", required=True, help="comma-separated part IDs")
    p.add_argument("--hidden", choices=["true", "false"], required=True)
    p.add_argument("--plate-id", help="plate ID")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("color", help="change filament color/material on part(s)")
    p.add_argument("--part-ids", required=True, help="comma-separated part IDs or JSON array")
    p.add_argument("--hex", required=True, help="hex color (e.g. #E03C31)")
    p.add_argument("--material", help="material type (e.g. PLA, PETG)")
    p.add_argument("--filament", help="filament profile/name")
    p.add_argument("--finish", help="surface finish")
    p.add_argument("--plate-id", help="plate ID")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("delete-parts", help="delete part(s) from a print plate")
    p.add_argument("--part-ids", required=True, help="comma-separated part IDs")
    p.add_argument("--plate-id", help="plate ID")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("bed-type", help="set the build plate bed type (e.g. 'Textured PEI Plate')")
    p.add_argument("bed_type", help="canonical bed type name")
    p.add_argument("--plate-id", help="plate ID")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("prime-tower", help="enable or disable the prime tower")
    p.add_argument("enabled", choices=["true", "false"])
    p.add_argument("--plate-id", help="plate ID")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("violations", help="check geometric and slicer violations on a plate")
    p.add_argument("--plate-id", help="plate ID")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("autofix", help="auto-fix out-of-bounds / colliding / prime-tower violations on a plate")
    p.add_argument("--plate-id", help="plate ID")
    p.add_argument("--repack", action="store_true", help="full repack of all parts on the plate")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("undo", help="undo last plate or assembly edit")
    p.add_argument("--plate-id", help="plate ID")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("redo", help="redo last undone edit")
    p.add_argument("--plate-id", help="plate ID")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("flush", help="flush deferred XML edits to working .3mf on disk")
    p.add_argument("--plate-id", help="plate ID")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("slice", help="queue a background slice in the workspace server")
    p.add_argument("--plate-id", help="plate ID")
    p.add_argument("--printer-id", help="target printer ID")
    p.add_argument("--timelapse", action="store_true")
    p.add_argument("--priority", action="store_true")
    p.add_argument("--preempt", action="store_true")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("slice-cancel", help="cancel queued/running background slice")
    p.add_argument("--plate-id", help="plate ID")
    p.add_argument("--all", dest="cancel_all", action="store_true")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("slice-prioritize", help="move a queued plate slice to the front")
    p.add_argument("--plate-id", required=True)
    p.add_argument("--port", type=int)

    p = plsub.add_parser("layer-gcode", help="read raw G-code lines and moves for a sliced layer")
    p.add_argument("layer", type=int, help="1-based layer number")
    p.add_argument("--port", type=int)

    # --- workspace pins ---
    pn = wsub.add_parser("pins", help="list, add, update, or delete shared 3D/slice annotation pins")
    pnsub = pn.add_subparsers(dest="pin_cmd", required=True)

    p = pnsub.add_parser("list", help="list all active pins")
    p.add_argument("--port", type=int)

    p = pnsub.add_parser("add", help="create a new pin")
    p.add_argument("--x", type=float, required=True)
    p.add_argument("--y", type=float, required=True)
    p.add_argument("--z", type=float)
    p.add_argument("--note", default="")
    p.add_argument("--author", default="agent")
    p.add_argument("--mode", choices=["assembly", "print", "slice"])
    p.add_argument("--plate-id")
    p.add_argument("--plate-view", choices=["3d_model", "3d_sliced"])
    p.add_argument("--layer", type=int)
    p.add_argument("--part-id")
    p.add_argument("--port", type=int)

    p = pnsub.add_parser("update", help="update an existing pin's note or coordinates")
    p.add_argument("pin_id", help="pin ID")
    p.add_argument("--note")
    p.add_argument("--x", type=float)
    p.add_argument("--y", type=float)
    p.add_argument("--z", type=float)
    p.add_argument("--port", type=int)

    p = pnsub.add_parser("delete", help="delete a pin by ID")
    p.add_argument("pin_id", help="pin ID")
    p.add_argument("--port", type=int)


def register_fleet_command(sub):
    """Attach top-level `agentctl fleet <printer|filaments|print>` commands."""
    fl = sub.add_parser("fleet", help="multi-printer fleet control, filaments/AMS, workspace print pipeline, and history")
    fsub = fl.add_subparsers(dest="fl_cmd", required=True)

    # --- fleet printer ---
    pr = fsub.add_parser("printer", help="list/select printers, status, dashboards, smart plugs, controls, camera, videos")
    prsub = pr.add_subparsers(dest="fpr_cmd", required=True)

    p = prsub.add_parser("list", help="list configured printers and active selection")
    p.add_argument("--port", type=int)
    p.add_argument("--start", action="store_true")

    p = prsub.add_parser("overview", help="live multi-printer status summary across the fleet")
    p.add_argument("--port", type=int)
    p.add_argument("--start", action="store_true")

    p = prsub.add_parser("select", help="select the active target printer for slicing & printing")
    p.add_argument("printer_id")
    p.add_argument("--no-wake", action="store_true", help="do not wake smart plug on select")
    p.add_argument("--port", type=int)

    p = prsub.add_parser("status", help="read live status and job state for a specific printer")
    p.add_argument("printer_id")
    p.add_argument("--port", type=int)

    p = prsub.add_parser("dashboard", help="read full printer dashboard (status, AMS, auto-power, videos, active job)")
    p.add_argument("printer_id")
    p.add_argument("--port", type=int)

    p = prsub.add_parser("camera", help="capture a JPEG snapshot from a specific printer's camera")
    p.add_argument("printer_id")
    p.add_argument("--out", required=True, help="output JPEG path")
    p.add_argument("--cam", help="optional camera selector (for dual-camera printers)")
    p.add_argument("--port", type=int)

    p = prsub.add_parser("wake", help="wake a printer via its smart plug")
    p.add_argument("printer_id")
    p.add_argument("--port", type=int)

    p = prsub.add_parser("cycle-plug", help="power-cycle a printer's smart plug")
    p.add_argument("printer_id")
    p.add_argument("--port", type=int)

    p = prsub.add_parser("auto-power", help="read or configure auto-power-off settings for a printer")
    p.add_argument("printer_id")
    p.add_argument("--config", help="JSON object (or path) to update auto-power config")
    p.add_argument("--port", type=int)

    p = prsub.add_parser("control", help="control a specific printer (pause/resume/stop/light/speed/temp/plug)")
    p.add_argument("printer_id")
    p.add_argument("action", choices=["pause", "resume", "stop", "light", "speed", "temp_bed", "temp_nozzle", "temp_nozzle_right", "temp_chamber", "set_temp", "plug"])
    p.add_argument("--on", choices=["true", "false"], help="boolean state for light or plug")
    p.add_argument("--level", type=int, help="speed level 1..4")
    p.add_argument("--target", type=float, help="target temperature in C")
    p.add_argument("--which", help="heater target for set_temp (bed, nozzle, nozzle_left, nozzle_right, chamber)")
    p.add_argument("--nozzle", help="optional nozzle selector (left/right) for temp_nozzle")
    p.add_argument("--port", type=int)

    p = prsub.add_parser("videos", help="list recorded clips or set video recording mode for a printer")
    p.add_argument("printer_id")
    p.add_argument("--mode", help="set recording mode (e.g. off, timelapse, continuous)")
    p.add_argument("--port", type=int)

    # --- fleet filaments ---
    fi = fsub.add_parser("filaments", help="AMS spools, Bambu filament profiles, My Spools, and AMS overrides")
    fisub = fi.add_subparsers(dest="ffi_cmd", required=True)

    p = fisub.add_parser("list", help="list printer AMS spools, My Spools, and filament catalog")
    p.add_argument("--printer-id")
    p.add_argument("--refresh", action="store_true")
    p.add_argument("--port", type=int)

    p = fisub.add_parser("profiles", help="list installed Bambu Studio filament profiles")
    p.add_argument("--material", default="ALL")
    p.add_argument("--printer-model")
    p.add_argument("--printer-id")
    p.add_argument("--port", type=int)

    p = fisub.add_parser("spool", help="add, remove, or toggle a spool in My Spools")
    p.add_argument("--action", choices=["add", "remove", "toggle"], default="toggle")
    p.add_argument("--spool", required=True, help="JSON object (or path) describing the spool")
    p.add_argument("--port", type=int)

    p = fisub.add_parser("ams-override", help="save an AMS slot filament override (and optionally sync to printer)")
    p.add_argument("printer_id")
    p.add_argument("slot", help="AMS slot (A1..D4, HT1..HT8, Ext)")
    p.add_argument("--profile-id")
    p.add_argument("--profile-name")
    p.add_argument("--material")
    p.add_argument("--color-hex")
    p.add_argument("--name")
    p.add_argument("--sync-printer", action="store_true")
    p.add_argument("--is-rfid", action="store_true")
    p.add_argument("--port", type=int)

    # --- fleet print ---
    fp = fsub.add_parser("print", help="workspace print pipeline (AMS matching, manual pick, start/cancel, history)")
    fpsub = fp.add_subparsers(dest="ffp_cmd", required=True)

    p = fpsub.add_parser("context", help="inspect print readiness, blocking errors, AMS auto-matching, and recommendations")
    p.add_argument("--plate-id")
    p.add_argument("--printer-id")
    p.add_argument("--fresh", action="store_true")
    p.add_argument("--port", type=int)

    p = fpsub.add_parser("pick-ams", help="override the AMS slot mapping for one project filament")
    p.add_argument("--slot", required=True, help="target AMS slot (e.g. A1, B2, HT1, Ext)")
    p.add_argument("--model-idx", type=int)
    p.add_argument("--slot-key")
    p.add_argument("--filament-id", type=int)
    p.add_argument("--plate-id")
    p.add_argument("--printer-id")
    p.add_argument("--port", type=int)

    p = fpsub.add_parser("start", help="start a print job through the workspace orchestrator")
    p.add_argument("--plate-id")
    p.add_argument("--printer-id")
    p.add_argument("--mapping", help="optional JSON array (or path) of AMS slot mappings")
    p.add_argument("--no-level", action="store_true")
    p.add_argument("--timelapse", action="store_true")
    p.add_argument("--port", type=int)

    p = fpsub.add_parser("cancel", help="cancel an active workspace print job")
    p.add_argument("--printer-id")
    p.add_argument("--port", type=int)

    p = fpsub.add_parser("dismiss", help="dismiss a completed/failed workspace print banner")
    p.add_argument("--printer-id")
    p.add_argument("--port", type=int)

    p = fpsub.add_parser("job", help="read active workspace orchestrator job state")
    p.add_argument("--printer-id")
    p.add_argument("--port", type=int)

    p = fpsub.add_parser("history", help="list recorded print/video history items")
    p.add_argument("--printer-id")
    p.add_argument("--kind")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--port", type=int)

    p = fpsub.add_parser("history-detail", help="read detailed metadata for a single history entry")
    p.add_argument("printer_id")
    p.add_argument("clip_id")
    p.add_argument("--port", type=int)


# ==================== EXECUTION HANDLERS ====================

def handle_workspace_extended(a):
    """Execute `agentctl workspace <project|assembly|plate|pins>` and return result dict (with exit_code)."""
    try:
        return _handle_workspace_extended_impl(a)
    except (ValueError, OSError) as e:
        return {"ok": False, "error": str(e), "exit_code": 64}


def _handle_workspace_extended_impl(a):
    port = getattr(a, "port", None)
    wcmd = a.ws_cmd

    if wcmd == "project":
        pc = a.proj_cmd
        if pc == "details":
            return _call_json("GET", "/api/project/details" + _qs({"project_id": a.project_id}), port=port)
        if pc == "aux":
            err = _ensure_ws(port=port)
            if err:
                return err
            q = _qs({"path": a.path, "project_id": a.project_id})
            code, raw, hdrs = ws_client.req_bytes("GET", "/api/project/aux" + q, port=port, timeout=30)
            if code != 200:
                try:
                    j = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
                except ValueError:
                    j = {}
                return {"ok": False, "error": j.get("error") or ("HTTP %s" % code), "exit_code": 4}
            dest = os.path.abspath(os.path.expanduser(a.out))
            os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
            with open(dest, "wb") as fh:
                fh.write(raw)
            return {
                "ok": True,
                "path": dest,
                "rel_path": a.path,
                "content_type": hdrs.get("content-type") or "application/octet-stream",
                "bytes": len(raw),
                "exit_code": 0,
            }
        if pc == "recent":
            return _call_json("GET", "/api/projects/recent", port=port, auto_start=bool(a.start))
        if pc == "open":
            try:
                url = ws_client.ensure_running(port=port)
            except RuntimeError as e:
                return {"ok": False, "error": str(e), "exit_code": 6}
            res = _call_json(
                "POST", "/api/projects/open",
                {
                    "path": os.path.abspath(os.path.expanduser(a.path)),
                    "world": a.world,
                    "append": not a.no_append,
                    "resume_working": not a.fresh,
                },
                port=port, timeout=60,
            )
            if res.get("ok"):
                res["url"] = url
                if not a.no_browser and (res.get("state") or {}).get("clients", 0) == 0:
                    ws_client.open_browser(url)
            return res
        if pc == "close":
            return _call_json("POST", "/api/projects/close", {"project_id": a.project_id}, port=port)
        if pc == "rename":
            return _call_json("POST", "/api/projects/rename", {"project_id": a.project_id, "name": a.name}, port=port)
        if pc == "revert":
            return _call_json("POST", "/api/projects/revert", {"project_id": a.project_id}, port=port, timeout=60)
        if pc == "fs-list":
            return _call_json("GET", "/api/fs/list" + _qs({"path": a.path}), port=port)
        if pc == "fs-favorites":
            if a.add:
                return _call_json("POST", "/api/fs/favorites", {"path": os.path.abspath(os.path.expanduser(a.add)), "label": a.label}, port=port)
            if a.remove:
                return _call_json("DELETE", "/api/fs/favorites", {"path": os.path.abspath(os.path.expanduser(a.remove))}, port=port)
            return _call_json("GET", "/api/fs/favorites", port=port)

    if wcmd == "assembly":
        ac = a.asm_cmd
        if ac == "meta":
            return _call_json("GET", "/api/assembly/meta", port=port, timeout=60)
        if ac == "subparts":
            return _call_json("GET", "/api/assembly/subparts" + _qs({"part_id": a.part_id}), port=port, timeout=60)
        if ac == "transform":
            tfs = _parse_json_arg(a.transforms, "transforms") if a.transforms else []
            if not tfs and not a.reset_all:
                return {"ok": False, "error": "provide --transforms or --reset-all", "exit_code": 64}
            if tfs is not None and not isinstance(tfs, list):
                return {"ok": False, "error": "--transforms must be a JSON array", "exit_code": 64}
            return _call_json(
                "POST", "/api/assembly/transform",
                {"plate_id": a.plate_id, "transforms": tfs or [], "reset_all": bool(a.reset_all)},
                port=port, timeout=60,
            )
        if ac == "groups":
            if a.set_groups is None:
                res = _call_json("GET", "/api/state", port=port)
                if not res.get("ok"):
                    return res
                return {"ok": True, "groups": res.get("assembly_groups") or [], "exit_code": 0}
            groups = _parse_json_arg(a.set_groups, "groups")
            if not isinstance(groups, list):
                return {"ok": False, "error": "--set must be a JSON array", "exit_code": 64}
            return _call_json("POST", "/api/assembly/groups", {"plate_id": a.plate_id, "groups": groups}, port=port)
        if ac == "hidden-subregions":
            if a.set_items is None:
                res = _call_json("GET", "/api/state", port=port)
                if not res.get("ok"):
                    return res
                return {"ok": True, "items": res.get("hidden_subregions") or [], "exit_code": 0}
            items = _parse_json_arg(a.set_items, "items")
            if not isinstance(items, list):
                return {"ok": False, "error": "--set must be a JSON array", "exit_code": 64}
            return _call_json("POST", "/api/assembly/hidden-subregions", {"plate_id": a.plate_id, "items": items}, port=port)
        if ac == "color":
            return _handle_parts_color(a, port)

    if wcmd == "plate":
        pc = a.pl_cmd
        if pc == "list":
            res = _call_json("GET", "/api/state", port=port)
            if not res.get("ok"):
                return res
            return {
                "ok": True,
                "active_plate_id": res.get("active_plate_id"),
                "world": res.get("world"),
                "plate_view": res.get("plate_view"),
                "plates": res.get("plates") or [],
                "save_status": res.get("save_status"),
                "exit_code": 0,
            }
        if pc == "meta":
            return _call_json("GET", "/api/print/meta" + _qs({"plate_id": a.plate_id}), port=port, timeout=60)
        if pc == "select":
            return _call_json("POST", "/api/plates/select", {"plate_id": a.plate_id}, port=port, timeout=60)
        if pc == "create":
            return _call_json("POST", "/api/plates/create", {"plate_id": a.plate_id, "name": a.name}, port=port)
        if pc == "delete":
            pids = _split_csv(a.plate_ids)
            if not pids:
                return {"ok": False, "error": "at least one plate_id is required", "exit_code": 64}
            if len(pids) == 1:
                return _call_json("DELETE", "/api/plates/" + urllib.parse.quote(pids[0], safe=""), port=port)
            return _call_json("POST", "/api/plates/delete-bulk", {"plate_ids": pids}, port=port)
        if pc == "merge":
            return _call_json(
                "POST", "/api/plates/merge",
                {
                    "source_plate_id": a.source_plate_id,
                    "target_plate_id": a.target_plate_id,
                    "spacing_mm": a.spacing,
                    "add_brim": bool(a.brim),
                    "auto_rotate": not a.no_rotate,
                    "split_by_material": not a.no_split_material,
                    "split_by_color": bool(a.split_color),
                },
                port=port, timeout=60,
            )
        if pc == "consolidate":
            body = {
                "engine": a.engine,
                "spacing_mm": a.spacing,
                "add_brim": bool(a.brim),
                "auto_rotate": not a.no_rotate,
                "split_by_material": not a.no_split_material,
                "split_by_color": bool(a.split_color),
            }
            if a.plate_ids:
                body["plate_ids"] = _split_csv(a.plate_ids)
            if a.part_ids:
                body["part_ids"] = _split_csv(a.part_ids)
            return _call_json("POST", "/api/plates/consolidate", body, port=port, timeout=120)
        if pc == "transform":
            tfs = _parse_json_arg(a.transforms, "transforms")
            if not isinstance(tfs, list):
                return {"ok": False, "error": "--transforms must be a JSON array", "exit_code": 64}
            return _call_json("POST", "/api/plates/transform", {"plate_id": a.plate_id, "transforms": tfs}, port=port, timeout=60)
        if pc == "duplicate":
            return _call_json(
                "POST", "/api/plates/duplicate",
                {
                    "plate_id": a.plate_id,
                    "part_ids": _split_csv(a.part_ids),
                    "count": a.count,
                    "auto_pack": not a.no_pack,
                    "spacing_mm": a.spacing,
                    "add_brim": bool(a.brim),
                    "dry_run": bool(a.dry_run),
                },
                port=port, timeout=60,
            )
        if pc == "move-parts":
            return _call_json(
                "POST", "/api/plates/move-parts",
                {"plate_id": a.plate_id, "part_ids": _split_csv(a.part_ids), "target_plate_id": a.target_plate_id},
                port=port, timeout=60,
            )
        if pc == "visibility":
            return _call_json(
                "POST", "/api/plates/parts/visibility",
                {"plate_id": a.plate_id, "part_ids": _split_csv(a.part_ids), "hidden": (a.hidden == "true")},
                port=port,
            )
        if pc == "color":
            return _handle_parts_color(a, port)
        if pc == "delete-parts":
            return _call_json(
                "POST", "/api/plates/parts/delete",
                {"plate_id": a.plate_id, "part_ids": _split_csv(a.part_ids)},
                port=port,
            )
        if pc == "bed-type":
            return _call_json("POST", "/api/plates/bed-type", {"plate_id": a.plate_id, "bed_type": a.bed_type}, port=port)
        if pc == "prime-tower":
            return _call_json("POST", "/api/plates/prime-tower", {"plate_id": a.plate_id, "enabled": (a.enabled == "true")}, port=port)
        if pc == "violations":
            return _call_json("GET", "/api/plates/violations" + _qs({"plate_id": a.plate_id}), port=port)
        if pc == "autofix":
            return _call_json("POST", "/api/plates/autofix", {"plate_id": a.plate_id, "repack": bool(a.repack)}, port=port, timeout=60)
        if pc == "undo":
            return _call_json("POST", "/api/plates/undo", {"plate_id": a.plate_id}, port=port)
        if pc == "redo":
            return _call_json("POST", "/api/plates/redo", {"plate_id": a.plate_id}, port=port)
        if pc == "flush":
            return _call_json("POST", "/api/plates/flush", {"plate_id": a.plate_id}, port=port, timeout=60)
        if pc == "slice":
            return _call_json(
                "POST", "/api/slice/run",
                {
                    "plate_id": a.plate_id,
                    "printer_id": a.printer_id,
                    "timelapse": bool(a.timelapse),
                    "priority": bool(a.priority),
                    "preempt": bool(a.preempt),
                },
                port=port, timeout=60,
            )
        if pc == "slice-cancel":
            return _call_json("POST", "/api/slice/cancel", {"plate_id": a.plate_id, "all": bool(a.cancel_all)}, port=port)
        if pc == "slice-prioritize":
            return _call_json("POST", "/api/slice/prioritize", {"plate_id": a.plate_id}, port=port)
        if pc == "layer-gcode":
            return _call_json("GET", "/api/slice/layer/%d/gcode" % int(a.layer), port=port)

    if wcmd == "pins":
        pc = a.pin_cmd
        if pc == "list":
            res = _call_json("GET", "/api/state", port=port)
            if not res.get("ok"):
                return res
            return {"ok": True, "pins": res.get("pins") or [], "exit_code": 0}
        if pc == "add":
            body = {"x": a.x, "y": a.y, "note": a.note, "author": a.author}
            if a.z is not None:
                body["z"] = a.z
            if a.mode:
                body["mode"] = a.mode
            if a.plate_id:
                body["plate_id"] = a.plate_id
            if a.plate_view:
                body["plate_view"] = a.plate_view
            if a.layer is not None:
                body["layer"] = a.layer
            if a.part_id:
                body["part_id"] = a.part_id
            return _call_json("POST", "/api/pins", body, port=port)
        if pc == "update":
            body = {}
            if a.note is not None:
                body["note"] = a.note
            if a.x is not None:
                body["x"] = a.x
            if a.y is not None:
                body["y"] = a.y
            if a.z is not None:
                body["z"] = a.z
            return _call_json("POST", "/api/pins/" + urllib.parse.quote(a.pin_id, safe=""), body, port=port)
        if pc == "delete":
            return _call_json("DELETE", "/api/pins/" + urllib.parse.quote(a.pin_id, safe=""), port=port)

    return {"ok": False, "error": "unknown workspace subcommand: %s" % wcmd, "exit_code": 64}


def _handle_parts_color(a, port):
    raw_ids = str(a.part_ids or "").strip()
    if raw_ids.startswith("["):
        targets = _parse_json_arg(raw_ids, "part_ids")
    else:
        targets = _split_csv(raw_ids)
    body = {"targets": targets, "hex": a.hex, "plate_id": a.plate_id}
    if a.material:
        body["material"] = a.material
    if a.filament:
        body["filament"] = a.filament
    if a.finish:
        body["finish"] = a.finish
    return _call_json("POST", "/api/plates/parts/color", body, port=port)


def handle_fleet(a):
    """Execute `agentctl fleet <printer|filaments|print>` and return result dict (with exit_code)."""
    try:
        return _handle_fleet_impl(a)
    except (ValueError, OSError) as e:
        return {"ok": False, "error": str(e), "exit_code": 64}


def _handle_fleet_impl(a):
    port = getattr(a, "port", None)
    fcmd = a.fl_cmd

    if fcmd == "printer":
        pc = a.fpr_cmd
        if pc == "list":
            return _call_json("GET", "/api/printers", port=port, auto_start=bool(a.start))
        if pc == "overview":
            return _call_json("GET", "/api/printers/overview", port=port, auto_start=bool(a.start))
        pid_enc = urllib.parse.quote(a.printer_id, safe="")
        if pc == "select":
            return _call_json("POST", "/api/printers/%s/select" % pid_enc, {"wake": not a.no_wake}, port=port)
        if pc == "status":
            return _call_json("GET", "/api/printers/%s/status" % pid_enc, port=port)
        if pc == "dashboard":
            return _call_json("GET", "/api/printers/%s/dashboard" % pid_enc, port=port)
        if pc == "camera":
            err = _ensure_ws(port=port)
            if err:
                return err
            code, raw, hdrs = ws_client.req_bytes(
                "GET", "/api/printers/%s/camera/snapshot%s" % (pid_enc, _qs({"cam": a.cam})),
                port=port, timeout=30,
            )
            if code != 200 or not raw:
                return {"ok": False, "error": "camera snapshot unavailable (HTTP %s)" % code, "exit_code": 4}
            dest = os.path.abspath(os.path.expanduser(a.out))
            os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
            with open(dest, "wb") as fh:
                fh.write(raw)
            return {
                "ok": True,
                "printer_id": a.printer_id,
                "frame": dest,
                "bytes": len(raw),
                "timestamp": hdrs.get("x-camera-timestamp"),
                "exit_code": 0,
            }
        if pc == "wake":
            return _call_json("POST", "/api/printers/%s/wake" % pid_enc, {}, port=port)
        if pc == "cycle-plug":
            return _call_json("POST", "/api/printers/%s/cycle-plug" % pid_enc, {}, port=port)
        if pc == "auto-power":
            if a.config is None:
                return _call_json("GET", "/api/printers/%s/auto-power" % pid_enc, port=port)
            cfg = _parse_json_arg(a.config, "config")
            if not isinstance(cfg, dict):
                return {"ok": False, "error": "--config must be a JSON object", "exit_code": 64}
            return _call_json("POST", "/api/printers/%s/auto-power" % pid_enc, cfg, port=port)
        if pc == "control":
            body = {"action": a.action}
            if a.on is not None:
                body["on"] = (a.on == "true")
            if a.level is not None:
                body["level"] = a.level
            if a.target is not None:
                body["target"] = a.target
            if a.which:
                body["which"] = a.which
            if a.nozzle:
                body["nozzle"] = a.nozzle
            return _call_json("POST", "/api/printers/%s/control" % pid_enc, body, port=port)
        if pc == "videos":
            if a.mode:
                return _call_json("POST", "/api/printers/%s/video/config" % pid_enc, {"mode": a.mode}, port=port)
            return _call_json("GET", "/api/printers/%s/videos" % pid_enc, port=port)

    if fcmd == "filaments":
        fc = a.ffi_cmd
        if fc == "list":
            q = _qs({"printer_id": a.printer_id, "refresh": "1" if a.refresh else None})
            return _call_json("GET", "/api/filaments" + q, port=port)
        if fc == "profiles":
            q = _qs({"material": a.material, "printer_model": a.printer_model, "printer_id": a.printer_id})
            return _call_json("GET", "/api/filaments/profiles" + q, port=port)
        if fc == "spool":
            sp = _parse_json_arg(a.spool, "spool")
            if not isinstance(sp, dict):
                return {"ok": False, "error": "--spool must be a JSON object", "exit_code": 64}
            return _call_json("POST", "/api/filaments/spools", {"action": a.action, "spool": sp}, port=port)
        if fc == "ams-override":
            pid_enc = urllib.parse.quote(a.printer_id, safe="")
            body = {
                "slot": a.slot,
                "profile_id": a.profile_id,
                "profile_name": a.profile_name,
                "material": a.material,
                "color_hex": a.color_hex,
                "name": a.name,
                "sync_printer": bool(a.sync_printer),
                "is_rfid": bool(a.is_rfid),
            }
            return _call_json("POST", "/api/printers/%s/ams/override" % pid_enc, body, port=port)

    if fcmd == "print":
        pc = a.ffp_cmd
        if pc == "context":
            q = _qs({"plate_id": a.plate_id, "printer_id": a.printer_id, "fresh": "1" if a.fresh else None})
            return _call_json("GET", "/api/print/context" + q, port=port)
        if pc == "pick-ams":
            body = {"slot": a.slot, "plate_id": a.plate_id, "printer_id": a.printer_id}
            if a.model_idx is not None:
                body["model_idx"] = a.model_idx
            if a.slot_key:
                body["slot_key"] = a.slot_key
            if a.filament_id is not None:
                body["filament_id"] = a.filament_id
            return _call_json("POST", "/api/print/manual-pick", body, port=port)
        if pc == "start":
            body = {
                "plate_id": a.plate_id,
                "printer_id": a.printer_id,
                "bed_leveling": not a.no_level,
                "timelapse": bool(a.timelapse),
            }
            if a.mapping:
                m = _parse_json_arg(a.mapping, "mapping")
                if not isinstance(m, list):
                    return {"ok": False, "error": "--mapping must be a JSON array", "exit_code": 64}
                body["mapping"] = m
            return _call_json("POST", "/api/print/start", body, port=port, timeout=60)
        if pc == "cancel":
            return _call_json("POST", "/api/print/cancel", {"printer_id": a.printer_id}, port=port)
        if pc == "dismiss":
            return _call_json("POST", "/api/print/dismiss", {"printer_id": a.printer_id}, port=port)
        if pc == "job":
            return _call_json("GET", "/api/print/job" + _qs({"printer_id": a.printer_id}), port=port)
        if pc == "history":
            q = _qs({"printer_id": a.printer_id, "kind": a.kind, "limit": a.limit})
            return _call_json("GET", "/api/history" + q, port=port)
        if pc == "history-detail":
            return _call_json(
                "GET",
                "/api/history/%s/%s" % (urllib.parse.quote(a.printer_id, safe=""), urllib.parse.quote(a.clip_id, safe="")),
                port=port,
            )

    return {"ok": False, "error": "unknown fleet subcommand: %s" % fcmd, "exit_code": 64}
