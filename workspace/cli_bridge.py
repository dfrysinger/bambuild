"""Modular CLI-to-HTTP bridge for BamBuild workspace and multi-printer fleet commands.

Keeps `agentctl` thin and provides a single source of truth for CLI argument parsing
and HTTP dispatch against `workspace/server.py` (`127.0.0.1:8012`).
"""
import argparse
import json
import os
import urllib.parse

from workspace import client as ws_client


class _CliParseError(ValueError):
    """Raised by _BridgeArgumentParser instead of calling sys.exit()."""


class _BridgeArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        kwargs["add_help"] = False
        super().__init__(*args, **kwargs)

    def add_subparsers(self, **kwargs):
        kwargs.setdefault("parser_class", _BridgeArgumentParser)
        return super().add_subparsers(**kwargs)

    def _print_message(self, message, file=None):
        return None

    def print_help(self, file=None):
        raise _CliParseError("help output is disabled in bridge mode")

    def print_usage(self, file=None):
        raise _CliParseError("usage output is disabled in bridge mode")

    def error(self, message):
        raise _CliParseError(message)

    def exit(self, status=0, message=None):
        raise _CliParseError((message or "").strip() or ("parser exited with %d" % status))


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
        if isinstance(res, dict) and res.get("timeout"):
            return {
                "ok": False,
                "timeout": True,
                "error": res.get("error") or ("workspace request timed out after %ss for %s %s" % (timeout, method, path)),
                "exit_code": 6,
            }
        return {
            "ok": False,
            "unreachable": True,
            "error": (res.get("error") if isinstance(res, dict) and res.get("error") else "workspace server unreachable for %s %s" % (method, path)),
            "exit_code": 6,
        }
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


def _bytes_error(code, raw, hdrs, label, timeout):
    if code is None:
        if (hdrs or {}).get("x-client-error") == "timeout":
            return {"ok": False, "timeout": True, "error": "%s timed out after %ss" % (label, timeout), "exit_code": 6}
        return {"ok": False, "unreachable": True, "error": "workspace server unreachable for %s" % label, "exit_code": 6}
    try:
        j = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
    except ValueError:
        j = {}
    return {"ok": False, "error": j.get("error") or ("%s failed (HTTP %s)" % (label, code)), "exit_code": 4 if 400 <= code < 500 else 6}


def _qs(params):
    clean = {k: str(v) for k, v in params.items() if v is not None and str(v) != ""}
    return ("?" + urllib.parse.urlencode(clean)) if clean else ""


def _split_csv(raw):
    if not raw:
        return []
    return [x.strip() for x in str(raw).split(",") if x.strip()]


# ==================== ARGUMENT PARSERS ====================

def register_workspace_command(sub):
    """Attach top-level `agentctl workspace` and all its subcommands."""
    ws = sub.add_parser("workspace", help="shared interactive 2D slice & 3D color-studio workspace")
    wsub = ws.add_subparsers(dest="ws_cmd", required=True)
    register_workspace_subcommands(wsub)
    return ws


