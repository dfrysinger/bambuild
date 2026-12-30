#!/usr/bin/env python3
"""Localhost HTTP + SSE shared workspace bridge for BamBuild.

Connects a browser UI (Slice Explorer + Assembly Color Studio) with CLI/MCP agents via one
canonical JSON state and on-demand canvas snapshot capture:
  - Agent -> Human: POST /api/open, /api/state, /api/pins broadcast SSE events so the browser
    jumps straight to a layer, zoom bbox, 3D camera angle, finding, pin, or proposed color palette.
  - Human -> Agent: POST /api/see requests a live PNG capture from the connected browser canvas
    over SSE (<100 ms) and returns both the exact image and the current viewport/selection/pins/palette.
    When no browser is open in slice mode, falls back cleanly to headless gcode_inspect/view.py.
"""
import argparse
import gzip
import hashlib
import io
import json
import math
import os
import queue
import re
import shutil
import signal
import struct
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
import zipfile
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.realpath(__file__))
REPO = os.path.dirname(HERE)
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from gcode_inspect import lint as gc_lint, parser as gc_parser, view as gc_view
from workspace import (
    assembly,
    assembly_service,
    auto_power,
    filaments,
    http_routes,
    layout,
    plate_ops,
    plate_thumbs,
    print_pipeline,
    printers,
    project_meta,
    session_store,
    slicer_catalog,
    slice_stream,
    slice_summary,
    threemf,
    video_recorder,
)
from bambu_core import slicer_engines
from gui import slicer as gui_slicer

WEB_DIR = os.path.join(HERE, "web")
DEFAULT_PORT = int(os.environ.get("BAM_WORKSPACE_PORT") or 8012)
DEFAULT_SESSION_PATH = os.path.expanduser(
    os.environ.get("BAM_WORKSPACE_SESSION") or "~/.bambuild/workspace_session.json"
)

# Backwards-compatible aliases to extracted modules
FEAT_LIST = slice_stream.FEAT_LIST
FEAT_INDEX = slice_stream.FEAT_INDEX
FEAT_HEX = slice_stream.FEAT_HEX
_INTERIOR_FEATS = slice_stream._INTERIOR_FEATS
_OUTER_FEATS = slice_stream._OUTER_FEATS
_SURFACE_FEATS = slice_stream._SURFACE_FEATS
_detect_capabilities = threemf.detect_capabilities
_has_open_shell_config = slice_stream._has_open_shell_config
_simplify_layer_segs = slice_stream._simplify_layer_segs
_read_gcode_bed_type = threemf.read_gcode_bed_type
_PayloadTooLargeError = http_routes._PayloadTooLargeError
HostPathDeniedError = http_routes.HostPathDeniedError
validate_host_path = http_routes.validate_host_path