def register_workspace_subcommands(wsub):
    """Attach all `workspace` subcommands (`open`, `see`, `point`, `palette`, `render`, `project`, `assembly`, `plate`, `pins`)."""

    # --- workspace open / see / point / palette ---
    w = wsub.add_parser("open", help="open a 3D/slice file in the shared interactive browser workspace")
    w.add_argument("file")
    w.add_argument("--mode", choices=["slice", "assembly"])
    w.add_argument("--world", choices=["assembly", "print"])
    w.add_argument("--append", action="store_true", help="append plate(s) instead of replacing")
    w.add_argument("--plate", type=int)
    w.add_argument("--port", type=int)
    w.add_argument("--no-browser", action="store_true")

    w = wsub.add_parser("see", help="capture current browser viewport (or headless fallback) PNG + state")
    w.add_argument("--out", help="output PNG path")
    w.add_argument("--timeout", type=float, default=4.0)
    w.add_argument("--port", type=int)

    w = wsub.add_parser("point", help="direct the open workspace to any world, plate, layer, move, seam, finding, part, or camera")
    w.add_argument("--world", choices=["assembly", "print"])
    w.add_argument("--plate-id", help="Print Plate ID (e.g. pl_1) to activate")
    w.add_argument("--plate-view", choices=["3d_model", "3d_sliced"], help="Print plate 3D view mode")
    w.add_argument("--mode", choices=["slice", "assembly"])
    w.add_argument("--layer", type=int)
    w.add_argument("--move", type=int, help="Extrusion move index within layer to scrub & zoom to")
    w.add_argument("--seam", action="store_true", help="Enable seams and zoom to seam on active layer")
    w.add_argument("--seam-index", type=int, default=0, help="Seam marker index on active layer")
    w.add_argument("--color-mode", choices=["feature", "filament", "speed", "flow", "temp", "fan", "height", "width", "support", "seam"])
    w.add_argument("--below", choices=["solid", "ghost", "single"], help="Lower-layer display mode")
    w.add_argument("--top-2d", choices=["true", "false"], help="Toggle smooth 2D Top overhead view")
    w.add_argument("--gcode", choices=["true", "false"], help="Open or close the G-code overlay drawer")
    w.add_argument("--show-seams", choices=["true", "false"], help="Show or hide 3D seam markers")
    w.add_argument("--point", help="Auto-zoom to CAD/bed point x,y[,z] in mm")
    w.add_argument("--radius", type=float, help="Zoom framing span in mm (default 14)")
    w.add_argument("--bbox", help="Zoom box x0,y0,x1,y1 in mm")
    w.add_argument("--part", help="Part ID or part name to select & frame in Assembly")
    w.add_argument("--finding", help="Lint finding ID (e.g. F001) to highlight & zoom to")
    w.add_argument("--explode", type=float, help="3D explode amount 0.0..1.0")
    w.add_argument("--camera-pos", help="3D camera pos x,y,z")
    w.add_argument("--camera-target", help="3D camera target x,y,z")
    w.add_argument("--view-preset", choices=["iso", "iso_front", "iso_back", "iso_left", "iso_right", "front", "back", "left", "right", "top", "bottom"], help="Snap 3D camera to a standard angle")
    w.add_argument("--panel", choices=["none", "project_details", "printer_dashboard", "history", "print_dialog", "settings", "filaments"], help="Open or close a UI panel/modal")
    w.add_argument("--printer-id", help="Printer ID when opening printer_dashboard panel")
    w.add_argument("--pin-id", help="Focus and open a specific pin popover (e.g. P1)")
    w.add_argument("--hud", choices=["true", "false"], help="Show or hide canvas HUD")
    w.add_argument("--pin", help="drop an agent pin at x,y (slice) or x,y,z (assembly)")
    w.add_argument("--note", help="short message/pin note shown to the user")
    w.add_argument("--port", type=int)

    w = wsub.add_parser("palette", help="read, apply, or export Assembly Color Studio palette")
    w.add_argument("--apply", help="JSON string or path to palette JSON mapping part_id -> {hex, finish, ...}")
    w.add_argument("--export-json", help="write current palette to JSON path")
    w.add_argument("--export-3mf", help="write recolored .3mf copy to path")
    w.add_argument("--port", type=int)

    # --- workspace render ---
    rn = wsub.add_parser("render", help="render a headless 3D PNG of Assembly or Print Plate from any angle (or 2x2 contact sheet)")
    rn.add_argument("--out", required=True, help="output PNG path")
    rn.add_argument("--world", choices=["assembly", "print"])
    rn.add_argument("--plate-id")
    rn.add_argument("--view", default="iso", choices=["iso", "iso_front", "iso_back", "iso_left", "iso_right", "front", "back", "left", "right", "top", "bottom", "contact_sheet"])
    rn.add_argument("--azim", type=float, help="custom azimuth angle in degrees")
    rn.add_argument("--elev", type=float, help="custom elevation angle in degrees")
    rn.add_argument("--cam-pos", help="explicit camera position x,y,z")
    rn.add_argument("--cam-target", help="explicit camera target x,y,z")
    rn.add_argument("--part-ids", help="optional comma-separated part IDs or names to isolate & frame")
    rn.add_argument("--explode", type=float, default=0.0, help="explode factor 0.0..1.5")
    rn.add_argument("--width", type=int, default=960)
    rn.add_argument("--height", type=int, default=720)
    rn.add_argument("--no-pins", action="store_true")
    rn.add_argument("--no-grid", action="store_true")
    rn.add_argument("--port", type=int)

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

    p = psub.add_parser("set-details", help="write Title, Description, Designer, License, ProfileDescription into .3mf")
    p.add_argument("--updates", required=True, help="JSON object (or path) of metadata fields to set")
    p.add_argument("--project-id", help="optional project ID")
    p.add_argument("--port", type=int)

    p = psub.add_parser("put-aux", help="write/attach a doc, BOM, image, or rendered 3D view into Auxiliaries/ inside .3mf")
    p.add_argument("path", help="target path under Auxiliaries/ (e.g. Auxiliaries/Assembly Guide/guide.md)")
    p.add_argument("--text", help="UTF-8 text/Markdown/HTML/CSV content")
    p.add_argument("--source", help="local file path to embed")
    p.add_argument("--render-view", help="JSON object or preset name (e.g. 'iso', 'contact_sheet') to render 3D PNG and attach directly")
    p.add_argument("--project-id", help="optional project ID")
    p.add_argument("--port", type=int)

    p = psub.add_parser("delete-aux", help="delete an Auxiliaries/ attachment from .3mf")
    p.add_argument("path", help="path under Auxiliaries/ to delete")
    p.add_argument("--project-id", help="optional project ID")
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
    p.add_argument("--project-id", help="optional project ID guard (returns 409 on mismatch)")
    p.add_argument("--port", type=int)

    p = asub.add_parser("subparts", help="decompose assembly part(s) into connected triangle shells for semantic hiding")
    p.add_argument("--part-id", help="specific part ID or name (omit for all assembly parts)")
    p.add_argument("--port", type=int)

    p = asub.add_parser("features", help="extract planar faces, circular bolt holes, and optional 1-DOF hinges")
    p.add_argument("--part-id", help="specific part ID or name (omit for all visible parts)")
    p.add_argument("--hinges-for", help="comma-separated part ID(s) to detect shared coaxial hinge axes against neighbors")
    p.add_argument("--skip-group", action="store_true", help="do not expand rigid group siblings for --hinges-for")
    p.add_argument("--world", choices=["assembly", "print"], default="assembly")
    p.add_argument("--plate-id")
    p.add_argument("--port", type=int)

    p = asub.add_parser("lay-flat", help="rotate a part so a chosen planar face sits flat on CAD -Z")
    p.add_argument("--part-id", required=True, help="part ID, name, or object_id")
    p.add_argument("--face-idx", type=int, help="face index from `features` (default 0 = largest flat face)")
    p.add_argument("--direction", help="cardinal direction (+x,-x,+y,-y,+z,-z,top,bottom,front,back,left,right) or nx,ny,nz")
    p.add_argument("--world", choices=["assembly", "print"], default="assembly")
    p.add_argument("--plate-id")
    p.add_argument("--port", type=int)

    p = asub.add_parser("mate-faces", help="mate a planar face of moving part flush against target part face (auto-keying concentric holes)")
    p.add_argument("--moving-part", required=True, help="moving part ID or name")
    p.add_argument("--target-part", required=True, help="stationary target part ID or name")
    p.add_argument("--moving-face", type=int, default=0)
    p.add_argument("--target-face", type=int, default=0)
    p.add_argument("--twist-deg", type=float, default=0.0)
    p.add_argument("--offset-mm", type=float, default=0.0)
    p.add_argument("--no-align-holes", action="store_true")
    p.add_argument("--move-with", help="optional comma-separated rigid sibling part IDs to carry along")
    p.add_argument("--plate-id")
    p.add_argument("--port", type=int)

    p = asub.add_parser("hinge-rotate", help="rotate part(s) around a detected 1-DOF coaxial hinge axis (or explicit pivot+axis)")
    p.add_argument("--part-ids", required=True, help="comma-separated moving part ID(s)")
    p.add_argument("--angle-deg", type=float, required=True, help="rotation angle in degrees")
    p.add_argument("--hinge-idx", type=int, default=0, help="detected hinge index from `features --hinges-for`")
    p.add_argument("--pivot", help="optional explicit pivot x,y,z")
    p.add_argument("--axis", help="optional explicit axis nx,ny,nz")
    p.add_argument("--plate-id")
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

    p = plsub.add_parser("select", help="activate a plate or project assembly in the workspace")
    p.add_argument("plate_id", nargs="?", help="plate ID (e.g. pl_1; optional when --project-id is given)")
    p.add_argument("--project-id", help="optional project ID to activate")
    p.add_argument("--world", choices=["print", "assembly"], help="optional target world (print or assembly)")
    p.add_argument("--plate-view", choices=["3d_model", "3d_sliced", "overlay", "2d"], help="optional target plate view")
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
    p.add_argument("--dry-run", action="store_true", default=argparse.SUPPRESS)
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

    p = plsub.add_parser("settings", help="read Bambu Studio slicer settings at project, plate, object, or part scope")
    p.add_argument("--plate-id")
    p.add_argument("--scope", choices=["project", "plate", "object", "part"])
    p.add_argument("--query", help="substring filter on setting keys (e.g. 'support', 'infill', 'seam', 'temp')")
    p.add_argument("--keys", help="comma-separated exact setting keys")
    p.add_argument("--object-id", help="optional object ID to read per-object overrides")
    p.add_argument("--part-id", help="optional sub-part ID (with --object-id)")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("settings-set", help="patch any Bambu Studio slicer setting(s) at project, plate, object, or part scope with Undo/Redo")
    p.add_argument("--settings", required=True, help="JSON object (or path) of key->value pairs (null resets key to default)")
    p.add_argument("--scope", choices=["project", "plate", "object", "part"])
    p.add_argument("--plate-id")
    p.add_argument("--object-id", help="optional object ID for per-object overrides")
    p.add_argument("--part-id", help="optional sub-part ID (with --object-id)")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("settings-schema", help="read version- & printer-reconciled slicer schema, valid enums, bounds, and process presets")
    p.add_argument("--plate-id")
    p.add_argument("--printer-id")
    p.add_argument("--scope", choices=["project", "plate", "object", "part"])
    p.add_argument("--slicer-engine", help="optional slicer engine id (e.g. bambu_studio, orca_slicer, or custom fork id)")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("slicer-engines", help="list available slicer engines (Bambu Studio, OrcaSlicer, and custom forks)")
    p.add_argument("--all", action="store_true", help="include unavailable/uninstalled engines")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("slicer-select", help="select the active slicer engine (e.g. bambu_studio, orca_slicer, or a custom fork)")
    p.add_argument("engine_id", help="slicer engine id from `slicer-engines`")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("slicer-add", help="register a custom slicer build or OrcaSlicer fork so users can select it in Settings")
    p.add_argument("--id", required=True, help="unique lowercase slug (e.g. orca-fine-layers)")
    p.add_argument("--name", required=True, help="display name shown in the Slicer Picker UI")
    p.add_argument("--app-path", help="macOS .app bundle path (e.g. /Applications/OrcaSlicer-FineLayers.app)")
    p.add_argument("--binary", help="explicit CLI binary path (inferred from --app-path if omitted)")
    p.add_argument("--profiles-dir", help="optional BBL system profiles directory")
    p.add_argument("--family", choices=["bambu", "orca"], help="slicer family (auto-inferred if omitted)")
    p.add_argument("--notes", default="", help="short description of what this fork/build adds")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("slicer-remove", help="remove a custom slicer engine from slicers.json")
    p.add_argument("engine_id", help="custom slicer engine id to remove")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("settings-state", help="read full 4-tier effective settings cascade (Preset -> Project -> Plate -> Object -> Part) and child overrides")
    p.add_argument("--plate-id")
    p.add_argument("--object-id")
    p.add_argument("--part-id")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("preset", help="switch the active project's base Bambu Studio process preset with Undo/Redo")
    p.add_argument("preset_id", help="process preset ID from `settings-schema` (e.g. '0.16mm Optimal @BBL X1C')")
    p.add_argument("--plate-id")
    p.add_argument("--discard-overrides", action="store_true", help="discard existing project diffs when switching preset")
    p.add_argument("--port", type=int)

    p = plsub.add_parser("lay-flat", help="lay a print-plate part flat onto the build plate using a chosen planar face")
    p.add_argument("--part-id", required=True)
    p.add_argument("--face-idx", type=int)
    p.add_argument("--direction")
    p.add_argument("--plate-id")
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
    p.add_argument("--title", default="")
    p.add_argument("--note", default="")
    p.add_argument("--author", default="agent")
    p.add_argument("--mode", choices=["assembly", "print", "slice"])
    p.add_argument("--plate-id")
    p.add_argument("--plate-view", choices=["3d_model", "3d_sliced"])
    p.add_argument("--layer", type=int)
    p.add_argument("--part-id")
    p.add_argument("--port", type=int)

    p = pnsub.add_parser("update", help="update an existing pin's title, note, resolved status, or coordinates")
    p.add_argument("pin_id", help="pin ID")
    p.add_argument("--title")
    p.add_argument("--note")
    p.add_argument("--resolved", choices=["true", "false"])
    p.add_argument("--x", type=float)
    p.add_argument("--y", type=float)
    p.add_argument("--z", type=float)
    p.add_argument("--port", type=int)

    p = pnsub.add_parser("comment", help="append a threaded comment onto an existing pin")
    p.add_argument("pin_id", help="pin ID")
    p.add_argument("--text", required=True, help="comment text")
    p.add_argument("--author", default="agent")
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

    p = prsub.add_parser("capabilities", help="list canonical printer models, specs, AMS types, and bed types")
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

    p = prsub.add_parser("calibration", help="read or update per-printer calibration preferences")
    p.add_argument("printer_id")
    p.add_argument("--config", help="JSON object (or path) of calibration preferences to update")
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
    p.add_argument("--calib", help="optional JSON object (or path) of per-printer calibration overrides")
    p.add_argument("--dry-run", action="store_true", default=argparse.SUPPRESS, help="validate and prepare print job without sending to printer")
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