class WorkspaceHub:
    """Thread-safe shared state, loaded slice/assembly cache, SSE broadcaster, and capture coordinator."""

    def __init__(self, persist_path=None):
        self.lock = threading.RLock()
        self.server_boot_id = uuid.uuid4().hex[:12]
        self.state_rev = 0
        self._persist_path = persist_path
        self._save_timer = None
        self._restoring = False
        self.state = {
            "version": 1,
            "slice_version": 0,
            "world": "assembly",            # "assembly" (Assembled World) | "print" (Print Plates World)
            "plate_view": "3d_model",       # "3d_model" | "3d_sliced" | "overlay" | "2d"
            "mode": "assembly",             # backward-compatible: "slice" iff world=="print" and plate_view=="2d"
            "file": None,
            "assembly_file": None,
            "print_file": None,
            "has_assembly_world": False,
            "has_print_world": False,
            "has_slice": False,
            "has_assembly": False,
            "plate": 1,
            "plates": [],
            "active_plate_id": None,
            "active_project_id": None,
            "nav": {"world": "print", "project_id": None, "plate_id": None, "plate_view": "3d_model"},
            "layer": 1,
            "seg_in_layer": None,
            "color_mode": "feature",
            "show_ghost": True,
            "show_seams": True,
            "show_travels": False,
            "below_mode": "solid",
            "top_2d": False,
            "gcode_open": False,
            "viewport_2d": {"bbox": None},
            "camera_3d": {"pos": None, "target": None, "fov": 38},
            "camera_assembly": {"pos": None, "target": None, "fov": 38},
            "camera_print": {"pos": None, "target": None, "fov": 38},
            "view_3d": "model",
            "explode": 0.0,
            "hidden_parts": [],
            "selection": {"part_id": None, "finding_id": None, "point_mm": None},
            "focus": None,
            "pins": [],
            "palette": {},
            "note": "",
            "recovery_warning": None,
            "slicer_engine": slicer_engines.DEFAULT_ENGINE_ID,
        }
        self.parsed_slice = None
        self.lint_report = None
        self.layer_cache = {}
        self._slice_3d_cache = None
        self._slice_3d_gz_src = None
        self._slice_3d_gz_cache = None
        self._slice_3d_gz_lock = threading.Lock()
        self._mesh_gz_cache = {}        # id(bytes) -> gzipped bytes (LRU capped at 12 entries)
        self._region_grid = None
        self._region_grid_slice_id = None
        self._region_grid_lock = threading.Lock()
        self._slice_3d_build_lock = threading.Lock()
        self._mesh_reload_lock = threading.Lock()
        self._project_assembly_cache = None  # (cache_key, assembly.load(use_assemble=True)) for active project
        self._assembly_load_lock = threading.Lock()
        self._assembly_load_locks = {}
        self.project_assembly_views = {}     # project_id -> {camera_assembly, explode, hidden_parts, palette}
        self._project_last_plate_id = {}     # unpersisted project_id -> last active plate_id (validated against live plates)
        self._thumb_render_sem = threading.Semaphore(2)
        self._plate_thumb_inflight = {}      # disk_key -> threading.Event (singleflight dedupe)
        self._assembly_thumb_cache = {}      # cache_key -> png_bytes (LRU capped at 24)
        self._part_thumb_cache = {}          # cache_key -> png_bytes (LRU capped at 256)
        self.print_loaded_mesh = None       # Active Print Plate mesh payload
        self.plates = []                    # Ordered list of Print Plate records
        self._select_seq = 0
        self.clients = set()                # set of queue.Queue
        self.pending_captures = {}      # capture_id -> {"event": Event, "png": bytes|None}
        self.last_png = None
        self.last_png_at = 0.0
        self._pin_seq = 0
        self._focus_seq = 0
        self._catalog_cache = None
        self.plate_sessions = {}        # source_file -> PlateWorkingSession
        self.plate_source_map = {}      # working_file -> source_file
        self.project_names = {}         # project_id -> display name
        self.project_printers = {}      # project_id -> remembered printer_id
        self.recent_projects = []       # [{path, name, dir, last_opened, plate_count}] (max 20)
        self.favorite_folders = []      # [{path, label}] (max 10)
        self.last_browse_dir = None
        self.stashed_project_pins = {}  # project_id -> [pin dicts] hidden while project closed
        self.cross_file_undo = []       # list of undo descriptors for cross-.3mf merges/moves
        self.pin_undo_snapshots = {}    # (working_path, revision) -> deep-copied pins list before mutation
        self.slice_summaries = {}       # (file, plate_num) -> latest summarize_slice dict
        self._manual_ams_picks = {}     # (plate_id) -> {model_idx: slot}
        self.printer_mgr = printers.PrinterManager()
        self.video_mgr = video_recorder.VideoRecorderManager(self.printer_mgr)
        self.auto_power = auto_power.AutoPowerManager(self.printer_mgr, video_mgr=self.video_mgr)
        self._active_3d_cache = {}      # (sig, plate_num) -> {"mesh": ..., "mesh_meta": ..., "slice3d": ...}
        self._active_3d_lock = threading.Lock()
        self._save_io_lock = threading.Lock()
        self._save_seq = 0
        self._last_saved_seq = 0
        self.orchestrator = print_pipeline.PrintOrchestrator(
            self.printer_mgr,
            slice_runner=self._execute_slice_request,
            persist_cb=lambda _snap: self.save_session(strict=True),
            emit_cb=self.broadcast,
        )

    def _bump_state_rev_locked(self):
        self.state_rev += 1
        self.state["version"] = int(self.state.get("version") or 0) + 1
        return self.state_rev

    def set_persist_path(self, persist_path):
        with self.lock:
            self._persist_path = persist_path

    def _schedule_save_session(self, immediate=False):
        return session_store.schedule_save_session(self, immediate=immediate)

    def save_session(self, strict=False):
        return session_store.save_session(self, strict=strict)

    def restore_session(self):
        return session_store.restore_session(self)

    def get_selected_printer_ams_spools(self, printer_id=None):
        """Return Live AMS spools for the active/requested printer (virtual or hardware, with overrides)."""
        pid = str(printer_id or "").strip() or getattr(self.orchestrator, "selected_printer_id", None)
        trays = []
        if pid and hasattr(self, "printer_mgr"):
            try:
                st = self.printer_mgr.get_status(pid, refresh=False)
                if isinstance(st, dict) and isinstance(st.get("trays"), list):
                    trays = st["trays"]
            except Exception:
                trays = []
        if trays:
            out = []
            for tr in trays:
                if not isinstance(tr, dict):
                    continue
                slot = str(tr.get("slot") or "").strip().upper()
                hx = str(tr.get("color_hex") or tr.get("hex") or "").strip()
                mat = str(tr.get("material") or "PLA").strip()
                if not slot or (not hx and not mat):
                    continue
                sub = str(tr.get("sub_brand") or tr.get("filament") or tr.get("name") or mat).strip()
                fin = str(tr.get("finish") or filaments.infer_finish(sub, mat, "")).strip()
                out.append({
                    "id": "ams-%s" % slot,
                    "slot": slot,
                    "ams_slot": slot,
                    "unit_id": tr.get("unit_id", 0),
                    "tray_id": tr.get("tray_id", 0),
                    "brand": str(tr.get("vendor") or ("AMS %s" % slot)),
                    "material": mat or "PLA",
                    "filament": sub or mat or "PLA",
                    "name": str(tr.get("name") or sub or ("Slot %s" % slot)),
                    "profile_id": str(tr.get("profile_id") or ""),
                    "profile_name": str(tr.get("profile_name") or ""),
                    "display_profile": str(tr.get("display_profile") or ""),
                    "detected_profile": str(tr.get("detected_profile") or ""),
                    "is_rfid": bool(tr.get("is_rfid")),
                    "color": str(tr.get("color") or sub or ("Slot %s" % slot)),
                    "color_hex": filaments.normalize_hex(hx or "#888888"),
                    "finish": fin or "satin",
                    "remain_pct": tr.get("remain_pct", tr.get("remain")),
                    "remain_g": tr.get("remain_g"),
                })
            if out:
                return out
        return filaments.load_ams_spools()

    def get_catalog(self, refresh=False):
        if self._catalog_cache is None or refresh:
            self._catalog_cache = filaments.load_catalog()
        return self._catalog_cache

    def subscribe(self):
        q = queue.Queue(maxsize=64)
        with self.lock:
            self.clients.add(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            self.clients.discard(q)

    def broadcast(self, event_name, payload):
        msg = "event: %s\ndata: %s\n\n" % (event_name, json.dumps(payload, separators=(",", ":"), default=str))
        with self.lock:
            dead = []
            for q in self.clients:
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self.clients.discard(q)

    @staticmethod
    def _is_stable_plate_id(pid):
        """Return True for content/path-hashed stable plate IDs (pl_<hex>), False for legacy sequential pl_<digits>."""
        s = str(pid or "")
        if not s.startswith("pl_") or len(s) < 11:
            return False
        body = s[3:].split("_", 1)[0]
        return len(body) >= 10 and all(c in "0123456789abcdef" for c in body.lower())

    @staticmethod
    def _make_plate_id(file_path, plate_num, existing_ids=None):
        """Deterministic, collision-free plate ID derived from (abspath, plate_num) — never shifts or reuses across restarts."""
        ap = os.path.abspath(os.path.expanduser(file_path or ""))
        pn = int(plate_num or 1)
        base = "pl_" + hashlib.sha256(f"{ap}|{pn}".encode("utf-8")).hexdigest()[:10]
        if not existing_ids or base not in existing_ids:
            return base
        suffix = 2
        while f"{base}_{suffix}" in existing_ids:
            suffix += 1
        return f"{base}_{suffix}"

    @staticmethod
    def _file_sig(path):
        if not path:
            return ""
        try:
            sr = os.stat(path)
            return f"{os.path.basename(path)}:{sr.st_size}:{sr.st_mtime_ns}"
        except OSError:
            return ""

    def _session_for_file_locked(self, fpath):
        if not fpath:
            return None
        src_key = self.plate_source_map.get(fpath, fpath)
        return self.plate_sessions.get(src_key)

    def snapshot_state(self):
        with self.lock:
            st = json.loads(json.dumps(self.state))
            st["server_boot_id"] = self.server_boot_id
            st["state_rev"] = self.state_rev
            st["clients"] = len(self.clients)
            act_pl = next((x for x in self.plates if x["id"] == st.get("active_plate_id")), None)
            act_pid = act_pl["id"] if act_pl else (st.get("active_plate_id") or "")
            pn = int(st.get("plate") or (act_pl.get("plate_num") if act_pl else 1) or 1)
            f_cur = (act_pl.get("file") if act_pl else None) or st.get("print_file")
            src_key = self.plate_source_map.get(f_cur, f_cur) if f_cur else None
            sess = self.plate_sessions.get(src_key) if src_key else None
            # Anchor geometry_sig on a frozen base file signature (captured at open time, never re-statted
            # after working.3mf write-behind flushes!) + sess.geometry_rev so pose/visibility/bed-type
            # edits, background flushes on reopened working.3mf files, and XML undo/redo keep
            # geometry_sig identical (zero 38 MB mesh re-downloads!) while layout_rev updates print_sig.
            if act_pl is not None and not act_pl.get("_base_file_sig"):
                act_pl["_base_file_sig"] = self._file_sig(src_key) or self._file_sig(f_cur)
            base_sig = (act_pl.get("_base_file_sig") if act_pl else None) or self._file_sig(src_key) or self._file_sig(f_cur)
            geo_rev = int(sess.geometry_rev) if sess else 1
            layout_rev = int(sess.layout_rev) if sess else 0
            sess_uid = str(getattr(sess, "session_uid", "") or "") if sess else ""
            sess_tag = f":s{sess_uid}" if sess_uid else ""
            if st.get("assembly_is_project") and base_sig:
                asm_geo_suffix = f":g{geo_rev}" if geo_rev > 1 else ""
                st["assembly_geo_sig"] = f"{base_sig}:asm{asm_geo_suffix}"
                st["assembly_sig"] = f"{st['assembly_geo_sig']}{sess_tag}:l{layout_rev}"
            else:
                fsig = self._file_sig(st.get("assembly_file"))
                st["assembly_geo_sig"] = fsig
                st["assembly_sig"] = fsig
            st["hidden_subregions"] = sess.get_hidden_subregions() if sess else []
            st["assembly_groups"] = sess.get_assembly_groups() if sess else []
            if base_sig:
                geo_suffix = f":g{geo_rev}" if geo_rev > 1 else ""
                geo_sig = f"{act_pid}:p{pn}:{base_sig}{geo_suffix}"
                st["geometry_sig"] = geo_sig
                st["print_sig"] = f"{geo_sig}{sess_tag}:l{layout_rev}"
            else:
                st["geometry_sig"] = ""
                st["print_sig"] = ""
            st["layout_rev"] = layout_rev
            # Stable content-addressed slice cache key derived strictly from act_pl (never global parsed_slice)
            if act_pl and st.get("has_slice"):
                gpath = act_pl.get("_cached_gcode_path") or (act_pl.get("_parsed_slice") or {}).get("file") or act_pl.get("file")
                gsig = self._file_sig(gpath)
                st["slice_cache_key"] = f"{act_pl['id']}:p{act_pl.get('plate_num') or 1}:{gsig}" if gsig else ""
            else:
                st["slice_cache_key"] = ""
            st["can_undo"] = bool(sess and sess.undo_stack)
            st["can_redo"] = bool(sess and sess.redo_stack)
            if act_pl is not None:
                st["bed_type"] = self._bed_type_for_plate_locked(act_pl)
                pr_for_pt = self.printer_mgr.get(self.orchestrator.selected_printer_id) if hasattr(self, "printer_mgr") and hasattr(self, "orchestrator") else None
                bed_for_pt = tuple((pr_for_pt or {}).get("bed_mm") or layout.DEFAULT_BED_MM)
                pt_snap = self._prime_tower_for_plate_locked(act_pl, act_pl.get("_loaded_mesh") or self.print_loaded_mesh, bed_mm=bed_for_pt)
                if pt_snap is not None:
                    st["prime_tower"] = pt_snap
            st["plates"] = self._public_plates()
            # Surface any failed background save across ALL sessions (never silently hide an error on another plate!)
            err_status = None
            for s_item in self.plate_sessions.values():
                ss = s_item.get_save_status()
                if ss.get("state") == "error":
                    err_status = dict(ss)
                    match_pl = next((x for x in self.plates if x.get("file") == s_item.working_path), None)
                    if match_pl:
                        err_status["plate_id"] = match_pl["id"]
                    break
            if err_status is not None:
                st["save_status"] = err_status
            elif sess is not None:
                st["save_status"] = sess.get_save_status()
            else:
                st["save_status"] = {"state": "saved", "error": None, "dirty": False, "retry_count": 0}
        st["slice_queue"] = self.orchestrator.get_slice_queue_state()
        pr_id = self.orchestrator.selected_printer_id
        st["selected_printer_id"] = pr_id
        pr_sel = self.printer_mgr.get(pr_id) if hasattr(self, "printer_mgr") else None
        st["bed_mm"] = [float(x) for x in ((pr_sel or {}).get("bed_mm") or layout.DEFAULT_BED_MM)]
        st["max_z_mm"] = float(
            (pr_sel or {}).get("max_z_mm")
            or printers.printer_capabilities_for_model((pr_sel or {}).get("model")).get("max_z_mm")
            or 250.0
        )
        st["exclude_mm"] = list(layout.resolve_exclude_mm((pr_sel or {}).get("exclude_mm")))
        st["selected_printer_model"] = (pr_sel or {}).get("model") or ""
        st["plate_family"] = printers.plate_family_for_model((pr_sel or {}).get("model"))
        st["selected_printer_name"] = (pr_sel or {}).get("name") or ""
        return st

    def get_pre_gzip(self, buf):
        """Return (and LRU-cache up to 12 entries) pre-gzipped bytes for large immutable mesh buffers."""
        if not buf or len(buf) <= 16384:
            return None
        bid = id(buf)
        hit = self._mesh_gz_cache.get(bid)
        if hit is not None and hit[0] is buf:
            return hit[1]
        gz = gzip.compress(buf, compresslevel=4)
        if len(self._mesh_gz_cache) >= 12:
            try:
                self._mesh_gz_cache.pop(next(iter(self._mesh_gz_cache)))
            except StopIteration:
                pass
        self._mesh_gz_cache[bid] = (buf, gz)
        return gz

    def get_slice_3d_pre_gzip(self, buf):
        """Return (and cache) pre-gzipped bytes for the currently active slice 3D buffer."""
        if not buf:
            return None
        with self._slice_3d_gz_lock:
            if self._slice_3d_gz_src is buf and self._slice_3d_gz_cache is not None:
                return self._slice_3d_gz_cache
        gz_buf = gzip.compress(buf, compresslevel=4)
        with self._slice_3d_gz_lock:
            self._slice_3d_gz_src = buf
            self._slice_3d_gz_cache = gz_buf
        return gz_buf

    def set_manual_ams_pick(self, plate_id, model_idx=None, slot=None, printer_id=None, slot_key=None, filament_id=None):
        """Record a manual AMS slot override for a plate's model filament and return updated print context."""
        fid, skey, midx = filaments.filament_identity({
            "slot_key": slot_key,
            "filament_id": filament_id,
            "model_idx": model_idx if model_idx is not None else 0,
        })
        with self.lock:
            pl_id = plate_id or self.state.get("active_plate_id") or ""
            picks = self._manual_ams_picks.setdefault(pl_id, {})
            picks.pop(str(midx), None)
            picks.pop(midx, None)
            picks[skey] = str(slot).upper()
        return self.get_print_context(plate_id=pl_id, printer_id=printer_id)

    _PLATE_VIEW_KEYS = (
        "plate_view", "layer", "seg_in_layer", "below_mode", "color_mode",
        "show_seams", "top_2d", "gcode_open", "camera_print", "viewport_2d", "selection",
    )
    _ASSEMBLY_VIEW_KEYS = (
        "camera_assembly", "explode", "hidden_parts", "palette",
    )

    @staticmethod
    def _default_assembly_view_state():
        return {
            "camera_assembly": {"pos": None, "target": None, "fov": 38},
            "explode": 0.0,
            "hidden_parts": [],
            "palette": {},
        }

    @staticmethod
    def _default_plate_view_state():
        return {
            "plate_view": None,
            "layer": None,
            "seg_in_layer": None,
            "below_mode": "solid",
            "color_mode": "feature",
            "show_seams": True,
            "top_2d": False,
            "gcode_open": False,
            "camera_print": {"pos": None, "target": None, "fov": 38},
        }

    MAX_FAVORITE_FOLDERS = 10
    MAX_RECENT_PROJECTS = 20
    SUPPORTED_PROJECT_EXTS = (".3mf", ".stl", ".obj", ".glb", ".gltf")

    @staticmethod
    def _project_id_for_source(src_path):
        ap = os.path.abspath(os.path.expanduser(src_path or ""))
        return "pr_" + hashlib.sha256(ap.encode("utf-8")).hexdigest()[:10]

    @staticmethod
    def _default_project_name(src_path, fallback_plate_name=""):
        base = os.path.basename(src_path or "")
        low = base.lower()
        for suf in (".gcode.3mf", ".3mf", ".stl", ".obj", ".glb", ".gltf"):
            if low.endswith(suf):
                base = base[:-len(suf)]
                break
        clean = base.replace("_", " ").strip()
        if not clean or clean.lower() == "working":
            fb = str(fallback_plate_name or "").strip()
            if fb and not fb.lower().startswith("plate "):
                return fb
            return "Project"
        return clean

    def _plate_source_file_locked(self, pl):
        if not pl:
            return ""
        src = pl.get("source_file") or self.plate_source_map.get(pl.get("file"), pl.get("file")) or ""
        return os.path.abspath(os.path.expanduser(src)) if src else ""

    def _plate_project_id_locked(self, pl):
        if not pl:
            return ""
        if pl.get("project_id"):
            return str(pl["project_id"])
        src = self._plate_source_file_locked(pl)
        pid = self._project_id_for_source(src)
        pl["project_id"] = pid
        return pid

    def _project_display_name_locked(self, project_id, src_path, fallback_plate_name=""):
        custom = self.project_names.get(project_id)
        if custom:
            return custom
        return self._default_project_name(src_path, fallback_plate_name=fallback_plate_name)

    def _record_recent_project_locked(self, src_path, name=None, plate_count=None):
        return session_store.record_recent_project_locked(self, src_path, name=name, plate_count=plate_count)

    def _public_projects_locked(self):
        pins = self.state.get("pins") or []
        plate_to_proj = {}
        for pl in self.plates:
            plate_to_proj[pl["id"]] = self._plate_project_id_locked(pl)

        # Ensure every open print/slice/assembly pin carries its owning project_id
        pins_by_proj = {}
        asm_proj_id = self.state.get("assembly_project_id")
        for pin in pins:
            mode = pin.get("mode")
            if mode in ("print", "slice"):
                ppid = plate_to_proj.get(pin.get("plate_id")) or pin.get("project_id")
            elif mode == "assembly":
                ppid = pin.get("project_id") or asm_proj_id
            else:
                continue
            if ppid:
                pin["project_id"] = ppid
                pins_by_proj.setdefault(ppid, []).append(pin)

        groups = {}
        order = []
        for pl in self.plates:
            proj_id = self._plate_project_id_locked(pl)
            src_file = self._plate_source_file_locked(pl)
            g = groups.get(proj_id)
            if g is None:
                order.append(proj_id)
                g = {
                    "id": proj_id,
                    "source_file": src_file,
                    "working_file": pl["file"],
                    "plates": [],
                }
                groups[proj_id] = g
            g["plates"].append(pl)

        sev_rank = {"error": 3, "warn": 2, "warning": 2, "info": 1, "clean": 0}
        out = []
        for proj_id in order:
            g = groups[proj_id]
            pls = g["plates"]
            first_pl = pls[0]
            src_file = g["source_file"]
            work_file = first_pl["file"]
            sess = self._session_for_file_locked(work_file)
            _, det_wp = plate_ops.working_copy_path_for_source(src_file) if src_file.lower().endswith(".3mf") else ("", "")
            has_working = bool(
                (work_file != src_file and os.path.isfile(src_file))
                or (sess is not None and (sess.is_dirty() or bool(sess.undo_stack)))
                or (det_wp and det_wp != src_file and os.path.isfile(det_wp) and os.path.isfile(src_file))
            )
            proj_findings = []
            any_processing = False
            any_sliced = False
            worst_sev = "clean"
            for pl in pls:
                if pl.get("has_gcode") or pl.get("_parsed_slice") is not None:
                    any_sliced = True
                rep = pl.get("_lint_report")
                if isinstance(rep, dict):
                    if rep.get("status") == "processing":
                        any_processing = True
                    for f in (rep.get("findings") or []):
                        fcopy = dict(f)
                        fcopy["plate_id"] = pl["id"]
                        fcopy["plate_num"] = pl["plate_num"]
                        fcopy["plate_name"] = pl.get("name") or f"Plate {pl['plate_num']}"
                        proj_findings.append(fcopy)
                        fsev = str(f.get("severity") or "info").lower()
                        if fsev == "warning":
                            fsev = "warn"
                        if sev_rank.get(fsev, 1) > sev_rank.get(worst_sev, 0):
                            worst_sev = fsev
            lint_status = "processing" if any_processing else ("ready" if any_sliced else "unsliced")
            proj_pins = pins_by_proj.get(proj_id) or []
            geo_rev = int(sess.geometry_rev) if sess else 1
            layout_rev = int(sess.layout_rev) if sess else 0
            sess_uid = str(getattr(sess, "session_uid", "") or "") if sess else ""
            fsig = self._file_sig(work_file)
            asm_thumb_sig = f"asm:{proj_id}:{fsig}:s{sess_uid}:g{geo_rev}:l{layout_rev}"
            total_objs = sum(int(pl.get("object_count") or 0) for pl in pls)
            out.append({
                "id": proj_id,
                "name": self._project_display_name_locked(proj_id, src_file, fallback_plate_name=first_pl.get("name") or ""),
                "printer_id": self.project_printers.get(proj_id) or None,
                "source_file": src_file,
                "working_file": work_file,
                "has_working_edits": has_working,
                "can_revert": bool(has_working and src_file != work_file and os.path.isfile(src_file)),
                "plate_ids": [pl["id"] for pl in pls],
                "plate_count": len(pls),
                "total_object_count": total_objs,
                "assembly_thumb_sig": asm_thumb_sig,
                "pin_count": len(proj_pins),
                "lint_count": len(proj_findings),
                "lint_status": lint_status,
                "lint_severity": worst_sev if proj_findings else ("clean" if any_sliced else "unsliced"),
                "lint_findings": proj_findings[:120],
            })
        return out

    def _bed_type_for_plate_locked(self, pl):
        """Return authoritative bed_type for a plate in <1ms (RAM session -> loaded mesh -> 1-time cached ZIP read)."""
        if not pl:
            return "Textured PEI Plate"
        f = pl.get("file")
        sess = self._session_for_file_locked(f) if f else None
        if sess is not None:
            bt = sess.get_bed_type(plate_num=pl.get("plate_num"))
            if bt:
                pl["_bed_type"] = bt
                return bt
        mesh = pl.get("_loaded_mesh")
        if isinstance(mesh, dict) and mesh.get("bed_type"):
            bt = str(mesh["bed_type"])
            pl["_bed_type"] = bt
            return bt
        cached = pl.get("_bed_type")
        if cached:
            return cached
        bt = "Textured PEI Plate"
        if f and str(f).lower().endswith(".3mf") and os.path.isfile(f):
            try:
                with zipfile.ZipFile(f, "r") as z:
                    if "Metadata/project_settings.config" in z.namelist():
                        cfg = json.loads(z.read("Metadata/project_settings.config"))
                        raw_bt = str(cfg.get("curr_bed_type") or "").strip()
                        if raw_bt:
                            bt = raw_bt
            except Exception:
                pass
        pl["_bed_type"] = bt
        return bt

    def _plate_layout_rev_locked(self, pl):
        if not pl:
            return 0
        sess = self._session_for_file_locked(pl.get("file"))
        if sess is not None:
            return int(getattr(sess, "layout_rev", 0) or 0)
        return int(pl.get("layout_rev") or 0)

    def _get_cli_violations_locked(self, pl, printer_model=None):
        """Return persisted CLI slice violations for `pl` if layout_rev & printer_model still match."""
        if not pl:
            return []
        rec = pl.get("_cli_violations")
        if not isinstance(rec, tuple) or len(rec) != 3:
            return []
        rec_rev, rec_model, rec_viols = rec
        cur_rev = self._plate_layout_rev_locked(pl)
        cur_model = str(printer_model or "").strip().upper()
        if not cur_model and hasattr(self, "printer_mgr") and hasattr(self, "orchestrator"):
            pr_sel = self.printer_mgr.get(self.orchestrator.selected_printer_id)
            cur_model = str((pr_sel or {}).get("model") or "").strip().upper()
        if rec_rev != cur_rev or (rec_model and cur_model and rec_model != cur_model):
            pl["_cli_violations"] = None
            return []
        return list(rec_viols or ())

    @staticmethod
    def _printer_max_z_mm(pr):
        val = (pr or {}).get("max_z_mm")
        if val is None:
            val = printers.printer_capabilities_for_model((pr or {}).get("model")).get("max_z_mm")
        try:
            f = float(val)
            return f if f > 0.0 else 250.0
        except (TypeError, ValueError):
            return 250.0

    def _get_slice_summary_for_printer_locked(self, file_path, plate_num, printer_model=None, printer_id=None):
        """Return cached slice summary ONLY if it belongs to the target printer model/id (never leak across printers)."""
        if not file_path:
            return None
        s_sum = self.slice_summaries.get((file_path, plate_num))
        if not isinstance(s_sum, dict):
            return None
        cur_model = str(printer_model or "").strip().upper()
        cur_pid = printer_id
        if not cur_model and hasattr(self, "printer_mgr") and hasattr(self, "orchestrator"):
            pr_sel = self.printer_mgr.get(cur_pid or self.orchestrator.selected_printer_id)
            cur_model = str((pr_sel or {}).get("model") or "").strip().upper()
            if not cur_pid:
                cur_pid = (pr_sel or {}).get("id")
        sum_model = str(s_sum.get("printer_model") or "").strip().upper()
        sum_pid = s_sum.get("printer_id")
        if sum_model and cur_model and sum_model != cur_model:
            return None
        if not sum_model and sum_pid and cur_pid and str(sum_pid) != str(cur_pid):
            return None
        return s_sum

    def _resolve_remembered_printer_locked(self, pl):
        if not pl:
            return None
        proj_id = self._plate_project_id_locked(pl)
        target_pid = pl.get("printer_id") or (self.project_printers.get(proj_id) if proj_id else None)
        if not target_pid:
            return None
        if not hasattr(self, "printer_mgr") or target_pid not in self.printer_mgr.by_id:
            return None
        return str(target_pid)

    def _sync_remembered_printer_for_plate(self, plate_id):
        """Switch active workspace printer to plate/project's remembered printer if valid and different."""
        if not plate_id or not hasattr(self, "printer_mgr") or not hasattr(self, "orchestrator"):
            return False
        with self.lock:
            pl = next((x for x in self.plates if x["id"] == plate_id), None)
            target_pid = self._resolve_remembered_printer_locked(pl)
        if not target_pid or target_pid == self.orchestrator.selected_printer_id:
            return False
        try:
            prev_pr = self.printer_mgr.get(self.orchestrator.selected_printer_id)
            prev_model = str((prev_pr or {}).get("model") or "").strip().upper()
            self.orchestrator.select_printer(target_pid, wake_new=False)
            new_pr = self.printer_mgr.get(self.orchestrator.selected_printer_id)
            new_model = str((new_pr or {}).get("model") or "").strip().upper()
            if new_model and new_model != prev_model:
                self.orchestrator.cancel_slice(cancel_all=True, preserve_print_jobs=True)
            with self.lock:
                if new_model and new_model != prev_model:
                    self.invalidate_slices_for_printer_change_locked(new_model)
                self._sync_active_world_fields()
                self._bump_state_rev_locked()
            return True
        except Exception as exc:
            print(f"[workspace] remembered printer switch to {target_pid!r} skipped: {exc}", file=sys.stderr)
            return False

    def select_printer(self, pr_id, wake_new=True):
        """Select active printer, record it on the active plate & project, and invalidate mismatched slices."""
        prev_pr = self.printer_mgr.get(self.orchestrator.selected_printer_id)
        prev_model = str((prev_pr or {}).get("model") or "").strip().upper()
        res = self.orchestrator.select_printer(pr_id, wake_new=wake_new)
        new_pid = self.orchestrator.selected_printer_id
        new_pr = self.printer_mgr.get(new_pid)
        new_model = str((new_pr or {}).get("model") or "").strip().upper()
        if new_model and new_model != prev_model:
            self.orchestrator.cancel_slice(cancel_all=True, preserve_print_jobs=True)
        with self.lock:
            act_pl = self._active_plate_record_locked()
            if act_pl is not None:
                act_pl["printer_id"] = new_pid
                proj_id = self._plate_project_id_locked(act_pl)
                if proj_id:
                    self.project_printers[proj_id] = new_pid
            if new_model and new_model != prev_model:
                self.invalidate_slices_for_printer_change_locked(new_model)
            self._sync_active_world_fields()
            self._bump_state_rev_locked()
        snap = self.snapshot_state()
        self.broadcast("state", snap)
        self._schedule_save_session(immediate=True)
        if isinstance(res, dict):
            res = dict(res)
            res["state"] = snap
        return res

    def add_printer(self, payload):
        """Add and persist a new printer, selecting it if none is currently selected, and broadcast state."""
        created = self.printer_mgr.add_printer(payload)
        orch_changed = False
        with self.orchestrator.lock:
            cur_sel = self.orchestrator.selected_printer_id
            if not cur_sel or cur_sel not in self.printer_mgr.by_id:
                self.orchestrator.selected_printer_id = created["id"]
                orch_changed = True
        if orch_changed:
            self.orchestrator._persist()
        with self.lock:
            self._sync_active_world_fields()
            self._bump_state_rev_locked()
        snap = self.snapshot_state()
        self.broadcast("state", snap)
        return {
            "ok": True,
            "printer": created,
            "printers": self.printer_mgr.list_public(),
            "selected_printer_id": self.orchestrator.selected_printer_id,
            "state": snap,
        }

    def remove_printer(self, printer_id):
        """Remove an idle printer (refusing with PrinterBusyError if busy/printing or locked by orchestrator)."""
        pr = self.printer_mgr.get(printer_id)
        pid = pr["id"]
        busy_job_states = print_pipeline.NON_TERMINAL_STATES | {"printing"}
        job = self.orchestrator.get_job(pid)
        if job and job.get("state") in busy_job_states:
            raise printers.PrinterBusyError("cannot remove printer %r while a print job is active" % pid)
        st = self.printer_mgr.get_status(pr, include_plug=False)
        if st.get("busy") or str(st.get("state") or "").upper() in printers.BUSY_STATES:
            raise printers.PrinterBusyError("cannot remove printer %r while it is busy or printing" % pid)

        removed = self.printer_mgr.remove_printer(pid)
        with self.orchestrator.lock:
            self.orchestrator.owned_wake_printers.discard(pid)
            self.orchestrator.wake_started_at.pop(pid, None)
            existing_job = self.orchestrator.jobs.get(pid)
            if existing_job and existing_job.get("state") not in busy_job_states:
                self.orchestrator.jobs.pop(pid, None)
            if self.orchestrator.selected_printer_id == pid:
                self.orchestrator.selected_printer_id = (
                    self.printer_mgr.printers[0]["id"] if self.printer_mgr.printers else None
                )
        self.orchestrator._persist()
        with self.lock:
            self._sync_active_world_fields()
            self._bump_state_rev_locked()
        snap = self.snapshot_state()
        self.broadcast("state", snap)
        return {
            "ok": True,
            "removed": removed,
            "printers": self.printer_mgr.list_public(),
            "selected_printer_id": self.orchestrator.selected_printer_id,
            "state": snap,
        }

    def _get_slice_blocking_errors_locked(self, pl, printer_model=None):
        """Return post-slice blocking errors (e.g. OUTSIDE_BUILD_PLATE) when a matching completed slice exists."""
        if not pl or not pl.get("has_gcode"):
            return []
        s_sum = self._get_slice_summary_for_printer_locked(
            pl.get("file"), pl.get("plate_num"), printer_model=printer_model,
        )
        if not isinstance(s_sum, dict):
            return []
        return [dict(e) for e in (s_sum.get("blocking_errors") or ()) if isinstance(e, dict) and e.get("blocking", True)]

    def _plate_violations_cached_locked(self, pl, bed_mm, excl_mm, max_z_mm=None):
        """Return blocking layout + persisted CLI + post-slice blocking violations (<0.2ms)."""
        mesh = pl.get("_loaded_mesh")
        if not isinstance(mesh, dict) and pl.get("id") == self.state.get("active_plate_id"):
            mesh = self.print_loaded_mesh
        pr_sel = self.printer_mgr.get(self.orchestrator.selected_printer_id) if hasattr(self, "printer_mgr") and hasattr(self, "orchestrator") else None
        cur_model = str((pr_sel or {}).get("model") or "").strip().upper()
        eff_max_z = self._printer_max_z_mm(pr_sel) if max_z_mm is None else max_z_mm
        cli_viols = self._get_cli_violations_locked(pl, cur_model)
        slice_viols = self._get_slice_blocking_errors_locked(pl, printer_model=cur_model)
        extra_viols = list(cli_viols)
        extra_seen = {v.get("id") for v in extra_viols}
        for sv in slice_viols:
            if sv.get("id") not in extra_seen:
                extra_viols.append(sv)
                extra_seen.add(sv.get("id"))
        if not isinstance(mesh, dict):
            return extra_viols
        parts = mesh.get("parts") or []
        if not parts:
            return extra_viols
        pt_info = self._prime_tower_for_plate_locked(pl, mesh, bed_mm=bed_mm)
        pt_key = (
            bool(pt_info.get("active")),
            bool(pt_info.get("enabled")),
            tuple(pt_info.get("rect_mm") or ()),
            tuple(pt_info.get("brim_rect_mm") or ()),
        ) if isinstance(pt_info, dict) else None
        extra_sig = tuple(v.get("id") for v in extra_viols)
        cache_key = (
            id(mesh), self._plate_layout_rev_locked(pl),
            tuple(bed_mm), tuple(excl_mm), eff_max_z, cur_model, pt_key, extra_sig,
        )
        cached = pl.get("_viol_cache")
        if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == cache_key:
            return cached[1]
        try:
            viols = layout.detect_plate_violations(
                parts,
                bed_mm=tuple(bed_mm),
                exclude_mm=tuple(excl_mm),
                prime_tower=pt_info,
                max_z_mm=eff_max_z,
                printer_model=cur_model,
            )
            blocking = [v for v in (viols or []) if v.get("blocking", True)]
        except Exception:
            blocking = []
        seen_ids = {v.get("id") for v in blocking}
        for ev in extra_viols:
            if ev.get("id") not in seen_ids:
                blocking.append(ev)
                seen_ids.add(ev.get("id"))
        pl["_viol_cache"] = (cache_key, blocking)
        return blocking

    def _plate_preview_parts_locked(self, pl):
        """Return lightweight metadata-only part rows for instant Left Menu expansion (<2ms, zero mesh load)."""
        mesh = pl.get("_loaded_mesh")
        if not isinstance(mesh, dict) and pl.get("id") == self.state.get("active_plate_id"):
            mesh = self.print_loaded_mesh
        if isinstance(mesh, dict) and isinstance(mesh.get("parts"), list):
            grouped = {}
            order = []
            for p in mesh["parts"]:
                oid = p.get("object_id")
                key = ("obj:%s" % oid) if (oid is not None and str(oid) != "") else ("part:%s" % p.get("id"))
                rec = grouped.get(key)
                col = str(p.get("color_hex") or "#60708A")
                if rec is None:
                    rec = {
                        "key": key,
                        "object_id": str(oid) if (oid is not None and str(oid) != "") else None,
                        "part_ids": [p["id"]] if p.get("id") else [],
                        "name": str(p.get("name") or p.get("id") or "Part"),
                        "colors": [col],
                        "hidden": bool(p.get("hidden")),
                        "parked": bool(p.get("parked")),
                    }
                    grouped[key] = rec
                    order.append(key)
                else:
                    if p.get("id") and p["id"] not in rec["part_ids"]:
                        rec["part_ids"].append(p["id"])
                    if col and col not in rec["colors"]:
                        rec["colors"].append(col)
                    if not p.get("hidden"):
                        rec["hidden"] = False
                    if p.get("parked"):
                        rec["parked"] = True
            return [grouped[k] for k in order[:60]]

        fpath = pl.get("file")
        pnum = int(pl.get("plate_num") or 1)
        fsig = self._file_sig(fpath) if fpath else ""
        cached = pl.get("_preview_parts_cache")
        if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == fsig:
            return cached[1]
        if fpath and os.path.isfile(fpath) and str(fpath).lower().endswith(".3mf"):
            try:
                infos = assembly.inspect_3mf_plates(fpath)
                by_pn = {int(x.get("plate_num") or 1): (x.get("preview_parts") or [])[:60] for x in infos}
                # Populate sibling plates from the same .3mf in one pass!
                for other in self.plates:
                    if other.get("file") == fpath:
                        opn = int(other.get("plate_num") or 1)
                        other["_preview_parts_cache"] = (fsig, by_pn.get(opn, []))
                return by_pn.get(pnum, [])
            except Exception:
                pass
        pl["_preview_parts_cache"] = (fsig, [])
        return []

    def _public_plates(self):
        pins = self.state.get("pins") or []
        pin_counts = {}
        for pin in pins:
            if pin.get("mode") in ("print", "slice") and pin.get("plate_id"):
                pin_counts[pin["plate_id"]] = pin_counts.get(pin["plate_id"], 0) + 1
        pr_sel = self.printer_mgr.get(self.orchestrator.selected_printer_id) if hasattr(self, "printer_mgr") and hasattr(self, "orchestrator") else None
        bed_mm = tuple((pr_sel or {}).get("bed_mm") or layout.DEFAULT_BED_MM)
        excl_mm = layout.resolve_exclude_mm((pr_sel or {}).get("exclude_mm"))
        max_z_mm = self._printer_max_z_mm(pr_sel)
        sev_rank = {"error": 3, "warn": 2, "warning": 2, "info": 1, "clean": 0}
        out = []
        for pl in self.plates:
            proj_id = self._plate_project_id_locked(pl)
            src_file = self._plate_source_file_locked(pl)
            rep = pl.get("_lint_report") if isinstance(pl.get("_lint_report"), dict) else None
            lint_status = rep.get("status", "ready") if rep else ("ready" if pl.get("has_gcode") else "unsliced")
            pl_findings = []
            worst_sev = "clean"
            if rep:
                for f in (rep.get("findings") or []):
                    fcopy = dict(f)
                    fcopy["plate_id"] = pl["id"]
                    fcopy["plate_num"] = pl.get("plate_num", 1)
                    fcopy["plate_name"] = pl.get("name") or f"Plate {pl.get('plate_num', 1)}"
                    pl_findings.append(fcopy)
                    fsev = str(f.get("severity") or "info").lower()
                    if fsev == "warning":
                        fsev = "warn"
                    if sev_rank.get(fsev, 1) > sev_rank.get(worst_sev, 0):
                        worst_sev = fsev
            lint_count = len(pl_findings)
            lint_sev = worst_sev if pl_findings else ("clean" if pl.get("has_gcode") else "unsliced")
            pl_viols = self._plate_violations_cached_locked(pl, bed_mm, excl_mm, max_z_mm=max_z_mm)
            lm = pl.get("_loaded_mesh")
            pl_bbox = lm.get("bbox") if isinstance(lm, dict) and lm.get("bbox") else pl.get("bbox")
            out.append({
                "id": pl["id"],
                "project_id": proj_id,
                "project_name": self._project_display_name_locked(proj_id, src_file, fallback_plate_name=pl.get("name") or ""),
                "printer_id": pl.get("printer_id") or self.project_printers.get(proj_id) or None,
                "source_file": src_file,
                "file": pl["file"],
                "plate_num": pl.get("plate_num", 1),
                "name": pl.get("name", ""),
                "has_gcode": bool(pl.get("has_gcode")),
                "has_mesh": bool(pl.get("has_mesh")),
                "has_thumb": True,
                "thumb_sig": f"iso3d_v2:{pl['id']}:p{pl.get('plate_num') or 1}:{self._file_sig(pl['file'])}:{pl.get('object_count')}",
                "prediction_s": pl.get("prediction_s"),
                "weight_g": pl.get("weight_g"),
                "object_count": pl.get("object_count"),
                "bbox": pl_bbox,
                "preview_parts": self._plate_preview_parts_locked(pl),
                "pin_count": pin_counts.get(pl["id"], 0),
                "lint_count": lint_count,
                "lint_status": lint_status,
                "lint_severity": lint_sev,
                "lint_findings": pl_findings[:80],
                "violation_count": len(pl_viols),
                "violations": pl_viols[:40],
                "camera_print": (pl.get("view_state") or {}).get("camera_print"),
                "bed_type": self._bed_type_for_plate_locked(pl),
                "plate_view": (pl.get("view_state") or {}).get("plate_view"),
                "color_mode": (pl.get("view_state") or {}).get("color_mode"),
                "below_mode": (pl.get("view_state") or {}).get("below_mode"),
                "show_seams": (pl.get("view_state") or {}).get("show_seams"),
            })
        return out

    def invalidate_slices_for_printer_change_locked(self, new_printer_model=None):
        """Clear in-memory slices from a different printer model so Sliced view slices/hydrates for the new printer."""
        active_id = self.state.get("active_plate_id")
        for pl in self.plates:
            if not pl.get("has_mesh"):
                continue
            pl["_parsed_slice"] = None
            pl["_lint_report"] = None
            pl["_layer_cache"] = {}
            pl["_slice_3d_cache"] = None
            pl["_cached_gcode_path"] = None
            pl["_cached_cli_res"] = None
            pl["has_gcode"] = False
            self.slice_summaries.pop((pl.get("file"), pl.get("plate_num")), None)
            if pl.get("id") == active_id:
                self.parsed_slice = None
                self.lint_report = None
                self.layer_cache = {}
                self._slice_3d_cache = None
                self.state["has_slice"] = False
            # Hydrate immediately from disk slice cache if this plate was already sliced for new_printer_model
            try:
                skey = self._default_slice_key_for_plate(pl)
                hit = self._lookup_disk_slice_cache(skey)
                if hit:
                    cached_g, cached_meta = hit
                    pl["_cached_gcode_path"] = cached_g
                    pl["_cached_cli_res"] = cached_meta.get("cli")
                    pl["has_gcode"] = True
                    if pl.get("id") == active_id:
                        self.state["has_slice"] = True
            except Exception:
                pass

    def _active_assembly_source_locked(self):
        """Return (asm_file, project_id, project_name, is_non_3mf) for the Assembled World.

        Always derives the active assembly strictly from the active project/plate (every opened file
        is a normal Project; zero hidden standalone assembly slot). `is_non_3mf` is True for raw
        .stl/.obj/.glb/.gltf projects that are not backed by a .3mf PlateWorkingSession XML file.
        """
        act_pl = next((x for x in self.plates if x["id"] == self.state.get("active_plate_id")), None)
        if act_pl is None and self.plates:
            act_pl = self.plates[0]
        if act_pl is not None:
            f = act_pl.get("file")
            if f and act_pl.get("has_mesh", True) and os.path.exists(f):
                proj_id = self._plate_project_id_locked(act_pl)
                src_file = self._plate_source_file_locked(act_pl)
                proj_name = self._project_display_name_locked(
                    proj_id, src_file, fallback_plate_name=act_pl.get("name") or "",
                )
                is_3mf = str(f).lower().endswith(".3mf")
                return (f, proj_id, proj_name, not is_3mf)
        return (None, None, None, False)

    def _is_plate_slicing_or_queued_locked(self, plate_id):
        if not plate_id:
            return False
        try:
            with self.orchestrator.lock:
                run = self.orchestrator._slice_running
                if run and run.get("plate_id") == plate_id:
                    return True
                for qj in (self.orchestrator._slice_queue or ()):
                    if qj.get("plate_id") == plate_id:
                        return True
        except Exception:
            pass
        return False

    def _enforce_nav_invariants_locked(self, explicit_plate_view=None):
        """Enforce canonical navigation invariants over (world, active_project_id, active_plate_id, plate_view)."""
        if not self.plates:
            self.state["active_plate_id"] = None
            self.state["active_project_id"] = None
            self.state["world"] = "print"
            self.state["plate_view"] = "3d_model"
            return

        act_id = self.state.get("active_plate_id")
        act_pl = next((x for x in self.plates if x["id"] == act_id), None)
        if act_pl is None:
            act_pl = self.plates[0]
            self.state["active_plate_id"] = act_pl["id"]
        proj_id = self._plate_project_id_locked(act_pl)
        self.state["active_project_id"] = proj_id
        if proj_id:
            self._project_last_plate_id[proj_id] = act_pl["id"]

        has_mesh = bool(act_pl.get("has_mesh", True))
        has_gcode = bool(act_pl.get("has_gcode") or act_pl.get("_parsed_slice") is not None)
        w = self.state.get("world")
        if w not in ("print", "assembly"):
            w = "print"
        if w == "assembly" and not has_mesh:
            w = "print"
        self.state["world"] = w

        pv = self.state.get("plate_view")
        if pv not in ("3d_model", "3d_sliced", "overlay", "2d"):
            pv = "3d_sliced" if has_gcode else "3d_model"
        if pv in ("3d_sliced", "overlay", "2d") and not has_gcode:
            allow_sliced_wait = (
                pv == "3d_sliced"
                and has_mesh
                and (
                    explicit_plate_view == "3d_sliced"
                    or self._is_plate_slicing_or_queued_locked(act_pl["id"])
                )
            )
            if not allow_sliced_wait:
                pv = "3d_model"
        elif pv in ("3d_model", "overlay") and (not has_mesh) and has_gcode:
            pv = "3d_sliced"
        self.state["plate_view"] = pv

    def _sync_camera_3d_from_world_locked(self):
        w = self.state.get("world")
        src_key = "camera_print" if w == "print" else "camera_assembly"
        cam = self.state.get(src_key)
        if isinstance(cam, dict):
            self.state["camera_3d"] = json.loads(json.dumps(cam))

    def _sync_active_world_fields(self, explicit_plate_view=None):
        self._enforce_nav_invariants_locked(explicit_plate_view=explicit_plate_view)
        w = self.state["world"]
        pv = self.state["plate_view"]
        self.state["plates"] = self._public_plates()
        self.state["projects"] = self._public_projects_locked()
        asm_f, asm_pid, asm_pname, is_non_3mf = self._active_assembly_source_locked()
        self.state["assembly_file"] = asm_f
        self.state["assembly_project_id"] = asm_pid
        self.state["assembly_project_name"] = asm_pname
        self.state["assembly_is_project"] = bool(asm_f and not is_non_3mf)
        self.state["has_assembly_world"] = bool(asm_f)
        self.state["has_assembly"] = bool(asm_f) or (self.print_loaded_mesh is not None)
        self.state["has_print_world"] = len(self.plates) > 0
        self.state["mode"] = "slice" if (w == "print" and pv == "2d") else "assembly"
        self.state["view_3d"] = (
            "sliced" if pv == "3d_sliced" else ("overlay" if pv == "overlay" else "model")
        )
        self.state["file"] = (
            self.state["print_file"] if (w == "print" and self.state["print_file"])
            else (self.state["assembly_file"] or self.state["print_file"])
        )
        self.state["nav"] = {
            "world": w,
            "project_id": self.state.get("active_project_id"),
            "plate_id": self.state.get("active_plate_id"),
            "plate_view": pv,
        }

    def _schedule_background_lint(self, pl, parsed, summary_ctx=None):
        """Run gc_lint.lint(parsed) asynchronously so giant models render immediately while lint finishes."""
        pending = {"status": "processing", "findings": [], "counts": {}, "summary": {}}
        with self.lock:
            pl["_lint_report"] = pending
            target_sv = pl.get("slice_version")
            target_pid = pl["id"]
            if self.state.get("active_plate_id") == target_pid:
                self.lint_report = pending

        def _worker():
            try:
                rep = gc_lint.lint(parsed)
                if isinstance(rep, dict):
                    rep = dict(rep)
                    rep["status"] = "ready"
            except Exception as e:
                rep = {"status": "error", "error": str(e), "findings": [], "counts": {}, "summary": {}}
            broadcast_needed = False
            with self.lock:
                cur_pl = next((x for x in self.plates if x["id"] == target_pid), None)
                if cur_pl is None or cur_pl.get("_parsed_slice") is not parsed:
                    return
                if target_sv is not None and cur_pl.get("slice_version") != target_sv:
                    return
                cur_pl["_lint_report"] = rep
                if self.state.get("active_plate_id") == target_pid:
                    self.lint_report = rep
                    self._bump_state_rev_locked()
                    broadcast_needed = True
                self._sync_active_world_fields()
                if summary_ctx is not None:
                    try:
                        updated_sum = slice_summary.summarize_slice(
                            parsed,
                            result_json=summary_ctx.get("cli_res"),
                            plate_parts=summary_ctx.get("plate_parts") or [],
                            source_path=summary_ctx.get("out_path") or cur_pl["file"],
                            plate_num=cur_pl["plate_num"],
                            bed_mm=summary_ctx.get("bed_mm") or layout.DEFAULT_BED_MM,
                            exclude_mm=layout.resolve_exclude_mm(summary_ctx.get("exclude_mm")),
                            lint_report=rep,
                            max_z_mm=summary_ctx.get("max_z_mm"),
                            printer_model=summary_ctx.get("printer_model"),
                        )
                        updated_sum["lint_status"] = rep.get("status", "ready")
                        if summary_ctx.get("printer_model"):
                            updated_sum["printer_model"] = summary_ctx["printer_model"]
                        if summary_ctx.get("printer_id"):
                            updated_sum["printer_id"] = summary_ctx["printer_id"]
                        self.slice_summaries[(cur_pl["file"], cur_pl["plate_num"])] = updated_sum
                    except Exception:
                        pass
            if broadcast_needed:
                self.broadcast("lint_ready", {
                    "plate_id": target_pid,
                    "slice_version": target_sv,
                    "status": rep.get("status", "ready"),
                    "finding_count": len(rep.get("findings") or []),
                })

        threading.Thread(target=_worker, daemon=True).start()
        return pending

    def _slice_disk_cache_dir(self):
        explicit = os.environ.get("BAM_SLICE_CACHE_DIR")
        if explicit:
            return explicit
        st_dir = os.environ.get("BAM_STATE_DIR")
        if st_dir:
            return os.path.join(st_dir, "slice-cache")
        return os.path.join(os.path.expanduser("~"), ".cache", "bambuild", "slice-cache")

    @staticmethod
    def _slice_key_hash(skey):
        raw = json.dumps(skey, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:24]

    def _prune_disk_slice_cache(self, max_entries=12, max_bytes=600 * 1024 * 1024):
        cdir = self._slice_disk_cache_dir()
        if not os.path.isdir(cdir):
            return
        entries = []
        total_bytes = 0
        try:
            for fn in os.listdir(cdir):
                if not fn.endswith(".gcode.3mf"):
                    continue
                fp = os.path.join(cdir, fn)
                try:
                    st = os.stat(fp)
                except OSError:
                    continue
                entries.append((st.st_mtime, st.st_size, fp, fp[:-len(".gcode.3mf")] + ".json"))
                total_bytes += st.st_size
        except OSError:
            return
        entries.sort(key=lambda x: x[0])  # oldest first
        while entries and (len(entries) > max_entries or total_bytes > max_bytes):
            _, sz, gp, jp = entries.pop(0)
            total_bytes -= sz
            for p in (gp, jp):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def _save_disk_slice_cache(self, skey, gcode_path, cli_res, plate_num):
        if not skey or not gcode_path or not os.path.isfile(gcode_path):
            return None
        cdir = self._slice_disk_cache_dir()
        tmp_g = None
        tmp_j = None
        try:
            os.makedirs(cdir, exist_ok=True)
            h = self._slice_key_hash(skey)
            dst_g = os.path.join(cdir, f"{h}.gcode.3mf")
            dst_j = os.path.join(cdir, f"{h}.json")
            tmp_g = f"{dst_g}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
            tmp_j = f"{dst_j}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
            if os.path.abspath(gcode_path) != os.path.abspath(dst_g):
                shutil.copy2(gcode_path, tmp_g)
                os.replace(tmp_g, dst_g)
                tmp_g = None
            meta = {
                "slice_key": list(skey) if isinstance(skey, (list, tuple)) else skey,
                "plate_num": int(plate_num or 1),
                "cli": dict(cli_res or {}, file=dst_g),
                "saved_at": round(time.time(), 3),
            }
            with open(tmp_j, "w", encoding="utf-8") as f:
                json.dump(meta, f, separators=(",", ":"), default=str)
            os.replace(tmp_j, dst_j)
            tmp_j = None
            self._prune_disk_slice_cache()
            return dst_g
        except OSError:
            for tp in (tmp_g, tmp_j):
                if tp:
                    try:
                        if os.path.exists(tp):
                            os.unlink(tp)
                    except OSError:
                        pass
            return None

    def _lookup_disk_slice_cache(self, skey):
        if not skey:
            return None
        cdir = self._slice_disk_cache_dir()
        h = self._slice_key_hash(skey)
        dst_g = os.path.join(cdir, f"{h}.gcode.3mf")
        dst_j = os.path.join(cdir, f"{h}.json")
        if not (os.path.isfile(dst_g) and os.path.getsize(dst_g) > 0 and os.path.isfile(dst_j)):
            return None
        try:
            with open(dst_j, "r", encoding="utf-8") as f:
                meta = json.load(f)
            now = time.time()
            try:
                # Touch only metadata json for LRU ordering — never mutate dst_g mtime so file_sig & client/s3d caches stay stable!
                os.utime(dst_j, (now, now))
            except OSError:
                pass
            return dst_g, meta
        except Exception:
            return None

    def _slice_source_sig_locked(self, fpath):
        sess = self._session_for_file_locked(fpath)
        if sess is not None:
            pl_match = next((x for x in self.plates if x.get("file") == fpath), None)
            src_key = self.plate_source_map.get(fpath, fpath)
            if pl_match is not None and not pl_match.get("_base_file_sig"):
                pl_match["_base_file_sig"] = self._file_sig(src_key) or self._file_sig(fpath)
            base = (pl_match.get("_base_file_sig") if pl_match else None) or self._file_sig(src_key) or self._file_sig(fpath)
            if not base:
                return ""
            try:
                xml_sig = sess.xml_content_sig()
            except Exception:
                xml_sig = f"l{sess.layout_rev}"
            return f"{base}:g{int(sess.geometry_rev)}:x{xml_sig}"
        return self._file_sig(fpath)

    def _stash_plate_slices_for_undo_locked(self, targets):
        """Cache any currently parsed plate slices under their pre-edit content-addressed key so Undo restores them in 0 ms."""
        for x in (targets or ()):
            if not x.get("has_gcode"):
                continue
            parsed = x.get("_parsed_slice")
            try:
                skey = self._default_slice_key_for_plate(x)
            except Exception:
                skey = None
            if not skey:
                continue
            gsrc = x.get("_cached_gcode_path") or x.get("file")
            sess_x = self._session_for_file_locked(x.get("file"))
            is_mutable_working = bool(
                gsrc and (
                    os.path.basename(gsrc) == "working.3mf"
                    or (sess_x is not None and os.path.abspath(gsrc) == os.path.abspath(sess_x.working_path))
                )
            )
            if is_mutable_working and os.path.isfile(gsrc):
                persisted = self._save_disk_slice_cache(skey, gsrc, x.get("_cached_cli_res"), x["plate_num"])
                if persisted:
                    gsrc = persisted
                    x["_cached_gcode_path"] = persisted
            if parsed is None:
                continue
            summary = self.slice_summaries.get((x["file"], x["plate_num"])) or {
                "time_s": x.get("prediction_s"),
                "total_g": x.get("weight_g"),
            }
            self.orchestrator.put_cached_slice(skey, {
                "file": gsrc,
                "cli": x.get("_cached_cli_res"),
                "summary": summary,
                "_parsed": parsed,
                "_lint": x.get("_lint_report"),
                "_slice_3d_cache": x.get("_slice_3d_cache"),
                "_slice_3d_ranges": x.get("_slice_3d_ranges"),
            })

    def _restore_cached_slice_for_plate_locked(self, x):
        """If `x`'s current content-addressed slice_key hits RAM cache (e.g. after Undo/Redo), restore its parsed slice immediately."""
        try:
            skey = self._default_slice_key_for_plate(x)
        except Exception:
            skey = None
        if not skey:
            return False
        pkg = self.orchestrator.get_cached_slice(skey)
        if not isinstance(pkg, dict) or not pkg.get("_parsed"):
            return False
        parsed = pkg["_parsed"]
        summary = pkg.get("summary") or {}
        x["_parsed_slice"] = parsed
        x["_lint_report"] = pkg.get("_lint")
        x["_cached_gcode_path"] = pkg.get("file")
        x["_cached_cli_res"] = pkg.get("cli")
        x["_layer_cache"] = {}
        x["_slice_3d_cache"] = pkg.get("_slice_3d_cache")
        if pkg.get("_slice_3d_ranges") is not None:
            x["_slice_3d_ranges"] = pkg.get("_slice_3d_ranges")
        x["has_gcode"] = True
        x["slice_version"] = int(x.get("slice_version") or 0) + 1
        if summary.get("time_s") is not None:
            x["prediction_s"] = summary["time_s"]
        if summary.get("total_g") is not None:
            x["weight_g"] = summary["total_g"]
        if summary:
            self.slice_summaries[(x["file"], x["plate_num"])] = summary
        return True

    def _default_slice_key_for_plate(self, pl):
        if not pl or not pl.get("file") or not os.path.isfile(pl["file"]):
            return None
        f = pl["file"]
        pn = int(pl.get("plate_num") or 1)
        src_key = self.plate_source_map.get(f, f)
        sess = self.plate_sessions.get(src_key)
        skip_objs = sess.get_skip_object_ids(pn) if sess else []
        bed_type = sess.get_bed_type(plate_num=pn) if sess else ((pl.get("_loaded_mesh") or {}).get("bed_type") or "Textured PEI Plate")
        print_sig = self._slice_source_sig_locked(f)
        printer_id = self.orchestrator.selected_printer_id
        pr = self.printer_mgr.get(printer_id)
        printer_model = str((pr or {}).get("model") or "").strip().upper()
        parts = ((pl.get("_loaded_mesh") or {}).get("parts")) or []
        proj_cfg = None
        if sess is not None:
            try:
                proj_cfg = sess.get_project_config()
            except Exception:
                proj_cfg = None
        try:
            mapping = self._derive_canonical_mapping(pl, parts, printer_id)
            prof_paths = self._resolve_profile_paths_for_mapping(mapping, printer_id, project_cfg=proj_cfg)
        except Exception:
            prof_paths = []
        slicer_eng = str(self.state.get("slicer_engine") or slicer_engines.DEFAULT_ENGINE_ID).strip()
        return print_pipeline.build_slice_key(
            print_sig, pn, bed_type, False, skip_objs, prof_paths,
            printer_model=printer_model, slicer_engine=slicer_eng,
        )

    def _ensure_plate_loaded(self, pl):
        """Lazily load and cache mesh + gcode + async lint for a plate record."""
        sess = self._session_for_file_locked(pl.get("file"))
        xml_ov = sess.get_xml_overrides() if (sess is not None and sess.is_dirty()) else None
        if pl["has_mesh"] and pl["_loaded_mesh"] is None:
            try:
                loaded_m = assembly.load(pl["file"], plate_num=pl["plate_num"], xml_overrides=xml_ov)
                self._ensure_mesh_poses(loaded_m)
                pl["_loaded_mesh"] = loaded_m
                if pl["object_count"] is None:
                    pl["object_count"] = len({
                        str(p.get("object_id") or p.get("id"))
                        for p in (pl["_loaded_mesh"].get("parts") or [])
                    })
            except Exception:
                pl["has_mesh"] = False
        # Auto-hydrate persisted disk slice cache for unchanged un-sliced source .3mfs across server restarts!
        if (not pl["has_gcode"]) and pl["_parsed_slice"] is None and pl.get("file") and os.path.isfile(pl["file"]):
            try:
                skey = self._default_slice_key_for_plate(pl)
                hit = self._lookup_disk_slice_cache(skey)
                if hit:
                    cached_g, cached_meta = hit
                    pl["_cached_gcode_path"] = cached_g
                    pl["_cached_cli_res"] = cached_meta.get("cli")
                    pl["has_gcode"] = True
            except Exception:
                pass
        if pl["has_gcode"] and pl["_parsed_slice"] is None:
            gcode_src = pl.get("_cached_gcode_path") or pl["file"]
            parsed = gc_parser.parse(gcode_src, plate=pl["plate_num"])
            pl["_parsed_slice"] = parsed
            seg_est = sum(len(ld.get("segs") or ()) for ld in (parsed.get("layers") or {}).values())
            if seg_est > 250_000:
                self._schedule_background_lint(pl, parsed)
            else:
                rep = gc_lint.lint(parsed)
                if isinstance(rep, dict):
                    rep = dict(rep)
                    rep["status"] = "ready"
                pl["_lint_report"] = rep

    def _capture_active_plate_view_locked(self):
        cur_id = self.state.get("active_plate_id")
        if not cur_id:
            return
        cur_pl = next((x for x in self.plates if x["id"] == cur_id), None)
        if cur_pl is None:
            return
        has_slice = bool(cur_pl.get("has_gcode") or cur_pl.get("_parsed_slice") is not None)
        cur_pl["view_state"] = {
            "layer": self.state.get("layer") if has_slice else None,
            "seg_in_layer": self.state.get("seg_in_layer") if has_slice else None,
            "camera_print": json.loads(json.dumps(self.state.get("camera_print") or {"pos": None, "target": None, "fov": 38})),
            "top_2d": bool(self.state.get("top_2d")),
            "plate_view": self.state.get("plate_view"),
            "below_mode": "single" if self.state.get("below_mode") == "single" else "solid",
            "color_mode": self.state.get("color_mode") or "feature",
            "show_seams": bool(self.state.get("show_seams", True)),
            "gcode_open": bool(self.state.get("gcode_open", False)) if has_slice else False,
        }

    def _capture_active_assembly_view_locked(self):
        proj_id = self.state.get("active_project_id") or self.state.get("assembly_project_id")
        if not proj_id:
            return
        self.project_assembly_views[proj_id] = {
            "camera_assembly": json.loads(json.dumps(self.state.get("camera_assembly") or {"pos": None, "target": None, "fov": 38})),
            "explode": float(self.state.get("explode") or 0.0),
            "hidden_parts": list(self.state.get("hidden_parts") or []),
            "palette": json.loads(json.dumps(self.state.get("palette") or {})),
        }

    def _restore_assembly_view_locked(self, proj_id, fallback_mesh=None):
        avs = self._default_assembly_view_state()
        saved = self.project_assembly_views.get(proj_id) if proj_id else None
        if isinstance(saved, dict):
            if isinstance(saved.get("camera_assembly"), dict):
                avs["camera_assembly"] = json.loads(json.dumps(saved["camera_assembly"]))
            if saved.get("explode") is not None:
                avs["explode"] = float(saved["explode"])
            if isinstance(saved.get("hidden_parts"), list):
                avs["hidden_parts"] = list(saved["hidden_parts"])
            if isinstance(saved.get("palette"), dict):
                avs["palette"] = json.loads(json.dumps(saved["palette"]))
        if not avs["palette"] and isinstance(fallback_mesh, dict) and fallback_mesh.get("parts"):
            avs["palette"] = {
                p["id"]: {
                    "name": p["name"],
                    "hex": p["color_hex"],
                    "finish": p["finish"],
                    "filament": p.get("filament") or "",
                    "ams_slot": None,
                }
                for p in fallback_mesh["parts"]
            }
        self.state["camera_assembly"] = avs["camera_assembly"]
        self.state["explode"] = avs["explode"]
        self.state["hidden_parts"] = avs["hidden_parts"]
        self.state["palette"] = avs["palette"]

    def _activate_plate_locked(self, plate_id, preferred_view=None, bump_rev=True, explicit_plate_view=None, skip_load_if_assembly=True):
        pl = next((x for x in self.plates if x["id"] == plate_id), None)
        if pl is None:
            return None
        prev_id = self.state.get("active_plate_id")
        prev_proj = self.state.get("active_project_id")
        next_proj = self._plate_project_id_locked(pl)
        if prev_id and prev_id != plate_id:
            self._capture_active_plate_view_locked()
        if prev_proj and prev_proj != next_proj:
            self._capture_active_assembly_view_locked()
        # Never block hub.lock parsing uncached print-plate meshes/G-code when activating Assembly world;
        # Print world navigation preloads off-lock via _preload_plate_off_lock().
        if not (skip_load_if_assembly and self.state.get("world") == "assembly"):
            self._ensure_plate_loaded(pl)
        self.print_loaded_mesh = pl["_loaded_mesh"]
        self.parsed_slice = pl["_parsed_slice"]
        self.lint_report = pl["_lint_report"]
        self.layer_cache = pl["_layer_cache"]
        self._slice_3d_cache = pl["_slice_3d_cache"]
        self.state["active_plate_id"] = pl["id"]
        self.state["active_project_id"] = next_proj
        self.state["print_file"] = pl["file"]
        self.state["plate"] = pl["plate_num"]
        self.state["has_slice"] = self.parsed_slice is not None
        self.state["slice_version"] = int(pl.get("slice_version") or 0)
        self.state["has_assembly"] = bool(pl.get("has_mesh", True)) or (self.print_loaded_mesh is not None)
        if next_proj != prev_proj:
            self._restore_assembly_view_locked(next_proj, fallback_mesh=self.print_loaded_mesh)

        # Always rebuild EVERY per-plate view field from canonical defaults + this plate's saved view_state
        # so zero state can ever bleed from the previously active plate.
        vs = self._default_plate_view_state()
        if isinstance(pl.get("view_state"), dict):
            vs.update(pl["view_state"])

        if self.parsed_slice:
            lnums = self.parsed_slice["layer_nums"]
            saved_lay = vs.get("layer")
            if saved_lay in lnums:
                self.state["layer"] = saved_lay
            else:
                self.state["layer"] = lnums[-1] if lnums else 1
            self.state["seg_in_layer"] = vs.get("seg_in_layer")
            self.state["viewport_2d"] = {"bbox": [round(v, 2) for v in self.parsed_slice["bbox"]]}
        else:
            self.state["layer"] = None
            self.state["seg_in_layer"] = None
            self.state["viewport_2d"] = {"bbox": None}

        cam_saved = vs.get("camera_print")
        if isinstance(cam_saved, dict) and cam_saved.get("pos"):
            self.state["camera_print"] = json.loads(json.dumps(cam_saved))
        else:
            self.state["camera_print"] = {"pos": None, "target": None, "fov": 38}
        self.state["top_2d"] = bool(vs.get("top_2d"))
        self.state["below_mode"] = "single" if vs.get("below_mode") == "single" else "solid"
        self.state["color_mode"] = vs.get("color_mode") or "feature"
        self.state["show_seams"] = bool(vs.get("show_seams", True))
        self.state["gcode_open"] = bool(vs.get("gcode_open", False)) if self.parsed_slice else False
        self.state["selection"] = {"part_id": None, "finding_id": None, "point_mm": None}

        if preferred_view in ("3d_model", "3d_sliced", "overlay", "2d"):
            pv = preferred_view
        elif vs.get("plate_view") in ("3d_model", "3d_sliced", "overlay", "2d"):
            pv = vs["plate_view"]
        else:
            pv = "3d_sliced" if pl["has_gcode"] else "3d_model"
        self.state["plate_view"] = pv
        self._sync_active_world_fields(explicit_plate_view=explicit_plate_view)
        self._sync_camera_3d_from_world_locked()
        if bump_rev:
            self._bump_state_rev_locked()
        return pl

    def _resolve_target_plate_locked(self, plate_id=None, project_id=None):
        if plate_id:
            pl = next((x for x in self.plates if x["id"] == plate_id), None)
            if pl is None:
                raise KeyError("plate not found: %s" % plate_id)
            return pl
        if project_id:
            pid = str(project_id).strip()
            proj_plates = [x for x in self.plates if self._plate_project_id_locked(x) == pid]
            if not proj_plates:
                raise KeyError("project not found: %s" % pid)
            cur_id = self.state.get("active_plate_id")
            cur_pl = next((x for x in proj_plates if x["id"] == cur_id), None)
            if cur_pl is not None:
                return cur_pl
            last_id = self._project_last_plate_id.get(pid)
            last_pl = next((x for x in proj_plates if x["id"] == last_id), None) if last_id else None
            return last_pl or proj_plates[0]
        cur_id = self.state.get("active_plate_id")
        return next((x for x in self.plates if x["id"] == cur_id), None) or (self.plates[0] if self.plates else None)

    def _preload_plate_off_lock(self, target_plate_id, skip_mesh_if_assembly=False, my_sel_seq=None):
        """Preload uncached mesh / G-code for `target_plate_id` outside self.lock, fenced by `_select_seq`."""
        with self.lock:
            if my_sel_seq is None:
                self._select_seq += 1
                my_sel_seq = self._select_seq
            elif my_sel_seq != self._select_seq:
                return {
                    "my_sel_seq": my_sel_seq,
                    "pre_mesh": None,
                    "mesh_failed": False,
                    "disk_hit": None,
                    "pre_parsed": None,
                    "pre_lint": None,
                    "pre_defer_lint": False,
                }
            pl = next((x for x in self.plates if x["id"] == target_plate_id), None)
            if pl is None:
                raise KeyError("plate not found: %s" % target_plate_id)
            need_mesh = bool((not skip_mesh_if_assembly) and pl["has_mesh"] and pl["_loaded_mesh"] is None)
            pl_file = pl["file"]
            pl_num = pl["plate_num"]
            pl_sess = self._session_for_file_locked(pl_file)
            need_disk_check = bool((not skip_mesh_if_assembly) and (not pl["has_gcode"]) and pl["_parsed_slice"] is None and pl_file and os.path.isfile(pl_file))
            need_gcode = bool((not skip_mesh_if_assembly) and pl["has_gcode"] and pl["_parsed_slice"] is None)
            cached_gcode_path = pl.get("_cached_gcode_path")
            skey_for_disk = self._default_slice_key_for_plate(pl) if (need_disk_check and not (pl_sess and pl_sess.is_dirty())) else None

        if pl_sess and pl_sess.is_dirty():
            pl_sess.flush_to_disk(wait=True)
            if need_disk_check:
                with self.lock:
                    pl_ref = next((x for x in self.plates if x["id"] == target_plate_id), None)
                    if pl_ref:
                        skey_for_disk = self._default_slice_key_for_plate(pl_ref)

        pre_mesh = None
        mesh_failed = False
        if need_mesh:
            try:
                pre_mesh = assembly.load(pl_file, plate_num=pl_num)
                self._ensure_mesh_poses(pre_mesh)
            except Exception:
                mesh_failed = True

        disk_hit = None
        if need_disk_check and skey_for_disk:
            try:
                disk_hit = self._lookup_disk_slice_cache(skey_for_disk)
            except Exception:
                disk_hit = None
            if disk_hit:
                cached_gcode_path = disk_hit[0]
                need_gcode = True

        pre_parsed = None
        pre_lint = None
        pre_defer_lint = False
        if need_gcode:
            try:
                gcode_src = cached_gcode_path or pl_file
                pre_parsed = gc_parser.parse(gcode_src, plate=pl_num)
                seg_est = sum(len(ld.get("segs") or ()) for ld in (pre_parsed.get("layers") or {}).values())
                if seg_est > 250_000:
                    pre_defer_lint = True
                else:
                    rep = gc_lint.lint(pre_parsed)
                    if isinstance(rep, dict):
                        rep = dict(rep)
                        rep["status"] = "ready"
                    pre_lint = rep
            except Exception:
                pre_parsed = None

        return {
            "my_sel_seq": my_sel_seq,
            "pre_mesh": pre_mesh,
            "mesh_failed": mesh_failed,
            "disk_hit": disk_hit,
            "pre_parsed": pre_parsed,
            "pre_lint": pre_lint,
            "pre_defer_lint": pre_defer_lint,
        }

    def _apply_preload_result_locked(self, target_plate_id, preload):
        pl = next((x for x in self.plates if x["id"] == target_plate_id), None)
        if pl is None:
            return None
        pre_mesh = preload["pre_mesh"]
        if pre_mesh is not None and pl["_loaded_mesh"] is None:
            pl["_loaded_mesh"] = pre_mesh
            if pl["object_count"] is None:
                pl["object_count"] = len({
                    str(p.get("object_id") or p.get("id"))
                    for p in (pre_mesh.get("parts") or [])
                })
        elif preload["mesh_failed"] and pl["_loaded_mesh"] is None:
            pl["has_mesh"] = False
        disk_hit = preload["disk_hit"]
        if disk_hit and not pl["has_gcode"]:
            pl["_cached_gcode_path"] = disk_hit[0]
            pl["_cached_cli_res"] = disk_hit[1].get("cli")
            pl["has_gcode"] = True
        pre_parsed = preload["pre_parsed"]
        if pre_parsed is not None and pl["_parsed_slice"] is None:
            pl["_parsed_slice"] = pre_parsed
            if preload["pre_defer_lint"]:
                self._schedule_background_lint(pl, pre_parsed)
            else:
                pl["_lint_report"] = preload["pre_lint"]
        return pl

    def _commit_nav_locked(
        self,
        *,
        plate_id=None,
        project_id=None,
        world=None,
        plate_view=None,
        bump_seq=True,
        bump_rev=True,
        force_activate=False,
    ):
        """Atomically commit a navigation transition under `self.lock`. Returns `(structural_changed, target_plate_id)`."""
        prev_plate = self.state.get("active_plate_id")
        prev_proj = self.state.get("active_project_id")
        prev_world = self.state.get("world")
        pl = self._resolve_target_plate_locked(plate_id=plate_id, project_id=project_id)
        if pl is None:
            self._sync_active_world_fields()
            if bump_rev:
                self._bump_state_rev_locked()
            return False, None

        if bump_seq:
            self._select_seq += 1

        target_id = pl["id"]
        target_proj = self._plate_project_id_locked(pl)
        next_world = world if world in ("print", "assembly") else prev_world
        explicit_pv = plate_view if plate_view in ("3d_model", "3d_sliced", "overlay", "2d") else None
        structural = (target_id != prev_plate) or (target_proj != prev_proj)
        need_print_rebind = bool(
            next_world == "print"
            and (
                (pl.get("has_mesh") and (self.print_loaded_mesh is None or self.print_loaded_mesh is not pl.get("_loaded_mesh")))
                or (pl.get("has_gcode") and (self.parsed_slice is None or self.parsed_slice is not pl.get("_parsed_slice")))
            )
        )

        if structural or force_activate or need_print_rebind or self.state.get("active_plate_id") is None:
            if next_world in ("print", "assembly"):
                self.state["world"] = next_world
            self._activate_plate_locked(
                target_id,
                preferred_view=explicit_pv,
                bump_rev=False,
                explicit_plate_view=explicit_pv,
            )
        else:
            if next_world != prev_world:
                self._capture_active_plate_view_locked()
                self._capture_active_assembly_view_locked()
                self.state["world"] = next_world
                self.state["selection"] = {"part_id": None, "finding_id": None, "point_mm": None}
            if explicit_pv is not None:
                self.state["plate_view"] = explicit_pv
            self._sync_active_world_fields(explicit_plate_view=explicit_pv)
            if next_world != prev_world:
                self._sync_camera_3d_from_world_locked()

        if bump_rev:
            self._bump_state_rev_locked()
        return structural, target_id

    def navigate(
        self,
        *,
        project_id=None,
        plate_id=None,
        world=None,
        plate_view=None,
        source="browser",
        sync_printer=True,
    ):
        """Canonical atomic server navigation entrypoint for project, plate, world, and plate_view switches."""
        with self.lock:
            target_pl = self._resolve_target_plate_locked(plate_id=plate_id, project_id=project_id)
            if target_pl is None:
                return self.snapshot_state()
            target_id = target_pl["id"]
            self._select_seq += 1
            my_sel_seq = self._select_seq
            eff_world = world if world in ("print", "assembly") else self.state.get("world")
            need_preload = (
                eff_world != "assembly"
                and (
                    (target_pl["has_mesh"] and target_pl["_loaded_mesh"] is None)
                    or (target_pl["has_gcode"] and target_pl["_parsed_slice"] is None)
                    or (not target_pl["has_gcode"] and target_pl["_parsed_slice"] is None and target_id != self.state.get("active_plate_id"))
                )
            )

        if sync_printer:
            self._sync_remembered_printer_for_plate(target_id)

        preload = None
        if need_preload:
            preload = self._preload_plate_off_lock(
                target_id,
                skip_mesh_if_assembly=(eff_world == "assembly"),
                my_sel_seq=my_sel_seq,
            )

        with self.lock:
            if preload is not None:
                pl_live = self._apply_preload_result_locked(target_id, preload)
                if pl_live is None or my_sel_seq != self._select_seq:
                    return self.snapshot_state()
            elif my_sel_seq != self._select_seq or not any(x["id"] == target_id for x in self.plates):
                return self.snapshot_state()
            structural, committed_pid = self._commit_nav_locked(
                plate_id=target_id,
                world=world,
                plate_view=plate_view,
                bump_seq=False,
                bump_rev=True,
            )
            st = self.snapshot_state()

        self.broadcast("loaded" if structural else "state", st)
        self._schedule_save_session(immediate=True)
        return st

    def select_plate(self, plate_id=None, project_id=None, world=None, plate_view=None):
        """Select a plate or project assembly atomically.

        Compatibility default: legacy plate-only calls (`plate_id` set, `world` omitted)
        default to `world="print"` matching prior `select_plate` behavior.
        """
        eff_world = world
        if eff_world is None and plate_id is not None:
            eff_world = "print"
        return self.navigate(
            project_id=project_id,
            plate_id=plate_id,
            world=eff_world,
            plate_view=plate_view,
            source="browser",
            sync_printer=True,
        )

    def remove_plate(self, plate_id):
        return self.remove_plates([plate_id])["state"]

    def remove_plates(self, plate_ids):
        rem_ids = [str(x) for x in (plate_ids or []) if x]
        rem_set = set(rem_ids)
        if not rem_set:
            with self.lock:
                return {"ok": True, "deleted": 0, "state": self.snapshot_state()}
        for pid in rem_set:
            self.orchestrator.cancel_slice(plate_id=pid)
        with self.lock:
            to_remove = [pl for pl in self.plates if pl["id"] in rem_set]
            if not to_remove:
                return {"ok": True, "deleted": 0, "state": self.snapshot_state()}
            # If a deleted plate shares its .3mf file with other remaining plates, also remove it from
            # the working copy so future edits on that .3mf never resurrect the deleted plate.
            # If ALL plates of a .3mf are being removed, simply drop them from memory without touching disk (I1).
            by_file = {}
            for pl in to_remove:
                by_file.setdefault(pl["file"], []).append(pl)
            touched_sessions = []
            for fpath, group in by_file.items():
                remaining_same = [x for x in self.plates if x["file"] == fpath and x["id"] not in rem_set]
                if remaining_same and fpath.lower().endswith(".3mf"):
                    sess, _ = self._ensure_plate_session_locked(group[0]["id"])
                    sess.delete_plates([pl["plate_num"] for pl in group])
                    touched_sessions.append(sess)

            was_active_removed = self.state.get("active_plate_id") in rem_set
            self.plates = [pl for pl in self.plates if pl["id"] not in rem_set]
            for pid in rem_set:
                self._manual_ams_picks.pop(pid, None)
            self.state["pins"] = [
                pin for pin in (self.state.get("pins") or [])
                if not (pin.get("mode") in ("print", "slice") and pin.get("plate_id") in rem_set)
            ]
            for sess in touched_sessions:
                self._sync_plates_after_edit_locked(sess, preferred_plate_num=None)

            fallback_pid = None
            if was_active_removed or (self.state.get("active_plate_id") and not any(x["id"] == self.state.get("active_plate_id") for x in self.plates)):
                self._select_seq += 1
                if self.plates:
                    fallback_pid = self.plates[0]["id"]
                    self._activate_plate_locked(fallback_pid, bump_rev=False)
                else:
                    self.print_loaded_mesh = None
                    self.parsed_slice = None
                    self.lint_report = None
                    self.layer_cache = {}
                    self._slice_3d_cache = None
                    self._project_assembly_cache = None
                    self.state["active_plate_id"] = None
                    self.state["active_project_id"] = None
                    self.state["print_file"] = None
                    self.state["has_slice"] = False
                    self.state["has_assembly"] = False
                    self.state["world"] = "print"
                    self.state["plate_view"] = "3d_model"
            self._sync_active_world_fields()
            self._bump_state_rev_locked()
            st = self.snapshot_state()
        if fallback_pid and self._sync_remembered_printer_for_plate(fallback_pid):
            st = self.snapshot_state()
        self.broadcast("loaded", st)
        self._schedule_save_session(immediate=True)
        return {"ok": True, "deleted": len(to_remove), "state": st}

    def plate_thumb(self, plate_id):
        with self.lock:
            pl = next((x for x in self.plates if x["id"] == plate_id), None)
            if not pl:
                return None
            empty_plate = pl.get("object_count") == 0
            fpath = pl["file"]
            pnum = pl["plate_num"]
            tfile = pl.get("thumb_file")
            obj_cnt = pl.get("object_count")
            fsig = self._file_sig(fpath)
            cached = pl.get("_generated_thumb")
            cached_sig = pl.get("_generated_thumb_sig")
            pl_sess = None if empty_plate else self._session_for_file_locked(fpath)
        if empty_plate:
            return plate_thumbs.render_empty_plate_thumb_png()
        # For working copies edited by BamBuild (not unsliced raw Bambu Studio .gcode.3mf),
        # regenerate if we haven't rendered an isometric 3D thumb yet!
        is_working = os.path.basename(fpath) == "working.3mf"
        sess_dirty = bool(pl_sess and pl_sess.is_dirty())
        xml_ov = None
        need_flush = False
        thumb_sig = fsig
        if sess_dirty:
            raw_ov = pl_sess.get_xml_overrides()
            xml_only_keys = {
                "3D/3dmodel.model",
                "Metadata/model_settings.config",
                "Metadata/project_settings.config",
                plate_ops.ASSEMBLY_META_ENTRY,
            }
            if getattr(pl_sess, "geometry_dirty", False) or any(k not in xml_only_keys for k in raw_ov):
                need_flush = True
            else:
                xml_ov = raw_ov
                try:
                    xsig = pl_sess.xml_content_sig()
                except Exception:
                    xsig = f"l{pl_sess.layout_rev}"
                thumb_sig = f"{fsig}:g{int(pl_sess.geometry_rev)}:x{xsig}"
        if cached and not need_flush and cached_sig == thumb_sig:
            return cached
        if not sess_dirty:
            raw = plate_thumbs.read_embedded_plate_thumb(fpath, plate_num=pnum, preferred_entry=tfile)
            # Serve immediately if non-working, already iso3d_v2, or a native transparent RGBA 3D thumbnail
            # (old flat-2D and v1 shadow-blob thumbnails were opaque RGB color_type=2 at PNG byte 25).
            is_rgba_png = bool(raw and len(raw) > 26 and raw[:8] == b"\x89PNG\r\n\x1a\n" and raw[25] == 6)
            if raw and (not is_working or b"iso3d_v2" in raw[:512] or is_rgba_png):
                with self.lock:
                    pl2 = next((x for x in self.plates if x["id"] == plate_id), None)
                    if pl2 is not None and pl2["file"] == fpath and pl2["plate_num"] == pnum:
                        pl2["_generated_thumb"] = raw
                        pl2["_generated_thumb_sig"] = thumb_sig
                return raw
        if need_flush:
            pl_sess.flush_to_disk(wait=True)
            with self.lock:
                fsig = self._file_sig(fpath)
                thumb_sig = fsig
        disk_key = ("plate_thumb_v3", fpath, int(pnum or 1), thumb_sig, obj_cnt)
        disk_png = plate_thumbs.disk_thumb_get(disk_key)
        if disk_png is not None:
            with self.lock:
                pl2 = next((x for x in self.plates if x["id"] == plate_id), None)
                if pl2 is not None and pl2["file"] == fpath and pl2["plate_num"] == pnum:
                    pl2["_generated_thumb"] = disk_png
                    pl2["_generated_thumb_sig"] = thumb_sig
            return disk_png

        # Singleflight deduplication + bounded render concurrency so concurrent drawer opens
        # never parse the same heavy 3MF twice or starve the Python GIL.
        wait_ev = None
        my_ev = None
        with self.lock:
            existing = self._plate_thumb_inflight.get(disk_key)
            if existing is not None:
                wait_ev = existing
            else:
                my_ev = threading.Event()
                self._plate_thumb_inflight[disk_key] = my_ev
        if wait_ev is not None:
            wait_ev.wait(timeout=30.0)
            disk_png = plate_thumbs.disk_thumb_get(disk_key)
            if disk_png is not None:
                return disk_png
            with self.lock:
                pl2 = next((x for x in self.plates if x["id"] == plate_id), None)
                if pl2 and pl2.get("_generated_thumb"):
                    return pl2["_generated_thumb"]
            return None

        png = None
        try:
            with self._thumb_render_sem:
                try:
                    png = plate_thumbs.render_plate_thumb_from_file(
                        fpath, plate_num=pnum, xml_overrides=xml_ov,
                    )
                except Exception:
                    png = (
                        (None if sess_dirty else plate_thumbs.read_embedded_plate_thumb(fpath, plate_num=pnum, preferred_entry=tfile))
                        or plate_thumbs.render_empty_plate_thumb_png()
                    )
            if png:
                plate_thumbs.disk_thumb_put(disk_key, png)
                with self.lock:
                    pl2 = next((x for x in self.plates if x["id"] == plate_id), None)
                    if pl2 is not None and pl2["file"] == fpath and pl2["plate_num"] == pnum:
                        pl2["_generated_thumb"] = png
                        pl2["_generated_thumb_sig"] = thumb_sig
        finally:
            with self.lock:
                if self._plate_thumb_inflight.get(disk_key) is my_ev:
                    self._plate_thumb_inflight.pop(disk_key, None)
            if my_ev is not None:
                my_ev.set()
        return png

    def open_file(self, path, mode=None, plate=None, world=None, append_plate=None, activate=True,
                  plate_id=None, source_file=None, project_name=None, resume_working=True):
        raw_ap = os.path.abspath(os.path.expanduser(path))
        if not os.path.exists(raw_ap):
            raise FileNotFoundError("file not found: %s" % raw_ap)
        canonical_src = os.path.abspath(os.path.expanduser(source_file)) if source_file else raw_ap
        ap = raw_ap
        recovery_warning = None

        # Always resume a persisted working.3mf across EVERY world (print AND assembly) when resume_working=True,
        # so reopening an edited .3mf into Assembly never overwrites working.3mf or drops undo history!
        if (
            resume_working
            and ap.lower().endswith(".3mf")
            and os.path.basename(ap) != "working.3mf"
        ):
            _, det_wp = plate_ops.working_copy_path_for_source(canonical_src)
            if det_wp != ap and os.path.isfile(det_wp):
                try:
                    plate_ops.recover_pending_journal(det_wp)
                    threemf.validate_3mf_zip(det_wp)
                    ap = det_wp
                except OSError as exc:
                    recovery_warning = (
                        "Could not finalize crash recovery (disk full or I/O error: %s). "
                        "Opened original file; unsaved edits remain preserved in the recovery journal."
                    ) % exc
                    sys.stderr.write("[server] journal recovery OSError for %s: %s\n" % (det_wp, exc))
                    ap = raw_ap
                except Exception:
                    ap = raw_ap

        if ap.lower().endswith(".3mf"):
            try:
                plate_ops.recover_pending_journal(ap)
            except OSError as exc:
                recovery_warning = (
                    "Could not finalize crash recovery (disk full or I/O error: %s). "
                    "Opened original file; unsaved edits remain preserved in the recovery journal."
                ) % exc
                sys.stderr.write("[server] journal recovery OSError for %s: %s\n" % (ap, exc))
            except Exception as exc:
                sys.stderr.write("[server] journal recovery warning for %s: %s\n" % (ap, exc))
            threemf.validate_3mf_zip(ap)
            if not recovery_warning and plate_ops.has_persisted_undo_history(ap):
                with self.lock:
                    src_k = canonical_src if canonical_src != ap else self.plate_source_map.get(ap, ap)
                    if src_k not in self.plate_sessions:
                        try:
                            sess = plate_ops.PlateWorkingSession(ap, on_save_state_change=self._on_plate_save_state_change)
                            self.plate_sessions[src_k] = sess
                            self.plate_source_map[sess.working_path] = src_k
                        except Exception as exc:
                            sys.stderr.write("[server] undo history restore warning for %s: %s\n" % (ap, exc))
            elif canonical_src != ap:
                with self.lock:
                    self.plate_source_map[ap] = canonical_src
        has_slice, has_asm = _detect_capabilities(ap)
        if not has_slice and not has_asm:
            raise ValueError("unsupported file or empty 3MF: %s" % ap)

        inspected = assembly.inspect_3mf_plates(ap) if ap.lower().endswith(".3mf") else []
        want_mode = (mode or "").lower()
        want_world = (world or "").lower()
        is_gltf = ap.lower().endswith((".glb", ".gltf"))
        if want_world not in ("assembly", "print"):
            if is_gltf:
                want_world = "assembly"
            elif want_mode == "slice" or has_slice or len(inspected) > 1 or bool(append_plate):
                want_world = "print"
            else:
                want_world = "assembly"
        if want_world == "assembly" and not has_asm:
            want_world = "print"

        # Resolve omitted append_plate=None AFTER world inference:
        # assembly opens preserve existing open projects by default; print opens replace unless append_plate=True.
        eff_append = (want_world == "assembly") if append_plate is None else bool(append_plate)

        # Every opened file (.3mf, .stl, .obj, .glb, .gltf, STL dir) registers as a standard Project in self.plates.
        plate_specs = inspected or [{
            "plate_num": 1,
            "name": os.path.splitext(os.path.basename(canonical_src))[0],
            "object_ids": None,
            "has_gcode": has_slice,
            "gcode_file": None,
            "thumb_file": None,
            "prediction_s": None,
            "weight_g": None,
            "object_count": None,
        }]

        proj_id = self._project_id_for_source(canonical_src)
        with self.lock:
            if not eff_append:
                self.plates = []
            if project_name:
                self.project_names[proj_id] = str(project_name).strip()
            used_ids = {x["id"] for x in self.plates}
            added_ids = []
            for ps in plate_specs:
                existing = next(
                    (
                        x for x in self.plates
                        if (x["file"] == ap or self._plate_source_file_locked(x) == canonical_src)
                        and x["plate_num"] == ps["plate_num"]
                    ),
                    None,
                )
                if existing is not None:
                    added_ids.append(existing["id"])
                    continue
                if plate_id and (plate is None or int(plate) == int(ps["plate_num"])) and plate_id not in used_ids:
                    pid = str(plate_id)
                else:
                    pid = self._make_plate_id(ap, ps["plate_num"], existing_ids=used_ids)
                used_ids.add(pid)
                self.plates.append({
                    "id": pid,
                    "project_id": proj_id,
                    "source_file": canonical_src,
                    "file": ap,
                    "plate_num": ps["plate_num"],
                    "name": ps["name"],
                    "has_gcode": bool(ps["has_gcode"]),
                    "has_mesh": has_asm,
                    "thumb_file": ps.get("thumb_file"),
                    "prediction_s": ps.get("prediction_s"),
                    "weight_g": ps.get("weight_g"),
                    "object_count": ps.get("object_count"),
                    "_base_file_sig": self._file_sig(canonical_src) or self._file_sig(ap),
                    "_loaded_mesh": None,
                    "_parsed_slice": None,
                    "_lint_report": None,
                    "_layer_cache": {},
                    "_slice_3d_cache": None,
                })
                added_ids.append(pid)

            # Restore any pins stashed when this project was previously closed
            stashed = self.stashed_project_pins.pop(proj_id, None)
            if stashed:
                existing_pin_ids = {p.get("id") for p in (self.state.get("pins") or [])}
                proj_plates = [x for x in self.plates if self._plate_project_id_locked(x) == proj_id]
                for sp in stashed:
                    if sp.get("id") in existing_pin_ids:
                        continue
                    sp_copy = dict(sp)
                    pn = sp_copy.get("plate_num")
                    match_pl = next((x for x in proj_plates if x["plate_num"] == pn), None) or (proj_plates[0] if proj_plates else None)
                    if match_pl:
                        sp_copy["plate_id"] = match_pl["id"]
                        sp_copy["plate_file"] = match_pl["file"]
                        sp_copy["plate_num"] = match_pl["plate_num"]
                        sp_copy["project_id"] = proj_id
                    self.state["pins"].append(sp_copy)
                    existing_pin_ids.add(sp_copy.get("id"))

            if not self._restoring:
                proj_pl_count = sum(1 for x in self.plates if self._plate_project_id_locked(x) == proj_id)
                first_name = plate_specs[0].get("name") if plate_specs else ""
                disp_name = self._project_display_name_locked(proj_id, canonical_src, fallback_plate_name=first_name)
                self._record_recent_project_locked(canonical_src, name=disp_name, plate_count=proj_pl_count)

            target_id = added_ids[0] if added_ids else (self.plates[0]["id"] if self.plates else None)
            if plate is not None:
                match = next((x["id"] for x in self.plates if (x["file"] == ap or self._plate_source_file_locked(x) == canonical_src) and x["plate_num"] == int(plate)), None)
                if match:
                    target_id = match

            if want_mode == "slice":
                pref_view = "2d"
            else:
                target_pl = next((x for x in self.plates if x["id"] == target_id), None)
                pref_view = "3d_sliced" if (target_pl and target_pl["has_gcode"]) else "3d_model"

            if not self._restoring or recovery_warning:
                self.state["recovery_warning"] = recovery_warning
            if not activate:
                return None

            self._commit_nav_locked(
                plate_id=target_id,
                world=want_world,
                plate_view=pref_view,
                bump_seq=True,
                bump_rev=True,
                force_activate=True,
            )
            st = self.snapshot_state()
        if self._sync_remembered_printer_for_plate(target_id):
            st = self.snapshot_state()
        self.broadcast("loaded", st)
        self._schedule_save_session(immediate=True)
        return st

    def _resolve_project_id_locked(self, project_id=None):
        pid = str(project_id or "").strip()
        if pid:
            return pid
        active_pid = str(self.state.get("assembly_project_id") or "").strip()
        if active_pid:
            return active_pid
        ap = self.state.get("active_plate_id")
        if ap:
            pl = next((x for x in self.plates if x.get("id") == ap), None)
            if pl is not None:
                return str(self._plate_project_id_locked(pl) or "").strip()
        return ""

    def close_project(self, project_id=None):
        """Close all plates of a project cleanly: flush working edits, stash its pins, keep files on disk."""
        with self.lock:
            pid = self._resolve_project_id_locked(project_id)
            if not pid:
                raise ValueError("project_id required")
            proj_plates = [pl for pl in self.plates if self._plate_project_id_locked(pl) == pid]
            if not proj_plates:
                return {"ok": True, "closed": 0, "state": self.snapshot_state()}
            plate_ids = {pl["id"] for pl in proj_plates}
            src_file = self._plate_source_file_locked(proj_plates[0])
            work_file = proj_plates[0]["file"]
            sess = self._session_for_file_locked(work_file)
            disp_name = self._project_display_name_locked(pid, src_file, fallback_plate_name=proj_plates[0].get("name") or "")
            pl_count = len(proj_plates)

        # Flush any dirty XML edits to working.3mf BEFORE removing plates so zero edits are lost!
        if sess is not None and sess.is_dirty():
            sess.flush_to_disk(wait=True)
        for pl_id in plate_ids:
            self.orchestrator.cancel_slice(plate_id=pl_id)

        with self.lock:
            # Stash pins belonging to this project so they are hidden while closed and restored on reopen
            keep_pins = []
            stash_pins = list(self.stashed_project_pins.get(pid) or [])
            stash_ids = {p.get("id") for p in stash_pins}
            for pin in (self.state.get("pins") or []):
                belongs = (
                    pin.get("mode") in ("print", "slice")
                    and (pin.get("plate_id") in plate_ids or pin.get("project_id") == pid)
                )
                if belongs:
                    if pin.get("id") not in stash_ids:
                        p_copy = dict(pin)
                        p_copy["project_id"] = pid
                        stash_pins.append(p_copy)
                        stash_ids.add(pin.get("id"))
                else:
                    keep_pins.append(pin)
            if stash_pins:
                self.stashed_project_pins[pid] = stash_pins
            self.state["pins"] = keep_pins

            self._record_recent_project_locked(src_file, name=disp_name, plate_count=pl_count)

            was_active = self.state.get("active_plate_id") in plate_ids
            self.plates = [pl for pl in self.plates if pl["id"] not in plate_ids]
            for pl_id in plate_ids:
                self._manual_ams_picks.pop(pl_id, None)

            if was_active or (self.state.get("active_plate_id") and not any(x["id"] == self.state.get("active_plate_id") for x in self.plates)):
                self._select_seq += 1
                if self.plates:
                    self._activate_plate_locked(self.plates[0]["id"], bump_rev=False)
                else:
                    self.print_loaded_mesh = None
                    self.parsed_slice = None
                    self.lint_report = None
                    self.layer_cache = {}
                    self._slice_3d_cache = None
                    self._project_assembly_cache = None
                    self.state["active_plate_id"] = None
                    self.state["active_project_id"] = None
                    self.state["print_file"] = None
                    self.state["has_slice"] = False
                    self.state["has_assembly"] = False
                    self.state["world"] = "print"
                    self.state["plate_view"] = "3d_model"
            # Prune closed project AFTER fallback activation so _capture_active_assembly_view_locked
            # cannot re-insert the closed project's view state!
            self.project_assembly_views.pop(pid, None)
            self._project_last_plate_id.pop(pid, None)
            self._sync_active_world_fields()
            self._bump_state_rev_locked()
            st = self.snapshot_state()
        self.broadcast("loaded", st)
        self._schedule_save_session(immediate=True)
        return {"ok": True, "closed": len(plate_ids), "project_id": pid, "state": st}

    def revert_project(self, project_id=None):
        """Discard working copy edits for a project and reload cleanly from its untouched source file."""
        with self.lock:
            pid = self._resolve_project_id_locked(project_id)
            if not pid:
                raise ValueError("project_id required")
            proj_plates = [pl for pl in self.plates if self._plate_project_id_locked(pl) == pid]
            if not proj_plates:
                raise KeyError("project not found: %s" % pid)
            src_file = self._plate_source_file_locked(proj_plates[0])
            work_file = proj_plates[0]["file"]
            if not src_file or not os.path.isfile(src_file):
                raise FileNotFoundError("original source file not found: %s" % src_file)
            if src_file == work_file:
                return {"ok": True, "reverted": False, "state": self.snapshot_state()}
            plate_ids = {pl["id"] for pl in proj_plates}
            sess = self.plate_sessions.pop(src_file, None)
            if sess is not None:
                self.plate_source_map.pop(sess.working_path, None)
            self.plate_source_map.pop(work_file, None)
            self._project_assembly_cache = None
        for pl_id in plate_ids:
            self.orchestrator.cancel_slice(plate_id=pl_id)
        plate_ops.clear_working_copy_for_source(src_file)
        with self.lock:
            self.plates = [pl for pl in self.plates if pl["id"] not in plate_ids]
            self._project_assembly_cache = None
        st = self.open_file(src_file, world="print", append_plate=bool(self.plates), activate=True, resume_working=False)
        return {"ok": True, "reverted": True, "project_id": pid, "state": st}

    def rename_project(self, project_id, name):
        clean = str(name or "").strip()[:80]
        if not clean:
            raise ValueError("project_id and name required")
        with self.lock:
            pid = self._resolve_project_id_locked(project_id)
            if not pid:
                raise ValueError("project_id and name required")
            self.project_names[pid] = clean
            for r in self.recent_projects:
                if r.get("project_id") == pid:
                    r["name"] = clean
            self._sync_active_world_fields()
            self._bump_state_rev_locked()
            st = self.snapshot_state()
        self.broadcast("state", st)
        self._schedule_save_session(immediate=True)
        return {"ok": True, "project_id": pid, "name": clean, "state": st}

    def list_recent_projects(self):
        return session_store.list_recent_projects(self)

    def remove_recent_project(self, path):
        return session_store.remove_recent_project(self, path)

    def _fs_presets(self):
        return session_store.fs_presets()

    def validate_host_path(self, path, purpose="read"):
        """Validate a host filesystem path against the strict allow/deny policy."""
        return validate_host_path(path, purpose=purpose)

    def fs_list(self, raw_path=None):
        return session_store.fs_list(self, raw_path=raw_path)

    def fs_list_favorites(self):
        return session_store.fs_list_favorites(self)

    def fs_add_favorite(self, raw_path, label=None):
        return session_store.fs_add_favorite(self, raw_path, label=label)

    def fs_remove_favorite(self, raw_path):
        return session_store.fs_remove_favorite(self, raw_path)

    def update_state(self, patch, source="agent"):
        req_plate = patch.get("plate_id")
        req_proj = patch.get("project_id")
        req_world = patch.get("world")
        req_pv = patch.get("plate_view")
        if "mode" in patch and patch["mode"] == "slice" and req_world is None and req_pv is None:
            req_world = "print"
            req_pv = "2d"

        # If navigation targets another plate (or switches into Print on an uncached plate),
        # validate browser scope FIRST, then reserve _select_seq under lock and preload off-lock BEFORE the single atomic commit!
        preload = None
        preload_target_id = None
        my_sel_seq = None
        for_plate = patch.get("for_plate_id")
        for_project = patch.get("for_project_id")
        for_world = patch.get("for_world")
        is_browser = (source == "browser")
        if req_plate or req_proj or req_world == "print":
            with self.lock:
                stale_pre_scope = bool(
                    is_browser and not req_plate and not req_proj and (
                        (for_plate and self.state.get("active_plate_id") and for_plate != self.state.get("active_plate_id"))
                        or (for_project and self.state.get("active_project_id") and for_project != self.state.get("active_project_id"))
                        or (for_world and self.state.get("world") and for_world != self.state.get("world"))
                    )
                )
                t_pl = None
                if not stale_pre_scope:
                    try:
                        t_pl = self._resolve_target_plate_locked(plate_id=req_plate, project_id=req_proj)
                    except KeyError:
                        t_pl = None
                eff_w = req_world if req_world in ("print", "assembly") else self.state.get("world")
                if t_pl is not None and eff_w != "assembly" and (
                    (t_pl["has_mesh"] and t_pl["_loaded_mesh"] is None)
                    or (t_pl["has_gcode"] and t_pl["_parsed_slice"] is None)
                    or (t_pl["id"] != self.state.get("active_plate_id") and not t_pl["has_gcode"] and t_pl["_parsed_slice"] is None)
                ):
                    preload_target_id = t_pl["id"]
                    self._select_seq += 1
                    my_sel_seq = self._select_seq
            if preload_target_id:
                preload = self._preload_plate_off_lock(
                    preload_target_id,
                    skip_mesh_if_assembly=False,
                    my_sel_seq=my_sel_seq,
                )

        plate_switched = False
        switched_pid = None
        with self.lock:
            if preload is not None and preload_target_id:
                pl_live = self._apply_preload_result_locked(preload_target_id, preload)
                if pl_live is None or my_sel_seq != self._select_seq:
                    return self.snapshot_state()

            allowed = (
                "layer", "seg_in_layer", "color_mode",
                "show_ghost", "show_seams", "show_travels", "below_mode", "top_2d", "gcode_open",
                "viewport_2d", "camera_3d", "camera_assembly", "camera_print", "view_3d",
                "explode", "hidden_parts", "selection", "focus", "palette", "note",
            )
            changed = False
            for_plate = patch.get("for_plate_id")
            for_project = patch.get("for_project_id")
            for_world = patch.get("for_world")
            is_browser = (source == "browser")
            stale_plate_patch = bool(
                is_browser and for_plate and self.state.get("active_plate_id")
                and for_plate != self.state.get("active_plate_id")
            )
            stale_project_patch = bool(
                is_browser and for_project and self.state.get("active_project_id")
                and for_project != self.state.get("active_project_id")
            )
            stale_world_patch = bool(
                is_browser and for_world and self.state.get("world")
                and for_world != self.state.get("world")
            )
            stale_browser_scope = stale_plate_patch or stale_project_patch or stale_world_patch

            has_nav_keys = any(k in patch for k in ("plate_id", "project_id", "world", "plate_view", "mode"))
            explicit_pv = None
            # Reject stale implicit browser nav patches (e.g. delayed plate_view/world push from an older plate/project/world)
            # BEFORE touching _commit_nav_locked or bumping _select_seq!
            if has_nav_keys and not (is_browser and not req_plate and not req_proj and stale_browser_scope):
                nav_pv = req_pv
                if nav_pv in ("3d_model", "3d_sliced", "overlay", "2d"):
                    explicit_pv = nav_pv
                try:
                    structural, committed_pid = self._commit_nav_locked(
                        plate_id=req_plate,
                        project_id=req_proj,
                        world=req_world,
                        plate_view=nav_pv,
                        bump_seq=(preload is None),
                        bump_rev=False,
                    )
                    if structural:
                        plate_switched = True
                        switched_pid = committed_pid
                    changed = True
                except KeyError:
                    pass
                # Re-evaluate staleness against the post-nav target if nav wasn't rejected
                stale_plate_patch = bool(
                    is_browser and for_plate and self.state.get("active_plate_id")
                    and for_plate != self.state.get("active_plate_id")
                )
                stale_project_patch = bool(
                    is_browser and for_project and self.state.get("active_project_id")
                    and for_project != self.state.get("active_project_id")
                )
                stale_world_patch = bool(
                    is_browser and for_world and self.state.get("world")
                    and for_world != self.state.get("world")
                )

            for k in allowed:
                if k not in patch:
                    continue
                if is_browser:
                    if k in self._PLATE_VIEW_KEYS and (stale_plate_patch or stale_world_patch):
                        continue
                    if k in self._ASSEMBLY_VIEW_KEYS and (stale_project_patch or stale_world_patch):
                        continue
                    if k == "camera_3d" and (stale_plate_patch or stale_project_patch or stale_world_patch):
                        continue
                if k == "focus" and isinstance(patch[k], dict):
                    self._focus_seq += 1
                    fobj = dict(patch[k])
                    fobj["seq"] = self._focus_seq
                    self.state["focus"] = fobj
                    changed = True
                elif k == "palette" and isinstance(patch[k], dict):
                    merged = dict(self.state["palette"])
                    for pid, spec in patch[k].items():
                        if isinstance(spec, dict):
                            cur = dict(merged.get(pid) or {})
                            if "hex" in spec or "color_hex" in spec:
                                cur["hex"] = filaments.normalize_hex(spec.get("hex") or spec.get("color_hex"))
                            for sk in ("name", "finish", "filament", "color_name", "type_label", "brand", "material", "ams_slot"):
                                if sk in spec:
                                    cur[sk] = spec[sk]
                            merged[pid] = cur
                    self.state["palette"] = merged
                    changed = True
                elif k == "selection" and isinstance(patch[k], dict):
                    sel = dict(self.state["selection"])
                    sel.update(patch[k])
                    self.state["selection"] = sel
                    changed = True
                elif k == "viewport_2d" and isinstance(patch[k], dict):
                    vp = dict(self.state["viewport_2d"])
                    vp.update(patch[k])
                    self.state["viewport_2d"] = vp
                    changed = True
                elif k in ("camera_3d", "camera_assembly", "camera_print") and isinstance(patch[k], dict):
                    cam = dict(self.state[k])
                    cam.update(patch[k])
                    self.state[k] = cam
                    cur_w = self.state.get("world")
                    if k == "camera_3d":
                        wk = "camera_print" if cur_w == "print" else "camera_assembly"
                        wcam = dict(self.state[wk])
                        wcam.update(patch[k])
                        self.state[wk] = wcam
                    elif (k == "camera_print" and cur_w == "print") or (k == "camera_assembly" and cur_w == "assembly"):
                        # Reverse camera_3d compatibility mirror so subsequent same-target SSE broadcasts
                        # and headless /api/see renders keep the user's live camera.
                        self.state["camera_3d"] = json.loads(json.dumps(cam))
                    changed = True
                else:
                    self.state[k] = patch[k]
                    changed = True
            if changed:
                self._sync_active_world_fields(explicit_plate_view=explicit_pv)
                self._bump_state_rev_locked()
            st = self.snapshot_state()
        if plate_switched and switched_pid and self._sync_remembered_printer_for_plate(switched_pid):
            st = self.snapshot_state()
        if changed:
            self._schedule_save_session(immediate=False)
        if changed and source != "browser":
            self.broadcast("loaded" if plate_switched else "state", st)
        return st

    def focus_view(self, body):
        """High-level agent director: switch world/plate/layer/view and smoothly zoom the user to a target."""
        patch = {}
        focus = dict(body.get("focus") or {})
        for fk in ("finding_id", "part_id", "part_name", "point", "bbox", "z", "radius", "view_dir",
                   "seg", "move", "seam", "seam_index", "layer",
                   "view_preset", "panel", "printer_id", "pin_id", "hud_visible", "camera_3d"):
            if fk in body and fk not in focus:
                focus[fk] = body[fk]
        if "move" in focus and "seg" not in focus:
            focus["seg"] = focus["move"]

        for sk in ("world", "plate_id", "plate_view", "layer", "seg_in_layer", "color_mode",
                   "show_seams", "below_mode", "top_2d", "gcode_open", "explode", "camera_3d", "note"):
            if sk in body:
                patch[sk] = body[sk]
        if "seg" in focus and "seg_in_layer" not in patch:
            patch["seg_in_layer"] = int(focus["seg"])
        if focus.get("seam"):
            patch.setdefault("show_seams", True)

        if "world" not in patch:
            if focus.get("part_id") or focus.get("part_name"):
                patch["world"] = "assembly"
            elif any(k in focus for k in ("finding_id", "layer", "seg", "seam", "bbox")):
                patch["world"] = "print"
                if self.parsed_slice:
                    patch.setdefault("plate_view", "3d_sliced")
        patch["focus"] = focus
        return self.update_state(patch, source="agent")

    def add_pin(self, pin_data):
        with self.lock:
            self._pin_seq += 1
            target_pid = pin_data.get("plate_id") or self.state.get("active_plate_id")
            target_pl = next((x for x in self.plates if x["id"] == target_pid), None) if target_pid else None
            mode = pin_data.get("mode") or self.state["mode"]
            pin_pv = pin_data.get("plate_view")
            if mode in ("print", "slice"):
                if pin_pv not in ("3d_model", "3d_sliced"):
                    if mode == "slice" or pin_data.get("layer") is not None:
                        pin_pv = "3d_sliced"
                    else:
                        pin_pv = "3d_sliced" if self.state.get("plate_view") == "3d_sliced" else "3d_model"
                pin_layer = pin_data.get("layer") if pin_pv == "3d_sliced" else None
                if pin_pv == "3d_sliced" and pin_layer is None and "layer" not in pin_data:
                    pin_layer = self.state.get("layer")
                pin_seg = pin_data.get("seg_in_layer") if pin_pv == "3d_sliced" else None
            else:
                pin_pv = None
                pin_layer = None
                pin_seg = None

            raw_cam = pin_data.get("camera")
            pin_cam = None
            if (
                isinstance(raw_cam, dict)
                and isinstance(raw_cam.get("pos"), list) and len(raw_cam["pos"]) == 3
                and isinstance(raw_cam.get("target"), list) and len(raw_cam["target"]) == 3
            ):
                try:
                    pin_cam = {
                        "pos": [round(float(v), 2) for v in raw_cam["pos"]],
                        "target": [round(float(v), 2) for v in raw_cam["target"]],
                        "fov": round(float(raw_cam.get("fov") or 38), 2),
                    }
                except (TypeError, ValueError):
                    pin_cam = None

            pin = {
                "id": "P%d" % self._pin_seq,
                "author": pin_data.get("author") or "human",
                "mode": mode,
                "project_id": (
                    self._plate_project_id_locked(target_pl)
                    if target_pl
                    else (pin_data.get("project_id") or (self.state.get("assembly_project_id") if mode == "assembly" else None))
                ),
                "plate_id": target_pid,
                "plate_file": target_pl["file"] if target_pl else pin_data.get("plate_file"),
                "plate_num": target_pl["plate_num"] if target_pl else pin_data.get("plate_num"),
                "plate_name": (target_pl.get("name") or "") if target_pl else str(pin_data.get("plate_name") or ""),
                "plate_view": pin_pv,
                "layer": pin_layer,
                "seg_in_layer": pin_seg,
                "x": pin_data.get("x"),
                "y": pin_data.get("y"),
                "z": pin_data.get("z"),
                "nx": pin_data.get("nx"),
                "ny": pin_data.get("ny"),
                "nz": pin_data.get("nz"),
                "camera": pin_cam,
                "part_id": pin_data.get("part_id"),
                "part_name": str(pin_data.get("part_name") or ""),
                "side": str(pin_data.get("side") or ""),
                "title": str(pin_data.get("title") or ""),
                "note": str(pin_data.get("note") or ""),
                "comments": list(pin_data.get("comments") or ()),
                "resolved": bool(pin_data.get("resolved", False)),
                "at": time.strftime("%H:%M:%S"),
            }
            self.state["pins"].append(pin)
            self._sync_active_world_fields()
            self._bump_state_rev_locked()
            st = self.snapshot_state()
        self._schedule_save_session(immediate=True)
        self.broadcast("state", st)
        return pin

    def update_pin(self, pin_id, patch):
        with self.lock:
            target = None
            for p in self.state["pins"]:
                if p["id"] == pin_id:
                    target = p
                    break
            if target is None:
                return None, self.snapshot_state()
            for k in ("title", "note", "side", "part_name"):
                if k in patch:
                    target[k] = str(patch[k] or "")
            if "resolved" in patch:
                target["resolved"] = bool(patch["resolved"])
            if "part_id" in patch:
                target["part_id"] = patch["part_id"]
            for k in ("x", "y", "z"):
                if k in patch:
                    v = patch[k]
                    target[k] = None if v is None else round(float(v), 3)
            for k in ("nx", "ny", "nz"):
                if k in patch:
                    v = patch[k]
                    target[k] = None if v is None else round(float(v), 4)
            if "plate_view" in patch and patch["plate_view"] in ("3d_model", "3d_sliced", None):
                target["plate_view"] = patch["plate_view"]
            if "layer" in patch:
                v = patch["layer"]
                target["layer"] = None if v is None else int(v)
            if "seg_in_layer" in patch:
                v = patch["seg_in_layer"]
                target["seg_in_layer"] = None if v is None else int(v)
            if "camera" in patch:
                raw_cam = patch["camera"]
                if raw_cam is None:
                    target["camera"] = None
                elif (
                    isinstance(raw_cam, dict)
                    and isinstance(raw_cam.get("pos"), list) and len(raw_cam["pos"]) == 3
                    and isinstance(raw_cam.get("target"), list) and len(raw_cam["target"]) == 3
                ):
                    try:
                        target["camera"] = {
                            "pos": [round(float(v), 2) for v in raw_cam["pos"]],
                            "target": [round(float(v), 2) for v in raw_cam["target"]],
                            "fov": round(float(raw_cam.get("fov") or 38), 2),
                        }
                    except (TypeError, ValueError):
                        pass
            self._bump_state_rev_locked()
            st = self.snapshot_state()
        self._schedule_save_session(immediate=True)
        self.broadcast("state", st)
        return dict(target), st

    def add_pin_comment(self, pin_id, text, author="agent"):
        """Append a threaded comment to an existing pin and broadcast updated state."""
        txt = str(text or "").strip()
        if not txt:
            raise ValueError("comment text is required")
        with self.lock:
            target = next((p for p in self.state["pins"] if p["id"] == pin_id), None)
            if target is None:
                return None, None, self.snapshot_state()
            comments = list(target.get("comments") or ())
            comment = {
                "id": "C%d" % (len(comments) + 1),
                "author": str(author or "agent"),
                "text": txt,
                "at": time.strftime("%H:%M:%S"),
            }
            comments.append(comment)
            target["comments"] = comments
            self._bump_state_rev_locked()
            st = self.snapshot_state()
        self._schedule_save_session(immediate=True)
        self.broadcast("state", st)
        return comment, dict(target), st

    def delete_pin(self, pin_id):
        with self.lock:
            before = len(self.state["pins"])
            self.state["pins"] = [p for p in self.state["pins"] if p["id"] != pin_id]
            if len(self.state["pins"]) != before:
                self._sync_active_world_fields()
                self._bump_state_rev_locked()
            st = self.snapshot_state()
        self.broadcast("state", st)
        self._schedule_save_session(immediate=False)
        return st

    def slice_meta(self, plate_id=None):
        with self.lock:
            if plate_id:
                pl = next((x for x in self.plates if x["id"] == plate_id), None)
                if not pl:
                    return None
                p = pl.get("_parsed_slice")
                rep = pl.get("_lint_report")
                out_pid = pl["id"]
            else:
                pl = next((x for x in self.plates if x["id"] == self.state.get("active_plate_id")), None)
                p = self.parsed_slice
                rep = self.lint_report
                out_pid = self.state.get("active_plate_id")
            pt_info = self._prime_tower_for_plate_locked(pl) if pl else None
        meta = slice_stream.build_slice_meta(p, rep=rep, plate_id=out_pid)
        if meta is not None and pt_info is not None:
            meta["prime_tower"] = pt_info
        return meta

    def slice_layer_payload(self, layer_num, include_support=False):
        with self.lock:
            p = self.parsed_slice
            if not p or layer_num not in p["layers"]:
                return None
            ck = (layer_num, bool(include_support))
            if ck in self.layer_cache:
                return self.layer_cache[ck]
        payload = slice_stream.build_slice_layer_payload(p, layer_num, include_support=include_support)
        if payload is not None:
            with self.lock:
                if self.parsed_slice is p:
                    self.layer_cache[ck] = payload
        return payload

    def slice_layer_gcode(self, layer_num):
        """Return annotated raw G-code lines for `layer_num` synced with segment progression indices."""
        with self.lock:
            p = self.parsed_slice
            if not p or layer_num not in p["layers"]:
                return None
            pl = next((x for x in self.plates if x["id"] == self.state.get("active_plate_id")), None)
            gidx = pl.get("_gcode_index") if pl else None
            if gidx is None:
                gidx = gc_parser.build_layer_gcode_index(p["file"], plate=p["plate"])
                if pl is not None:
                    pl["_gcode_index"] = gidx
            res = gc_parser.extract_layer_gcode(gidx, layer_num)
            res["z"] = p["layers"][layer_num]["z"]
            return res

    def slice_3d_payload(self, plate_id=None):
        """Pack all sliced extrusion segments and 3D seam markers across all layers into a compact binary buffer.

        Runs heavy simplification & packing outside `self.lock` (under `_slice_3d_build_lock`) so rapid
        plate switching, thumbnails, and `/api/state` stay instant even while packing millions of segments.
        """
        with self.lock:
            if plate_id and plate_id != self.state.get("active_plate_id"):
                pl = next((x for x in self.plates if x["id"] == plate_id), None)
                return pl.get("_slice_3d_cache") if pl else None
            p = self.parsed_slice
            if not p:
                return None
            if self._slice_3d_cache is not None:
                return self._slice_3d_cache
            target_pl_id = self.state.get("active_plate_id")
            mesh_bbox = list(self.print_loaded_mesh["bbox"]) if (self.print_loaded_mesh and self.print_loaded_mesh.get("bbox")) else None

        with self._slice_3d_build_lock:
            with self.lock:
                if self.parsed_slice is p and self._slice_3d_cache is not None:
                    return self._slice_3d_cache
                tpl = next((x for x in self.plates if x["id"] == target_pl_id), None) if target_pl_id else None
                if tpl is not None and tpl.get("_parsed_slice") is p and tpl.get("_slice_3d_cache") is not None:
                    return tpl["_slice_3d_cache"]

            gfile = p.get("file") or ""
            blob, ranges_out, simplified = slice_stream.pack_slice_3d(
                p,
                mesh_bbox=mesh_bbox,
                include_seams=True,
                cache_dir=self._slice_disk_cache_dir(),
                file_sig=self._file_sig(gfile),
                save_disk_cache=True,
            )
            with self.lock:
                tpl = next((x for x in self.plates if x["id"] == target_pl_id), None) if target_pl_id else None
                if tpl is not None and tpl.get("_parsed_slice") is p:
                    tpl["_slice_3d_cache"] = blob
                    tpl["_slice_3d_ranges"] = ranges_out
                if self.parsed_slice is p:
                    self._slice_3d_ranges = ranges_out
                    self._slice_3d_cache = blob
                    self._region_grid = None
                    self._region_grid_slice_id = id(p)
            if simplified:
                # Warm the 16x16x16 spatial region index in the background so zoom-in raw patches respond fast!
                threading.Thread(target=self._ensure_region_grid, args=(p,), daemon=True).start()
            return blob

    def _ensure_region_grid(self, p=None):
        """Build (or return cached) 16x16x16 3D brick spatial index for per-ray surface-hugging patches."""
        if p is None:
            p = self.parsed_slice
        if not p or not p.get("layer_nums"):
            return None
        pid = id(p)
        cached = getattr(self, "_region_grid", None)
        if cached is not None and getattr(self, "_region_grid_slice_id", None) == pid:
            return cached
        with self._region_grid_lock:
            cached = getattr(self, "_region_grid", None)
            if cached is not None and getattr(self, "_region_grid_slice_id", None) == pid:
                return cached
            grid = slice_stream.ensure_region_grid(p)
            if self.parsed_slice is p:
                self._region_grid = grid
                self._region_grid_slice_id = pid
            return grid

    def slice_layer_3d_payload(self, layer_num):
        """Pack 100% raw unsimplified segments for a single active layer (used when full stack is simplified)."""
        with self.lock:
            p = self.parsed_slice
            if not p or layer_num not in p["layers"]:
                return None
            active_pl = next((x for x in self.plates if x["id"] == self.state.get("active_plate_id")), None)
            ranges = (active_pl.get("_slice_3d_ranges") if active_pl else None) or getattr(self, "_slice_3d_ranges", None)
        return slice_stream.build_slice_layer_3d_payload(p, layer_num, ranges=ranges)

    def slice_region_3d_payload(
        self, x0, y0, x1, y1, lmin=0, lmax=999999, max_segs=240000,
        include_interior=True, cam_pos=None, cam_dir=None, overlap_mm=3.2,
        cam_right=None, cam_up=None, fov_deg=None, aspect=None, cam_near=0.0,
    ):
        """Pack per-ray surface-hugging high-detail segments into a 16x16x16 masked patch."""
        with self.lock:
            p = self.parsed_slice
            if not p or not p.get("layer_nums"):
                return None
            active_pl = next((x for x in self.plates if x["id"] == self.state.get("active_plate_id")), None)
            ranges = (active_pl.get("_slice_3d_ranges") if active_pl else None) or getattr(self, "_slice_3d_ranges", None)
        grid = self._ensure_region_grid(p)
        return slice_stream.build_slice_region_3d_payload(
            p, grid, x0, y0, x1, y1,
            lmin=lmin, lmax=lmax, max_segs=max_segs,
            include_interior=include_interior,
            cam_pos=cam_pos, cam_dir=cam_dir, overlap_mm=overlap_mm,
            cam_right=cam_right, cam_up=cam_up,
            fov_deg=fov_deg, aspect=aspect, cam_near=cam_near,
            ranges=ranges,
        )

    def record_telemetry(self, payload):
        """Append client crash / WebGL / perf event to local JSONL ring log."""
        if not isinstance(payload, dict):
            return {"ok": False}
        log_dir = os.path.join(os.path.expanduser("~"), ".cache", "bambuild")
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, "client-telemetry.jsonl")
        rec = dict(payload)
        rec["server_ts"] = round(time.time(), 3)
        line = json.dumps(rec, separators=(",", ":"), default=str) + "\n"
        try:
            if os.path.isfile(log_path) and os.path.getsize(log_path) > 2 * 1024 * 1024:
                os.replace(log_path, log_path + ".prev")
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            pass
        return {"ok": True}

    def recent_telemetry(self, limit=50):
        log_path = os.path.join(os.path.expanduser("~"), ".cache", "bambuild", "client-telemetry.jsonl")
        if not os.path.isfile(log_path):
            return []
        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()[-max(1, min(200, int(limit))):]
            out = []
            for ln in lines:
                try:
                    out.append(json.loads(ln))
                except ValueError:
                    pass
            return out
        except OSError:
            return []

    def _format_mesh_meta(self, a, extra=None):
        if not a:
            return None
        self._ensure_mesh_poses(a)
        out = {
            "file": a["file"],
            "format": a["format"],
            "bbox": a["bbox"],
            "center": a["center"],
            "parts": a["parts"],
            "filament_colours": a.get("filament_colours") or [],
        }
        if extra:
            out.update(extra)
        return out

    def _ensure_project_assembly(self):
        return assembly_service.ensure_project_assembly(self)

    def _assembly_thumb_key_locked(self):
        return assembly_service.assembly_thumb_key_locked(self)

    def assembly_thumb(self, project_id=None):
        return assembly_service.assembly_thumb(self, project_id=project_id)

    def part_thumb(self, scope, part_ids, plate_id=None):
        return assembly_service.part_thumb(self, scope, part_ids, plate_id=plate_id)

    def assembly_meta_scoped(self, project_id=None):
        a, asm_pid, asm_pname, _, is_3mf = assembly_service.resolve_assembly_record(self, expected_project_id=project_id)
        if a == "conflict":
            return None, True
        if not a:
            return None, False
        extra = {
            "project_id": asm_pid,
            "project_name": asm_pname,
        }
        if is_3mf:
            extra["has_bambu_assemble"] = bool(a.get("has_bambu_assemble"))
            extra["has_bambu_steps"] = bool(a.get("has_bambu_steps"))
            extra["assembly_steps"] = a.get("assembly_steps") or []
        return self._format_mesh_meta(a, extra=extra), False

    def assembly_meta(self, project_id=None):
        meta, _ = self.assembly_meta_scoped(project_id=project_id)
        return meta

    def assembly_buffer_scoped(self, part_id, project_id=None):
        a, _, _, _, _ = assembly_service.resolve_assembly_record(self, expected_project_id=project_id)
        if a == "conflict":
            return None, True
        if not a:
            return None, False
        return a["buffers"].get(part_id), False

    def assembly_buffer(self, part_id, project_id=None):
        buf, _ = self.assembly_buffer_scoped(part_id, project_id=project_id)
        return buf

    def assembly_subparts(self, part_id=None):
        return assembly_service.assembly_subparts(self, part_id=part_id)

    def _resolve_assembly_moving_parts(self, parts, refs, target_world="assembly", skip_group=False, exclude_keys=None, strict=True):
        return assembly_service.resolve_assembly_moving_parts(
            self, parts, refs, target_world=target_world, skip_group=skip_group, exclude_keys=exclude_keys, strict=strict,
        )

    def assembly_features(self, part_id=None, hinges_for=None, world=None, plate_id=None, skip_group=False):
        return assembly_service.assembly_features(
            self, part_id=part_id, hinges_for=hinges_for, world=world, plate_id=plate_id, skip_group=skip_group,
        )

    def assembly_mate(self, body):
        return assembly_service.assembly_mate(self, body)

    def _sync_project_assembly_from_xml_locked(self, sess):
        return assembly_service.sync_project_assembly_from_xml_locked(self, sess)

    def _resolve_project_source_locked(self, project_id=None):
        """Return `(path, xml_overrides, matching_plates, project_name, target_pid)` for a project_id (or active project)."""
        active_pid = self.state.get("assembly_project_id")
        target_pid = project_id or active_pid
        matching = []
        if target_pid:
            matching = [x for x in self.plates if self._plate_project_id_locked(x) == target_pid]
        if not matching and not project_id:
            act_pl = self._active_plate_locked()
            if act_pl:
                tp = self._plate_project_id_locked(act_pl)
                matching = [x for x in self.plates if self._plate_project_id_locked(x) == tp]
                target_pid = tp
        path = None
        proj_name = ""
        if matching:
            path = matching[0].get("file") or matching[0].get("source_file")
            proj_name = matching[0].get("project_name") or os.path.splitext(os.path.basename(path or ""))[0]
        elif not project_id:
            asm_f, _, _, _ = self._active_assembly_source_locked()
            path = asm_f
            proj_name = self.state.get("assembly_project_name") or os.path.splitext(os.path.basename(path or ""))[0]
        if not path:
            return (None, None, [], proj_name, target_pid)
        sess = self._session_for_file_locked(path)
        xml_ov = sess.get_xml_overrides() if sess is not None else None
        real_path = sess.working_path if (sess is not None and os.path.isfile(sess.working_path)) else path
        return (real_path, xml_ov, matching, proj_name, target_pid)

    def project_details(self, project_id=None):
        """Return MakerWorld/Bambu Studio project metadata, Auxiliaries lists, and build summary."""
        with self.lock:
            path, xml_ov, matching, proj_name, target_pid = self._resolve_project_source_locked(project_id)
            if not path or not os.path.isfile(path):
                return {"ok": False, "error": "project file not found"}
            plate_count = len(matching)
            total_sec = 0.0
            total_grams = 0.0
            sliced_count = 0
            fil_map = {}
            for pl in matching:
                sm = pl.get("slice_summary") or pl.get("summary") or {}
                if pl.get("has_gcode") or sm.get("time_s"):
                    sliced_count += 1
                    total_sec += float(sm.get("time_s") or 0)
                    total_grams += float(sm.get("weight_g") or 0)
                for f in (pl.get("filaments") or ()):
                    if isinstance(f, dict):
                        hx = str(f.get("color") or f.get("hex") or "").upper()
                        tp = str(f.get("type") or f.get("material") or "PLA")
                        k = f"{tp}:{hx}"
                        if k not in fil_map:
                            fil_map[k] = {"hex": hx or "#888888", "material": tp, "name": str(f.get("name") or f.get("filament") or tp)}
            printer_model = self._selected_printer_model_locked()
            nozzle_mm = self.state.get("nozzle_mm") or ""
            asm_parts_count = 0
            if self._project_assembly_cache is not None and self._project_assembly_cache[0][0] == path:
                asm_parts_count = len((self._project_assembly_cache[1] or {}).get("parts") or ())
            mtime = int(os.path.getmtime(path))
        details = project_meta.extract_project_details(path, xml_overrides=xml_ov)
        return {
            "ok": True,
            "project_id": target_pid or "",
            "project_name": proj_name or os.path.splitext(os.path.basename(path))[0],
            "file_name": os.path.basename(path),
            "mtime": mtime,
            "summary": {
                "plate_count": plate_count,
                "sliced_plate_count": sliced_count,
                "part_count": asm_parts_count,
                "total_time_s": round(total_sec, 1),
                "total_weight_g": round(total_grams, 1),
                "filaments": list(fil_map.values()),
                "printer_model": printer_model,
                "nozzle_mm": nozzle_mm,
            },
            **details,
        }

    def project_aux(self, rel_path, project_id=None):
        """Return `(bytes, mime_type, filename, inline_safe)` for an Auxiliaries/ or Metadata/ entry."""
        with self.lock:
            path, _, _, _, _ = self._resolve_project_source_locked(project_id)
        if not path:
            return None
        return project_meta.read_project_aux(path, rel_path)

    def update_project_details(self, updates, project_id=None):
        """Write Title, Description, Designer, License, ProfileDescription, etc. into working.3mf."""
        with self.lock:
            path, _, matching, _, target_pid = self._resolve_project_source_locked(project_id)
            if not path:
                raise ValueError("no active project")
            pl_id = matching[0]["id"] if matching else self.state.get("active_plate_id")
            sess, _ = self._ensure_plate_session_locked(pl_id)
            res = sess.set_project_metadata(updates, defer_disk=True)
            self._bump_state_rev_locked()
            st = self.snapshot_state()
        self.broadcast("state", st)
        self._schedule_save_session()
        res["details"] = self.project_details(project_id=target_pid)
        return res

    def put_project_aux(self, rel_path, data_bytes, project_id=None):
        """Attach or replace an `Auxiliaries/...` doc or image in the project's working .3mf."""
        with self.lock:
            path, _, matching, _, target_pid = self._resolve_project_source_locked(project_id)
            if not path:
                raise ValueError("no active project")
            pl_id = matching[0]["id"] if matching else self.state.get("active_plate_id")
            sess, _ = self._ensure_plate_session_locked(pl_id)
        # Perform atomic ZIP rewrite outside HUB.lock (lock ordering invariant)
        res = sess.put_project_aux(rel_path, data_bytes)
        with self.lock:
            self._bump_state_rev_locked()
            st = self.snapshot_state()
        self.broadcast("state", st)
        self._schedule_save_session()
        res["project_id"] = target_pid or ""
        return res

    def delete_project_aux(self, rel_path, project_id=None):
        """Remove an `Auxiliaries/...` file from the project's working .3mf."""
        with self.lock:
            path, _, matching, _, target_pid = self._resolve_project_source_locked(project_id)
            if not path:
                raise ValueError("no active project")
            pl_id = matching[0]["id"] if matching else self.state.get("active_plate_id")
            sess, _ = self._ensure_plate_session_locked(pl_id)
        res = sess.delete_project_aux(rel_path)
        with self.lock:
            self._bump_state_rev_locked()
            st = self.snapshot_state()
        self.broadcast("state", st)
        self._schedule_save_session()
        res["project_id"] = target_pid or ""
        return res

    def active_bed_mm(self, printer_id=None):
        """Return (bed_w, bed_d) mm for the active or specified printer (falling back to DEFAULT_BED_MM)."""
        pr_id = printer_id or self.orchestrator.selected_printer_id
        try:
            pr = self.printer_mgr.get(pr_id) if pr_id else {}
        except KeyError:
            pr = {}
        raw = (pr or {}).get("bed_mm")
        if isinstance(raw, (list, tuple)) and len(raw) >= 2:
            try:
                w, d = float(raw[0]), float(raw[1])
                if w > 0 and d > 0:
                    return (w, d)
            except (TypeError, ValueError):
                pass
        return tuple(layout.DEFAULT_BED_MM)

    def _selected_printer_model_locked(self, printer_id=None):
        pr_id = printer_id or self.orchestrator.selected_printer_id
        try:
            pr = self.printer_mgr.get(pr_id) if pr_id else {}
        except KeyError:
            pr = {}
        return str((pr or {}).get("model") or "").strip()

    def list_slicer_engines(self, include_unavailable=False):
        """Return available slicer engines plus the currently selected engine ID."""
        with self.lock:
            active_id = str(self.state.get("slicer_engine") or slicer_engines.DEFAULT_ENGINE_ID)
        engines = slicer_engines.list_slicer_engines(include_unavailable=include_unavailable)
        if not any(e["id"] == active_id for e in engines):
            active_id = slicer_engines.DEFAULT_ENGINE_ID
        return {
            "ok": True,
            "active_engine_id": active_id,
            "registry_path": slicer_engines.registry_path(),
            "engines": engines,
        }

    def _switch_active_slicer_engine(self, new_engine_id):
        """Switch active slicer engine, invalidate caches, cancel in-flight slices, and hydrate disk cache outside lock."""
        keys_to_lookup = []
        changed = False
        with self.lock:
            prev = str(self.state.get("slicer_engine") or slicer_engines.DEFAULT_ENGINE_ID)
            self.state["slicer_engine"] = new_engine_id
            if prev != new_engine_id:
                changed = True
                active_id = self.state.get("active_plate_id")
                for pl in self.plates:
                    pl["_parsed_slice"] = None
                    pl["_lint_report"] = None
                    pl["_layer_cache"] = {}
                    pl["_slice_3d_cache"] = None
                    pl["_cached_gcode_path"] = None
                    pl["_cached_cli_res"] = None
                    pl["has_gcode"] = False
                    self.slice_summaries.pop((pl.get("file"), pl.get("plate_num")), None)
                    if pl.get("id") == active_id:
                        self.parsed_slice = None
                        self.lint_report = None
                        self.layer_cache = {}
                        self._slice_3d_cache = None
                        self.state["has_slice"] = False
                    try:
                        keys_to_lookup.append((pl.get("id"), self._default_slice_key_for_plate(pl)))
                    except Exception:
                        pass
                self._bump_state_rev_locked()
            if not changed:
                return self.snapshot_state()

        # Cancel in-flight preview slices (preserving active print jobs) and look up disk cache OUTSIDE self.lock
        self.orchestrator.cancel_slice(cancel_all=True, preserve_print_jobs=True)
        disk_hits = {}
        for pid, skey in keys_to_lookup:
            try:
                hit = self._lookup_disk_slice_cache(skey)
                if hit:
                    disk_hits[pid] = (skey, hit)
            except Exception:
                pass

        with self.lock:
            if disk_hits and str(self.state.get("slicer_engine") or slicer_engines.DEFAULT_ENGINE_ID) == new_engine_id:
                active_id = self.state.get("active_plate_id")
                hydrated_any = False
                for pl in self.plates:
                    entry = disk_hits.get(pl.get("id"))
                    if not entry:
                        continue
                    skey, (cached_g, cached_meta) = entry
                    try:
                        if self._default_slice_key_for_plate(pl) != skey:
                            continue
                    except Exception:
                        continue
                    pl["_cached_gcode_path"] = cached_g
                    pl["_cached_cli_res"] = cached_meta.get("cli")
                    pl["has_gcode"] = True
                    if pl.get("id") == active_id:
                        self.state["has_slice"] = True
                    hydrated_any = True
                if hydrated_any:
                    self._bump_state_rev_locked()
            return self.snapshot_state()

    def set_slicer_engine(self, engine_id):
        """Switch active slicer engine (Bambu Studio, OrcaSlicer, or custom fork) and refresh cache hydration."""
        eng = slicer_engines.get_slicer_engine(engine_id)
        if not eng.get("available") and eng["id"] != slicer_engines.DEFAULT_ENGINE_ID:
            raise ValueError("slicer engine %r is not installed at %s" % (eng["id"], eng.get("binary")))
        snap = self._switch_active_slicer_engine(eng["id"])
        self._schedule_save_session()
        self.broadcast("loaded", snap)
        return {
            "ok": True,
            "slicer_engine": eng,
            "engines": slicer_engines.list_slicer_engines(include_unavailable=False),
            "state": snap,
        }

    def add_slicer_engine(self, spec):
        """Register or update a custom slicer engine (OrcaSlicer fork or derivative) in slicers.json."""
        eng = slicer_engines.upsert_slicer_engine(spec)
        return {
            "ok": True,
            "slicer_engine": eng,
            "registry_path": slicer_engines.registry_path(),
            "engines": slicer_engines.list_slicer_engines(include_unavailable=False),
        }

    def remove_slicer_engine(self, engine_id):
        """Remove a custom slicer engine; falls back to bambu_studio if it was active."""
        res = slicer_engines.remove_slicer_engine(engine_id)
        with self.lock:
            was_active = (str(self.state.get("slicer_engine") or "") == res["removed"])
            snap = None if was_active else self.snapshot_state()
        if was_active:
            snap = self._switch_active_slicer_engine(slicer_engines.DEFAULT_ENGINE_ID)
        self._schedule_save_session()
        self.broadcast("loaded", snap)
        return {
            "ok": True,
            "removed": res["removed"],
            "active_engine_id": snap.get("slicer_engine") or slicer_engines.DEFAULT_ENGINE_ID,
            "engines": slicer_engines.list_slicer_engines(include_unavailable=False),
        }

    def get_slicer_schema(self, plate_id=None, printer_id=None, scope=None, slicer_engine=None):
        """Return version- & hardware-reconciled slicer schema + process presets for UI & MCP."""
        with self.lock:
            model = self._selected_printer_model_locked(printer_id) or "P1S"
            nozzle = str(self.state.get("nozzle_mm") or "0.4")
            active_eng = str(slicer_engine or self.state.get("slicer_engine") or slicer_engines.DEFAULT_ENGINE_ID).strip()
            extra_cfg = None
            try:
                sess, _ = self._ensure_plate_session_locked(plate_id)
                cfg = sess.get_project_config()
                if isinstance(cfg, dict):
                    extra_cfg = cfg
                    noz_arr = cfg.get("nozzle_diameter")
                    if isinstance(noz_arr, list) and noz_arr and noz_arr[0]:
                        nozzle = str(noz_arr[0])
            except Exception:
                pass
        return slicer_catalog.reconcile_schema(
            printer_model=model,
            nozzle_mm=nozzle,
            scope=scope,
            extra_project_cfg=extra_cfg,
            slicer_engine=active_eng,
        )

    @staticmethod
    def _engine_profile_arg(slicer_engine=None):
        """Return active engine's profiles_dir or app_path for preset resolution (None for default Bambu Studio)."""
        if not slicer_engine or str(slicer_engine).strip().lower() == slicer_engines.DEFAULT_ENGINE_ID:
            return None
        try:
            eng = slicer_engines.get_slicer_engine(slicer_engine)
        except ValueError:
            return None
        return eng.get("profiles_dir") or eng.get("app_path") or None

    @classmethod
    def _resolve_project_preset_defaults(cls, cfg, printer_model=None, slicer_engine=None):
        """Resolve (process_defaults, filament_defaults_list, machine_defaults) for project_settings.config."""
        cfg = cfg if isinstance(cfg, dict) else {}
        eng_prof = cls._engine_profile_arg(slicer_engine)
        proc_id = str(cfg.get("print_settings_id") or "").strip()
        mach_id = str(cfg.get("printer_settings_id") or "").strip()
        fil_ids = cfg.get("filament_settings_id") if isinstance(cfg.get("filament_settings_id"), list) else []
        pdefs = slicer_catalog.resolve_process_preset(proc_id, app_path=eng_prof) if proc_id else {}
        if not pdefs and proc_id and eng_prof is not None:
            pdefs = slicer_catalog.resolve_process_preset(proc_id)
        fdefs = []
        for fid in fil_ids:
            if not fid:
                fdefs.append({})
                continue
            fd = slicer_catalog.resolve_filament_preset(str(fid), app_path=eng_prof, printer_model=printer_model)
            if not fd and eng_prof is not None:
                fd = slicer_catalog.resolve_filament_preset(str(fid), printer_model=printer_model)
            fdefs.append(fd)
        mdefs = slicer_catalog.resolve_machine_preset(mach_id, app_path=eng_prof) if mach_id else {}
        if not mdefs and mach_id and eng_prof is not None:
            mdefs = slicer_catalog.resolve_machine_preset(mach_id)
        return pdefs, fdefs, mdefs

    def _invalidate_slicer_settings_plates_locked(self, sess, pl, plate_only_num=None):
        """Invalidate slice state and sync in-memory bed_type / prime_tower_cfg after slicer setting edits."""
        wp = sess.working_path
        invalidate_all = plate_only_num is None
        targets = (
            [x for x in self.plates if x.get("file") == wp]
            if invalidate_all
            else [x for x in self.plates if x.get("file") == wp and int(x.get("plate_num") or 0) == int(plate_only_num)]
        )
        if not targets and pl is not None:
            targets = [pl]
        pt_cfg = sess.get_prime_tower_cfg()
        for x in targets:
            bt_x = sess.get_bed_type(plate_num=x.get("plate_num"))
            if bt_x:
                x["_bed_type"] = bt_x
            m = x.get("_loaded_mesh")
            if isinstance(m, dict):
                nm = self._clone_mesh_meta_snapshot(m)
                if m.get("buffers") and not m.get("_buffers_stale"):
                    nm["buffers"] = m["buffers"]
                    nm["_buffers_stale"] = False
                if bt_x:
                    nm["bed_type"] = bt_x
                nm["prime_tower_cfg"] = dict(pt_cfg)
                x["_loaded_mesh"] = nm
                if self.state.get("active_plate_id") == x["id"]:
                    self.print_loaded_mesh = nm
        target_pl = next((x for x in targets if x["id"] == self.state.get("active_plate_id")), targets[0] if targets else pl)
        st = self._apply_fast_xml_plate_state_locked(target_pl, None, sess, invalidate_all_plates=invalidate_all)
        invalidated_pids = [x["id"] for x in targets if x.get("id")]
        if pl and pl.get("id") and pl["id"] not in invalidated_pids and invalidate_all:
            invalidated_pids.append(pl["id"])
        return st, invalidated_pids

    def get_slicer_state(self, plate_id=None, object_id=None, part_id=None):
        """Return effective 4-tier settings cascade (Preset -> Project -> Plate -> Object -> Part)."""
        with self.lock:
            sess, pl = self._ensure_plate_session_locked(plate_id)
            pn = int(pl["plate_num"])
            cfg = sess.get_project_config()
            printer_model = self._selected_printer_model_locked()
            active_eng = str(self.state.get("slicer_engine") or slicer_engines.DEFAULT_ENGINE_ID).strip()
        pdefs, fdefs, mdefs = self._resolve_project_preset_defaults(
            cfg, printer_model=printer_model, slicer_engine=active_eng,
        )
        sdefs = slicer_catalog.get_engine_probed_process_defaults(active_eng)
        with self.lock:
            res = sess.get_effective_slicer_state(
                plate_num=pn, object_id=object_id, part_id=part_id,
                preset_defaults=pdefs, filament_defaults=fdefs, machine_defaults=mdefs,
                schema_defaults=sdefs,
            )
            res["plate_id"] = pl["id"]
            res["plate_name"] = pl.get("name") or ("Plate %d" % pn)
            res["sliced"] = bool(pl.get("has_gcode"))
        return res

    def apply_slicer_preset(self, body):
        """Switch the active project's process preset cleanly with Undo/Redo."""
        body = body if isinstance(body, dict) else {}
        preset_id = str(body.get("preset_id") or "").strip()
        if not preset_id:
            raise ValueError("preset_id is required")
        with self.lock:
            active_eng = str(body.get("slicer_engine") or self.state.get("slicer_engine") or slicer_engines.DEFAULT_ENGINE_ID).strip()
        eng_prof = self._engine_profile_arg(active_eng)
        resolved = slicer_catalog.resolve_process_preset(preset_id, app_path=eng_prof)
        if not resolved and eng_prof is not None:
            resolved = slicer_catalog.resolve_process_preset(preset_id)
        if not resolved:
            raise ValueError("process preset not found in active slicer (%s): %r" % (active_eng, preset_id))
        sdefs = slicer_catalog.get_engine_probed_process_defaults(active_eng)
        keep = bool(body.get("keep_overrides", True))
        with self.lock:
            sess, pl = self._ensure_plate_session_locked(body.get("plate_id"))
            same_file_others = [x for x in self.plates if x.get("file") == sess.working_path and x is not pl]
            self._stash_plate_slices_for_undo_locked(same_file_others + [pl])
            res = sess.apply_process_preset(
                preset_id, resolved, keep_overrides=keep, defer_disk=True, schema_defaults=sdefs,
            )
            st, invalidated_pids = self._invalidate_slicer_settings_plates_locked(sess, pl, plate_only_num=None)
        for pid in invalidated_pids:
            self.orchestrator.cancel_slice(plate_id=pid)
        self.broadcast("state", st)
        self._schedule_save_session()
        res["plate_id"] = pl["id"]
        res["state"] = st
        return res

    def get_slicer_settings(self, plate_id=None, query=None, keys=None, object_id=None, scope=None, part_id=None):
        """Read slicer settings at project, plate, object, or part scope."""
        with self.lock:
            sess, pl = self._ensure_plate_session_locked(plate_id)
            res = sess.get_slicer_settings(
                query=query, keys=keys, object_id=object_id, scope=scope,
                plate_num=int(pl["plate_num"]), part_id=part_id,
            )
            res["plate_id"] = pl["id"]
        return res

    def update_slicer_settings(self, body):
        """Patch any Bambu Studio slicer setting(s) at project, plate, object, or part scope with Undo/Redo."""
        body = body if isinstance(body, dict) else {}
        settings = body.get("settings")
        object_id = body.get("object_id")
        part_id = body.get("part_id")
        scope = body.get("scope")
        with self.lock:
            sess, pl = self._ensure_plate_session_locked(body.get("plate_id"))
            pn = int(body.get("plate_num") or pl["plate_num"])
            cfg = sess.get_project_config()
            printer_model = self._selected_printer_model_locked()
            active_eng = str(self.state.get("slicer_engine") or slicer_engines.DEFAULT_ENGINE_ID).strip()
        pdefs, fdefs, mdefs = self._resolve_project_preset_defaults(
            cfg, printer_model=printer_model, slicer_engine=active_eng,
        )
        sdefs = slicer_catalog.get_engine_probed_process_defaults(active_eng)
        with self.lock:
            if scope == "plate":
                stash_targets = [pl]
            else:
                same_file_others = [x for x in self.plates if x.get("file") == sess.working_path and x is not pl]
                stash_targets = same_file_others + [pl]
            self._stash_plate_slices_for_undo_locked(stash_targets)
            res = sess.update_slicer_settings(
                settings, object_id=object_id, scope=scope, plate_num=pn,
                part_id=part_id, preset_defaults=pdefs, filament_defaults=fdefs,
                machine_defaults=mdefs, schema_defaults=sdefs,
                printer_model=printer_model or None, defer_disk=True,
            )
            plate_only = pn if res.get("scope") == "plate" else None
            st, invalidated_pids = self._invalidate_slicer_settings_plates_locked(sess, pl, plate_only_num=plate_only)
        for pid in invalidated_pids:
            self.orchestrator.cancel_slice(plate_id=pid)
        self.broadcast("state", st)
        self._schedule_save_session()
        res["plate_id"] = pl["id"]
        res["state"] = st
        return res

    def printer_capabilities_matrix(self):
        """Return canonical printer models, capabilities, AMS types, and canonical bed types."""
        return {
            "ok": True,
            "models": printers.PRINTER_MODEL_CAPABILITIES,
            "ams_types": printers.AMS_TYPE_NAMES,
            "rack_slot_counts": printers.RACK_SLOT_COUNTS,
            "bed_types": list(plate_ops.BED_TYPES),
            "configured_printers": self.printer_mgr.list_public(),
            "selected_printer_id": self.orchestrator.selected_printer_id,
        }

    def _build_assembly_prev_snap_locked(self, pl, pn, pins_before):
        prev_mesh = pl.get("_loaded_mesh") or (
            self.print_loaded_mesh if self.state.get("active_plate_id") == pl["id"] else None
        )
        if prev_mesh is not None:
            self._ensure_mesh_poses(prev_mesh)
        return {
            "mesh": self._clone_mesh_meta_snapshot(prev_mesh) if prev_mesh is not None else None,
            "pins": pins_before,
            "plate_num": pn,
            "assembly_only": True,
        }

    def assembly_edit(self, op, body):
        return assembly_service.assembly_edit(self, op, body)

    def set_parts_color(self, body):
        """Change filament color/material on selected part(s) across Print Model & Assembly views.

        Persists non-destructively to the project's working `.3mf` (`project_settings.config` +
        `model_settings.config`) with full Undo/Redo, updates loaded plate & assembly meshes in place
        without re-downloading geometry, and invalidates affected plates' cached G-code.
        """
        body = body if isinstance(body, dict) else {}
        targets = body.get("targets") or body.get("part_ids") or []
        hex_color = body.get("hex") or body.get("color_hex")
        if not hex_color or not targets:
            raise ValueError("targets/part_ids and hex required")
        material = body.get("material")
        filament_name = body.get("filament") or body.get("filament_name")
        finish = body.get("finish")

        with self.lock:
            import copy as _copy
            pins_before = _copy.deepcopy(self.state.get("pins") or [])
            sess, pl = self._ensure_plate_session_locked(body.get("plate_id"))
            pn = int(body.get("plate_num") or pl["plate_num"])
            prev_mesh = pl.get("_loaded_mesh") or (
                self.print_loaded_mesh if self.state.get("active_plate_id") == pl["id"] else None
            )
            if prev_mesh is not None:
                self._ensure_mesh_poses(prev_mesh)

            # Gather known_parts from BOTH loaded plate meshes AND cached project assembly so IDs from either view match!
            known_parts = []
            if self._project_assembly_cache is not None and self._project_assembly_cache[0][0] == sess.working_path:
                known_parts.extend(self._project_assembly_cache[1].get("parts") or [])
            for x in self.plates:
                if x.get("file") == sess.working_path and x.get("_loaded_mesh"):
                    known_parts.extend(x["_loaded_mesh"].get("parts") or [])
            if prev_mesh is not None:
                known_parts.extend(prev_mesh.get("parts") or [])

            prev_snap = (
                {"mesh": self._clone_mesh_meta_snapshot(prev_mesh), "pins": pins_before, "plate_num": pn}
                if prev_mesh is not None else None
            )
            same_file_others = [x for x in self.plates if x.get("file") == sess.working_path and x is not pl]
            self._stash_plate_slices_for_undo_locked(same_file_others + [pl])
            rev_before = sess.revision
            res = sess.set_parts_filament(
                targets, hex_color, material=material, filament_name=filament_name,
                finish=finish, known_parts=known_parts, defer_disk=True,
            )
            if prev_snap is not None and sess.revision != rev_before:
                sess.attach_top_undo_meta(prev_snap)

            touched_oids = set(str(o) for o in (res.get("touched_oids") or ()))
            target_sub_pairs = set()
            part_by_id = {str(p.get("id") or ""): p for p in known_parts}
            for t in targets:
                if isinstance(t, str) and t in part_by_id:
                    p = part_by_id[t]
                    target_sub_pairs.add((str(p.get("object_id") or ""), str(p.get("part_id") or "")))
                elif isinstance(t, dict):
                    oid = str(t.get("object_id") or "")
                    spid = str(t.get("sub_part_id") or "")
                    if not oid and t.get("part_id") and str(t["part_id"]) in part_by_id:
                        p = part_by_id[str(t["part_id"])]
                        oid = str(p.get("object_id") or "")
                        spid = spid or str(p.get("part_id") or "")
                    if oid:
                        target_sub_pairs.add((oid, spid))

            new_hex = res["color_hex"]
            new_ext = res["extruder"]
            new_mat = res["material"]
            new_fil = res["filament"]
            new_fin = res["finish"]

            def _patch_mesh_colors(m_obj):
                if not isinstance(m_obj, dict):
                    return
                fcols = list(m_obj.get("filament_colours") or [])
                ftypes = list(m_obj.get("filament_types") or [])
                fids = list(m_obj.get("filament_settings_id") or [])
                while len(fcols) < new_ext:
                    fcols.append(new_hex)
                fcols[new_ext - 1] = new_hex
                while len(ftypes) < new_ext:
                    ftypes.append(new_mat)
                ftypes[new_ext - 1] = new_mat
                while len(fids) < new_ext:
                    fids.append(new_fil)
                fids[new_ext - 1] = new_fil
                m_obj["filament_colours"] = fcols
                m_obj["filament_types"] = ftypes
                m_obj["filament_settings_id"] = fids
                for p in (m_obj.get("parts") or []):
                    p_oid = str(p.get("object_id") or "")
                    p_spid = str(p.get("part_id") or "")
                    if p_oid not in touched_oids:
                        continue
                    if target_sub_pairs and (p_oid, p_spid) not in target_sub_pairs and (p_oid, "") not in target_sub_pairs:
                        continue
                    p["color_hex"] = new_hex
                    p["extruder"] = new_ext
                    p["material"] = new_mat
                    p["filament"] = new_fil
                    p["finish"] = new_fin
                    p.pop("paint_colors", None)
                    p.pop("paint_extruders", None)
                    p["has_vertex_colors"] = False

            affected_set = set(int(x) for x in (res.get("affected_plates") or ()))
            for x in self.plates:
                if x.get("file") != sess.working_path:
                    continue
                if x.get("_loaded_mesh") is not None:
                    _patch_mesh_colors(x["_loaded_mesh"])
                if isinstance(x.get("preview_parts"), list):
                    for pp in x["preview_parts"]:
                        if str(pp.get("object_id") or "") in touched_oids:
                            pp["colors"] = [new_hex]
                if int(x.get("plate_num") or 0) in affected_set:
                    x["has_gcode"] = False
                    x["_parsed_slice"] = None
                    x["_lint_report"] = None
                    x["_layer_cache"] = {}
                    x["_slice_3d_cache"] = None
                    x["_cached_gcode_path"] = None
                    x["_cached_cli_res"] = None
                    x["_cli_violations"] = None
                    x["_viol_cache"] = None
                    self.slice_summaries.pop((x.get("file"), x.get("plate_num")), None)
                    if x["id"] == self.state.get("active_plate_id"):
                        self.parsed_slice = None
                        self.lint_report = None
                        self.layer_cache = {}
                        self._slice_3d_cache = None
                        self.state["has_slice"] = False
                        if self.state.get("plate_view") in ("3d_sliced", "overlay", "2d"):
                            self.state["plate_view"] = "3d_model"

            sess_uid = getattr(sess, "session_uid", "")
            if (
                self._project_assembly_cache is not None
                and len(self._project_assembly_cache[0]) >= 5
                and self._project_assembly_cache[0][0] == sess.working_path
                and self._project_assembly_cache[0][1] == sess_uid
            ):
                _patch_mesh_colors(self._project_assembly_cache[1])
                new_ck = (sess.working_path, sess_uid, int(sess.geometry_rev), int(sess.layout_rev), "")
                self._project_assembly_cache = (new_ck, self._project_assembly_cache[1])
            else:
                self._project_assembly_cache = None

            self._sync_active_world_fields()
            self._bump_state_rev_locked()
            st = self.snapshot_state()
        res["state"] = st
        self.broadcast("state", st)
        self._schedule_save_session()
        return res

    def _prime_tower_for_plate_locked(self, pl, mesh=None, bed_mm=None):
        if not pl and not mesh:
            return None
        m = mesh or (pl.get("_loaded_mesh") if pl else None) or self.print_loaded_mesh
        parts = (m or {}).get("parts") or []
        pn = int((pl or {}).get("plate_num") or 1)
        f = (pl or {}).get("file") or (m or {}).get("file")
        sess = self._session_for_file_locked(f) if f else None
        pt_cfg = dict((m or {}).get("prime_tower_cfg") or {})
        if sess is not None:
            scfg = sess.get_prime_tower_cfg()
            for k, v in scfg.items():
                if v is not None:
                    pt_cfg[k] = v
        pr = self.printer_mgr.get(self.orchestrator.selected_printer_id) if hasattr(self, "printer_mgr") and hasattr(self, "orchestrator") else None
        if bed_mm is None:
            bed_mm = tuple((pr or {}).get("bed_mm") or layout.DEFAULT_BED_MM)
        pr_model = (pr or {}).get("model")
        pr_caps = printers.printer_capabilities_for_model(pr_model) if pr_model else {}
        target_def_pos = pr_caps.get("default_wipe_tower_pos")
        # Snap to ground-truth sliced Prime Tower geometry whenever a valid parsed slice exists for this plate!
        sliced_tower = None
        parsed = (pl.get("_parsed_slice") if pl else None)
        if parsed is None and pl and pl.get("id") == self.state.get("active_plate_id"):
            parsed = self.parsed_slice
        if parsed is not None:
            sliced_tower = layout.extract_sliced_prime_tower(parsed)
        return layout.compute_prime_tower(
            parts, cfg=pt_cfg, plate_num=pn, bed_mm=bed_mm, sliced_tower=sliced_tower,
            target_printer_model=pr_model, target_default_pos=target_def_pos,
        )

    def print_meta(self, plate_id=None):
        reload_info = None
        with self.lock:
            if plate_id:
                pl = next((x for x in self.plates if x["id"] == plate_id), None)
                if not pl:
                    return None
                a = pl.get("_loaded_mesh")
                if a is None and self.state.get("active_plate_id") == plate_id:
                    a = self.print_loaded_mesh
            else:
                a = self.print_loaded_mesh
                pl = next((x for x in self.plates if x["id"] == self.state.get("active_plate_id")), None)
            if a is None and pl and pl.get("has_mesh") and pl.get("file") and os.path.isfile(pl["file"]):
                reload_info = (pl["id"], pl["file"], pl["plate_num"], self._session_for_file_locked(pl["file"]))
        if reload_info:
            pid_r, f_r, pn_r, sess_r = reload_info
            with self._mesh_reload_lock:
                if sess_r and sess_r.is_dirty():
                    sess_r.flush_to_disk(wait=True)
                with self.lock:
                    pl_chk = next((x for x in self.plates if x["id"] == pid_r), None)
                    need_load = bool(pl_chk and pl_chk.get("_loaded_mesh") is None and pl_chk.get("file") == f_r and pl_chk.get("plate_num") == pn_r)
                if need_load:
                    try:
                        fresh = assembly.load(f_r, plate_num=pn_r)
                        self._ensure_mesh_poses(fresh)
                    except Exception:
                        fresh = None
                    if fresh is not None:
                        with self.lock:
                            pl_chk = next((x for x in self.plates if x["id"] == pid_r), None)
                            if pl_chk and pl_chk.get("file") == f_r and pl_chk.get("plate_num") == pn_r:
                                pl_chk["_loaded_mesh"] = fresh
                                if self.state.get("active_plate_id") == pid_r:
                                    self.print_loaded_mesh = fresh
        with self.lock:
            if plate_id:
                pl = next((x for x in self.plates if x["id"] == plate_id), None)
                if not pl:
                    return None
                a = pl.get("_loaded_mesh")
                if a is None and self.state.get("active_plate_id") == plate_id:
                    a = self.print_loaded_mesh
            else:
                a = self.print_loaded_mesh
                pl = next((x for x in self.plates if x["id"] == self.state.get("active_plate_id")), None)
            extra = {"plate_id": pl["id"], "plate_num": pl["plate_num"], "plate_name": pl["name"]} if pl else {}
            pr_sel = self.printer_mgr.get(self.orchestrator.selected_printer_id) if hasattr(self, "printer_mgr") and hasattr(self, "orchestrator") else None
            bed_mm = [float(x) for x in ((pr_sel or {}).get("bed_mm") or layout.DEFAULT_BED_MM)]
            excl_mm = list(layout.resolve_exclude_mm((pr_sel or {}).get("exclude_mm")))
            extra["bed_mm"] = bed_mm
            extra["exclude_mm"] = excl_mm
            extra["printer_model"] = (pr_sel or {}).get("model") or ""
            extra["plate_family"] = printers.plate_family_for_model((pr_sel or {}).get("model"))
            pt_info = self._prime_tower_for_plate_locked(pl, a, bed_mm=tuple(bed_mm))
            if pt_info is not None:
                extra["prime_tower"] = pt_info
            f_pl = (pl or {}).get("file") or (a or {}).get("file")
            sess_pl = self._session_for_file_locked(f_pl) if f_pl else None
            bed_t = sess_pl.get_bed_type(plate_num=pl.get("plate_num") if pl else None) if sess_pl else ((a or {}).get("bed_type") or "Textured PEI Plate")
            extra["bed_type"] = bed_t
            return self._format_mesh_meta(a, extra=extra or None)

    def print_buffer(self, part_id, plate_id=None):
        reload_info = None
        with self.lock:
            if plate_id:
                pl = next((x for x in self.plates if x["id"] == plate_id), None)
                a = pl.get("_loaded_mesh") if pl else None
                if a is None and self.state.get("active_plate_id") == plate_id:
                    a = self.print_loaded_mesh
            else:
                pl = next((x for x in self.plates if x["id"] == self.state.get("active_plate_id")), None)
                a = self.print_loaded_mesh
            if a and not a.get("_buffers_stale"):
                return (a.get("buffers") or {}).get(part_id)
            if pl and pl.get("file") and os.path.isfile(pl["file"]):
                reload_info = (pl["id"], pl["file"], pl["plate_num"], self._session_for_file_locked(pl["file"]))
        if not reload_info:
            return None
        pid_r, f_r, pn_r, sess_r = reload_info
        # Serialize lazy reloads so 4 parallel browser mesh requests never trigger a 4x assembly.load() GIL stampede!
        with self._mesh_reload_lock:
            if sess_r and sess_r.is_dirty():
                sess_r.flush_to_disk(wait=True)
            with self.lock:
                pl = next((x for x in self.plates if x["id"] == pid_r), None)
                a = pl.get("_loaded_mesh") if pl else None
                if a and not a.get("_buffers_stale") and pl.get("file") == f_r and pl.get("plate_num") == pn_r:
                    return (a.get("buffers") or {}).get(part_id)
            try:
                fresh = assembly.load(f_r, plate_num=pn_r)
                self._ensure_mesh_poses(fresh)
            except Exception:
                return None
            with self.lock:
                pl = next((x for x in self.plates if x["id"] == pid_r), None)
                if pl and pl.get("file") == f_r and pl.get("plate_num") == pn_r:
                    pl["_loaded_mesh"] = fresh
                    if self.state.get("active_plate_id") == pid_r:
                        self.print_loaded_mesh = fresh
                return (fresh.get("buffers") or {}).get(part_id)

    def submit_snapshot(self, capture_id, png_bytes):
        with self.lock:
            self.last_png = png_bytes
            self.last_png_at = time.time()
            slot = self.pending_captures.get(capture_id)
            if slot is not None:
                slot["png"] = png_bytes
                slot["event"].set()

    def _get_print_mesh_data(self, plate_id=None):
        """Return loaded print plate mesh dict (`parts` + `buffers`), loading on demand if needed."""
        with self.lock:
            pl = (
                next((x for x in self.plates if x["id"] == plate_id), None)
                if plate_id
                else next((x for x in self.plates if x["id"] == self.state.get("active_plate_id")), None)
            )
            if not pl:
                return self.print_loaded_mesh
            mesh = pl.get("_loaded_mesh")
            if mesh is None and self.state.get("active_plate_id") == pl["id"]:
                mesh = self.print_loaded_mesh
            if mesh is not None and not mesh.get("_buffers_stale") and (mesh.get("buffers") or not mesh.get("parts")):
                return mesh
            fpath = pl.get("file")
            pnum = pl.get("plate_num") or 1
            sess = self._session_for_file_locked(fpath)
            xml_ov = sess.get_xml_overrides() if sess is not None else None
            pr = self.printer_mgr.get(self.orchestrator.selected_printer_id)
            bed_mm = tuple(pr.get("bed_mm") or layout.DEFAULT_BED_MM)
        if not fpath or not os.path.isfile(fpath):
            return None
        return assembly.load(fpath, plate_num=pnum, bed_mm=bed_mm, xml_overrides=xml_ov)

    def render_3d_view(
        self,
        world=None,
        plate_id=None,
        view="iso",
        azim_deg=None,
        elev_deg=None,
        camera_pos=None,
        camera_target=None,
        width=960,
        height=720,
        part_ids=None,
        explode=0.0,
        show_pins=True,
        show_grid=True,
    ):
        return assembly_service.render_3d_view(
            self,
            world=world,
            plate_id=plate_id,
            view=view,
            azim_deg=azim_deg,
            elev_deg=elev_deg,
            camera_pos=camera_pos,
            camera_target=camera_target,
            width=width,
            height=height,
            part_ids=part_ids,
            explode=explode,
            show_pins=show_pins,
            show_grid=show_grid,
        )

    def request_live_capture(self, timeout_s=4.0):
        """Ask the connected browser to capture its exact current <canvas> PNG; fallback to headless PNG."""
        with self.lock:
            has_clients = len(self.clients) > 0
            st = self.snapshot_state()
        if has_clients:
            cid = uuid.uuid4().hex[:10]
            ev = threading.Event()
            with self.lock:
                self.pending_captures[cid] = {"event": ev, "png": None}
            self.broadcast("capture_request", {"id": cid})
            ev.wait(timeout=timeout_s)
            with self.lock:
                slot = self.pending_captures.pop(cid, None)
                st = self.snapshot_state()
            if slot and slot["png"]:
                return slot["png"], st, "browser-live-canvas"
        # Graceful fallback when no browser is connected and a slice is loaded
        with self.lock:
            p = self.parsed_slice
            st = self.snapshot_state()
        if p and st["mode"] == "slice":
            bbox = (st.get("viewport_2d") or {}).get("bbox")
            im = gc_view.render_layer(
                p, st["layer"], mode=st["color_mode"],
                bbox=tuple(bbox) if bbox and len(bbox) == 4 else None,
                ghost_prev=st["show_ghost"], show_seams=st["show_seams"],
                show_travels=st["show_travels"], size=900,
            )
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            return buf.getvalue(), st, "headless-fallback"
        # Headless 3D fallback for Assembly View or Print Model View when no browser tab is connected
        cam = st.get("camera_3d") or {}
        png_3d = self.render_3d_view(
            world=st.get("world") or ("assembly" if st.get("mode") == "assembly" else "print"),
            plate_id=st.get("active_plate_id"),
            view="iso",
            camera_pos=cam.get("pos"),
            camera_target=cam.get("target"),
            width=960,
            height=720,
            explode=float(st.get("explode") or 0.0),
            show_pins=True,
        )
        if png_3d:
            return png_3d, st, "headless-3d-fallback"
        return None, st, "no-browser-connected"

    # --- Phase 1: Working-Copy Plate Operations, Speculative Slicing & Print Drawer API ---

    def _active_plate_record_locked(self, plate_id=None, strict_id=False):
        if plate_id:
            pl = next((x for x in self.plates if x["id"] == plate_id), None)
            if pl:
                return pl
            if strict_id:
                raise KeyError("plate not found: %r" % plate_id)
        pid = self.state.get("active_plate_id")
        if pid:
            pl = next((x for x in self.plates if x["id"] == pid), None)
            if pl:
                return pl
        return self.plates[0] if self.plates else None

    def _on_plate_save_state_change(self, sess, status):
        try:
            with self.lock:
                self._bump_state_rev_locked()
                st = self.snapshot_state()
            self.broadcast("state", st)
        except Exception:
            pass

    def flush_plate(self, plate_id=None):
        """Synchronously flush deferred XML writes for one plate (or all dirty/errored sessions) to disk."""
        with self.lock:
            targets = []
            if plate_id:
                pl = self._active_plate_record_locked(plate_id, strict_id=False)
                if pl:
                    s = self._session_for_file_locked(pl.get("file"))
                    if s is not None:
                        targets.append(s)
            for s in self.plate_sessions.values():
                if s not in targets and (s.is_dirty() or s.get_save_status().get("state") == "error"):
                    targets.append(s)
        for s in targets:
            s.flush_to_disk(wait=True)
        with self.lock:
            if targets:
                self._bump_state_rev_locked()
            st = self.snapshot_state()
        self.broadcast("state", st)
        return {"ok": True, "flushed": len(targets), "save_status": st.get("save_status"), "state": st}

    def flush_all_sessions(self):
        """Best-effort synchronous flush of all dirty plate sessions & workspace_session.json on shutdown."""
        with self.lock:
            sessions = list(self.plate_sessions.values())
        for s in sessions:
            try:
                s.flush_to_disk(wait=True)
                s.save_history()
            except Exception as exc:
                sys.stderr.write("[server] shutdown flush failed for %s: %s\n" % (s.working_path, exc))
        try:
            self.save_session(strict=False)
        except Exception as exc:
            sys.stderr.write("[server] shutdown session save failed: %s\n" % exc)

    def _ensure_plate_session_locked(self, plate_id=None):
        pl = self._active_plate_record_locked(plate_id, strict_id=bool(plate_id))
        if not pl:
            raise ValueError("no print plate loaded")
        f = pl["file"]
        src = self.plate_source_map.get(f, f)
        if src not in self.plate_sessions:
            if not src.lower().endswith(".3mf"):
                raise ValueError("plate layout editing requires a .3mf file")
            sess = plate_ops.PlateWorkingSession(src, on_save_state_change=self._on_plate_save_state_change)
            self.plate_sessions[src] = sess
            self.plate_source_map[sess.working_path] = src
            # Re-point all plates belonging to `src` to the non-destructive working copy
            for x in self.plates:
                if x["file"] == src:
                    x["file"] = sess.working_path
        return self.plate_sessions[src], pl

    @staticmethod
    def _known_parts_from_mesh(mesh):
        """Group cached assembly mesh subparts by rigid object_id for fast transform_parts (<1ms)."""
        if not mesh or not mesh.get("parts"):
            return None
        grouped = {}
        order = []
        for p in mesh["parts"]:
            oid = str(p.get("object_id") or "")
            key = ("oid", oid) if oid else ("id", p["id"])
            if key not in grouped:
                rec = dict(p)
                rec["part_ids"] = [p["id"]]
                rec["extruders"] = [p.get("extruder") if p.get("extruder") is not None else 1]
                col0 = str(p.get("color_hex") or "#60708A")
                rec["colors"] = list(p.get("paint_colors") or [col0])
                if isinstance(p.get("paint_ext_max_z"), dict):
                    rec["paint_ext_max_z"] = dict(p["paint_ext_max_z"])
                grouped[key] = rec
                order.append(key)
            else:
                rec = grouped[key]
                rec["part_ids"].append(p["id"])
                ext_i = p.get("extruder") if p.get("extruder") is not None else 1
                if ext_i not in rec["extruders"]:
                    rec["extruders"].append(ext_i)
                for col_i in (p.get("paint_colors") or [str(p.get("color_hex") or "#60708A")]):
                    if col_i not in rec["colors"]:
                        rec["colors"].append(col_i)
                if isinstance(p.get("paint_ext_max_z"), dict):
                    merged_ez = dict(rec.get("paint_ext_max_z") or {})
                    for ek, ev in p["paint_ext_max_z"].items():
                        if ev is not None and float(ev) > float(merged_ez.get(ek, 0.0)):
                            merged_ez[ek] = float(ev)
                    rec["paint_ext_max_z"] = merged_ez
                pb, rb = p.get("bbox"), rec.get("bbox")
                if pb and rb and len(pb) == 6 and len(rb) == 6:
                    ub = [
                        min(rb[0], pb[0]), min(rb[1], pb[1]), min(rb[2], pb[2]),
                        max(rb[3], pb[3]), max(rb[4], pb[4]), max(rb[5], pb[5]),
                    ]
                    rec["bbox"] = ub
                    rec["center"] = [
                        round((ub[0] + ub[3]) * 0.5, 3),
                        round((ub[1] + ub[4]) * 0.5, 3),
                        round((ub[2] + ub[5]) * 0.5, 3),
                    ]
        return [grouped[k] for k in order]

    @staticmethod
    def _ensure_mesh_poses(mesh, bed_mm=None):
        """Ensure every part in `mesh['parts']` carries an authoritative object `pose` ({cx, cy, rot_z_deg, scale, scale_x, scale_y, scale_z})."""
        if not mesh or not mesh.get("parts"):
            return mesh
        parts = mesh["parts"]
        if all(
            isinstance(p.get("pose"), dict)
            and isinstance(p.get("buf_pose"), dict)
            and "scale" in p["pose"]
            and "scale_x" in p["pose"]
            and "scale_y" in p["pose"]
            and "scale_z" in p["pose"]
            for p in parts
        ):
            return mesh
        grouped_bb = {}
        for p in parts:
            oid = str(p.get("object_id") or "")
            key = ("oid", oid) if oid else ("id", p["id"])
            bb = p.get("bbox")
            if not (bb and len(bb) == 6):
                continue
            cur = grouped_bb.get(key)
            if cur is None:
                grouped_bb[key] = list(bb)
            else:
                grouped_bb[key] = [
                    min(cur[0], bb[0]), min(cur[1], bb[1]), min(cur[2], bb[2]),
                    max(cur[3], bb[3]), max(cur[4], bb[4]), max(cur[5], bb[5]),
                ]
        cx_bed, cy_bed = layout.bed_center_xy(bed_mm or mesh.get("bed_mm") or layout.DEFAULT_BED_MM)
        for p in parts:
            if isinstance(p.get("pose"), dict):
                sc = float(p["pose"].setdefault("scale", 1.0))
                p["pose"].setdefault("scale_x", sc)
                p["pose"].setdefault("scale_y", sc)
                p["pose"].setdefault("scale_z", sc)
                if not isinstance(p.get("buf_pose"), dict):
                    p["buf_pose"] = dict(p["pose"])
                continue
            oid = str(p.get("object_id") or "")
            key = ("oid", oid) if oid else ("id", p["id"])
            ub = grouped_bb.get(key)
            if ub and len(ub) == 6:
                ucx = round((ub[0] + ub[3]) * 0.5, 3)
                ucy = round((ub[1] + ub[4]) * 0.5, 3)
            elif p.get("center") and len(p["center"]) >= 2:
                ucx = round(float(p["center"][0]), 3)
                ucy = round(float(p["center"][1]), 3)
            else:
                ucx, ucy = cx_bed, cy_bed
            p["pose"] = {
                "cx": ucx, "cy": ucy, "rot_z_deg": 0.0,
                "scale": 1.0, "scale_x": 1.0, "scale_y": 1.0, "scale_z": 1.0,
            }
            p["buf_pose"] = dict(p["pose"])
        return mesh

    @classmethod
    def _clone_mesh_meta_snapshot(cls, mesh):
        """Return a lightweight (~5 KB) deep copy of mesh metadata (no binary vertex buffers)."""
        if not mesh:
            return None
        import copy as _copy
        cls._ensure_mesh_poses(mesh)
        out = {k: _copy.deepcopy(v) for k, v in mesh.items() if k != "buffers"}
        out["buffers"] = {}
        out["_buffers_stale"] = True
        return out

    @classmethod
    def _apply_visibility_in_memory(cls, mesh, changed_oids, hidden):
        """Toggle `hidden` on cached mesh metadata in <0.5 ms without touching binary buffers."""
        if not mesh:
            return None
        out = cls._clone_mesh_meta_snapshot(mesh)
        oid_set = {str(o) for o in (changed_oids or ())}
        for p in (out.get("parts") or ()):
            oid = str(p.get("object_id") or "")
            if oid in oid_set or p.get("id") in oid_set:
                p["hidden"] = bool(hidden)
        return out

    @classmethod
    def _apply_bed_type_in_memory(cls, mesh, bed_type):
        if not mesh:
            return None
        out = cls._clone_mesh_meta_snapshot(mesh)
        out["bed_type"] = bed_type
        return out

    @classmethod
    def _apply_prime_tower_in_memory(cls, mesh, enabled):
        if not mesh:
            return None
        out = cls._clone_mesh_meta_snapshot(mesh)
        pt_cfg = dict(out.get("prime_tower_cfg") or {})
        pt_cfg["enable_prime_tower"] = "1" if bool(enabled) else "0"
        out["prime_tower_cfg"] = pt_cfg
        return out

    @classmethod
    def _transform_loaded_mesh_in_memory(cls, mesh, moved_objects, bed_mm=layout.DEFAULT_BED_MM):
        """Apply rigid XY move/rotation to cached mesh metadata (bbox/center/hull_2d/pose) in <1ms; mark buffers stale."""
        if not mesh or not moved_objects:
            return None
        if any(m.get("is_3d_rot") for m in moved_objects):
            return None
        import copy as _copy
        import math as _math
        cls._ensure_mesh_poses(mesh)
        mv_by_oid = {str(m.get("object_id") or ""): m for m in moved_objects if m.get("object_id")}
        if not mv_by_oid:
            return None
        out = {k: v for k, v in mesh.items() if k not in ("parts", "buffers")}
        # Preserve cached binary vertex buffers (baked at each part's immutable `buf_pose`) so page reloads
        # after drags/rotations/scales NEVER trigger a 30-60s 289MB XML re-parse in assembly.load()!
        cached_bufs = mesh.get("buffers") or {}
        out["buffers"] = cached_bufs
        out["_buffers_stale"] = bool(mesh.get("_buffers_stale") or not cached_bufs)
        new_parts = []
        all_bb = None
        for p in (mesh.get("parts") or ()):
            np = _copy.deepcopy(p)
            oid = str(p.get("object_id") or "")
            mv = mv_by_oid.get(oid)
            if mv:
                rot_deg = float(mv.get("rot_z_deg") or 0.0)
                sc = float(mv.get("scale") or 1.0)
                sx = float(mv["scale_x"]) if mv.get("scale_x") is not None else sc
                sy = float(mv["scale_y"]) if mv.get("scale_y") is not None else sc
                sz = float(mv["scale_z"]) if mv.get("scale_z") is not None else sc
                rad = _math.radians(rot_deg)
                c, s = _math.cos(rad), _math.sin(rad)
                ocx, ocy = float(mv["old_cx"]), float(mv["old_cy"])
                ncx, ncy = float(mv["new_cx"]), float(mv["new_cy"])
                old_pose = np.get("pose") if isinstance(np.get("pose"), dict) else {}
                old_rot = float(old_pose.get("rot_z_deg") or 0.0)
                old_scale = float(old_pose.get("scale") or 1.0)
                old_sx = float(old_pose.get("scale_x") or old_scale)
                old_sy = float(old_pose.get("scale_y") or old_scale)
                old_sz = float(old_pose.get("scale_z") or old_scale)
                # World-axis non-uniform XY scale on an object rotated 90°/270° commutes with R(90°/270°) by swapping local X/Y;
                # oblique non-90° rotation + non-uniform XY scale introduces shear and falls back to exact structural reload.
                rot_mod = old_rot % 90.0
                if abs(sx - sy) > 1e-6 and rot_mod > 0.1 and rot_mod < 89.9:
                    return None
                swap_xy = abs(((old_rot % 180.0) - 90.0)) < 0.1
                new_sx = old_sx * (sy if swap_xy else sx)
                new_sy = old_sy * (sx if swap_xy else sy)
                new_sz = old_sz * sz
                np["pose"] = {
                    "cx": round(ncx, 3),
                    "cy": round(ncy, 3),
                    "rot_z_deg": round((old_rot + rot_deg) % 360.0, 3),
                    "scale": round(old_scale * sc, 5),
                    "scale_x": round(new_sx, 5),
                    "scale_y": round(new_sy, 5),
                    "scale_z": round(new_sz, 5),
                }
                hull = np.get("hull_2d")
                if hull and len(hull) >= 3:
                    nh = []
                    for pt in hull:
                        dx, dy = (float(pt[0]) - ocx) * sx, (float(pt[1]) - ocy) * sy
                        nh.append([round(dx * c - dy * s + ncx, 2), round(dx * s + dy * c + ncy, 2)])
                    np["hull_2d"] = nh
                    xs = [pt[0] for pt in nh]
                    ys = [pt[1] for pt in nh]
                    z0 = round(float(np["bbox"][2]) * sz, 3) if np.get("bbox") else 0.0
                    z1 = round(float(np["bbox"][5]) * sz, 3) if np.get("bbox") else 0.0
                    np["bbox"] = [round(min(xs), 3), round(min(ys), 3), z0, round(max(xs), 3), round(max(ys), 3), z1]
                elif np.get("bbox") and len(np["bbox"]) == 6:
                    b = np["bbox"]
                    corners = [(b[0], b[1]), (b[3], b[1]), (b[3], b[4]), (b[0], b[4])]
                    xs, ys = [], []
                    for px, py in corners:
                        dx, dy = (px - ocx) * sx, (py - ocy) * sy
                        xs.append(dx * c - dy * s + ncx)
                        ys.append(dx * s + dy * c + ncy)
                    np["bbox"] = [
                        round(min(xs), 3), round(min(ys), 3), round(float(b[2]) * sz, 3),
                        round(max(xs), 3), round(max(ys), 3), round(float(b[5]) * sz, 3),
                    ]
                if np.get("bbox") and len(np["bbox"]) == 6:
                    b = np["bbox"]
                    np["center"] = [
                        round((b[0] + b[3]) * 0.5, 3),
                        round((b[1] + b[4]) * 0.5, 3),
                        round((b[2] + b[5]) * 0.5, 3),
                    ]
                if 0.0 <= ncx <= bed_mm[0] and 0.0 <= ncy <= bed_mm[1]:
                    np["parked"] = False
            bb = np.get("bbox")
            if bb and len(bb) == 6:
                if all_bb is None:
                    all_bb = list(bb)
                else:
                    all_bb = [
                        min(all_bb[0], bb[0]), min(all_bb[1], bb[1]), min(all_bb[2], bb[2]),
                        max(all_bb[3], bb[3]), max(all_bb[4], bb[4]), max(all_bb[5], bb[5]),
                    ]
            new_parts.append(np)
        out["parts"] = new_parts
        if all_bb is not None:
            out["bbox"] = [round(v, 3) for v in all_bb]
        return out

    def _apply_fast_xml_plate_state_locked(self, pl, new_mesh, sess, invalidate_all_plates=False):
        """Update in-memory plate state for XML-only edits & undo/redo in <1 ms (no ZIP read or assembly.load)."""
        wp = sess.working_path
        targets = [x for x in self.plates if x["file"] == wp] if invalidate_all_plates else [pl]
        for x in targets:
            x["has_gcode"] = False
            x["_cached_gcode_path"] = None
            x["_cached_cli_res"] = None
            x["_parsed_slice"] = None
            x["_lint_report"] = None
            x["_layer_cache"] = {}
            x["_slice_3d_cache"] = None
            x["_generated_thumb"] = None
            self.slice_summaries.pop((wp, x["plate_num"]), None)
            self.slice_summaries.pop((x["file"], x["plate_num"]), None)
        if new_mesh is not None:
            self._ensure_mesh_poses(new_mesh)
            # Re-attach existing in-RAM binary vertex buffers onto undo/redo metadata snapshots when every
            # part's immutable `buf_pose` matches — avoids triggering an expensive XML re-parse on reload!
            if new_mesh.get("_buffers_stale") or not new_mesh.get("buffers"):
                prev_loaded = pl.get("_loaded_mesh") or (
                    self.print_loaded_mesh if self.state.get("active_plate_id") == pl["id"] else None
                )
                prev_bufs = (prev_loaded or {}).get("buffers") if (prev_loaded and not prev_loaded.get("_buffers_stale")) else None
                if prev_bufs:
                    prev_bp = {p["id"]: p.get("buf_pose") for p in (prev_loaded.get("parts") or ())}
                    new_parts = new_mesh.get("parts") or ()
                    if new_parts and all(
                        p["id"] in prev_bufs and p.get("buf_pose") == prev_bp.get(p["id"])
                        for p in new_parts
                    ):
                        new_mesh["buffers"] = prev_bufs
                        new_mesh["_buffers_stale"] = False
            pl["_loaded_mesh"] = new_mesh
        active_target = next((x for x in targets if x["id"] == self.state.get("active_plate_id")), None)
        for x in targets:
            self._restore_cached_slice_for_plate_locked(x)
        if active_target is not None:
            if new_mesh is not None and active_target["id"] == pl["id"]:
                self.print_loaded_mesh = new_mesh
            restored_parsed = active_target.get("_parsed_slice")
            self.parsed_slice = restored_parsed
            self.lint_report = active_target.get("_lint_report")
            self.layer_cache = active_target["_layer_cache"]
            self._slice_3d_cache = active_target.get("_slice_3d_cache")
            self.state["print_file"] = active_target["file"]
            self.state["plate"] = active_target["plate_num"]
            self.state["has_slice"] = restored_parsed is not None
            self.state["slice_version"] = int(active_target.get("slice_version") or 0)
            if restored_parsed is not None:
                lnums = (restored_parsed.get("layer_nums") or []) if isinstance(restored_parsed, dict) else []
                self.state["layer"] = lnums[-1] if lnums else 1
                self.state["seg_in_layer"] = None
                if isinstance(restored_parsed, dict) and restored_parsed.get("bbox"):
                    self.state["viewport_2d"] = {"bbox": [round(v, 2) for v in restored_parsed["bbox"]]}
            else:
                self.state["layer"] = None
                self.state["seg_in_layer"] = None
                self.state["gcode_open"] = False
                self.state["plate_view"] = "3d_model"
            self.state["has_assembly"] = bool(active_target.get("has_mesh", True)) or (self.print_loaded_mesh is not None)
        self._sync_active_world_fields()
        self._bump_state_rev_locked()
        return self.snapshot_state()

    def _sync_plates_after_edit_locked(self, sess, preferred_plate_num=None, preloaded_meshes=None, inspected=None):
        """Refresh self.plates entries from sess.working_path and reload active plate mesh."""
        wp = sess.working_path
        if inspected is None:
            inspected = assembly.inspect_3mf_plates(wp)
        old_for_file = {x["plate_num"]: x for x in self.plates if x["file"] == wp}
        insert_idx = next((i for i, x in enumerate(self.plates) if x["file"] == wp), None)
        other_plates = [x for x in self.plates if x["file"] != wp]
        used_ids = {x["id"] for x in other_plates}
        pre_map = preloaded_meshes or {}
        new_for_file = []
        src_file = self.plate_source_map.get(wp, wp)
        proj_id = self._project_id_for_source(src_file)
        for ps in inspected:
            pn = ps["plate_num"]
            prev = old_for_file.get(pn)
            if prev:
                pid = prev["id"]
                view_st = prev.get("view_state")
            else:
                pid = self._make_plate_id(wp, pn, existing_ids=used_ids)
                view_st = None
            used_ids.add(pid)
            rec = {
                "id": pid,
                "project_id": (prev.get("project_id") if prev else None) or proj_id,
                "source_file": (prev.get("source_file") if prev else None) or src_file,
                "file": wp,
                "plate_num": pn,
                "name": ps["name"],
                "has_gcode": bool(ps["has_gcode"]),
                "has_mesh": True,
                "thumb_file": ps.get("thumb_file"),
                "prediction_s": ps.get("prediction_s"),
                "weight_g": ps.get("weight_g"),
                "object_count": ps.get("object_count"),
                "_base_file_sig": (prev.get("_base_file_sig") if prev else None) or self._file_sig(self.plate_source_map.get(wp, wp)) or self._file_sig(wp),
                "_loaded_mesh": pre_map.get(pn),
                "_parsed_slice": None,
                "_lint_report": None,
                "_layer_cache": {},
                "_slice_3d_cache": None,
            }
            if view_st:
                rec["view_state"] = view_st
            new_for_file.append(rec)

        if insert_idx is None:
            self.plates = other_plates + new_for_file
        else:
            # Preserve exact plate order in the Left Drawer (never jump an edited plate to the bottom!)
            self.plates = other_plates[:insert_idx] + new_for_file + other_plates[insert_idx:]
        # Clear stale slice summaries for this working file
        for k in [k for k in self.slice_summaries if k[0] == wp]:
            self.slice_summaries.pop(k, None)

        target = None
        if preferred_plate_num is not None:
            target = next((x for x in new_for_file if x["plate_num"] == int(preferred_plate_num)), None)
        if target is None and new_for_file:
            target = new_for_file[0]
        if target is None and self.plates:
            target = self.plates[0]
        if target:
            self._activate_plate_locked(target["id"], preferred_view="3d_model")
        self._bump_state_rev_locked()
        return self.snapshot_state()

    def _transform_pins_for_moved_objects_locked(self, moved_objects, wp, old_plate_id_by_pnum, new_plate_id_by_pnum, bed_mm=None):
        """Translate & rotate print-mode pins along with any moved/consolidated 3D parts."""
        if not moved_objects or not self.state.get("pins"):
            return
        import math
        eff_bed = bed_mm if bed_mm is not None else self.active_bed_mm()
        bed_cx, bed_cy = layout.bed_center_xy(eff_bed)
        for pin in self.state["pins"]:
            if pin.get("mode") not in ("print", "slice"):
                continue
            if pin.get("x") is None or pin.get("y") is None:
                continue
            pid_on_pin = pin.get("plate_id")
            px_cad = float(pin["x"]) + bed_cx
            py_cad = float(pin["y"]) + bed_cy

            matched = None
            # 1. Exact part_id match (on matching plate if plate_id is set)
            pin_part_id = pin.get("part_id")
            if pin_part_id:
                for mv in moved_objects:
                    src_pid = old_plate_id_by_pnum.get(mv["old_plate_num"])
                    if pid_on_pin and src_pid and pid_on_pin != src_pid:
                        continue
                    if pin_part_id in (mv.get("part_ids") or ()):
                        matched = mv
                        break
            # 2. Spatial bbox match (for pins dropped in Sliced mode where part_id is None)
            if matched is None:
                best_dist = 8.0
                for mv in moved_objects:
                    src_pid = old_plate_id_by_pnum.get(mv["old_plate_num"])
                    if pid_on_pin and src_pid and pid_on_pin != src_pid:
                        continue
                    bb = mv.get("old_bbox") or []
                    if len(bb) >= 6:
                        dx_box = max(bb[0] - px_cad, 0.0, px_cad - bb[3])
                        dy_box = max(bb[1] - py_cad, 0.0, py_cad - bb[4])
                        d_box = math.hypot(dx_box, dy_box)
                        if d_box <= best_dist:
                            best_dist = d_box
                            matched = mv
            if matched is None:
                continue

            rad = math.radians(float(matched.get("rot_z_deg") or 0.0))
            sc = float(matched.get("scale") or 1.0)
            sx = float(matched["scale_x"]) if matched.get("scale_x") is not None else sc
            sy = float(matched["scale_y"]) if matched.get("scale_y") is not None else sc
            sz = float(matched["scale_z"]) if matched.get("scale_z") is not None else sc
            c, s = math.cos(rad), math.sin(rad)
            dx = (px_cad - float(matched["old_cx"])) * sx
            dy = (py_cad - float(matched["old_cy"])) * sy
            new_x_cad = dx * c - dy * s + float(matched["new_cx"])
            new_y_cad = dx * s + dy * c + float(matched["new_cy"])
            pin["x"] = round(new_x_cad - bed_cx, 3)
            pin["y"] = round(new_y_cad - bed_cy, 3)
            if pin.get("z") is not None and abs(sz - 1.0) > 1e-6:
                pin["z"] = round(float(pin["z"]) * sz, 3)
            if pin.get("nx") is not None and pin.get("ny") is not None:
                nnx = float(pin["nx"]) / sx
                nny = float(pin["ny"]) / sy
                nnz = float(pin["nz"]) / sz if pin.get("nz") is not None else None
                if abs(rad) > 1e-6:
                    rnx = nnx * c - nny * s
                    rny = nnx * s + nny * c
                else:
                    rnx, rny = nnx, nny
                if abs(rad) > 1e-6 or abs(sx - sy) > 1e-6 or abs(sx - sz) > 1e-6:
                    nlen = math.sqrt(rnx * rnx + rny * rny + ((nnz * nnz) if nnz is not None else 0.0))
                    if nlen > 1e-6:
                        pin["nx"] = round(rnx / nlen, 4)
                        pin["ny"] = round(rny / nlen, 4)
                        if nnz is not None:
                            pin["nz"] = round(nnz / nlen, 4)
            cam = pin.get("camera")
            if isinstance(cam, dict):
                for ck in ("pos", "target"):
                    vec = cam.get(ck)
                    if isinstance(vec, list) and len(vec) == 3:
                        cx_cad = float(vec[0]) + bed_cx
                        cy_cad = -float(vec[2]) + bed_cy
                        cdx = (cx_cad - float(matched["old_cx"])) * sx
                        cdy = (cy_cad - float(matched["old_cy"])) * sy
                        ncx = cdx * c - cdy * s + float(matched["new_cx"])
                        ncy = cdx * s + cdy * c + float(matched["new_cy"])
                        ny_cam = float(vec[1]) * sz if abs(sz - 1.0) > 1e-6 else float(vec[1])
                        cam[ck] = [round(ncx - bed_cx, 2), round(ny_cam, 2), round(-(ncy - bed_cy), 2)]
            new_pid = new_plate_id_by_pnum.get(matched["new_plate_num"])
            if new_pid:
                pin["plate_id"] = new_pid

    def _plate_edit_bambu_cli_arrange(self, body):
        """Run external Bambu Studio CLI arrange outside `self.lock` so state/HTTP stays responsive."""
        with self.lock:
            sess, pl = self._ensure_plate_session_locked(body.get("plate_id"))
            pn = int(body.get("plate_num") or pl["plate_num"])
            pl_id = pl["id"]
            working_path = sess.working_path
            work_dir = sess.work_dir
            plates_before = len(self.plates)
            rev_before = sess.revision

        # Blocking disk flush + external CLI process runs strictly OUTSIDE self.lock
        sess.flush_to_disk(wait=True)
        in_tmp = os.path.join(work_dir, "cli_arrange_in_%s.3mf" % uuid.uuid4().hex[:8])
        out_tmp = os.path.join(work_dir, "cli_arranged_%s.3mf" % uuid.uuid4().hex[:8])
        try:
            shutil.copy2(working_path, in_tmp)
            gui_slicer.arrange_file(in_tmp, out_tmp)
            inspected_out = assembly.inspect_3mf_plates(out_tmp)
        except Exception:
            for tmp_p in (in_tmp, out_tmp):
                try:
                    if os.path.isfile(tmp_p):
                        os.remove(tmp_p)
                except OSError:
                    pass
            raise
        finally:
            try:
                if os.path.isfile(in_tmp):
                    os.remove(in_tmp)
            except OSError:
                pass

        # Validate & commit under self.lock
        try:
            with self.lock:
                sess_active = any(v is sess for v in self.plate_sessions.values())
                has_live_plate = any(x.get("file") == sess.working_path for x in self.plates)
                if not sess_active or not has_live_plate:
                    raise RuntimeError("project was closed while arrange was running; please retry")
                if sess.revision != rev_before:
                    raise RuntimeError("plate was modified while arrange was running; please retry")
                sess.replace_working_file(out_tmp, label="Bambu CLI Arrange")
                out_tmp = None
                self._sync_plates_after_edit_locked(sess, preferred_plate_num=pn, inspected=inspected_out)
                res = {
                    "ok": True,
                    "engine": "bambu_cli",
                    "plates_before": plates_before,
                    "plates_after": len(inspected_out),
                    "utilization_pct": 0,
                    "revision": sess.revision,
                    "can_undo": bool(sess.undo_stack),
                    "can_redo": bool(sess.redo_stack),
                }
                edited_pids = [x["id"] for x in self.plates if x["file"] == sess.working_path]
                if pl_id and pl_id not in edited_pids:
                    edited_pids.append(pl_id)
        finally:
            if out_tmp and os.path.isfile(out_tmp):
                try:
                    os.remove(out_tmp)
                except OSError:
                    pass

        for pid in edited_pids:
            self.orchestrator.cancel_slice(plate_id=pid)
        st = self.snapshot_state()
        res["state"] = st
        res["violations"] = self.get_plate_violations(st.get("active_plate_id"))
        self.broadcast("loaded", st)
        self._schedule_save_session(immediate=True)
        return res

    def _dirty_plate_edit_sessions_locked(self, op, body):
        """Return any dirty sessions involved in cross-file plate edits (caller holds `self.lock`)."""
        dirty_sessions = []
        if op == "move_parts":
            pl = self._active_plate_record_locked(body.get("plate_id"))
            if pl:
                s = self._session_for_file_locked(pl.get("file"))
                if s is not None and s.is_dirty():
                    dirty_sessions.append(s)
            tgt_id = body.get("target_plate_id")
            if tgt_id and tgt_id != "new":
                tpl = next((x for x in self.plates if x["id"] == tgt_id), None)
                if tpl:
                    ts = self._session_for_file_locked(tpl.get("file"))
                    if ts is not None and ts.is_dirty() and ts not in dirty_sessions:
                        dirty_sessions.append(ts)
        elif op == "merge":
            for key in ("source_plate_id", "target_plate_id"):
                xpl = next((x for x in self.plates if x["id"] == body.get(key)), None)
                if xpl:
                    s = self._session_for_file_locked(xpl.get("file"))
                    if s is not None and s.is_dirty() and s not in dirty_sessions:
                        dirty_sessions.append(s)
        elif op == "consolidate":
            pids = body.get("plate_ids")
            pid_set = set(pids) if pids else None
            for x in self.plates:
                if pid_set is None or x["id"] in pid_set:
                    s = self._session_for_file_locked(x.get("file"))
                    if s is not None and s.is_dirty() and s not in dirty_sessions:
                        dirty_sessions.append(s)
        return dirty_sessions

    def _preflush_plate_edit_sessions(self, op, body):
        """Flush any dirty sessions involved in cross-file plate edits strictly OUTSIDE `self.lock`."""
        if op not in ("move_parts", "merge", "consolidate"):
            return
        for _ in range(3):
            with self.lock:
                dirty_sessions = self._dirty_plate_edit_sessions_locked(op, body)
            if not dirty_sessions:
                return
            for s in dirty_sessions:
                s.flush_to_disk(wait=True)

    def _finish_plate_edit_locked(
        self, op, sess, pl, res, pref_pn, preloaded_meshes,
        fast_xml_mode, fast_xml_mesh, fast_xml_all_plates,
        old_plate_id_by_pnum, pins_before_edit,
        fast_xml_assembly_only=False,
        fast_xml_pl=None,
    ):
        """Finalize in-memory plate state & pin transforms under `self.lock` after a plate edit."""
        if fast_xml_mode and fast_xml_assembly_only:
            self._sync_project_assembly_from_xml_locked(sess)
            self._sync_active_world_fields()
            self._bump_state_rev_locked()
            res["can_undo"] = bool(sess.undo_stack)
            res["can_redo"] = bool(sess.redo_stack)
            return []
        if fast_xml_mode:
            self._sync_project_assembly_from_xml_locked(sess)
        elif not self._sync_project_assembly_from_xml_locked(sess):
            self._project_assembly_cache = None
        cur_old_map = {x["plate_num"]: x["id"] for x in self.plates if x["file"] == sess.working_path} or old_plate_id_by_pnum
        target_xml_pl = fast_xml_pl if fast_xml_pl is not None else pl
        if fast_xml_mode:
            self._apply_fast_xml_plate_state_locked(target_xml_pl, fast_xml_mesh, sess, invalidate_all_plates=fast_xml_all_plates)
        else:
            self._sync_plates_after_edit_locked(sess, preferred_plate_num=pref_pn, preloaded_meshes=preloaded_meshes)
        moved_objs = res.get("moved_objects") or []
        if moved_objs and op not in ("undo", "redo"):
            new_plate_id_by_pnum = {x["plate_num"]: x["id"] for x in self.plates if x["file"] == sess.working_path}
            if not fast_xml_mode:
                self.pin_undo_snapshots[(sess.working_path, sess.revision)] = pins_before_edit
            self._transform_pins_for_moved_objects_locked(moved_objs, sess.working_path, cur_old_map, new_plate_id_by_pnum)
        res["can_undo"] = bool(sess.undo_stack)
        res["can_redo"] = bool(sess.redo_stack)
        if fast_xml_mode and not fast_xml_all_plates:
            edited_pids = [target_xml_pl["id"]] if target_xml_pl and target_xml_pl.get("id") else []
        else:
            edited_pids = [x["id"] for x in self.plates if x["file"] == sess.working_path]
            if pl.get("id") and pl["id"] not in edited_pids:
                edited_pids.append(pl["id"])
        return edited_pids

    def plate_edit(self, op, body):
        """Dispatch a non-destructive .3mf plate edit, broadcast updated state, and return result."""
        if op != "duplicate" and isinstance(body, dict) and body.get("dry_run"):
            raise ValueError("dry_run is only supported for 'duplicate', not %r" % op)
        if op == "consolidate" and str(body.get("engine") or "outline_2d") == "bambu_cli":
            return self._plate_edit_bambu_cli_arrange(body)
        self._preflush_plate_edit_sessions(op, body)
        post_flush_sess = None
        bump_geom_rev = False
        edited_pids = []
        for _attempt in range(4):
            retry_flush = []
            post_flush_sess = None
            bump_geom_rev = False
            edited_pids = []
            with self.lock:
                if op in ("move_parts", "merge", "consolidate"):
                    retry_flush = self._dirty_plate_edit_sessions_locked(op, body)
                if not retry_flush:
                    import copy as _copy
                    pins_before_edit = _copy.deepcopy(self.state.get("pins") or [])
                    sess, pl = self._ensure_plate_session_locked(body.get("plate_id"))
                    pn = int(body.get("plate_num") or pl["plate_num"])
                    pr = self.printer_mgr.get(self.orchestrator.selected_printer_id)
                    bed_mm = tuple(pr.get("bed_mm") or layout.DEFAULT_BED_MM)
                    excl_mm = layout.resolve_exclude_mm(pr.get("exclude_mm"))
                    old_plate_id_by_pnum = {x["plate_num"]: x["id"] for x in self.plates if x["file"] == sess.working_path}

                    preloaded_meshes = None
                    fast_xml_mesh = None
                    fast_xml_pl = pl
                    fast_xml_mode = False
                    fast_xml_all_plates = False
                    fast_xml_assembly_only = False
                    prev_mesh = pl.get("_loaded_mesh") or (
                        self.print_loaded_mesh if self.state.get("active_plate_id") == pl["id"] else None
                    )
                    if prev_mesh is not None:
                        self._ensure_mesh_poses(prev_mesh, bed_mm=bed_mm)
                    if op not in ("undo", "redo"):
                        if op in ("transform", "visibility", "autofix", "duplicate", "delete_parts", "delete_plate"):
                            stash_targets = [pl]
                        elif op == "create_plate":
                            stash_targets = []
                        elif op == "move_parts":
                            stash_targets = []
                            tgt_id = body.get("target_plate_id")
                            if tgt_id and tgt_id != "new":
                                tpl_s = next((x for x in self.plates if x["id"] == tgt_id and x is not pl), None)
                                if tpl_s is not None:
                                    stash_targets.append(tpl_s)
                            elif body.get("target_plate_num") is not None:
                                tpl_s = next((x for x in self.plates if x.get("file") == sess.working_path and x["plate_num"] == int(body["target_plate_num"]) and x is not pl), None)
                                if tpl_s is not None:
                                    stash_targets.append(tpl_s)
                            stash_targets.append(pl)
                        elif op == "merge":
                            stash_targets = []
                            for mk in ("source_plate_id", "target_plate_id"):
                                mpl_s = next((x for x in self.plates if x["id"] == body.get(mk)), None)
                                if mpl_s is not None and mpl_s not in stash_targets:
                                    stash_targets.append(mpl_s)
                        elif op == "consolidate" and body.get("plate_ids"):
                            pid_set_s = set(body.get("plate_ids") or ())
                            stash_targets = [x for x in self.plates if x["id"] in pid_set_s and x is not pl]
                            if pl["id"] in pid_set_s:
                                stash_targets.append(pl)
                        else:
                            same_file_others = [x for x in self.plates if x.get("file") == sess.working_path and x is not pl]
                            stash_targets = same_file_others + [pl]
                        self._stash_plate_slices_for_undo_locked(stash_targets)

                    if op == "transform":
                        known_parts = self._known_parts_from_mesh(prev_mesh)
                        prev_snap = {"mesh": self._clone_mesh_meta_snapshot(prev_mesh), "pins": pins_before_edit, "plate_num": pn} if prev_mesh is not None else None
                        rev_before = sess.revision
                        res = sess.transform_parts(
                            pn, body.get("transforms") or [], bed_mm=bed_mm,
                            known_parts=known_parts, refresh_thumbs=(), defer_disk=True,
                        )
                        if prev_snap is not None and sess.revision != rev_before:
                            sess.attach_top_undo_meta(prev_snap)
                        fast_mesh = self._transform_loaded_mesh_in_memory(prev_mesh, res.get("moved_objects"), bed_mm=bed_mm)
                        if fast_mesh is not None:
                            fast_xml_mesh = fast_mesh
                            fast_xml_mode = True
                        elif res.get("moved_objects"):
                            post_flush_sess = sess
                            bump_geom_rev = True
                            fast_xml_mode = False
                        elif prev_mesh is not None:
                            fast_xml_mesh = prev_mesh
                            fast_xml_mode = True
                        pref_pn = pn
                    elif op == "duplicate":
                        res = sess.duplicate_parts(
                            pn, body.get("part_ids") or [],
                            count=int(body.get("count") or 2),
                            auto_pack=bool(body.get("auto_pack", True)),
                            dry_run=bool(body.get("dry_run", False)),
                            spacing_mm=float(body.get("spacing_mm") or 4.0),
                            add_brim=bool(body.get("add_brim", False)),
                            auto_rotate=bool(body.get("auto_rotate", True)),
                            split_by_material=bool(body.get("split_by_material", True)),
                            split_by_color=bool(body.get("split_by_color", False)),
                            bed_mm=bed_mm, exclude_mm=excl_mm,
                        )
                        if body.get("dry_run"):
                            return res
                        pref_pn = pn
                    elif op == "move_parts":
                        tgt_id = body.get("target_plate_id")
                        cross_file_tpl = None
                        if tgt_id == "new":
                            tgt_pn = "new"
                        elif body.get("target_plate_num") is not None:
                            tgt_pn = int(body["target_plate_num"])
                        else:
                            tpl = next((x for x in self.plates if x["id"] == tgt_id), None)
                            if not tpl:
                                raise ValueError("target plate not found: %r" % tgt_id)
                            if tpl["file"] != pl["file"]:
                                cross_file_tpl = tpl
                            else:
                                tgt_pn = tpl["plate_num"]
                        if cross_file_tpl is not None:
                            tgt_sess, tgt_pl = self._ensure_plate_session_locked(cross_file_tpl["id"])
                            part_ids = body.get("part_ids") or []
                            res = tgt_sess.import_from_3mf(
                                sess.working_path, pn, tgt_pl["plate_num"],
                                part_ids=part_ids, auto_pack=True,
                                spacing_mm=float(body.get("spacing_mm") or 4.0),
                                add_brim=bool(body.get("add_brim", False)),
                                auto_rotate=bool(body.get("auto_rotate", True)),
                                split_by_material=bool(body.get("split_by_material", True)),
                                split_by_color=bool(body.get("split_by_color", False)),
                                bed_mm=bed_mm, exclude_mm=excl_mm,
                            )
                            sess.delete_parts(pn, part_ids)
                            self._sync_plates_after_edit_locked(sess, preferred_plate_num=None)
                            self.cross_file_undo.append({
                                "dst_wp": tgt_sess.working_path,
                                "dst_rev": tgt_sess.revision,
                                "src_sessions": [sess],
                                "restored_plates": [],
                            })
                            sess = tgt_sess
                            pref_pn = tgt_pl["plate_num"]
                            res["moved"] = res.get("imported", len(part_ids))
                            res["target_plate_num"] = tgt_pl["plate_num"]
                        else:
                            res = sess.move_parts_to_plate(pn, body.get("part_ids") or [], tgt_pn, bed_mm=bed_mm)
                            pref_pn = res.get("target_plate_num") or pn
                    elif op == "visibility":
                        known_parts = self._known_parts_from_mesh(prev_mesh)
                        prev_snap = {"mesh": self._clone_mesh_meta_snapshot(prev_mesh), "pins": pins_before_edit, "plate_num": pn} if prev_mesh is not None else None
                        rev_before = sess.revision
                        res = sess.set_parts_visibility(
                            pn, body.get("part_ids") or [], bool(body.get("hidden")),
                            known_parts=known_parts, defer_disk=True,
                        )
                        if prev_snap is not None and sess.revision != rev_before:
                            sess.attach_top_undo_meta(prev_snap)
                        if prev_mesh is not None:
                            fast_xml_mesh = self._apply_visibility_in_memory(prev_mesh, res.get("changed_oids") or body.get("part_ids"), bool(body.get("hidden")))
                            fast_xml_mode = True
                        pref_pn = pn
                    elif op == "delete_parts":
                        res = sess.delete_parts(pn, body.get("part_ids") or [])
                        pref_pn = pn
                    elif op == "create_plate":
                        res = sess.create_plate(name=body.get("name"))
                        pref_pn = res["plate_num"]
                    elif op == "delete_plate":
                        res = sess.delete_plate(pn)
                        pref_pn = None
                    elif op == "merge":
                        src_pl = next((x for x in self.plates if x["id"] == body.get("source_plate_id")), None)
                        tgt_pl = next((x for x in self.plates if x["id"] == body.get("target_plate_id")), None)
                        if not src_pl or not tgt_pl:
                            raise ValueError("source and target plates required")
                        if src_pl["file"] != tgt_pl["file"]:
                            # Cross-.3mf drag consolidation: destination is the dropped-onto plate (tgt_pl)!
                            tgt_sess, tgt_pl = self._ensure_plate_session_locked(tgt_pl["id"])
                            src_sess, src_pl = self._ensure_plate_session_locked(src_pl["id"])
                            src_file_plates = [x for x in self.plates if x["file"] == src_sess.working_path]
                            res = tgt_sess.import_from_3mf(
                                src_sess.working_path, src_pl["plate_num"], tgt_pl["plate_num"],
                                auto_pack=True,
                                spacing_mm=float(body.get("spacing_mm") or 4.0),
                                add_brim=bool(body.get("add_brim", False)),
                                auto_rotate=bool(body.get("auto_rotate", True)),
                                split_by_material=bool(body.get("split_by_material", True)),
                                split_by_color=bool(body.get("split_by_color", False)),
                                bed_mm=bed_mm, exclude_mm=excl_mm,
                            )
                            if len(src_file_plates) > 1:
                                src_sess.delete_plate(src_pl["plate_num"])
                                self._sync_plates_after_edit_locked(src_sess, preferred_plate_num=None)
                                self.cross_file_undo.append({
                                    "dst_wp": tgt_sess.working_path,
                                    "dst_rev": tgt_sess.revision,
                                    "src_sessions": [src_sess],
                                    "restored_plates": [],
                                })
                            else:
                                saved_rec = {k: v for k, v in src_pl.items() if not k.startswith("_")}
                                self.plates = [x for x in self.plates if x["id"] != src_pl["id"]]
                                self.cross_file_undo.append({
                                    "dst_wp": tgt_sess.working_path,
                                    "dst_rev": tgt_sess.revision,
                                    "src_sessions": [],
                                    "restored_plates": [saved_rec],
                                })
                            sess = tgt_sess
                            pref_pn = tgt_pl["plate_num"]
                        else:
                            tgt_sess, tgt_pl = self._ensure_plate_session_locked(tgt_pl["id"])
                            res = tgt_sess.consolidate(
                                plate_nums=[tgt_pl["plate_num"], src_pl["plate_num"]],
                                spacing_mm=float(body.get("spacing_mm") or 4.0),
                                add_brim=bool(body.get("add_brim", False)),
                                auto_rotate=bool(body.get("auto_rotate", True)),
                                split_by_material=bool(body.get("split_by_material", True)),
                                split_by_color=bool(body.get("split_by_color", False)),
                                bed_mm=bed_mm, exclude_mm=excl_mm,
                            )
                            sess = tgt_sess
                            pref_pn = tgt_pl["plate_num"]
                    elif op == "consolidate":
                        pids = body.get("plate_ids")
                        part_ids_filter = body.get("part_ids")
                        other_file_plates = [
                            x for x in self.plates
                            if x["file"] != sess.working_path and (not pids or x["id"] in set(pids))
                        ] if not part_ids_filter else []
                        total_before = len(self.plates) if not pids else len(pids)
                        if other_file_plates:
                            # Cross-.3mf Consolidate: import selected other-file plates onto the anchored plate's working .3mf, then pack!
                            same_file_pnums = [
                                x["plate_num"] for x in self.plates
                                if x["file"] == sess.working_path and x["id"] in set(pids)
                            ] if pids else None
                            if same_file_pnums is not None and pn not in same_file_pnums:
                                same_file_pnums.append(pn)
                            sess.push_file_undo("Consolidate across %d plates" % total_before)
                            saved_others = []
                            src_sessions_to_sync = []
                            other_ids = {x["id"] for x in other_file_plates}
                            for opl in other_file_plates:
                                osess, opl_ref = self._ensure_plate_session_locked(opl["id"])
                                sess.import_from_3mf(
                                    osess.working_path, opl_ref["plate_num"], pn,
                                    auto_pack=False, push_undo=False,
                                    bed_mm=bed_mm, exclude_mm=excl_mm,
                                )
                                remaining_in_other = [
                                    x for x in self.plates
                                    if x["file"] == osess.working_path and x["id"] not in other_ids
                                ]
                                if remaining_in_other:
                                    osess.delete_plate(opl_ref["plate_num"])
                                    if osess not in src_sessions_to_sync:
                                        src_sessions_to_sync.append(osess)
                                else:
                                    saved_others.append({k: v for k, v in opl_ref.items() if not k.startswith("_")})
                            self.plates = [x for x in self.plates if x["id"] not in other_ids]
                            for osess in src_sessions_to_sync:
                                self._sync_plates_after_edit_locked(osess, preferred_plate_num=None)
                            res = sess.consolidate(
                                plate_nums=same_file_pnums,
                                spacing_mm=float(body.get("spacing_mm") or 4.0),
                                add_brim=bool(body.get("add_brim", False)),
                                auto_rotate=bool(body.get("auto_rotate", True)),
                                split_by_material=bool(body.get("split_by_material", True)),
                                split_by_color=bool(body.get("split_by_color", False)),
                                bed_mm=bed_mm, exclude_mm=excl_mm,
                            )
                            # Collapse intermediate snapshot so 1 Undo reverts the entire cross-file consolidation
                            if len(sess.undo_stack) >= 2:
                                sess.pop_undo_entry()
                            self.cross_file_undo.append({
                                "dst_wp": sess.working_path,
                                "dst_rev": sess.revision,
                                "src_sessions": src_sessions_to_sync,
                                "restored_plates": saved_others,
                            })
                            res["plates_before"] = total_before
                            pref_pn = (res.get("plate_nums") or [pn])[0]
                        else:
                            pnums = [x["plate_num"] for x in self.plates if x["file"] == sess.working_path and x["id"] in set(pids)] if pids else None
                            res = sess.consolidate(
                                plate_nums=pnums,
                                part_ids=part_ids_filter,
                                spacing_mm=float(body.get("spacing_mm") or 4.0),
                                add_brim=bool(body.get("add_brim", False)),
                                auto_rotate=bool(body.get("auto_rotate", True)),
                                split_by_material=bool(body.get("split_by_material", True)),
                                split_by_color=bool(body.get("split_by_color", False)),
                                bed_mm=bed_mm, exclude_mm=excl_mm,
                            )
                            pref_pn = (res.get("plate_nums") or [pn])[0]
                    elif op == "autofix":
                        known_parts = self._known_parts_from_mesh(prev_mesh)
                        pt_autofix = self._prime_tower_for_plate_locked(pl, prev_mesh, bed_mm=bed_mm)
                        prev_snap = {"mesh": self._clone_mesh_meta_snapshot(prev_mesh), "pins": pins_before_edit, "plate_num": pn} if prev_mesh is not None else None
                        rev_before = sess.revision
                        res = sess.autofix_plate(
                            pn, issue_part_ids=body.get("part_ids"), bed_mm=bed_mm, exclude_mm=excl_mm,
                            known_parts=known_parts, refresh_thumbs=(), defer_disk=True,
                            prime_tower=pt_autofix, repack=bool(body.get("repack", False)),
                            max_z_mm=self._printer_max_z_mm(pr),
                        )
                        pl["_cli_violations"] = None
                        pl["_viol_cache"] = None
                        if prev_snap is not None and sess.revision != rev_before:
                            sess.attach_top_undo_meta(prev_snap)
                        fast_mesh = self._transform_loaded_mesh_in_memory(prev_mesh, res.get("moved_objects"), bed_mm=bed_mm)
                        if fast_mesh is not None:
                            fast_xml_mesh = fast_mesh
                            fast_xml_mode = True
                        elif res.get("moved_objects"):
                            post_flush_sess = sess
                            bump_geom_rev = True
                            fast_xml_mode = False
                        elif prev_mesh is not None:
                            fast_xml_mesh = prev_mesh
                            fast_xml_mode = True
                        pref_pn = pn
                    elif op == "bed_type":
                        prev_snap = {"mesh": self._clone_mesh_meta_snapshot(prev_mesh), "pins": pins_before_edit, "plate_num": pn} if prev_mesh is not None else None
                        rev_before = sess.revision
                        res = sess.set_bed_type(body["bed_type"], defer_disk=True)
                        if prev_snap is not None and sess.revision != rev_before:
                            sess.attach_top_undo_meta(prev_snap)
                        if prev_mesh is not None:
                            fast_xml_mesh = self._apply_bed_type_in_memory(prev_mesh, body["bed_type"])
                            fast_xml_mode = True
                            fast_xml_all_plates = True
                        for x in self.plates:
                            if x.get("file") == sess.working_path:
                                x["_bed_type"] = body["bed_type"]
                        pref_pn = pn
                    elif op == "prime_tower":
                        prev_snap = {"mesh": self._clone_mesh_meta_snapshot(prev_mesh), "pins": pins_before_edit, "plate_num": pn} if prev_mesh is not None else None
                        rev_before = sess.revision
                        enabled = bool(body.get("enabled", True))
                        res = sess.set_prime_tower(enabled, defer_disk=True)
                        if prev_snap is not None and sess.revision != rev_before:
                            sess.attach_top_undo_meta(prev_snap)
                        if prev_mesh is not None:
                            fast_xml_mesh = self._apply_prime_tower_in_memory(prev_mesh, enabled)
                            fast_xml_mode = True
                            fast_xml_all_plates = True
                        pref_pn = pn
                    elif op == "undo":
                        xf = None
                        if self.cross_file_undo and self.cross_file_undo[-1]["dst_wp"] == sess.working_path and self.cross_file_undo[-1]["dst_rev"] == sess.revision:
                            xf = self.cross_file_undo.pop()
                        pin_snap = self.pin_undo_snapshots.pop((sess.working_path, sess.revision), None)
                        top_entry = sess.undo_stack[-1] if (sess.undo_stack and isinstance(sess.undo_stack[-1], dict)) else None
                        top_meta = top_entry.get("meta") if top_entry else None
                        top_label = str((top_entry or {}).get("label") or "")
                        top_asm_only = isinstance(top_meta, dict) and bool(top_meta.get("assembly_only"))
                        top_settings_only = (
                            (isinstance(top_meta, dict) and bool(top_meta.get("settings_only")))
                            or top_label.startswith((
                                "Update slicer settings", "Update project settings",
                                "Update plate settings", "Update object settings",
                                "Update part settings", "Switch preset to",
                            ))
                        )
                        top_omit_pins = top_asm_only and top_meta.get("pins") is None
                        top_meta_pn = int(top_meta.get("plate_num") or pn) if isinstance(top_meta, dict) else pn
                        target_pl_for_meta = (
                            next((x for x in self.plates if x["file"] == sess.working_path and x["plate_num"] == top_meta_pn), pl)
                            if top_meta_pn != pn else pl
                        )
                        target_prev_mesh = (
                            target_pl_for_meta.get("_loaded_mesh")
                            if target_pl_for_meta is not pl else prev_mesh
                        )
                        if target_prev_mesh is not None:
                            self._ensure_mesh_poses(target_prev_mesh, bed_mm=bed_mm)
                        # Preserve State B slice before Undo so Redo restores it in 0 ms
                        if top_entry is not None and not top_asm_only:
                            if top_settings_only or top_entry.get("kind") != "xml":
                                same_others = [x for x in self.plates if x.get("file") == sess.working_path and x is not target_pl_for_meta]
                                self._stash_plate_slices_for_undo_locked(same_others + [target_pl_for_meta])
                            else:
                                self._stash_plate_slices_for_undo_locked([target_pl_for_meta])
                        if top_settings_only:
                            cur_meta = {"settings_only": True}
                        elif top_asm_only:
                            cur_meta = {"mesh": self._clone_mesh_meta_snapshot(target_prev_mesh) if target_prev_mesh is not None else None, "pins": None if top_omit_pins else pins_before_edit, "plate_num": top_meta_pn, "assembly_only": True}
                        else:
                            cur_meta = {"mesh": self._clone_mesh_meta_snapshot(target_prev_mesh), "pins": pins_before_edit, "plate_num": top_meta_pn} if target_prev_mesh is not None else None
                        res = sess.undo(current_meta=cur_meta, defer_disk=True)
                        if not res.get("ok"):
                            return res
                        restored_meta = res.pop("restored_meta", None)
                        restored_label = str(res.get("label") or "")
                        restored_settings_only = (
                            (isinstance(restored_meta, dict) and bool(restored_meta.get("settings_only")))
                            or restored_label.startswith((
                                "Update slicer settings", "Update project settings",
                                "Update plate settings", "Update object settings",
                                "Update part settings", "Switch preset to",
                            ))
                        )
                        restored_omit_pins = isinstance(restored_meta, dict) and bool(restored_meta.get("assembly_only")) and restored_meta.get("pins") is None
                        if isinstance(restored_meta, dict) and restored_meta.get("pins") is not None:
                            self.state["pins"] = _copy.deepcopy(restored_meta["pins"])
                        elif pin_snap is not None and not restored_omit_pins and not restored_settings_only:
                            self.state["pins"] = pin_snap
                        if res.get("kind") == "xml" and not xf and isinstance(restored_meta, dict) and restored_meta.get("assembly_only"):
                            fast_xml_mode = True
                            fast_xml_assembly_only = True
                        elif res.get("kind") == "xml" and not xf and restored_settings_only:
                            # Slicer-settings-only XML undo: geometry & part poses are untouched (<1ms, zero ZIP flush or assembly.load!)
                            bt_now = sess.get_bed_type(plate_num=pn)
                            pt_cfg = sess.get_prime_tower_cfg()
                            pt_now = pt_cfg.get("enabled") if isinstance(pt_cfg, dict) else None
                            for x in self.plates:
                                if x.get("file") == sess.working_path and bt_now:
                                    x["_bed_type"] = bt_now
                            if prev_mesh is not None:
                                m_upd = prev_mesh
                                if bt_now:
                                    m_upd = self._apply_bed_type_in_memory(m_upd, bt_now)
                                if pt_now is not None:
                                    m_upd = self._apply_prime_tower_in_memory(m_upd, bool(pt_now))
                                fast_xml_mesh = m_upd
                            fast_xml_mode = True
                            fast_xml_all_plates = True
                        elif res.get("kind") == "xml" and not xf and isinstance(restored_meta, dict) and restored_meta.get("mesh") is not None:
                            meta_pn = int(restored_meta.get("plate_num") or pn)
                            if meta_pn == pn:
                                fast_xml_pl = pl
                                fast_xml_mesh = restored_meta["mesh"]
                                fast_xml_mode = True
                            else:
                                other_pl = next((x for x in self.plates if x["file"] == sess.working_path and x["plate_num"] == meta_pn), None)
                                if other_pl is not None:
                                    fast_xml_pl = other_pl
                                    fast_xml_mesh = restored_meta["mesh"]
                                    fast_xml_mode = True
                                else:
                                    post_flush_sess = sess
                        elif res.get("kind") == "xml" and not xf:
                            # XML undo without cached mesh metadata: flush outside lock before full sync
                            post_flush_sess = sess
                        if xf:
                            for ss in xf.get("src_sessions") or []:
                                ss.undo()
                                self._sync_plates_after_edit_locked(ss, preferred_plate_num=None)
                            for rrec in xf.get("restored_plates") or []:
                                if not any(x["id"] == rrec["id"] for x in self.plates):
                                    restored = dict(rrec)
                                    restored.update({
                                        "_loaded_mesh": None,
                                        "_parsed_slice": None,
                                        "_lint_report": None,
                                        "_layer_cache": {},
                                        "_slice_3d_cache": None,
                                    })
                                    self.plates.append(restored)
                        pref_pn = pn
                    elif op == "redo":
                        top_entry = sess.redo_stack[-1] if (sess.redo_stack and isinstance(sess.redo_stack[-1], dict)) else None
                        top_meta = top_entry.get("meta") if top_entry else None
                        top_label = str((top_entry or {}).get("label") or "")
                        top_asm_only = isinstance(top_meta, dict) and bool(top_meta.get("assembly_only"))
                        top_settings_only = (
                            (isinstance(top_meta, dict) and bool(top_meta.get("settings_only")))
                            or top_label.startswith((
                                "Update slicer settings", "Update project settings",
                                "Update plate settings", "Update object settings",
                                "Update part settings", "Switch preset to",
                            ))
                        )
                        top_omit_pins = top_asm_only and top_meta.get("pins") is None
                        top_meta_pn = int(top_meta.get("plate_num") or pn) if isinstance(top_meta, dict) else pn
                        target_pl_for_meta = (
                            next((x for x in self.plates if x["file"] == sess.working_path and x["plate_num"] == top_meta_pn), pl)
                            if top_meta_pn != pn else pl
                        )
                        target_prev_mesh = (
                            target_pl_for_meta.get("_loaded_mesh")
                            if target_pl_for_meta is not pl else prev_mesh
                        )
                        if target_prev_mesh is not None:
                            self._ensure_mesh_poses(target_prev_mesh, bed_mm=bed_mm)
                        if top_entry is not None and not top_asm_only:
                            if top_settings_only or top_entry.get("kind") != "xml":
                                same_others = [x for x in self.plates if x.get("file") == sess.working_path and x is not target_pl_for_meta]
                                self._stash_plate_slices_for_undo_locked(same_others + [target_pl_for_meta])
                            else:
                                self._stash_plate_slices_for_undo_locked([target_pl_for_meta])
                        if top_settings_only:
                            cur_meta = {"settings_only": True}
                        elif top_asm_only:
                            cur_meta = {"mesh": self._clone_mesh_meta_snapshot(target_prev_mesh) if target_prev_mesh is not None else None, "pins": None if top_omit_pins else pins_before_edit, "plate_num": top_meta_pn, "assembly_only": True}
                        else:
                            cur_meta = {"mesh": self._clone_mesh_meta_snapshot(target_prev_mesh), "pins": pins_before_edit, "plate_num": top_meta_pn} if target_prev_mesh is not None else None
                        res = sess.redo(current_meta=cur_meta, defer_disk=True)
                        if not res.get("ok"):
                            return res
                        restored_meta = res.pop("restored_meta", None)
                        restored_label = str(res.get("label") or "")
                        restored_settings_only = (
                            (isinstance(restored_meta, dict) and bool(restored_meta.get("settings_only")))
                            or restored_label.startswith((
                                "Update slicer settings", "Update project settings",
                                "Update plate settings", "Update object settings",
                                "Update part settings", "Switch preset to",
                            ))
                        )
                        if isinstance(restored_meta, dict) and restored_meta.get("pins") is not None:
                            self.state["pins"] = _copy.deepcopy(restored_meta["pins"])
                        if res.get("kind") == "xml" and isinstance(restored_meta, dict) and restored_meta.get("assembly_only"):
                            fast_xml_mode = True
                            fast_xml_assembly_only = True
                        elif res.get("kind") == "xml" and restored_settings_only:
                            bt_now = sess.get_bed_type(plate_num=pn)
                            pt_cfg = sess.get_prime_tower_cfg()
                            pt_now = pt_cfg.get("enabled") if isinstance(pt_cfg, dict) else None
                            for x in self.plates:
                                if x.get("file") == sess.working_path and bt_now:
                                    x["_bed_type"] = bt_now
                            if prev_mesh is not None:
                                m_upd = prev_mesh
                                if bt_now:
                                    m_upd = self._apply_bed_type_in_memory(m_upd, bt_now)
                                if pt_now is not None:
                                    m_upd = self._apply_prime_tower_in_memory(m_upd, bool(pt_now))
                                fast_xml_mesh = m_upd
                            fast_xml_mode = True
                            fast_xml_all_plates = True
                        elif res.get("kind") == "xml" and isinstance(restored_meta, dict) and restored_meta.get("mesh") is not None:
                            meta_pn = int(restored_meta.get("plate_num") or pn)
                            if meta_pn == pn:
                                fast_xml_pl = pl
                                fast_xml_mesh = restored_meta["mesh"]
                                fast_xml_mode = True
                            else:
                                other_pl = next((x for x in self.plates if x["file"] == sess.working_path and x["plate_num"] == meta_pn), None)
                                if other_pl is not None:
                                    fast_xml_pl = other_pl
                                    fast_xml_mesh = restored_meta["mesh"]
                                    fast_xml_mode = True
                                else:
                                    post_flush_sess = sess
                        elif res.get("kind") == "xml":
                            post_flush_sess = sess
                        pref_pn = pn
                    else:
                        raise ValueError("unknown plate op: %s" % op)

                    if post_flush_sess is None:
                        edited_pids = self._finish_plate_edit_locked(
                            op, sess, pl, res, pref_pn, preloaded_meshes,
                            fast_xml_mode, fast_xml_mesh, fast_xml_all_plates,
                            old_plate_id_by_pnum, pins_before_edit,
                            fast_xml_assembly_only=fast_xml_assembly_only,
                            fast_xml_pl=fast_xml_pl,
                        )
            if retry_flush:
                for s in retry_flush:
                    s.flush_to_disk(wait=True)
                continue
            break
        else:
            raise RuntimeError("source plate session remained dirty during cross-file %s" % op)

        if post_flush_sess is not None:
            post_flush_sess.flush_to_disk(wait=True)
            with self.lock:
                if bump_geom_rev:
                    post_flush_sess.bump_geometry_rev()
                edited_pids = self._finish_plate_edit_locked(
                    op, sess, pl, res, pref_pn, preloaded_meshes,
                    fast_xml_mode, fast_xml_mesh, fast_xml_all_plates,
                    old_plate_id_by_pnum, pins_before_edit,
                    fast_xml_assembly_only=fast_xml_assembly_only,
                    fast_xml_pl=fast_xml_pl,
                )

        # Cancel any obsolete background slice jobs for edited plates (terminating stale CLI processes)
        for pid in edited_pids:
            self.orchestrator.cancel_slice(plate_id=pid)
        st = self.snapshot_state()
        res["state"] = st
        res["violations"] = self.get_plate_violations(st.get("active_plate_id"))
        self.broadcast("loaded", st)
        self._schedule_save_session(immediate=(not fast_xml_mode and op not in ("transform", "visibility", "bed_type", "prime_tower")))
        return res

    def get_plate_violations(self, plate_id=None):
        with self.lock:
            pl = self._active_plate_record_locked(plate_id)
            if not pl:
                return []
            mesh = pl.get("_loaded_mesh") or self.print_loaded_mesh
            parts = (mesh or {}).get("parts") or []
            pr = self.printer_mgr.get(self.orchestrator.selected_printer_id)
            bed_mm = tuple(pr.get("bed_mm") or layout.DEFAULT_BED_MM)
            excl_mm = layout.resolve_exclude_mm(pr.get("exclude_mm"))
            max_z_mm = self._printer_max_z_mm(pr)
            cur_model = str((pr or {}).get("model") or "").strip().upper()
            pt_info = self._prime_tower_for_plate_locked(pl, mesh, bed_mm=bed_mm)
            viols = layout.detect_plate_violations(
                parts,
                bed_mm=bed_mm,
                exclude_mm=excl_mm,
                prime_tower=pt_info,
                max_z_mm=max_z_mm,
                printer_model=cur_model,
            )
            cli_viols = self._get_cli_violations_locked(pl, cur_model)
            slice_viols = self._get_slice_blocking_errors_locked(pl, printer_model=cur_model)
            seen_ids = {v.get("id") for v in viols}
            for ev in (*cli_viols, *slice_viols):
                if ev.get("id") not in seen_ids:
                    viols.append(ev)
                    seen_ids.add(ev.get("id"))
            return viols

    def _resolve_profile_paths_for_mapping(self, mapping, printer_id, project_cfg=None):
        """Resolve ordered filament JSON paths for CLI --load-filaments preserving in-3MF filament overrides."""
        if not mapping:
            return []
        printer_model = None
        try:
            pr = self.printer_mgr.get(printer_id)
            printer_model = pr.get("model")
        except (KeyError, AttributeError):
            pass
        norm_model = printers.normalize_printer_model(printer_model)
        caps = printers.PRINTER_MODEL_CAPABILITIES.get(norm_model) or {}
        all_profiles = filaments.load_bambu_profiles()
        compat_profiles = (
            filaments.load_bambu_profiles(printer_model=printer_model)
            if printer_model else all_profiles
        )
        by_id = {p["id"]: p for p in all_profiles}
        by_name = {p["name"]: p for p in all_profiles}
        overrides = filaments.load_ams_overrides().get(str(printer_id)) or {}
        out_dir = os.path.join(tempfile.gettempdir(), "bambuild-resolved-filaments")
        os.makedirs(out_dir, exist_ok=True)

        cfg = project_cfg if isinstance(project_cfg, dict) else {}
        diff_list = cfg.get("different_settings_to_system") if isinstance(cfg.get("different_settings_to_system"), list) else []
        fil_ids_cfg = cfg.get("filament_settings_id") if isinstance(cfg.get("filament_settings_id"), list) else []
        n_cfg_fils = max(len(fil_ids_cfg), len(mapping))
        fsi = cfg.get("filament_self_index")
        k_var = (len(fsi) // n_cfg_fils) if (n_cfg_fils > 0 and isinstance(fsi, list) and len(fsi) > n_cfg_fils and (len(fsi) % n_cfg_fils) == 0) else 1

        def _extract_slot_overrides(slot_idx):
            if not cfg or slot_idx < 0 or (1 + slot_idx) >= len(diff_list):
                return {}
            raw = diff_list[1 + slot_idx]
            if not isinstance(raw, str) or not raw.strip():
                return {}
            slot_ov = {}
            for fk in sorted({t.strip() for t in raw.split(";") if t.strip()}):
                if fk not in cfg or fk in slicer_catalog._SKIP_EXTRA_KEYS:
                    continue
                rv = cfg[fk]
                if isinstance(rv, list):
                    if k_var > 1 and len(rv) == n_cfg_fils * k_var:
                        sv = rv[slot_idx * k_var]
                    elif slot_idx < len(rv):
                        sv = rv[slot_idx]
                    else:
                        sv = rv[0] if rv else ""
                else:
                    sv = rv
                # Clamp thermal values to target printer capabilities
                max_c = None
                if fk.startswith("nozzle_temperature"):
                    max_c = caps.get("max_nozzle_temp_c")
                elif ("_plate_temp" in fk or fk.startswith("bed_temperature")) and fk != "bed_temperature_formula":
                    max_c = caps.get("max_bed_temp_c")
                elif fk.startswith("chamber_temperature"):
                    max_c = caps.get("chamber_temp_max_c") if caps.get("chamber_heater") else 0
                if max_c is not None:
                    try:
                        if float(str(sv).strip()) > float(max_c):
                            sv = str(int(max_c))
                    except (TypeError, ValueError):
                        pass
                slot_ov[fk] = [str(sv)] if isinstance(rv, list) else sv
            return slot_ov

        paths = []
        any_custom = False
        unresolved = []
        for idx, m in enumerate(mapping):
            slot = str(m.get("slot") or "").upper()
            ov = overrides.get(slot) or {}
            pid = m.get("profile_id") or ov.get("profile_id")
            pnm = m.get("profile_name") or ov.get("profile_name")
            if pid or pnm or m.get("requires_reslice"):
                any_custom = True
            prof = by_id.get(pid) or by_name.get(pnm)
            if not prof and m.get("expected_material"):
                want_mat = str(m["expected_material"]).upper()
                mat_cands = [p for p in compat_profiles if p["material"].upper().startswith(want_mat)]
                if not mat_cands:
                    mat_cands = [p for p in all_profiles if p["material"].upper().startswith(want_mat)]
                if mat_cands:
                    prof = mat_cands[0]
            if prof:
                raw_midx = m.get("model_idx")
                if raw_midx is not None:
                    proj_idx = int(raw_midx)
                elif m.get("filament_id") is not None:
                    proj_idx = max(0, int(m.get("filament_id")) - 1)
                else:
                    proj_idx = idx
                slot_ov = _extract_slot_overrides(proj_idx)
                if slot_ov:
                    ov_sig = hashlib.sha256(json.dumps(slot_ov, sort_keys=True).encode("utf-8")).hexdigest()[:10]
                    out_fp = os.path.join(out_dir, "fil_%s_%d_%s.json" % (prof["id"][:32], proj_idx, ov_sig))
                else:
                    out_fp = os.path.join(out_dir, "fil_%s_%d.json" % (prof["id"][:32], proj_idx))
                filaments.write_resolved_filament_json(prof, out_fp, extra_overrides=slot_ov or None)
                paths.append(out_fp)
            else:
                unresolved.append(slot or ("slot_%d" % (idx + 1)))
        if any_custom and unresolved:
            raise ValueError("could not resolve filament profile for slot(s): %s" % ", ".join(unresolved))
        return paths if any_custom else []

    def _snapshot_source_for_slice(self, src_path, print_sig):
        """Snapshot mutable working.3mf to a content-keyed immutable path so edits never race CLI slicing.

        Runs outside `self.lock`. Uses zero-copy hardlink (`os.link`) when on the same filesystem
        (safe because working.3mf is always replaced atomically via os.replace), falling back to shutil.copy2.
        """
        snap_dir = os.path.join(tempfile.gettempdir(), "bambuild-slices", "src_snaps")
        os.makedirs(snap_dir, exist_ok=True)
        digest = hashlib.sha256(("%s|%s" % (os.path.abspath(src_path), print_sig or "")).encode("utf-8")).hexdigest()[:24]
        snap_path = os.path.join(snap_dir, "snap_%s.3mf" % digest)
        if not os.path.isfile(snap_path):
            tmp_snap = f"{snap_path}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
            try:
                try:
                    os.link(src_path, tmp_snap)
                except OSError:
                    shutil.copy2(src_path, tmp_snap)
                os.replace(tmp_snap, snap_path)
            except Exception:
                try:
                    if os.path.exists(tmp_snap):
                        os.unlink(tmp_snap)
                except OSError:
                    pass
                raise
        return snap_path

    def _execute_slice_request(self, slice_req, progress_cb):
        """Run headless BambuStudio CLI slice in an isolated per-run dir + publish ONLY if slice_key still matches."""
        src = slice_req.get("source_3mf")
        live_src = slice_req.get("live_source_3mf") or src
        plate_num = int(slice_req.get("plate_num") or 1)
        req_key = slice_req.get("slice_key")
        req_sig = slice_req.get("print_sig")
        if not src or not os.path.isfile(src):
            raise ValueError("no source .3mf available to slice")

        def _emit_prog(pct, stage, phase=None):
            if not progress_cb:
                return
            try:
                progress_cb(pct, stage, phase=phase)
            except TypeError:
                progress_cb(pct, stage)

        # Check persistent disk slice cache first so unchanged plates survive server restarts without re-slicing!
        disk_hit = self._lookup_disk_slice_cache(req_key)
        if disk_hit:
            out_path, cached_meta = disk_hit
            cli_res = dict(cached_meta.get("cli") or {}, file=out_path)
            _emit_prog(75, "Loading cached slice", phase="parsing")
        else:
            # Unique per-run directory prevents parallel CLI runs from colliding on result.json!
            run_dir = os.path.join(tempfile.gettempdir(), "bambuild-slices", "run_%s" % uuid.uuid4().hex[:10])
            os.makedirs(run_dir, exist_ok=True)
            out_path = os.path.join(run_dir, "plate_%d.gcode.3mf" % plate_num)
            want_bed = slice_req.get("bed_type") or "Textured PEI Plate"

            try:
                cli_res = gui_slicer.slice_file(
                    src,
                    plate=plate_num,
                    out_path=out_path,
                    timelapse=bool(slice_req.get("timelapse", False)),
                    min_save=True,
                    skip_objects=slice_req.get("skip_objects") or None,
                    load_filaments=slice_req.get("resolved_filament_profiles") or None,
                    progress_cb=progress_cb,
                    timeout=int(slice_req.get("timeout_s") or print_pipeline.DEFAULT_SLICE_TIMEOUT_S),
                    cancel_event=slice_req.get("cancel_event"),
                    expected_bed_type=want_bed,
                    printer_model=slice_req.get("printer_model"),
                    bed_mm=slice_req.get("bed_mm"),
                    exclude_mm=slice_req.get("exclude_mm"),
                    prime_tower=slice_req.get("prime_tower"),
                    slicer_engine=slice_req.get("slicer_engine"),
                )
            except gui_slicer.SlicerError as exc:
                conflict = getattr(exc, "conflict", None)
                with self.lock:
                    pl_c = next((x for x in self.plates if x["file"] == live_src and x["plate_num"] == plate_num), None)
                    mesh_c = pl_c.get("_loaded_mesh") if pl_c else None
                    pr_c = self.printer_mgr.get(self.orchestrator.selected_printer_id)
                    bed_c = tuple(pr_c.get("bed_mm") or layout.DEFAULT_BED_MM)
                    model_c = str(slice_req.get("printer_model") or (pr_c or {}).get("model") or "").strip().upper()
                    pt_c = self._prime_tower_for_plate_locked(pl_c, mesh_c, bed_mm=bed_c) if pl_c else None
                if isinstance(conflict, dict):
                    c_parts = [p for p in ((mesh_c or {}).get("parts") or []) if not p.get("hidden") and not p.get("parked")]
                    pname = str(conflict.get("part_name") or "").strip()
                    oname = str(conflict.get("other_name") or "").strip()
                    exact_a = [p for p in c_parts if str(p.get("name") or "").strip().lower() == pname.lower()]
                    if not exact_a and pname:
                        exact_a = [p for p in c_parts if pname.lower() in str(p.get("name") or "").lower()]
                    hit = exact_a[0] if exact_a else None
                    hit_other = None
                    # When multiple parts share the same model name (e.g. duplicated gears), pick the closest colliding pair
                    if conflict.get("kind") == "part_collision":
                        exact_b = [p for p in c_parts if oname and str(p.get("name") or "").strip().lower() == oname.lower()]
                        if not exact_b and oname:
                            exact_b = [p for p in c_parts if oname.lower() in str(p.get("name") or "").lower()]
                        pool_a = exact_a or c_parts
                        pool_b = exact_b or pool_a
                        best_d = 1e9
                        for pa_cand in pool_a:
                            ca = pa_cand.get("center") or [0.0, 0.0]
                            for pb_cand in pool_b:
                                if pa_cand.get("id") == pb_cand.get("id"):
                                    continue
                                cb = pb_cand.get("center") or [0.0, 0.0]
                                d = ((float(ca[0]) - float(cb[0])) ** 2 + (float(ca[1]) - float(cb[1])) ** 2) ** 0.5
                                if d < best_d:
                                    best_d = d
                                    hit = pa_cand
                                    hit_other = pb_cand
                    elif conflict.get("kind") == "prime_tower_collision" and len(exact_a) > 1 and isinstance(pt_c, dict):
                        pr_rect = pt_c.get("brim_rect_mm") or pt_c.get("rect_mm")
                        if pr_rect and len(pr_rect) >= 4:
                            tcx = (float(pr_rect[0]) + float(pr_rect[2])) * 0.5
                            tcy = (float(pr_rect[1]) + float(pr_rect[3])) * 0.5
                            hit = min(
                                exact_a,
                                key=lambda p: ((float((p.get("center") or [0.0, 0.0])[0]) - tcx) ** 2
                                               + (float((p.get("center") or [0.0, 0.0])[1]) - tcy) ** 2),
                            )
                    pbb = hit.get("bbox") if hit else None
                    obb = hit_other.get("bbox") if hit_other else None
                    clip_bb = pbb
                    if pbb and obb and len(pbb) >= 6 and len(obb) >= 6:
                        clip_bb = [
                            min(pbb[0], obb[0]), min(pbb[1], obb[1]), min(pbb[2], obb[2]),
                            max(pbb[3], obb[3]), max(pbb[4], obb[4]), max(pbb[5], obb[5]),
                        ]
                    elif conflict.get("kind") == "prime_tower_collision" and isinstance(pt_c, dict) and pt_c.get("brim_rect_mm"):
                        r = pt_c["brim_rect_mm"]
                        ph = float(pt_c.get("height_mm") or 10.0)
                        if pbb and len(pbb) >= 6:
                            ix0, iy0 = max(pbb[0], r[0]), max(pbb[1], r[1])
                            ix1, iy1 = min(pbb[3], r[2]), min(pbb[4], r[3])
                            if ix1 > ix0 + 0.1 and iy1 > iy0 + 0.1:
                                clip_bb = [round(ix0, 2), round(iy0, 2), round(pbb[2], 2),
                                           round(ix1, 2), round(iy1, 2), round(max(pbb[2] + 2.0, min(pbb[5], ph)), 2)]
                        else:
                            clip_bb = [r[0], r[1], 0.0, r[2], r[3], ph]
                    ckind = conflict.get("kind") or "part_collision"
                    disp_name = (hit or {}).get("name") or pname or "Part"
                    if ckind == "part_collision":
                        same_nm = bool(oname and oname.lower() == disp_name.lower())
                        v_title = ("%s · Support/brim overlap" % disp_name) if same_nm else ("%s · Collides with %s" % (disp_name, oname or "neighbor"))
                        v_detail = "Parts are too close — support or brim paths overlap"
                    else:
                        v_title = conflict.get("title") or ("%s · Slicer conflict" % disp_name)
                        v_detail = conflict.get("detail") or "G-code path conflict"
                    part_ids_list = [x["id"] for x in (hit, hit_other) if x and x.get("id")]
                    exc.violation = {
                        "id": "viol_cli_%s_%s" % (ckind, (hit or {}).get("id") or pname or "part"),
                        "severity": "error",
                        "blocking": True,
                        "kind": ckind,
                        "autofix_kind": "move_inside",
                        "part_id": (hit or {}).get("id"),
                        "object_id": (hit or {}).get("object_id"),
                        "other_part_id": (hit_other or {}).get("id"),
                        "other_object_id": (hit_other or {}).get("object_id"),
                        "part_ids": part_ids_list,
                        "part_name": disp_name,
                        "title": v_title,
                        "detail": v_detail,
                        "clip_bbox": clip_bb,
                        "part_bbox": pbb,
                        "other_part_bbox": obb,
                    }
                elif not isinstance(exc, gui_slicer.SliceCancelledError):
                    raw_msg = str(exc or "Slicing failed").strip()
                    clean_msg = re.sub(r"^CLI slice failed:\s*", "", raw_msg, flags=re.I)[:180]
                    lo_msg = clean_msg.lower()
                    can_repack = any(tok in lo_msg for tok in ("outside", "printable", "wipe tower", "brim", "support", "conflict", "exclusion", "too close"))
                    exc.violation = {
                        "id": "viol_cli_slice_error_%s" % (pl_c["id"] if pl_c else plate_num),
                        "severity": "error",
                        "blocking": True,
                        "kind": "slice_error",
                        "autofix_kind": "move_inside" if can_repack else None,
                        "part_id": None,
                        "object_id": None,
                        "part_name": "Plate %d" % plate_num,
                        "title": "Slicer could not finish",
                        "detail": clean_msg,
                        "clip_bbox": None,
                        "part_bbox": None,
                    }
                if getattr(exc, "violation", None) and pl_c is not None:
                    with self.lock:
                        cur_rev = self._plate_layout_rev_locked(pl_c)
                        pl_c["_cli_violations"] = (cur_rev, model_c, [exc.violation])
                        pl_c["_viol_cache"] = None
                        self.state["plates"] = self._public_plates()
                        self._bump_state_rev_locked()
                    self.broadcast("state", self.snapshot_state())
                raise
            gui_slicer.verify_sliced_bed_type(out_path, want_bed, plate_num=plate_num)
            saved_g = self._save_disk_slice_cache(req_key, out_path, cli_res, plate_num)
            if saved_g:
                out_path = saved_g
                cli_res = dict(cli_res, file=saved_g)

        # Parse resulting G-code & compute Slice Breakdown right away; run heavy gc_lint in background!
        _emit_prog(85, "Parsing G-code…", phase="parsing")
        parsed = gc_parser.parse(out_path, plate=plate_num)
        seg_est = sum(len(ld.get("segs") or ()) for ld in (parsed.get("layers") or {}).values())
        defer_lint = seg_est > 250_000
        if defer_lint:
            lint_rep = {"status": "processing", "findings": [], "counts": {}, "summary": {}}
        else:
            lint_rep = gc_lint.lint(parsed)
            if isinstance(lint_rep, dict):
                lint_rep = dict(lint_rep)
                lint_rep["status"] = "ready"
        with self.lock:
            pl = next((x for x in self.plates if x["file"] == live_src and x["plate_num"] == plate_num), None)
            mesh = pl.get("_loaded_mesh") if pl else None
            pr_id_for_slice = slice_req.get("printer_id") or self.orchestrator.selected_printer_id
            pr = self.printer_mgr.get(pr_id_for_slice)
            bed_mm = tuple(pr.get("bed_mm") or layout.DEFAULT_BED_MM)
            excl_mm = layout.resolve_exclude_mm(pr.get("exclude_mm"))
            max_z_mm = self._printer_max_z_mm(pr)
            pr_model_for_slice = str((pr or {}).get("model") or "").strip().upper()
        # Never borrow an unrelated currently-selected plate's mesh if pl wasn't loaded; read from pinned snapshot!
        if mesh is None:
            try:
                mesh = assembly.load(src, plate_num=plate_num)
            except Exception:
                mesh = None
        plate_parts = (mesh or {}).get("parts") or []

        _emit_prog(92, "Summarizing layers…", phase="parsing")
        summary = slice_summary.summarize_slice(
            parsed, result_json=cli_res, plate_parts=plate_parts,
            source_path=out_path, plate_num=plate_num,
            bed_mm=bed_mm, exclude_mm=excl_mm, lint_report=lint_rep,
            max_z_mm=max_z_mm, printer_model=pr_model_for_slice,
        )
        summary["lint_status"] = lint_rep.get("status", "ready")
        summary["printer_model"] = pr_model_for_slice
        summary["printer_id"] = pr.get("id")

        # Publish to active plate/workspace ONLY if geometry sig AND active slice_key still match (§5.3 / §6)!
        result_pkg = {"file": out_path, "cli": cli_res, "summary": summary, "_parsed": parsed, "_lint": lint_rep}
        published = self._publish_slice_result_if_current(
            live_src, plate_num, req_sig, req_key, result_pkg, plate_id=slice_req.get("plate_id")
        )
        if published:
            snap = self.snapshot_state()
            evt = "loaded" if (pl is not None and snap.get("active_plate_id") == pl["id"]) else "state"
            self.broadcast(evt, snap)
            if defer_lint and pl is not None:
                self._schedule_background_lint(
                    pl, parsed,
                    summary_ctx={
                        "cli_res": cli_res,
                        "plate_parts": plate_parts,
                        "out_path": out_path,
                        "bed_mm": bed_mm,
                        "exclude_mm": excl_mm,
                        "max_z_mm": max_z_mm,
                        "printer_model": pr_model_for_slice,
                        "printer_id": pr.get("id"),
                    },
                )
        return result_pkg

    def _publish_slice_result_if_current(self, live_src, plate_num, req_sig, req_key, result_pkg, plate_id=None):
        """Attach parsed slice + summary to active plate ONLY if geometry sig and slice_key still match."""
        parsed = result_pkg.get("_parsed")
        lint_rep = result_pkg.get("_lint")
        summary = result_pkg.get("summary")
        if not parsed or not summary:
            return False
        with self.lock:
            with self.orchestrator.lock:
                cur_sig = self._slice_source_sig_locked(live_src)
                pl = (
                    next((x for x in self.plates if x["id"] == plate_id), None)
                    if plate_id else None
                ) or next((x for x in self.plates if x["file"] == live_src and x["plate_num"] == plate_num), None)
                scope_key = (pl["id"] if pl is not None else plate_id) or plate_num
                cur_engine = str(self.state.get("slicer_engine") or slicer_engines.DEFAULT_ENGINE_ID)
                req_engine = slicer_engines.DEFAULT_ENGINE_ID
                if isinstance(req_key, (tuple, list)):
                    for item in req_key:
                        if isinstance(item, str) and item.startswith("eng:"):
                            req_engine = item[4:] or slicer_engines.DEFAULT_ENGINE_ID
                            break
                still_current = (
                    (not req_sig or cur_sig == req_sig)
                    and cur_engine == req_engine
                    and self.orchestrator.is_active_slice_key(scope_key, req_key, fallback_scope=plate_num)
                )
                if not still_current:
                    return False
                self.slice_summaries[(live_src, plate_num)] = summary
                if pl is not None:
                    was_unsliced = not bool(pl.get("has_gcode"))
                    pl["_cli_violations"] = None
                    pl["_viol_cache"] = None
                    pl["_parsed_slice"] = parsed
                    pl["_lint_report"] = lint_rep
                    pl["_cached_gcode_path"] = result_pkg.get("file") or pl.get("_cached_gcode_path")
                    pl["_cached_cli_res"] = result_pkg.get("cli") or pl.get("_cached_cli_res")
                    pl["_layer_cache"] = {}
                    pl["_slice_3d_cache"] = None
                    pl["has_gcode"] = True
                    pl["slice_version"] = int(pl.get("slice_version") or 0) + 1
                    pl["prediction_s"] = summary["time_s"]
                    pl["weight_g"] = summary["total_g"]
                    lnums = (parsed.get("layer_nums") or []) if isinstance(parsed, dict) else []
                    top_layer = lnums[-1] if lnums else 1
                    if isinstance(pl.get("view_state"), dict):
                        if was_unsliced or pl["view_state"].get("layer") not in lnums:
                            pl["view_state"]["layer"] = top_layer
                            pl["view_state"]["seg_in_layer"] = None
                    self.state["plates"] = self._public_plates()
                    self._bump_state_rev_locked()
                    if self.state.get("active_plate_id") == pl["id"]:
                        self.parsed_slice = parsed
                        self.lint_report = lint_rep
                        self.layer_cache = {}
                        self._slice_3d_cache = None
                        self.state["has_slice"] = True
                        self.state["slice_version"] = pl["slice_version"]
                        if was_unsliced or self.state.get("layer") not in lnums:
                            self.state["layer"] = top_layer
                            self.state["seg_in_layer"] = None
                        if isinstance(parsed, dict) and parsed.get("bbox"):
                            self.state["viewport_2d"] = {"bbox": [round(v, 2) for v in parsed["bbox"]]}
                        self._capture_active_plate_view_locked()
            return True

    @staticmethod
    def _extract_mesh_model_filaments(mesh, parts):
        """Extract all active 1-based model filaments from plate parts, including multi-color vertex-painted extruders."""
        m = mesh or {}
        fil_cols = list(m.get("filament_colours") or ())
        fil_types = list(m.get("filament_types") or ())
        fil_ids = list(m.get("filament_settings_id") or ())

        def _norm_hex(v):
            s = str(v or "").strip().upper()
            if not s:
                return ""
            if not s.startswith("#"):
                s = "#" + s
            return s[:7] if len(s) >= 7 else s

        norm_fil_cols = [_norm_hex(c) for c in fil_cols]
        seen_ext = {}

        def _add_ext(ext_num, fallback_part, fallback_hex=None):
            ext = max(1, int(ext_num or 1))
            if ext in seen_ext:
                return
            idx = ext - 1
            hx = (norm_fil_cols[idx] if idx < len(norm_fil_cols) and norm_fil_cols[idx] else "") or _norm_hex(fallback_hex) or _norm_hex(fallback_part.get("color_hex")) or "#888888"
            mat = (str(fil_types[idx]).strip() if idx < len(fil_types) and fil_types[idx] else "") or str(fallback_part.get("material") or "PLA")
            nm = (str(fil_ids[idx]).strip() if idx < len(fil_ids) and fil_ids[idx] else "") or str(fallback_part.get("filament") or mat or ("Color %d" % ext))
            seen_ext[ext] = {
                "slot_key": "fil_%d" % ext,
                "filament_id": ext,
                "extruder": ext,
                "model_idx": idx,
                "name": nm,
                "material": mat,
                "hex": hx,
                "total_g": 0.0,
            }

        for p in (parts or ()):
            if p.get("hidden") or p.get("parked"):
                continue
            base_ext = int(p.get("extruder") or 1)
            paint_exts = p.get("paint_extruders")
            if isinstance(paint_exts, (list, tuple)) and paint_exts:
                for pe in paint_exts:
                    _add_ext(pe, p)
                continue
            _add_ext(base_ext, p)
            paint_cols = p.get("paint_colors")
            if isinstance(paint_cols, (list, tuple)) and len(paint_cols) > 1:
                for pc in paint_cols:
                    nh = _norm_hex(pc)
                    if not nh:
                        continue
                    # Match painted hex to its 1-based project filament slot (skip already-added base slot if same color)
                    matched_idx = None
                    for ci, fc in enumerate(norm_fil_cols, 1):
                        if fc == nh and ci not in seen_ext:
                            matched_idx = ci
                            break
                    if matched_idx is not None:
                        _add_ext(matched_idx, p, fallback_hex=nh)
                    elif not any(v["hex"] == nh for v in seen_ext.values()):
                        next_ext = max(seen_ext.keys(), default=0) + 1
                        _add_ext(next_ext, p, fallback_hex=nh)

        return [seen_ext[k] for k in sorted(seen_ext.keys())]

    def _derive_canonical_mapping(self, pl, parts, printer_id, status=None, mesh=None):
        """Derive the exact same AMS auto-matched mapping as Print Drawer (non-blocking cached status)."""
        if status is None:
            pr = self.printer_mgr.get(printer_id)
            status = self.printer_mgr.get_status_cached(pr)
        with self.lock:
            picks = dict(self._manual_ams_picks.get(pl["id"] if pl else "") or {})
            if mesh is None and pl is not None:
                mesh = pl.get("_loaded_mesh") or (self.print_loaded_mesh if self.state.get("active_plate_id") == pl.get("id") else None)
        model_fils = self._extract_mesh_model_filaments(mesh, parts)
        matched = filaments.auto_match_filaments(model_fils, status.get("trays") or [], manual_picks=picks)
        ams_off = bool(status.get("connected") and not status.get("ams_online"))
        out = []
        for m in matched:
            tray = m.get("tray") or {}
            out.append({
                "slot_key": m["slot_key"],
                "filament_id": m["filament_id"],
                "model_idx": m["model_idx"],
                "slot": "EXT" if ams_off else (m.get("slot") or "EXT"),
                "expected_material": tray.get("material") or m.get("model_material") or "PLA",
                "expected_hex": tray.get("color_hex") or m.get("model_hex") or "#888888",
                "profile_id": tray.get("profile_id"),
                "profile_name": tray.get("profile_name"),
                "requires_reslice": bool(m.get("material_mismatch_warn")),
            })
        return out

    def start_background_slice(self, body):
        with self.lock:
            pl0 = self._active_plate_record_locked(body.get("plate_id"))
            if not pl0:
                raise ValueError("no active plate to slice")
            sess0 = self._session_for_file_locked(pl0["file"])
        if sess0 and sess0.is_dirty():
            sess0.flush_to_disk(wait=True)
        with self.lock:
            pl = self._active_plate_record_locked(body.get("plate_id"))
            if not pl:
                raise ValueError("no active plate to slice")
            f = pl["file"]
            pn = pl["plate_num"]
            pl_id = pl["id"]
            raw_nm = str(pl.get("name") or "").strip()
            proj_id_sl = self._plate_project_id_locked(pl)
            src_sl = self._plate_source_file_locked(pl)
            proj_nm_sl = self._project_display_name_locked(proj_id_sl, src_sl, fallback_plate_name=raw_nm)
            if proj_nm_sl:
                pl_label = f"{proj_nm_sl} · Plate {pn}"
            else:
                pl_label = f"Plate {pn}" + (f" · {raw_nm}" if raw_nm and not raw_nm.lower().startswith("plate ") else "")
            src_key = self.plate_source_map.get(f, f)
            sess = self.plate_sessions.get(src_key)
            skip_objs = sess.get_skip_object_ids(pn) if sess else []
            bed_type = sess.get_bed_type(plate_num=pn) if sess else ((pl.get("_loaded_mesh") or {}).get("bed_type") or "Textured PEI Plate")
            proj_cfg = None
            if sess is not None:
                try:
                    proj_cfg = sess.get_project_config()
                except Exception:
                    proj_cfg = None
            print_sig = self._slice_source_sig_locked(f)
            printer_id = body.get("printer_id") or self.orchestrator.selected_printer_id
            pr = self.printer_mgr.get(printer_id)
            printer_model = str((pr or {}).get("model") or "").strip().upper()
            bed_mm = list((pr or {}).get("bed_mm") or layout.DEFAULT_BED_MM)
            excl_mm = list(layout.resolve_exclude_mm((pr or {}).get("exclude_mm")))
            timelapse = bool(body.get("timelapse", False))
            mesh = pl.get("_loaded_mesh") or (self.print_loaded_mesh if self.state.get("active_plate_id") == pl_id else None)
            parts = (mesh or {}).get("parts") or []
            pt_slice = self._prime_tower_for_plate_locked(pl, mesh, bed_mm=tuple(bed_mm))
            client_mapping = body.get("mapping") or []
            slicer_eng = str(body.get("slicer_engine") or self.state.get("slicer_engine") or slicer_engines.DEFAULT_ENGINE_ID).strip()
        snap_src = self._snapshot_source_for_slice(f, print_sig)
        mapping = client_mapping if client_mapping else self._derive_canonical_mapping(pl, parts, printer_id, mesh=mesh)
        prof_paths = self._resolve_profile_paths_for_mapping(mapping, printer_id, project_cfg=proj_cfg)
        skey = print_pipeline.build_slice_key(
            print_sig, pn, bed_type, timelapse, skip_objs, prof_paths,
            printer_model=printer_model, slicer_engine=slicer_eng,
        )
        req = {
            "plate_id": pl_id,
            "plate_label": pl_label,
            "slice_key": skey,
            "print_sig": print_sig,
            "plate_num": pn,
            "bed_type": bed_type,
            "printer_model": printer_model,
            "slicer_engine": slicer_eng,
            "bed_mm": bed_mm,
            "exclude_mm": excl_mm,
            "prime_tower": pt_slice,
            "timelapse": timelapse,
            "skip_objects": skip_objs,
            "resolved_filament_profiles": prof_paths,
            "source_3mf": snap_src,
            "live_source_3mf": f,
            "timeout_s": self.orchestrator._slice_timeout_s,
        }
        res = self.orchestrator.start_slice(
            req,
            priority=bool(body.get("priority", False)),
            preempt=bool(body.get("preempt", False)),
        )
        if res.get("state") == "done" and res.get("cached"):
            cached_pkg = self.orchestrator.get_cached_slice(skey)
            if cached_pkg:
                if self._publish_slice_result_if_current(f, pn, print_sig, skey, cached_pkg, plate_id=pl_id):
                    self.broadcast("loaded", self.snapshot_state())
        return res

    def get_print_context(self, plate_id=None, printer_id=None, manual_picks=None, fresh=False):
        """Return complete bootstrap payload for the Unified Print Drawer (non-blocking unless fresh=True)."""
        pr = self.printer_mgr.get(printer_id or self.orchestrator.selected_printer_id)
        pr_model = str((pr or {}).get("model") or "").strip().upper()
        max_z_mm = self._printer_max_z_mm(pr)
        status = self.printer_mgr.get_status(pr, include_plug=True) if fresh else self.printer_mgr.get_status_cached(pr)
        with self.lock:
            pl = self._active_plate_record_locked(plate_id)
            f = pl["file"] if pl else None
            pn = pl["plate_num"] if pl else 1
            src_key = self.plate_source_map.get(f, f) if f else None
            sess = self.plate_sessions.get(src_key) if src_key else None
            mesh = (pl.get("_loaded_mesh") if pl else None) or self.print_loaded_mesh
            parts = (mesh or {}).get("parts") or []
            bed_type = sess.get_bed_type(plate_num=pn) if sess else ((mesh or {}).get("bed_type") or "Textured PEI Plate")
            cached_sum = self._get_slice_summary_for_printer_locked(f, pn, printer_model=pr_model, printer_id=pr.get("id")) if f else None
            parsed = (pl.get("_parsed_slice") if pl else None) or self.parsed_slice
            lint_rep = (pl.get("_lint_report") if pl else None) or self.lint_report
            cached_gcode = pl.get("_cached_gcode_path") if pl else None
            cached_cli = pl.get("_cached_cli_res") if pl else None
            can_undo = bool(sess and sess.undo_stack)
            can_redo = bool(sess and sess.redo_stack)
            picks = manual_picks if manual_picks is not None else (self._manual_ams_picks.get(pl["id"] if pl else "") or {})

        bed_mm = tuple(pr.get("bed_mm") or layout.DEFAULT_BED_MM)
        excl_mm = layout.resolve_exclude_mm(pr.get("exclude_mm"))
        with self.lock:
            pt_info = self._prime_tower_for_plate_locked(pl, mesh, bed_mm=bed_mm)
        viols = layout.detect_plate_violations(
            parts, bed_mm=bed_mm, exclude_mm=excl_mm, prime_tower=pt_info,
            max_z_mm=max_z_mm, printer_model=pr_model,
        )

        if cached_sum is None and parsed is not None:
            # Compute small slice summaries inline; run giant (>250k seg) summaries asynchronously so the drawer stays instant.
            seg_est = sum(len(ld.get("segs") or ()) for ld in (parsed.get("layers") or {}).values())
            if seg_est <= 250_000:
                cached_sum = slice_summary.summarize_slice(
                    parsed, result_json=cached_cli, plate_parts=parts, source_path=cached_gcode or f, plate_num=pn,
                    bed_mm=bed_mm, exclude_mm=excl_mm, lint_report=lint_rep,
                    max_z_mm=max_z_mm, printer_model=pr_model,
                )
                cached_sum["printer_model"] = pr_model
                cached_sum["printer_id"] = pr.get("id")
                if f:
                    with self.lock:
                        self.slice_summaries[(f, pn)] = cached_sum
            elif f:
                sum_key = (f, pn, pr_model)
                if not hasattr(self, "_summarizing_keys"):
                    self._summarizing_keys = set()
                should_spawn = False
                with self.lock:
                    if sum_key not in self._summarizing_keys:
                        self._summarizing_keys.add(sum_key)
                        should_spawn = True
                if should_spawn:
                    def _bg_summarize(p_obj=parsed, cli_obj=cached_cli, pts=parts, sp=cached_gcode or f, pnum=pn, fp=f, bm=bed_mm, em=excl_mm, lr=lint_rep, sk=sum_key, mz=max_z_mm, pm=pr_model, pid=pr.get("id")):
                        try:
                            s_out = slice_summary.summarize_slice(
                                p_obj, result_json=cli_obj, plate_parts=pts, source_path=sp, plate_num=pnum,
                                bed_mm=bm, exclude_mm=em, lint_report=lr,
                                max_z_mm=mz, printer_model=pm,
                            )
                            s_out["printer_model"] = pm
                            s_out["printer_id"] = pid
                            with self.lock:
                                self.slice_summaries[(fp, pnum)] = s_out
                        except Exception:
                            pass
                        finally:
                            with self.lock:
                                self._summarizing_keys.discard(sk)
                    threading.Thread(target=_bg_summarize, daemon=True).start()

        has_embedded_est = bool(pl and (pl.get("has_gcode") or pl.get("prediction_s") is not None))
        pre_est = (
            {"estimated": False, "time_s": cached_sum.get("time_s"), "total_g": cached_sum.get("total_g"), "swaps": cached_sum.get("swaps")}
            if cached_sum is not None
            else (slice_summary.pre_slice_estimate(f, pn) if (f and has_embedded_est) else {"estimated": True, "time_s": None, "total_g": None, "swaps": None})
        )

        # Derive model filaments from slice summary, fast G-code header (so large slices never
        # briefly hide support-interface filaments while _bg_summarize runs), or loaded plate mesh
        # (including multi-color vertex-painted extruders!).
        if cached_sum and cached_sum.get("by_filament"):
            model_fils = cached_sum["by_filament"]
        else:
            fast_fils = slice_summary.fast_slice_filaments(
                parsed, result_json=cached_cli, source_path=cached_gcode or f, plate_num=pn
            ) if parsed is not None else []
            if fast_fils:
                model_fils = fast_fils
            else:
                model_fils = self._extract_mesh_model_filaments(mesh, parts)

        mappings = filaments.auto_match_filaments(model_fils, status["trays"], manual_picks=picks)
        mats = [m["model_material"] for m in mappings]
        preheat_def = print_pipeline.default_preheat_for_materials(
            mats, max_bed_temp_c=(pr.get("capabilities") or {}).get("max_bed_temp_c")
        )

        sq = self.orchestrator.get_slice_queue_state()
        pl_id = pl["id"] if pl else None
        return {
            "ok": True,
            "plate": {
                "id": pl_id,
                "plate_num": pn,
                "name": pl["name"] if pl else "Plate 1",
                "has_gcode": bool(pl.get("has_gcode")) if pl else False,
                "part_count": len([p for p in parts if not p.get("hidden") and not p.get("parked")]),
            },
            "printer": next((x for x in self.printer_mgr.list_public() if x["id"] == pr["id"]), None),
            "printers": self.printer_mgr.list_public(),
            "status": status,
            "owned_wake": pr["id"] in self.orchestrator.owned_wake_printers,
            "boot": self.orchestrator.get_boot_progress(pr["id"], status),
            "timeouts": {
                "boot_s": self.orchestrator.boot_timeout_s,
                "slice_s": self.orchestrator._slice_timeout_s,
                "verify_ams_s": 20.0,
                "send_s": 60.0,
            },
            "bed_type": bed_type,
            "bed_types": [dict(v, key=k) for k, v in plate_ops.BED_TYPES.items()],
            "prime_tower": pt_info,
            "video": self.video_mgr.get_status(pr["id"]),
            "auto_power": self.auto_power.get_state(pr["id"]),
            "slice_summary": cached_sum,
            "summary_pending": bool(cached_sum is None and parsed is not None),
            "lint_status": (lint_rep or {}).get("status", "ready") if parsed is not None else None,
            "slice_job": sq["by_plate"].get(pl_id) if pl_id else None,
            "slice_queue": sq,
            "pre_slice": pre_est,
            "violations": viols,
            "mappings": mappings,
            "preheat_default": preheat_def,
            "job": self.orchestrator.reconcile_job_with_status(pr["id"], status),
            "can_undo": can_undo,
            "can_redo": can_redo,
        }

    def _resolve_active_print_source(self, pr, status, job):
        """Locate both gcode_path (for 3D Sliced) and mesh_path (for 3D Model) for the printer's current print.

        Order:
        1. Best-scoring workspace plate matching subtask_name / job detail (preferring plates with cached gcode)
        2. Active print_pipeline job's sliced_file (exact file sent from BamBuild)
        3. Gateway archive source download (for prints started outside BamBuild)
        4. Fallback to active workspace plate when idle
        """
        def _norm(s):
            t = re.sub(r"\bplate[\s_-]*\d+\b", "", str(s or ""), flags=re.I)
            t = re.sub(r"\.gcode(\.3mf)?$|\.3mf$", "", t, flags=re.I)
            return "".join(ch for ch in t.lower() if ch.isalnum())

        subtask = str((status or {}).get("subtask_name") or (job or {}).get("detail") or "").strip()
        sub_norm = _norm(subtask)

        with self.lock:
            plates_snap = list(self.plates)
            active_pl_id = self.state.get("active_plate_id")

        # 1. Score workspace plates by longest non-generic name match + gcode presence
        best_pl = None
        best_score = 0
        if sub_norm:
            for pl in plates_snap:
                pnm = _norm(pl.get("name"))
                fstem = _norm(os.path.basename(pl.get("file") or ""))
                score = 0
                if pnm and len(pnm) >= 3 and (pnm in sub_norm or sub_norm in pnm):
                    score = max(score, len(pnm) * 10)
                if fstem and len(fstem) >= 3 and (fstem in sub_norm or sub_norm in fstem):
                    score = max(score, len(fstem) * 8)
                if score > 0:
                    if pl.get("_cached_gcode_path") and os.path.isfile(pl["_cached_gcode_path"]):
                        score += 50
                    elif pl.get("has_gcode"):
                        score += 30
                    if score > best_score:
                        best_score = score
                        best_pl = pl

        if best_pl is not None:
            pn = int(best_pl.get("plate_num") or 1)
            f_path = best_pl.get("file")
            g_cand = best_pl.get("_cached_gcode_path")
            if not (g_cand and os.path.isfile(g_cand)):
                g_cand = f_path if (f_path and os.path.isfile(f_path) and _detect_capabilities(f_path)[0]) else None
            m_cand = f_path if (f_path and os.path.isfile(f_path) and _detect_capabilities(f_path)[1]) else None
            return {
                "gcode_path": g_cand,
                "mesh_path": m_cand,
                "plate_num": pn,
                "name": subtask or best_pl.get("name") or ("Plate %d" % pn),
                "source": "workspace",
                "plate_id": best_pl.get("id"),
            }

        # 2. Gateway archive source (prints started outside BamBuild)
        aid = (status or {}).get("current_archive_id")
        if aid is not None:
            cache_dir = os.path.expanduser("~/.bambuild/active_print_cache")
            arch_path = self.printer_mgr.fetch_archive_source(pr, aid, cache_dir)
            if arch_path and os.path.isfile(arch_path):
                try:
                    threemf.validate_3mf_zip(arch_path, allow_gcode_only=True)
                except (threemf.Unsafe3MFError, zipfile.BadZipFile, OSError) as exc:
                    sys.stderr.write("[server] rejected unsafe archive %r: %s\n" % (aid, exc))
                    try:
                        os.remove(arch_path)
                    except OSError:
                        pass
                    arch_path = None
            if arch_path and os.path.isfile(arch_path):
                hg, hm = _detect_capabilities(arch_path)
                arch_plate_num = 1
                if hg:
                    try:
                        sp_map = gui_slicer.sliced_plates(arch_path)
                        if sp_map and 1 not in sp_map:
                            arch_plate_num = sorted(sp_map)[0]
                    except Exception:
                        pass
                return {
                    "gcode_path": arch_path if hg else None,
                    "mesh_path": arch_path if hm else None,
                    "plate_num": arch_plate_num,
                    "name": subtask or ("Archive %s" % aid),
                    "source": "archive",
                    "plate_id": None,
                }

        # 3. Fallback to active workspace plate (idle preview or unmatched name)
        act_pl = next((x for x in plates_snap if x["id"] == active_pl_id), None) if active_pl_id else (plates_snap[0] if plates_snap else None)
        if act_pl:
            pn = int(act_pl.get("plate_num") or 1)
            f_path = act_pl.get("file")
            g_cand = act_pl.get("_cached_gcode_path")
            if not (g_cand and os.path.isfile(g_cand)):
                g_cand = f_path if (f_path and os.path.isfile(f_path) and _detect_capabilities(f_path)[0]) else None
            m_cand = f_path if (f_path and os.path.isfile(f_path) and _detect_capabilities(f_path)[1]) else None
            return {
                "gcode_path": g_cand,
                "mesh_path": m_cand,
                "plate_num": pn,
                "name": subtask or act_pl.get("name") or ("Plate %d" % pn),
                "source": "active_plate",
                "plate_id": act_pl.get("id"),
            }
        return None

    def get_active_print_3d(self, printer_id, kind="slice3d", part_id=None):
        """Load & cache 3D slice binary or 3D mesh for the printer's active print without altering workspace state."""
        pr = self.printer_mgr.get(printer_id)
        status = self.printer_mgr.get_status(pr, include_plug=False)
        job = self.orchestrator.reconcile_job_with_status(pr["id"], status)
        src = self._resolve_active_print_source(pr, status, job)
        if not src:
            return None
        g_path = src.get("gcode_path")
        m_path = src.get("mesh_path")
        pn = int(src.get("plate_num") or 1)

        # Fast-path: if it matches the currently active workspace plate, reuse live workspace cache directly!
        with self.lock:
            act_pl_id = self.state.get("active_plate_id")
            act_pl = next((x for x in self.plates if x["id"] == act_pl_id), None) if act_pl_id else None
        if act_pl and src.get("plate_id") == act_pl_id:
            if kind == "slice3d":
                cached = self.slice_3d_payload(plate_id=act_pl_id)
                if cached is not None:
                    return cached
            if kind == "mesh_meta" and self.print_loaded_mesh:
                return self._format_mesh_meta(self.print_loaded_mesh)
            if kind == "mesh_part" and self.print_loaded_mesh and not self.print_loaded_mesh.get("_buffers_stale") and part_id:
                return (self.print_loaded_mesh.get("buffers") or {}).get(part_id)

        sig = "%s|%s" % (self._file_sig(g_path or ""), self._file_sig(m_path or ""))
        ck = (sig, pn)
        with self._active_3d_lock:
            entry = self._active_3d_cache.get(ck)
            if entry is None:
                entry = {}
                if len(self._active_3d_cache) >= 4:
                    self._active_3d_cache.clear()
                self._active_3d_cache[ck] = entry

        if kind in ("mesh_meta", "mesh_part"):
            if "mesh" not in entry:
                loaded = None
                if m_path and os.path.isfile(m_path):
                    try:
                        loaded = assembly.load(m_path, plate_num=pn)
                    except Exception:
                        loaded = None
                with self._active_3d_lock:
                    entry["mesh"] = loaded
                    entry["mesh_meta"] = self._format_mesh_meta(loaded) if loaded else None
            if kind == "mesh_meta":
                return entry.get("mesh_meta")
            m = entry.get("mesh")
            return ((m.get("buffers") or {}).get(part_id)) if (m and part_id) else None

        if kind == "slice3d":
            if "slice3d" not in entry:
                blob = None
                if g_path and os.path.isfile(g_path):
                    try:
                        parsed = gc_parser.parse(g_path, plate=pn)
                        if parsed and parsed.get("layer_nums"):
                            mesh_bbox = None
                            if "mesh" not in entry and m_path and os.path.isfile(m_path):
                                try:
                                    loaded = assembly.load(m_path, plate_num=pn)
                                    with self._active_3d_lock:
                                        entry["mesh"] = loaded
                                        entry["mesh_meta"] = self._format_mesh_meta(loaded) if loaded else None
                                except Exception:
                                    pass
                            m = entry.get("mesh")
                            if m and m.get("bbox"):
                                mesh_bbox = list(m["bbox"])
                            blob = self._pack_slice_3d_for_parsed(parsed, mesh_bbox=mesh_bbox)
                    except Exception:
                        blob = None
                with self._active_3d_lock:
                    entry["slice3d"] = blob
            return entry.get("slice3d")
        return None

    def _pack_slice_3d_for_parsed(self, p, mesh_bbox=None):
        """Pack an arbitrary parsed G-code dict into the standard s3d_v5_i16 binary payload for the Dashboard 3D view."""
        gfile = p.get("file") or ""
        blob, _ranges, _simplified = slice_stream.pack_slice_3d(
            p,
            mesh_bbox=mesh_bbox,
            include_seams=False,
            cache_dir=self._slice_disk_cache_dir(),
            file_sig=self._file_sig(gfile),
            save_disk_cache=False,
        )
        return blob

    def get_printer_dashboard(self, printer_id=None):
        pr = self.printer_mgr.get(printer_id or self.orchestrator.selected_printer_id)
        pid = pr["id"]
        status = self.printer_mgr.get_status(pr, include_plug=True)
        job = self.orchestrator.reconcile_job_with_status(pid, status)
        src = self._resolve_active_print_source(pr, status, job)
        active_3d = {"available": False}
        if src and (src.get("gcode_path") or src.get("mesh_path")):
            has_gc = bool(src.get("gcode_path") and os.path.isfile(src["gcode_path"]))
            has_m = bool(src.get("mesh_path") and os.path.isfile(src["mesh_path"]))
            sig = "%s|%s" % (self._file_sig(src.get("gcode_path") or ""), self._file_sig(src.get("mesh_path") or ""))
            enc_pid = urllib.parse.quote(pid, safe="")
            gcode_bed_type = None
            gcode_bed_temp = None
            if has_gc:
                try:
                    gcode_bed_type, gcode_bed_temp = _read_gcode_bed_type(src["gcode_path"], src["plate_num"])
                except Exception:
                    gcode_bed_type, gcode_bed_temp = None, None
            bed_info = plate_ops.BED_TYPES.get(gcode_bed_type) if gcode_bed_type else None
            bed_label = (bed_info or {}).get("label") or gcode_bed_type
            live_bed_target = (status.get("temperatures") or {}).get("bed_target")
            temp_mismatch = bool(
                gcode_bed_temp and live_bed_target and float(live_bed_target) > 0
                and abs(float(live_bed_target) - float(gcode_bed_temp)) > 5.0
            )
            active_3d = {
                "available": bool(has_gc or has_m),
                "has_gcode": has_gc,
                "has_mesh": has_m,
                "source": src["source"],
                "name": src["name"],
                "plate_num": src["plate_num"],
                "plate_id": src.get("plate_id"),
                "bed_type": gcode_bed_type,
                "bed_label": bed_label,
                "gcode_bed_temp_c": gcode_bed_temp,
                "live_bed_target_c": live_bed_target,
                "bed_temp_mismatch": temp_mismatch,
                "sig": f"{sig}:p{src['plate_num']}",
                "slice_url": f"/api/printers/{enc_pid}/active-slice3d?sig={urllib.parse.quote(sig, safe='')}",
                "mesh_url": f"/api/printers/{enc_pid}/active-mesh?sig={urllib.parse.quote(sig, safe='')}",
                "mesh_part_base": f"/api/printers/{enc_pid}/active-mesh-part",
            }
        enc_pid_cam = urllib.parse.quote(pid, safe="")
        cam_ids = printers.printer_cameras(pr, status)
        cam_labels = printers.camera_labels_for_printer(pr, status)
        cam_list = [
            {
                "id": cid,
                "label": cam_labels.get(cid) or cid.title(),
                "snapshot_url": (f"/api/printers/{enc_pid_cam}/camera/snapshot"
                                 + (f"?cam={cid}" if cid != "liveview" else "")),
                "stream_url": (f"/api/printers/{enc_pid_cam}/camera/stream"
                               + (f"?cam={cid}" if cid != "liveview" else "")),
            }
            for cid in cam_ids
        ]
        return {
            "ok": True,
            "printer": next((x for x in self.printer_mgr.list_public() if x["id"] == pid), None),
            "printers": self.printer_mgr.list_public(),
            "status": status,
            "job": job,
            "active_3d": active_3d,
            "camera": {
                "snapshot_url": f"/api/printers/{enc_pid_cam}/camera/snapshot",
                "stream_url": f"/api/printers/{enc_pid_cam}/camera/stream",
                "available": bool(self.printer_mgr.resolve_camera_source(pr)),
                "cameras": cam_list,
            },
            "auto_power": self.auto_power.get_state(pid),
            "video": self.video_mgr.get_status(pid),
            "clips": self.video_mgr.list_clips(pid, limit=12),
            "queue": self.printer_mgr.get_queue(pr),
            "speed_levels": [
                {"level": k, "label": v[0], "pct": v[1]} for k, v in sorted(printers.SPEED_LEVEL_LABELS.items())
            ],
            "drying_presets": list(printers.AMS_DRYING_PRESETS),
        }

    def control_printer(self, printer_id, body):
        pr = self.printer_mgr.get(printer_id)
        action = str((body or {}).get("action") or "").strip().lower()
        if action in ("pause", "resume", "stop"):
            res = self.printer_mgr.control_print(pr, action)
        elif action == "light":
            res = self.printer_mgr.set_light(pr, bool(body.get("on")))
        elif action == "speed":
            res = self.printer_mgr.set_speed(pr, int(body.get("level", 2)))
        elif action == "temp_bed":
            res = self.printer_mgr.set_bed_temp(pr, float(body.get("target", 0)))
        elif action == "temp_nozzle":
            noz = body.get("nozzle")
            res = self.printer_mgr.set_nozzle_temp(pr, float(body.get("target", 0)), nozzle=noz)
        elif action == "temp_nozzle_right":
            res = self.printer_mgr.set_nozzle_temp(pr, float(body.get("target", 0)), nozzle="right")
        elif action == "temp_chamber":
            res = self.printer_mgr.set_chamber_temp(pr, float(body.get("target", 0)))
        elif action == "set_temp":
            which = str(body.get("which") or "").strip().lower()
            tgt = float(body.get("target", 0))
            if which in ("nozzle", "nozzle_left"):
                res = self.printer_mgr.set_nozzle_temp(pr, tgt, nozzle=("left" if which == "nozzle_left" else None))
            elif which == "nozzle_right":
                res = self.printer_mgr.set_nozzle_temp(pr, tgt, nozzle="right")
            elif which == "bed":
                res = self.printer_mgr.set_bed_temp(pr, tgt)
            elif which == "chamber":
                res = self.printer_mgr.set_chamber_temp(pr, tgt)
            else:
                raise ValueError("unsupported temperature target: %r" % which)
        elif action == "plug":
            res = self.printer_mgr.set_plug(pr, bool(body.get("on")))
        elif action == "fan":
            res = self.printer_mgr.set_fan(pr, body.get("which"), float(body.get("pct", 0)))
        elif action == "home":
            res = self.printer_mgr.home_axes(pr, body.get("axes") or "XYZ")
        elif action == "jog":
            res = self.printer_mgr.jog_axis(pr, body.get("axis"), float(body.get("delta_mm", 0)))
        elif action == "extrude":
            res = self.printer_mgr.extrude_filament(pr, float(body.get("delta_mm", 0)))
        elif action in ("ams_load", "ams_batch_load"):
            slots = body.get("slots") if body.get("slots") is not None else body.get("slot")
            res = self.printer_mgr.ams_load_slots(pr, slots, is_load=True)
        elif action in ("ams_unload", "ams_batch_unload"):
            slots = body.get("slots") if body.get("slots") is not None else body.get("slot")
            res = self.printer_mgr.ams_load_slots(pr, slots, is_load=False)
        elif action == "ams_control":
            res = self.printer_mgr.ams_control(pr, body.get("param"))
        elif action == "ams_dry":
            res = self.printer_mgr.ams_dry(
                pr,
                body.get("ams_id", 0),
                start=bool(body.get("start", True)),
                temp_c=body.get("temp_c", 55),
                duration_h=body.get("duration_h", 8),
                rotate_tray=bool(body.get("rotate_tray", False)),
                dry_run=bool(body.get("dry_run", False)),
            )
        elif action == "bed_dry":
            res = self.printer_mgr.bed_dry(
                pr,
                start=bool(body.get("start", True)),
                temp_c=body.get("temp_c", 55),
                duration_h=body.get("duration_h", 6),
                fan_pct=body.get("fan_pct", 40),
                dry_run=bool(body.get("dry_run", False)),
            )
        else:
            raise ValueError("unsupported control action: %r" % action)
        return {"ok": True, "action": action, "result": res, "status": self.printer_mgr.get_status(pr, include_plug=True)}

    def start_print_job(self, body):
        req = None
        pr = None
        printer_id = None
        snap_args = None
        prof_args = None
        for _ in range(5):
            sess_to_flush = None
            with self.lock:
                pl = self._active_plate_record_locked(body.get("plate_id"))
                if not pl:
                    raise ValueError("no active plate to print")
                f = pl["file"]
                pn = pl["plate_num"]
                sess = self._session_for_file_locked(f)
                if sess is not None and sess.is_dirty():
                    sess_to_flush = sess
                else:
                    skip_objs = sess.get_skip_object_ids(pn) if sess else []
                    bed_type = sess.get_bed_type(plate_num=pn) if sess else ((pl.get("_loaded_mesh") or {}).get("bed_type") or "Textured PEI Plate")
                    proj_cfg = None
                    if sess is not None:
                        try:
                            proj_cfg = sess.get_project_config()
                        except Exception:
                            proj_cfg = None
                    print_sig = self._slice_source_sig_locked(f)
                    mesh = pl.get("_loaded_mesh") or self.print_loaded_mesh
                    parts = (mesh or {}).get("parts") or []
                    printer_id = body.get("printer_id") or self.orchestrator.selected_printer_id
                    pr = self.printer_mgr.get(printer_id)
                    bed_mm = tuple(pr.get("bed_mm") or layout.DEFAULT_BED_MM)
                    excl_mm = layout.resolve_exclude_mm(pr.get("exclude_mm"))
                    max_z_mm = self._printer_max_z_mm(pr)
                    pr_model = str((pr or {}).get("model") or "").strip().upper()
                    pt_print = self._prime_tower_for_plate_locked(pl, mesh, bed_mm=bed_mm)
                    viols = layout.detect_plate_violations(
                        parts,
                        bed_mm=bed_mm,
                        exclude_mm=excl_mm,
                        prime_tower=pt_print,
                        max_z_mm=max_z_mm,
                        printer_model=pr_model,
                    )
                    cached_sum = self._get_slice_summary_for_printer_locked(f, pn, printer_model=pr_model, printer_id=printer_id)
                    known_blocking = list(viols)
                    if cached_sum:
                        known_blocking.extend(e for e in (cached_sum.get("blocking_errors") or ()) if e["id"] not in {v["id"] for v in viols})

                    mapping = body.get("mapping") or []
                    prof_args = (mapping, printer_id, proj_cfg)
                    snap_args = (f, print_sig)
                    req = {
                        "plate_id": pl["id"],
                        "plate_label": f"Plate {pn}",
                        "printer_id": printer_id,
                        "printer_model": str((pr or {}).get("model") or "").strip().upper(),
                        "slicer_engine": str(body.get("slicer_engine") or self.state.get("slicer_engine") or slicer_engines.DEFAULT_ENGINE_ID).strip(),
                        "bed_mm": list(bed_mm),
                        "exclude_mm": list(excl_mm),
                        "prime_tower": pt_print,
                        "plate_num": pn,
                        "print_sig": print_sig,
                        "bed_type": bed_type,
                        "source_3mf": None,
                        "live_source_3mf": f,
                        "mapping": mapping,
                        "options": body.get("options") or {},
                        "skip_objects": skip_objs,
                        "resolved_filament_profiles": [],
                        "blocking_errors": known_blocking,
                        "dry_run": bool(body.get("dry_run", False)),
                    }
            if sess_to_flush is not None:
                sess_to_flush.flush_to_disk(wait=True)
                continue
            break
        if req is None:
            raise RuntimeError("plate session remained dirty while preparing print job")
        req["resolved_filament_profiles"] = self._resolve_profile_paths_for_mapping(
            prof_args[0], prof_args[1], project_cfg=prof_args[2],
        )
        req["source_3mf"] = self._snapshot_source_for_slice(snap_args[0], snap_args[1])
        opts = body.get("options") or {}
        if isinstance(opts.get("video"), dict):
            vm, _ = print_pipeline.compute_video_mode(
                opts.get("video"),
                bool((pr.get("capabilities") or {}).get("host_video_capture", True)),
            )
            try:
                self.video_mgr.set_mode(printer_id, vm)
            except Exception:
                pass
        return self.orchestrator.start_print(req)


HUB = WorkspaceHub()


Handler = http_routes.make_handler(
    hub_getter=lambda: HUB,
    web_dir_getter=lambda: WEB_DIR,
)


class WorkspaceHTTPServer(ThreadingHTTPServer):
    request_queue_size = 128
    daemon_threads = True
    allow_reuse_address = True


def run_server(port=DEFAULT_PORT, initial_file=None, initial_mode=None, host="127.0.0.1", persist_path=DEFAULT_SESSION_PATH):
    srv = WorkspaceHTTPServer((host, port), Handler)
    if initial_file:
        if persist_path:
            HUB.set_persist_path(persist_path)
        HUB.open_file(initial_file, mode=initial_mode)
    elif persist_path:
        HUB.set_persist_path(persist_path)
        with HUB.lock:
            HUB.state["restoring"] = True

        def _bg_restore():
            try:
                HUB.restore_session()
            finally:
                with HUB.lock:
                    HUB.state["restoring"] = False
                    HUB._bump_state_rev_locked()
                HUB.broadcast("loaded", HUB.snapshot_state())

        threading.Thread(target=_bg_restore, daemon=True).start()
    HUB.video_mgr.start()
    HUB.auto_power.start()

    # Graceful SIGTERM/SIGINT shutdown so `launchctl kickstart -k` flushes pending XML saves cleanly
    if threading.current_thread() is threading.main_thread():
        def _handle_term(signum, _frame):
            threading.Thread(target=srv.shutdown, daemon=True).start()
        try:
            signal.signal(signal.SIGTERM, _handle_term)
        except Exception:
            pass

    print(json.dumps({"ok": True, "url": "http://%s:%d" % (host, port), "pid": os.getpid()}), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        HUB.flush_all_sessions()
        HUB.auto_power.stop()
        HUB.video_mgr.stop()
        srv.server_close()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="127.0.0.1", help="bind host (default 127.0.0.1; use tailscale serve for remote HTTPS)")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--file", help="optional initial .3mf/.gcode.3mf/.stl/.glb file or directory to load")
    ap.add_argument("--mode", choices=["slice", "assembly"], help="initial view mode")
    a = ap.parse_args()
    run_server(port=a.port, initial_file=a.file, initial_mode=a.mode, host=a.host)


if __name__ == "__main__":
    main()