def build_parser():
    """Build a standalone parser for `workspace ...` and `fleet ...` commands (used in-process by bambuild-mcp)."""
    p = _BridgeArgumentParser(prog="agentctl", add_help=False)
    p.add_argument("--dry-run", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    register_workspace_command(sub)
    register_fleet_command(sub)
    return p


def _dry_run_allowed_workspace(a):
    """Allow --dry-run only on read-only workspace queries and commands with real dry-run support."""
    wcmd = a.ws_cmd
    if wcmd in ("see", "render"):
        return True
    if wcmd == "palette":
        return not a.apply
    if wcmd == "project":
        pc = a.proj_cmd
        if pc in ("details", "aux", "recent", "fs-list"):
            return True
        if pc == "fs-favorites":
            return not a.add and not a.remove
        return False
    if wcmd == "assembly":
        ac = a.asm_cmd
        if ac in ("meta", "subparts", "features"):
            return True
        if ac == "groups":
            return a.set_groups is None
        if ac == "hidden-subregions":
            return a.set_items is None
        return False
    if wcmd == "plate":
        return a.pl_cmd in (
            "list", "meta", "violations", "layer-gcode",
            "settings", "settings-schema", "settings-state", "slicer-engines",
            "duplicate",
        )
    if wcmd == "pins":
        return a.pin_cmd == "list"
    return False


def _dry_run_allowed_fleet(a):
    """Allow --dry-run only on read-only fleet queries and commands with real dry-run support."""
    fcmd = a.fl_cmd
    if fcmd == "printer":
        pc = a.fpr_cmd
        if pc in ("list", "overview", "capabilities", "status", "dashboard", "camera"):
            return True
        if pc in ("auto-power", "calibration"):
            return a.config is None
        if pc == "videos":
            return not a.mode
        return False
    if fcmd == "filaments":
        return a.ffi_cmd in ("list", "profiles")
    if fcmd == "print":
        return a.ffp_cmd in ("context", "job", "history", "history-detail", "start")
    return False


def dispatch_argv(argv):
    """Parse and execute a `workspace ...` or `fleet ...` CLI argv in-process.

    Returns (exit_code, result_dict) without spawning a subprocess or calling sys.exit().
    """
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv))
    except _CliParseError as e:
        return 64, {"ok": False, "error": str(e), "exit_code": 64}
    if args.cmd == "workspace":
        res = handle_workspace(args)
    elif args.cmd == "fleet":
        res = handle_fleet(args)
    else:
        res = {"ok": False, "error": "unsupported command: %s" % args.cmd, "exit_code": 64}
    if not isinstance(res, dict):
        res = {"ok": False, "error": "unexpected non-dict bridge response", "exit_code": 6}
    code = int(res.get("exit_code", 0 if res.get("ok") else 6))
    res.setdefault("exit_code", code)
    return code, res


def handle_workspace(a):
    """Execute `agentctl workspace <open|see|point|palette|render|project|assembly|plate|pins>`."""
    try:
        return _handle_workspace_impl(a)
    except (ValueError, OSError) as e:
        return {"ok": False, "error": str(e), "exit_code": 64}


handle_workspace_extended = handle_workspace


def _handle_workspace_impl(a):
    if bool(getattr(a, "dry_run", False)) and not _dry_run_allowed_workspace(a):
        return {"ok": False, "error": "--dry-run is not supported for this mutating command", "exit_code": 64}
    port = getattr(a, "port", None)
    wcmd = a.ws_cmd

    if wcmd == "open":
        try:
            url = ws_client.ensure_running(port=port)
        except RuntimeError as e:
            return {"ok": False, "error": str(e), "exit_code": 6}
        open_body = {
            "file": os.path.abspath(os.path.expanduser(a.file)),
            "mode": a.mode,
            "plate": a.plate,
        }
        if a.world:
            open_body["world"] = a.world
        if a.append:
            open_body["append_plate"] = True
        res = _call_json("POST", "/api/open", open_body, port=port, timeout=60)
        if not res.get("ok"):
            return res
        res["url"] = url
        if not a.no_browser and (res.get("state") or {}).get("clients", 0) == 0:
            ws_client.open_browser(url)
        return res

    if wcmd == "see":
        body = {"timeout_s": a.timeout}
        if a.out:
            body["out_path"] = os.path.abspath(os.path.expanduser(a.out))
        return _call_json("POST", "/api/see", body, port=port, timeout=a.timeout + 10)

    if wcmd == "point":
        body = {}
        use_focus = False
        if a.world:
            body["world"] = a.world
        if a.plate_id:
            body["plate_id"] = a.plate_id
        if a.plate_view:
            body["plate_view"] = a.plate_view
        if a.mode:
            body["mode"] = a.mode
        if a.layer is not None:
            body["layer"] = a.layer
        if a.move is not None:
            body["seg"] = a.move
            use_focus = True
        if a.seam:
            body["seam"] = True
            body["seam_index"] = a.seam_index
            use_focus = True
        if a.color_mode:
            body["color_mode"] = a.color_mode
        if a.below:
            body["below_mode"] = a.below
        if a.top_2d:
            body["top_2d"] = (a.top_2d == "true")
        if a.gcode:
            body["gcode_open"] = (a.gcode == "true")
        if a.show_seams:
            body["show_seams"] = (a.show_seams == "true")
        if a.radius is not None:
            body["radius"] = a.radius
        if a.point:
            try:
                vals = [float(x) for x in a.point.split(",")]
                if len(vals) not in (2, 3):
                    raise ValueError
                body["point"] = vals
                use_focus = True
            except ValueError:
                return {"ok": False, "error": "point must be x,y or x,y,z", "exit_code": 64}
        if a.bbox:
            try:
                vals = [float(x) for x in a.bbox.split(",")]
                if len(vals) != 4:
                    raise ValueError
                body["bbox"] = vals
                body["viewport_2d"] = {"bbox": vals}
                use_focus = True
            except ValueError:
                return {"ok": False, "error": "bbox must be x0,y0,x1,y1", "exit_code": 64}
        if a.part is not None:
            if a.part:
                body["part_name"] = a.part
                body["part_id"] = a.part if a.part.startswith("p") and "_" in a.part else None
                use_focus = True
            else:
                body.setdefault("selection", {})["part_id"] = None
        if a.finding:
            body["finding_id"] = a.finding.upper()
            use_focus = True
        if a.explode is not None:
            body["explode"] = max(0.0, min(1.0, a.explode))
        if a.camera_pos or a.camera_target:
            cam = {}
            if a.camera_pos:
                try:
                    vals = [float(x) for x in a.camera_pos.split(",")]
                    if len(vals) != 3:
                        raise ValueError
                    cam["pos"] = vals
                except ValueError:
                    return {"ok": False, "error": "camera-pos must be x,y,z: %r" % a.camera_pos, "exit_code": 64}
            if a.camera_target:
                try:
                    vals = [float(x) for x in a.camera_target.split(",")]
                    if len(vals) != 3:
                        raise ValueError
                    cam["target"] = vals
                except ValueError:
                    return {"ok": False, "error": "camera-target must be x,y,z: %r" % a.camera_target, "exit_code": 64}
            body["camera_3d"] = cam
            use_focus = True
        if a.view_preset:
            body["view_preset"] = a.view_preset
            use_focus = True
        if a.panel:
            body["panel"] = a.panel
            use_focus = True
        if a.printer_id:
            body["printer_id"] = a.printer_id
            use_focus = True
        if a.pin_id:
            body["pin_id"] = a.pin_id
            use_focus = True
        if a.hud:
            body["hud_visible"] = (a.hud == "true")
            use_focus = True
        pin_coords = None
        if a.pin:
            try:
                pin_coords = [float(x) for x in a.pin.split(",")]
                if len(pin_coords) not in (2, 3):
                    raise ValueError
            except ValueError:
                return {"ok": False, "error": "pin must be x,y or x,y,z: %r" % a.pin, "exit_code": 64}
        if a.note is not None:
            body["note"] = a.note
        endpoint = "/api/focus" if use_focus else "/api/state"
        if not use_focus:
            body["source"] = "agent"
        res = _call_json("POST", endpoint, body, port=port)
        if not res.get("ok"):
            return res
        if pin_coords is not None:
            pin_body = {"author": "agent", "note": a.note or "", "x": pin_coords[0], "y": pin_coords[1]}
            if len(pin_coords) >= 3:
                pin_body["z"] = pin_coords[2]
            if a.layer is not None:
                pin_body["layer"] = a.layer
            if a.part:
                pin_body["part_id"] = a.part
            pin_res = _call_json("POST", "/api/pins", pin_body, port=port)
            if isinstance(pin_res, dict) and pin_res.get("ok"):
                res["pin"] = pin_res.get("pin")
        return res

    if wcmd == "palette":
        pal_data = None
        if a.apply:
            pal_data = _parse_json_arg(a.apply, "apply")
            if not isinstance(pal_data, dict):
                return {"ok": False, "error": "invalid --apply palette JSON: palette JSON must be an object", "exit_code": 64}
            if "palette" in pal_data and isinstance(pal_data["palette"], dict):
                pal_data = pal_data["palette"]
        if pal_data is not None:
            res = _call_json("POST", "/api/state", {"palette": pal_data, "source": "agent"}, port=port)
            if not res.get("ok"):
                return res
        if a.export_json or a.export_3mf:
            ebody = {}
            if a.export_json:
                ebody["out_json"] = os.path.abspath(os.path.expanduser(a.export_json))
            if a.export_3mf:
                ebody["out_3mf"] = os.path.abspath(os.path.expanduser(a.export_3mf))
            return _call_json("POST", "/api/export/palette", ebody, port=port, timeout=30)
        st = _call_json("GET", "/api/state", port=port)
        if not st.get("ok"):
            return st
        return {
            "ok": True,
            "file": st.get("file"),
            "palette": st.get("palette", {}),
            "selection": st.get("selection"),
            "exit_code": 0,
        }

    if wcmd == "render":
        err = _ensure_ws(port=port)
        if err:
            return err
        q = _qs({
            "world": a.world,
            "plate_id": a.plate_id,
            "view": a.view,
            "azim": a.azim,
            "elev": a.elev,
            "cam_pos": a.cam_pos,
            "cam_target": a.cam_target,
            "part_ids": a.part_ids,
            "explode": a.explode,
            "width": a.width,
            "height": a.height,
            "pins": "0" if a.no_pins else "1",
            "grid": "0" if a.no_grid else "1",
        })
        code, raw, hdrs = ws_client.req_bytes("GET", "/api/render/3d" + q, port=port, timeout=60)
        if code != 200 or not raw:
            return _bytes_error(code, raw, hdrs, "GET /api/render/3d", 60)
        dest = os.path.abspath(os.path.expanduser(a.out))
        os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
        with open(dest, "wb") as fh:
            fh.write(raw)
        return {
            "ok": True,
            "image": dest,
            "view": a.view,
            "world": a.world,
            "bytes": len(raw),
            "exit_code": 0,
        }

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
                return _bytes_error(code, raw, hdrs, "GET /api/project/aux", 30)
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
        if pc == "set-details":
            upd = _parse_json_arg(a.updates, "updates")
            if not isinstance(upd, dict) or not upd:
                return {"ok": False, "error": "--updates must be a non-empty JSON object", "exit_code": 64}
            return _call_json("POST", "/api/project/details", {"project_id": a.project_id, "updates": upd}, port=port)
        if pc == "put-aux":
            body = {"path": a.path, "project_id": a.project_id}
            if a.render_view:
                rv_s = a.render_view.strip()
                body["render_view"] = _parse_json_arg(rv_s, "render_view") if rv_s.startswith("{") else {"view": rv_s}
            elif a.source:
                body["source_path"] = os.path.abspath(os.path.expanduser(a.source))
            elif a.text is not None:
                body["text"] = a.text
            else:
                return {"ok": False, "error": "provide --text, --source, or --render-view", "exit_code": 64}
            return _call_json("POST", "/api/project/aux", body, port=port, timeout=60)
        if pc == "delete-aux":
            return _call_json("DELETE", "/api/project/aux", {"path": a.path, "project_id": a.project_id}, port=port)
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
            return _call_json(
                "GET",
                "/api/assembly/meta" + _qs({"project_id": getattr(a, "project_id", None)}),
                port=port, timeout=60,
            )
        if ac == "subparts":
            return _call_json("GET", "/api/assembly/subparts" + _qs({"part_id": a.part_id}), port=port, timeout=60)
        if ac == "features":
            q = _qs({
                "part_id": a.part_id,
                "hinges_for": a.hinges_for,
                "world": a.world,
                "plate_id": a.plate_id,
                "skip_group": "1" if getattr(a, "skip_group", False) else None,
            })
            return _call_json("GET", "/api/assembly/features" + q, port=port, timeout=60)
        if ac == "lay-flat":
            body = {"op": "lay_flat", "part_id": a.part_id, "world": a.world, "plate_id": a.plate_id}
            if a.face_idx is not None:
                body["face_idx"] = a.face_idx
            if a.direction:
                d_s = a.direction.strip()
                body["direction"] = [float(x) for x in d_s.split(",")] if "," in d_s else d_s
            return _call_json("POST", "/api/assembly/mate", body, port=port, timeout=60)
        if ac == "mate-faces":
            body = {
                "op": "mate_faces",
                "moving_part_id": a.moving_part,
                "target_part_id": a.target_part,
                "moving_face_idx": a.moving_face,
                "target_face_idx": a.target_face,
                "twist_deg": a.twist_deg,
                "offset_mm": a.offset_mm,
                "align_holes": not a.no_align_holes,
                "plate_id": a.plate_id,
            }
            if a.move_with:
                body["move_with_part_ids"] = _split_csv(a.move_with)
            return _call_json("POST", "/api/assembly/mate", body, port=port, timeout=60)
        if ac == "hinge-rotate":
            body = {
                "op": "hinge_rotate",
                "part_ids": _split_csv(a.part_ids),
                "angle_deg": a.angle_deg,
                "hinge_idx": a.hinge_idx,
                "plate_id": a.plate_id,
            }
            if a.pivot:
                body["pivot"] = [float(x) for x in a.pivot.split(",")]
            if a.axis:
                body["axis"] = [float(x) for x in a.axis.split(",")]
            return _call_json("POST", "/api/assembly/mate", body, port=port, timeout=60)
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
            body = {}
            if getattr(a, "plate_id", None):
                body["plate_id"] = a.plate_id
            if getattr(a, "project_id", None):
                body["project_id"] = a.project_id
            if getattr(a, "world", None):
                body["world"] = a.world
            if getattr(a, "plate_view", None):
                body["plate_view"] = a.plate_view
            return _call_json("POST", "/api/plates/select", body, port=port, timeout=60)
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
                    "dry_run": bool(getattr(a, "dry_run", False)),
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
        if pc == "settings":
            q = _qs({
                "plate_id": a.plate_id, "scope": a.scope, "query": a.query,
                "keys": a.keys, "object_id": a.object_id, "part_id": a.part_id,
            })
            return _call_json("GET", "/api/plates/settings" + q, port=port)
        if pc == "settings-set":
            s_obj = _parse_json_arg(a.settings, "settings")
            if not isinstance(s_obj, dict) or not s_obj:
                return {"ok": False, "error": "--settings must be a non-empty JSON object", "exit_code": 64}
            return _call_json(
                "POST", "/api/plates/settings",
                {
                    "plate_id": a.plate_id, "scope": a.scope,
                    "object_id": a.object_id, "part_id": a.part_id,
                    "settings": s_obj,
                },
                port=port,
            )
        if pc == "settings-schema":
            q = _qs({"plate_id": a.plate_id, "printer_id": a.printer_id, "scope": a.scope, "slicer_engine": a.slicer_engine})
            return _call_json("GET", "/api/slicer/schema" + q, port=port)
        if pc == "slicer-engines":
            q = _qs({"all": "1" if a.all else None})
            return _call_json("GET", "/api/slicer/engines" + q, port=port)
        if pc == "slicer-select":
            return _call_json("POST", "/api/slicer/engine", {"engine_id": a.engine_id}, port=port)
        if pc == "slicer-add":
            body = {
                "id": a.id,
                "name": a.name,
                "app_path": a.app_path,
                "binary": a.binary,
                "profiles_dir": a.profiles_dir,
                "family": a.family,
                "notes": a.notes,
            }
            return _call_json("POST", "/api/slicer/engines", body, port=port)
        if pc == "slicer-remove":
            return _call_json("DELETE", "/api/slicer/engines/" + urllib.parse.quote(str(a.engine_id), safe=""), port=port)
        if pc == "settings-state":
            q = _qs({"plate_id": a.plate_id, "object_id": a.object_id, "part_id": a.part_id})
            return _call_json("GET", "/api/slicer/state" + q, port=port)
        if pc == "preset":
            return _call_json(
                "POST", "/api/slicer/preset",
                {"plate_id": a.plate_id, "preset_id": a.preset_id, "keep_overrides": not a.discard_overrides},
                port=port,
            )
        if pc == "lay-flat":
            body = {"op": "lay_flat", "part_id": a.part_id, "world": "print", "plate_id": a.plate_id}
            if a.face_idx is not None:
                body["face_idx"] = a.face_idx
            if a.direction:
                d_s = a.direction.strip()
                body["direction"] = [float(x) for x in d_s.split(",")] if "," in d_s else d_s
            return _call_json("POST", "/api/assembly/mate", body, port=port, timeout=60)

    if wcmd == "pins":
        pc = a.pin_cmd
        if pc == "list":
            res = _call_json("GET", "/api/state", port=port)
            if not res.get("ok"):
                return res
            return {"ok": True, "pins": res.get("pins") or [], "exit_code": 0}
        if pc == "add":
            body = {"x": a.x, "y": a.y, "title": a.title, "note": a.note, "author": a.author}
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
            if a.title is not None:
                body["title"] = a.title
            if a.note is not None:
                body["note"] = a.note
            if a.resolved is not None:
                body["resolved"] = (a.resolved == "true")
            if a.x is not None:
                body["x"] = a.x
            if a.y is not None:
                body["y"] = a.y
            if a.z is not None:
                body["z"] = a.z
            return _call_json("POST", "/api/pins/" + urllib.parse.quote(a.pin_id, safe=""), body, port=port)
        if pc == "comment":
            return _call_json(
                "POST",
                "/api/pins/%s/comments" % urllib.parse.quote(a.pin_id, safe=""),
                {"text": a.text, "author": a.author},
                port=port,
            )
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
    if bool(getattr(a, "dry_run", False)) and not _dry_run_allowed_fleet(a):
        return {"ok": False, "error": "--dry-run is not supported for this mutating command", "exit_code": 64}
    port = getattr(a, "port", None)
    fcmd = a.fl_cmd

    if fcmd == "printer":
        pc = a.fpr_cmd
        if pc == "list":
            return _call_json("GET", "/api/printers", port=port, auto_start=bool(a.start))
        if pc == "overview":
            return _call_json("GET", "/api/printers/overview", port=port, auto_start=bool(a.start))
        if pc == "capabilities":
            return _call_json("GET", "/api/printers/capabilities", port=port, auto_start=bool(a.start))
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
                return _bytes_error(code, raw, hdrs, "GET /api/printers/%s/camera/snapshot" % pid_enc, 30)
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
        if pc == "calibration":
            if a.config is None:
                return _call_json("GET", "/api/printers/%s/calibration" % pid_enc, port=port)
            cfg = _parse_json_arg(a.config, "config")
            if not isinstance(cfg, dict):
                return {"ok": False, "error": "--config must be a JSON object", "exit_code": 64}
            return _call_json("POST", "/api/printers/%s/calibration" % pid_enc, cfg, port=port)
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
            calib_opt = {}
            if a.no_level:
                calib_opt["bed_leveling"] = False
            raw_calib = getattr(a, "calib", None)
            if raw_calib:
                parsed_cal = _parse_json_arg(raw_calib, "calib")
                if not isinstance(parsed_cal, dict):
                    return {"ok": False, "error": "--calib must be a JSON object", "exit_code": 64}
                if a.no_level and ("bed_leveling" in parsed_cal or "bed_leveling_mode" in parsed_cal):
                    return {"ok": False, "error": "Cannot combine --no-level with bed_leveling in --calib", "exit_code": 64}
                calib_opt.update(parsed_cal)
            options = (
                {"calib": calib_opt, "video": {"timelapse": bool(a.timelapse)}}
                if calib_opt
                else {"video": {"timelapse": bool(a.timelapse)}}
            )
            body = {
                "plate_id": a.plate_id,
                "printer_id": a.printer_id,
                "dry_run": bool(getattr(a, "dry_run", False)),
                "options": options,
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
