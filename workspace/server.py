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
    calibration_prefs,
    filaments,
    http_routes,
    http_security,
    layout,
    nav_controller,
    plate_edit_service,
    plate_ops,
    plate_thumbs,
    print_pipeline,
    printers,
    project_meta,
    server_lifecycle,
    session_store,
    slice_service,
    slicer_catalog,
    slice_stream,
    slice_summary,
    threemf,
    video_recorder,
)
from bambu_core import platform_paths, slicer_engines
from gui import slicer as gui_slicer

WEB_DIR = os.path.join(HERE, "web")
RESTART_EXIT_CODE = server_lifecycle.RESTART_EXIT_CODE
DEFAULT_PORT = int(os.environ.get("BAM_WORKSPACE_PORT") or platform_paths.DEFAULT_WORKSPACE_PORT)
DEFAULT_SESSION_PATH = os.path.expanduser(
    os.environ.get("BAM_WORKSPACE_SESSION") or os.path.join(platform_paths.bambuild_state_dir(), "workspace_session.json")
)

ServerLockError = server_lifecycle.ServerLockError
_acquire_server_lock = server_lifecycle.acquire_server_lock
_release_server_lock = server_lifecycle.release_server_lock
_detach_stdin_for_eof_watch = server_lifecycle.detach_stdin_for_eof_watch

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
HostPathDeniedError = http_security.HostPathDeniedError
validate_host_path = http_security.validate_host_path
is_within_root = http_security.is_within_root


class WorkspaceHub:
    """Thread-safe shared state, loaded slice/assembly cache, SSE broadcaster, and capture coordinator."""

    def __init__(self, persist_path=None):
        self.lock = threading.RLock()
        self.server_boot_id = uuid.uuid4().hex[:12]
        self.state_rev = 0
        self._persist_path = persist_path
        self.save_timer = None
        self._restoring = False
        self.state = {
            "version": 1,
            "slice_version": 0,
            "world": "print",               # "assembly" (Assembled World) | "print" (Print Plates World)
            "plate_view": "3d_model",       # "3d_model" | "3d_sliced" | "overlay" | "2d"
            "mode": "print",                # backward-compatible: "slice" iff world=="print" and plate_view=="2d"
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
        self.project_last_plate_id = {}      # unpersisted project_id -> last active plate_id (validated against live plates)
        self._thumb_render_sem = threading.Semaphore(2)
        self._plate_thumb_inflight = {}      # disk_key -> threading.Event (singleflight dedupe)
        self._assembly_thumb_cache = {}      # cache_key -> png_bytes (LRU capped at 24)
        self._part_thumb_cache = {}          # cache_key -> png_bytes (LRU capped at 256)
        self.print_loaded_mesh = None       # Active Print Plate mesh payload
        self.plates = []                    # Ordered list of Print Plate records
        self._select_seq = 0
        slice_service.clear_dead_undo_stashes()
        self.clients = set()                # set of queue.Queue
        self.pending_captures = {}      # capture_id -> {"event": Event, "png": bytes|None}
        self.last_png = None
        self.last_png_at = 0.0
        self.pin_seq = 0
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
        self.cloud_sync_enabled = False
        self.video_mgr = video_recorder.VideoRecorderManager(
            self.printer_mgr,
            slice3d_provider=self._capture_history_slice3d,
        )
        self.auto_power = auto_power.AutoPowerManager(self.printer_mgr, video_mgr=self.video_mgr)
        self.calib_store = calibration_prefs.PrinterCalibrationStore(lambda: self.printer_mgr)
        self._active_3d_cache = {}      # (sig, plate_num) -> {"mesh": ..., "mesh_meta": ..., "slice3d": ...}
        self._active_3d_lock = threading.Lock()
        self.save_io_lock = threading.Lock()
        self.save_seq = 0
        self.last_saved_seq = 0
        self.bind_host = "127.0.0.1"
        self.bind_port = DEFAULT_PORT
        self.managed_by = "tauri" if os.environ.get("BAM_MANAGED_BY") == "tauri" else "external"
        self._exit_code = 0
        self._http_server = None
        self.orchestrator = print_pipeline.PrintOrchestrator(
            self.printer_mgr,
            slice_runner=self._execute_slice_request,
            persist_cb=lambda _snap: self.save_session(strict=True),
            emit_cb=self.broadcast,
        )

    # --- Public service facade properties & lock/cache helpers ---

    @property
    def persist_path(self):
        return self._persist_path

    @persist_path.setter
    def persist_path(self, value):
        self._persist_path = value

    @property
    def restoring(self):
        return self._restoring

    @restoring.setter
    def restoring(self, value):
        self._restoring = bool(value)

    @property
    def project_assembly_cache(self):
        return self._project_assembly_cache

    @project_assembly_cache.setter
    def project_assembly_cache(self, value):
        self._project_assembly_cache = value

    @property
    def thumb_render_sem(self):
        return self._thumb_render_sem

    @property
    def manual_ams_picks(self):
        return self._manual_ams_picks

    @manual_ams_picks.setter
    def manual_ams_picks(self, value):
        self._manual_ams_picks = value

    @property
    def select_seq(self):
        return self._select_seq

    @select_seq.setter
    def select_seq(self, value):
        self._select_seq = int(value)

    @property
    def slice_3d_cache(self):
        return self._slice_3d_cache

    @slice_3d_cache.setter
    def slice_3d_cache(self, value):
        self._slice_3d_cache = value

    def assembly_load_lock_locked(self, path):
        """Return (creating if needed) the per-file assembly parse lock (caller holds `self.lock`)."""
        if not path:
            return self._assembly_load_lock
        lk = self._assembly_load_locks.get(path)
        if lk is None:
            lk = threading.Lock()
            self._assembly_load_locks[path] = lk
        return lk

    def prune_assembly_load_locks_locked(self, candidate_paths):
        """Drop per-file assembly load locks for paths no longer referenced by any open plate."""
        if not candidate_paths or not self._assembly_load_locks:
            return
        live_paths = set()
        for pl in self.plates:
            if pl.get("file"):
                live_paths.add(pl["file"])
            src = self._plate_source_file_locked(pl)
            if src:
                live_paths.add(src)
        for p in candidate_paths:
            if p and p not in live_paths:
                self._assembly_load_locks.pop(p, None)

    def get_cached_thumb(self, kind, key):
        cache = self._assembly_thumb_cache if kind == "assembly" else self._part_thumb_cache
        return cache.get(key)

    def put_cached_thumb(self, kind, key, png, max_size=24):
        cache = self._assembly_thumb_cache if kind == "assembly" else self._part_thumb_cache
        if len(cache) >= max_size:
            cache.pop(next(iter(cache)))
        cache[key] = png

    def bump_state_rev_locked(self):
        self.state_rev += 1
        self.state["version"] = int(self.state.get("version") or 0) + 1
        return self.state_rev

    _bump_state_rev_locked = bump_state_rev_locked

    def set_persist_path(self, persist_path):
        with self.lock:
            self._persist_path = persist_path

    def _schedule_save_session(self, immediate=False):
        return session_store.schedule_save_session(self, immediate=immediate)

    def schedule_save_session(self, immediate=False):
        return self._schedule_save_session(immediate=immediate)

    def save_session(self, strict=False):
        return session_store.save_session(self, strict=strict)

    def restore_session(self):
        return session_store.restore_session(self)

    def get_selected_printer_ams_spools(self, printer_id=None):
        """Return Live AMS spools for the active/requested printer (virtual or hardware, with overrides)."""
        pid = str(printer_id or "").strip() or getattr(self.orchestrator, "selected_printer_id", None)
        pr = None
        has_printers = False
        if hasattr(self, "printer_mgr"):
            pr_snap = (
                self.printer_mgr.list_printers_snapshot()
                if hasattr(self.printer_mgr, "list_printers_snapshot")
                else list(getattr(self.printer_mgr, "printers", ()) or ())
            )
            has_printers = bool(pr_snap)
            if pid:
                try:
                    pr = self.printer_mgr.get(pid)
                except KeyError:
                    pr = None
            if pr is None and has_printers and not str(printer_id or "").strip():
                try:
                    pr = self.printer_mgr.get(None)
                except KeyError:
                    pr = None
        if pr is not None:
            trays = []
            try:
                st = self.printer_mgr.get_status(pr, include_plug=False)
                if isinstance(st, dict) and isinstance(st.get("trays"), list):
                    trays = st["trays"]
            except Exception:
                trays = []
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
            return out
        if has_printers:
            return []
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
        pr_sel = None
        if pr_id and hasattr(self, "printer_mgr"):
            try:
                pr_sel = self.printer_mgr.get(pr_id)
            except KeyError:
                pr_sel = None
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

    @staticmethod
    def _manual_picks_key(plate_id, printer_id=None):
        pl = str(plate_id or "").strip()
        pr = str(printer_id or "").strip()
        if not pl:
            return ""
        return f"{pl}::{pr}" if pr else pl

    def get_manual_ams_picks_locked(self, plate_id, printer_id=None):
        """Return manual AMS picks strictly scoped to `(plate_id, printer_id)` (never bleeding across printers)."""
        pl = str(plate_id or "").strip()
        if not pl:
            return {}
        eff_pr = str(printer_id or "").strip() or str(getattr(self.orchestrator, "selected_printer_id", "") or "").strip()
        comp_key = self._manual_picks_key(pl, eff_pr)
        if comp_key in self._manual_ams_picks:
            return dict(self._manual_ams_picks[comp_key])
        if eff_pr:
            prefix = f"{pl}::"
            if any(str(k).startswith(prefix) for k in self._manual_ams_picks):
                return {}
            if hasattr(self, "printer_mgr") and len(getattr(self.printer_mgr, "printers", None) or ()) > 1:
                return {}
        legacy = self._manual_ams_picks.get(pl)
        return dict(legacy) if isinstance(legacy, dict) else {}

    def purge_manual_ams_picks_for_plate_locked(self, plate_id):
        pl = str(plate_id or "").strip()
        if not pl:
            return
        prefix = f"{pl}::"
        for k in [k for k in self._manual_ams_picks if k == pl or str(k).startswith(prefix)]:
            self._manual_ams_picks.pop(k, None)

    def _purge_manual_ams_picks_for_printer_locked(self, printer_id):
        pr = str(printer_id or "").strip()
        if not pr:
            return
        suffix = f"::{pr}"
        for k in [k for k in self._manual_ams_picks if str(k).endswith(suffix)]:
            self._manual_ams_picks.pop(k, None)

    def set_manual_ams_pick(self, plate_id, model_idx=None, slot=None, printer_id=None, slot_key=None, filament_id=None):
        """Record a manual AMS slot override for a plate's model filament scoped to `(plate_id, printer_id)`."""
        fid, skey, midx = filaments.filament_identity({
            "slot_key": slot_key,
            "filament_id": filament_id,
            "model_idx": model_idx if model_idx is not None else 0,
        })
        with self.lock:
            pl_id = plate_id or self.state.get("active_plate_id") or ""
            eff_pid = str(printer_id or "").strip() or str(getattr(self.orchestrator, "selected_printer_id", "") or "").strip()
            pick_key = self._manual_picks_key(pl_id, eff_pid)
            if eff_pid and pl_id in self._manual_ams_picks and pick_key != pl_id:
                self._manual_ams_picks.pop(pl_id, None)
            picks = self._manual_ams_picks.setdefault(pick_key, {})
            picks.pop(str(midx), None)
            picks.pop(midx, None)
            picks[skey] = str(slot).upper()
        return self.get_print_context(plate_id=pl_id, printer_id=eff_pid or printer_id)

    _PLATE_VIEW_KEYS = (
        "plate_view", "layer", "seg_in_layer", "below_mode", "color_mode",
        "show_seams", "top_2d", "gcode_open", "camera_print", "viewport_2d", "selection",
    )
    _ASSEMBLY_VIEW_KEYS = (
        "camera_assembly", "explode", "hidden_parts", "palette",
    )

    @staticmethod
    def _default_assembly_view_state():
        return nav_controller.default_assembly_view_state()

    @staticmethod
    def _default_plate_view_state():
        return nav_controller.default_plate_view_state()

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

    def _get_cli_violations_locked(self, pl, printer_model=None, printer_id=None):
        """Return persisted CLI slice violations for `pl` if layout_rev, printer_model, and printer_id still match."""
        if not pl:
            return []
        rec = pl.get("_cli_violations")
        if not isinstance(rec, tuple) or len(rec) not in (3, 4):
            return []
        if len(rec) == 4:
            rec_rev, rec_model, rec_pid, rec_viols = rec
        else:
            rec_rev, rec_model, rec_viols = rec
            rec_pid = None
        cur_rev = self._plate_layout_rev_locked(pl)
        cur_pid = printer_id or (getattr(self.orchestrator, "selected_printer_id", None) if hasattr(self, "orchestrator") else None)
        cur_model = str(printer_model or "").strip().upper()
        if not cur_model and hasattr(self, "printer_mgr") and hasattr(self, "orchestrator"):
            try:
                pr_sel = self.printer_mgr.get(cur_pid)
            except KeyError:
                pr_sel = None
            cur_model = str((pr_sel or {}).get("model") or "").strip().upper()
        if rec_rev != cur_rev or (rec_model and cur_model and rec_model != cur_model):
            pl["_cli_violations"] = None
            return []
        if rec_pid and cur_pid and str(rec_pid) != str(cur_pid):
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
        """Return cached slice summary ONLY if it belongs to the target printer id AND model (never leak across printers)."""
        if not file_path:
            return None
        s_sum = self.slice_summaries.get((file_path, plate_num))
        if not isinstance(s_sum, dict):
            return None
        cur_pid = printer_id or (getattr(self.orchestrator, "selected_printer_id", None) if hasattr(self, "orchestrator") else None)
        cur_model = str(printer_model or "").strip().upper()
        if (not cur_model or not cur_pid) and hasattr(self, "printer_mgr"):
            try:
                pr_sel = self.printer_mgr.get(cur_pid)
            except KeyError:
                pr_sel = None
            if pr_sel:
                if not cur_model:
                    cur_model = str(pr_sel.get("model") or "").strip().upper()
                if not cur_pid:
                    cur_pid = pr_sel.get("id")
        sum_model = str(s_sum.get("printer_model") or "").strip().upper()
        sum_pid = s_sum.get("printer_id")
        if sum_pid and cur_pid and str(sum_pid) != str(cur_pid):
            return None
        if sum_model and cur_model and sum_model != cur_model:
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
            prev_pid = self.orchestrator.selected_printer_id
            prev_pr = self.printer_mgr.get(prev_pid)
            prev_model = str((prev_pr or {}).get("model") or "").strip().upper()
            self.orchestrator.select_printer(target_pid, wake_new=False)
            new_pid = self.orchestrator.selected_printer_id
            new_pr = self.printer_mgr.get(new_pid)
            new_model = str((new_pr or {}).get("model") or "").strip().upper()
            printer_changed = bool(new_pid and new_pid != prev_pid) or bool(new_model and new_model != prev_model)
            if printer_changed:
                self.orchestrator.cancel_slice(cancel_all=True, preserve_print_jobs=True)
            with self.lock:
                if printer_changed:
                    self.invalidate_slices_for_printer_change_locked(new_model)
                self._sync_active_world_fields()
                self._bump_state_rev_locked()
            return True
        except Exception as exc:
            print(f"[workspace] remembered printer switch to {target_pid!r} skipped: {exc}", file=sys.stderr)
            return False

    def select_printer(self, pr_id, wake_new=True):
        """Select active printer, record it on the active plate & project, and invalidate mismatched slices."""
        prev_pid = self.orchestrator.selected_printer_id
        prev_pr = self.printer_mgr.get(prev_pid)
        prev_model = str((prev_pr or {}).get("model") or "").strip().upper()
        res = self.orchestrator.select_printer(pr_id, wake_new=wake_new)
        new_pid = self.orchestrator.selected_printer_id
        new_pr = self.printer_mgr.get(new_pid)
        new_model = str((new_pr or {}).get("model") or "").strip().upper()
        printer_changed = bool(new_pid and new_pid != prev_pid) or bool(new_model and new_model != prev_model)
        if printer_changed:
            self.orchestrator.cancel_slice(cancel_all=True, preserve_print_jobs=True)
        with self.lock:
            act_pl = self._active_plate_record_locked()
            if act_pl is not None:
                act_pl["printer_id"] = new_pid
                proj_id = self._plate_project_id_locked(act_pl)
                if proj_id:
                    self.project_printers[proj_id] = new_pid
            if printer_changed:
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
            self.orchestrator.persist()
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

    def _cleanup_deleted_printer_sidecars(self, pid):
        """Purge orphaned per-printer automation, calibration, AMS override, and pick state on removal."""
        for mgr, meth in (
            (getattr(self, "auto_power", None), "remove_printer_state"),
            (getattr(self, "video_mgr", None), "remove_printer_state"),
            (getattr(self, "calib_store", None), "remove_printer_state"),
        ):
            fn = getattr(mgr, meth, None) if mgr is not None else None
            if callable(fn):
                try:
                    fn(pid)
                except Exception:
                    pass
        try:
            filaments.delete_ams_overrides_for_printer(pid)
        except Exception:
            pass
        if hasattr(self.printer_mgr, "_delete_ams_cache"):
            try:
                self.printer_mgr._delete_ams_cache(pid)
            except Exception:
                pass
        with self.lock:
            self._purge_manual_ams_picks_for_printer_locked(pid)
            for proj_id, rem_pid in list(self.project_printers.items()):
                if rem_pid == pid:
                    self.project_printers.pop(proj_id, None)
            for pl in self.plates:
                if pl.get("printer_id") == pid:
                    pl.pop("printer_id", None)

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
        sel_changed = False
        new_sel_id = None
        new_model = None
        with self.orchestrator.lock:
            self.orchestrator.owned_wake_printers.discard(pid)
            self.orchestrator.wake_started_at.pop(pid, None)
            existing_job = self.orchestrator.jobs.get(pid)
            if existing_job and existing_job.get("state") not in busy_job_states:
                self.orchestrator.jobs.pop(pid, None)
            if self.orchestrator.selected_printer_id == pid:
                new_sel_id = self.printer_mgr.printers[0]["id"] if self.printer_mgr.printers else None
                self.orchestrator.selected_printer_id = new_sel_id
                sel_changed = True
        self._cleanup_deleted_printer_sidecars(pid)
        if sel_changed:
            self.orchestrator.cancel_slice(cancel_all=True, preserve_print_jobs=True)
            if new_sel_id:
                try:
                    new_pr = self.printer_mgr.get(new_sel_id)
                    new_model = str((new_pr or {}).get("model") or "").strip().upper() or None
                except KeyError:
                    new_model = None
        self.orchestrator.persist()
        with self.lock:
            if sel_changed:
                self.invalidate_slices_for_printer_change_locked(new_model)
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

    def sync_cloud_printers(self, force=False, min_interval_s=20.0, fetcher=None):
        """Sync cloud-bound printers from Bambu Cloud (SSOT), preserving busy printers and invalidating slices on model change."""
        busy_job_states = print_pipeline.NON_TERMINAL_STATES | {"printing"}
        with self.orchestrator.lock:
            prev_sel_id = self.orchestrator.selected_printer_id
        prev_model = ""
        if prev_sel_id:
            try:
                prev_pr = self.printer_mgr.get(prev_sel_id)
                prev_model = str((prev_pr or {}).get("model") or "").strip().upper()
            except KeyError:
                prev_model = ""

        def _active_pids_now():
            with self.orchestrator.lock:
                return {
                    pid for pid, j in (self.orchestrator.jobs or {}).items()
                    if isinstance(j, dict) and j.get("state") in busy_job_states
                }

        res = self.printer_mgr.sync_cloud_printers(
            force=force,
            min_interval_s=min_interval_s,
            fetcher=fetcher,
            active_printer_ids_fn=_active_pids_now,
        )
        if res.get("changed"):
            pub_list = self.printer_mgr.list_public()
            pub_by_id = {p["id"]: p for p in pub_list}
            orch_changed = False
            with self.orchestrator.lock:
                cur_sel = self.orchestrator.selected_printer_id
                if not cur_sel or cur_sel not in pub_by_id:
                    self.orchestrator.selected_printer_id = (
                        pub_list[0]["id"] if pub_list else None
                    )
                    orch_changed = True
                for rm_id in res.get("removed") or ():
                    self.orchestrator.owned_wake_printers.discard(rm_id)
                    self.orchestrator.wake_started_at.pop(rm_id, None)
                    existing_job = self.orchestrator.jobs.get(rm_id)
                    if existing_job and existing_job.get("state") not in busy_job_states:
                        self.orchestrator.jobs.pop(rm_id, None)
                new_sel_id = self.orchestrator.selected_printer_id
            if orch_changed:
                self.orchestrator._persist()
            for rm_id in res.get("removed") or ():
                self._cleanup_deleted_printer_sidecars(rm_id)
            new_model = str((pub_by_id.get(new_sel_id) or {}).get("model") or "").strip().upper()
            printer_changed = bool(new_sel_id and prev_sel_id and new_sel_id != prev_sel_id) or bool(new_model and prev_model and new_model != prev_model)
            if printer_changed:
                self.orchestrator.cancel_slice(cancel_all=True, preserve_print_jobs=True)
            with self.lock:
                if printer_changed:
                    self.invalidate_slices_for_printer_change_locked(new_model)
                self._sync_active_world_fields()
                self._bump_state_rev_locked()
            snap = self.snapshot_state()
            self.broadcast("state", snap)
            res = dict(res)
            res["state"] = snap
        res["selected_printer_id"] = self.orchestrator.selected_printer_id
        return res

    def sync_cloud_printers_async(self, force=False, min_interval_s=20.0):
        """Non-blocking background Bambu Cloud printer sync."""
        def _bg():
            try:
                self.sync_cloud_printers(force=force, min_interval_s=min_interval_s)
            except Exception:
                pass
        threading.Thread(target=_bg, name="bambu-cloud-sync", daemon=True).start()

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
                "thumb_sig": f"iso3d_v2:{pl['id']}:p{pl.get('plate_num') or 1}:{self._file_sig(pl['file'])}:{pl.get('object_count')}:{int(round(bed_mm[0]))}x{int(round(bed_mm[1]))}",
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
            pl["_slice_printer_id"] = None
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
                    pl["_slice_printer_id"] = getattr(self.orchestrator, "selected_printer_id", None)
                    pl["has_gcode"] = True
                    if pl.get("id") == active_id:
                        self.state["has_slice"] = True
            except Exception:
                pass

    def _active_assembly_source_locked(self):
        return nav_controller.active_assembly_source_locked(self)

    active_assembly_source_locked = _active_assembly_source_locked

    def _is_plate_slicing_or_queued_locked(self, plate_id):
        return nav_controller.is_plate_slicing_or_queued_locked(self, plate_id)

    def _enforce_nav_invariants_locked(self, explicit_plate_view=None):
        return nav_controller.enforce_nav_invariants_locked(self, explicit_plate_view=explicit_plate_view)

    enforce_nav_invariants_locked = _enforce_nav_invariants_locked

    def _sync_camera_3d_from_world_locked(self):
        return nav_controller.sync_camera_3d_from_world_locked(self)

    sync_camera_3d_from_world_locked = _sync_camera_3d_from_world_locked

    def _sync_active_world_fields(self, explicit_plate_view=None):
        return nav_controller.sync_active_world_fields(self, explicit_plate_view=explicit_plate_view)

    sync_active_world_fields = _sync_active_world_fields

    def _schedule_background_lint(self, pl, parsed, summary_ctx=None):
        return slice_service.schedule_background_lint(self, pl, parsed, summary_ctx=summary_ctx)

    schedule_background_lint = _schedule_background_lint

    def _slice_disk_cache_dir(self):
        return slice_service.slice_disk_cache_dir()

    @staticmethod
    def _slice_key_hash(skey):
        return slice_service.slice_key_hash(skey)

    def _prune_disk_slice_cache(self, max_entries=12, max_bytes=600 * 1024 * 1024):
        return slice_service.prune_disk_slice_cache(max_entries=max_entries, max_bytes=max_bytes)

    def _save_disk_slice_cache(self, skey, gcode_path, cli_res, plate_num):
        return slice_service.save_disk_slice_cache(skey, gcode_path, cli_res, plate_num)

    def _lookup_disk_slice_cache(self, skey):
        return slice_service.lookup_disk_slice_cache(skey)

    lookup_disk_slice_cache = _lookup_disk_slice_cache

    def _slice_source_sig_locked(self, fpath):
        return slice_service.slice_source_sig_locked(self, fpath)

    def _stash_plate_slices_for_undo_locked(self, targets):
        return slice_service.stash_plate_slices_for_undo_locked(self, targets)

    stash_plate_slices_for_undo_locked = _stash_plate_slices_for_undo_locked

    def _restore_cached_slice_for_plate_locked(self, x):
        return slice_service.restore_cached_slice_for_plate_locked(self, x)

    restore_cached_slice_for_plate_locked = _restore_cached_slice_for_plate_locked

    def _default_slice_key_for_plate(self, pl):
        return slice_service.default_slice_key_for_plate(self, pl)

    default_slice_key_for_plate = _default_slice_key_for_plate

    def _ensure_plate_loaded(self, pl):
        return nav_controller.ensure_plate_loaded(self, pl)

    def ensure_plate_loaded(self, pl):
        return self._ensure_plate_loaded(pl)

    def _capture_active_plate_view_locked(self):
        return nav_controller.capture_active_plate_view_locked(self)

    capture_active_plate_view_locked = _capture_active_plate_view_locked

    def _capture_active_assembly_view_locked(self):
        return nav_controller.capture_active_assembly_view_locked(self)

    capture_active_assembly_view_locked = _capture_active_assembly_view_locked

    def _restore_assembly_view_locked(self, proj_id, fallback_mesh=None):
        return nav_controller.restore_assembly_view_locked(self, proj_id, fallback_mesh=fallback_mesh)

    def _activate_plate_locked(self, plate_id, preferred_view=None, bump_rev=True, explicit_plate_view=None, skip_load_if_assembly=True):
        return nav_controller.activate_plate_locked(
            self, plate_id, preferred_view=preferred_view, bump_rev=bump_rev,
            explicit_plate_view=explicit_plate_view, skip_load_if_assembly=skip_load_if_assembly,
        )

    activate_plate_locked = _activate_plate_locked

    def _resolve_target_plate_locked(self, plate_id=None, project_id=None):
        return nav_controller.resolve_target_plate_locked(self, plate_id=plate_id, project_id=project_id)

    def _preload_plate_off_lock(self, target_plate_id, skip_mesh_if_assembly=False, my_sel_seq=None):
        return nav_controller.preload_plate_off_lock(
            self, target_plate_id, skip_mesh_if_assembly=skip_mesh_if_assembly, my_sel_seq=my_sel_seq,
        )

    def _apply_preload_result_locked(self, target_plate_id, preload):
        return nav_controller.apply_preload_result_locked(self, target_plate_id, preload)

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
        return nav_controller.commit_nav_locked(
            self, plate_id=plate_id, project_id=project_id, world=world,
            plate_view=plate_view, bump_seq=bump_seq, bump_rev=bump_rev, force_activate=force_activate,
        )

    commit_nav_locked = _commit_nav_locked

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
        return nav_controller.navigate(
            self, project_id=project_id, plate_id=plate_id, world=world,
            plate_view=plate_view, source=source, sync_printer=sync_printer,
        )

    def select_plate(self, plate_id=None, project_id=None, world=None, plate_view=None):
        return nav_controller.select_plate(
            self, plate_id=plate_id, project_id=project_id, world=world, plate_view=plate_view,
        )

    def remove_plate(self, plate_id):
        return self.remove_plates([plate_id])["state"]

    def remove_plates(self, plate_ids):
        return nav_controller.remove_plates(self, plate_ids)

    def plate_thumb(self, plate_id):
        pr_sel = None
        if hasattr(self, "printer_mgr") and hasattr(self, "orchestrator"):
            try:
                pr_sel = self.printer_mgr.get(self.orchestrator.selected_printer_id)
            except KeyError:
                pr_sel = None
        bed_mm = tuple(round(float(x), 1) for x in ((pr_sel or {}).get("bed_mm") or layout.DEFAULT_BED_MM))
        pr_model = str((pr_sel or {}).get("model") or "").strip().upper()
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
        bed_tag = f"{int(round(bed_mm[0]))}x{int(round(bed_mm[1]))}:{pr_model}"
        thumb_sig = f"{fsig}:{bed_tag}"
        if sess_dirty:
            raw_ov, geo_dirty, geo_rev, xsig = pl_sess.get_xml_overrides_and_sig()
            xml_only_keys = {
                "3D/3dmodel.model",
                "Metadata/model_settings.config",
                "Metadata/project_settings.config",
                plate_ops.ASSEMBLY_META_ENTRY,
            }
            if geo_dirty or any(k not in xml_only_keys for k in raw_ov):
                need_flush = True
            else:
                xml_ov = raw_ov
                thumb_sig = f"{fsig}:g{geo_rev}:x{xsig}:{bed_tag}"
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
                thumb_sig = f"{fsig}:{bed_tag}"
        disk_key = ("plate_thumb_v3", fpath, int(pnum or 1), thumb_sig, obj_cnt, bed_mm, pr_model)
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
                        fpath, plate_num=pnum, xml_overrides=xml_ov, bed_mm=bed_mm,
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
        return nav_controller.open_file(
            self, path, mode=mode, plate=plate, world=world, append_plate=append_plate,
            activate=activate, plate_id=plate_id, source_file=source_file,
            project_name=project_name, resume_working=resume_working,
        )

    def _resolve_project_id_locked(self, project_id=None):
        return nav_controller.resolve_project_id_locked(self, project_id=project_id)

    def close_project(self, project_id=None):
        return nav_controller.close_project(self, project_id=project_id)

    def revert_project(self, project_id=None):
        return nav_controller.revert_project(self, project_id=project_id)

    def rename_project(self, project_id, name):
        return nav_controller.rename_project(self, project_id, name)

    def list_recent_projects(self):
        return session_store.list_recent_projects(self)

    def remove_recent_project(self, path):
        return session_store.remove_recent_project(self, path)

    def _fs_presets(self, remote=False):
        return session_store.fs_presets(remote=remote)

    def _remote_project_scope(self):
        """Return `(allowed_roots, allowed_files)` for currently loaded projects/plates.

        Parent directories of loaded projects (e.g. `~/Documents`, `~/Downloads`,
        `~/Desktop`) are NEVER admitted into remote `allowed_roots`; remote callers
        receive read-only access strictly to exact currently-loaded files in
        `allowed_files` (in addition to safe `~/.bambuild/{work,uploads,downloads,handoff}`
        and explicit `BAM_ALLOWED_ROOTS` configured by the host owner).
        """
        is_win = os.name == "nt" or str(sys.platform).lower().startswith("win")
        norm = (lambda s: s.casefold()) if is_win else (lambda s: s)

        raw_files = []
        with self.lock:
            for k in ("file", "assembly_file", "print_file"):
                v = self.state.get(k)
                if v:
                    raw_files.append(v)
            for pl in self.plates:
                if pl.get("file"):
                    raw_files.append(pl["file"])
                src = self._plate_source_file_locked(pl)
                if src:
                    raw_files.append(src)

        allowed_files = []
        seen_files = set()
        for rf in raw_files:
            if platform_paths.is_unc_or_device_path(rf):
                continue
            try:
                canon_f = os.path.realpath(os.path.abspath(os.path.expanduser(str(rf))))
            except OSError:
                continue
            nf = norm(canon_f)
            if nf not in seen_files:
                seen_files.add(nf)
                allowed_files.append(canon_f)
        return [], allowed_files

    def validate_host_path(self, path, purpose="read", remote=False):
        """Validate a host filesystem path against the strict allow/deny policy."""
        if not remote:
            return validate_host_path(path, purpose=purpose, remote=False)
        proj_roots, proj_files = self._remote_project_scope()
        return validate_host_path(
            path,
            purpose=purpose,
            allowed_roots=proj_roots,
            remote=True,
            allowed_files=proj_files,
        )

    def fs_list(self, raw_path=None, remote=False):
        return session_store.fs_list(self, raw_path=raw_path, remote=remote)

    def fs_list_favorites(self, remote=False):
        return session_store.fs_list_favorites(self, remote=remote)

    def fs_add_favorite(self, raw_path, label=None, remote=False):
        return session_store.fs_add_favorite(self, raw_path, label=label, remote=remote)

    def fs_remove_favorite(self, raw_path):
        return session_store.fs_remove_favorite(self, raw_path)

    @property
    def exit_code(self):
        return int(self._exit_code or 0)

    def reset_exit_code(self):
        self._exit_code = 0

    def attach_http_server(self, srv):
        self._http_server = srv

    def request_restart(self, exit_code=RESTART_EXIT_CODE, delay_s=0.12):
        """Schedule a clean HTTP server shutdown and exit with `exit_code` (75 for Tauri respawn)."""
        self._exit_code = int(exit_code)
        srv = self._http_server
        if srv is not None:
            def _do_shutdown():
                if delay_s and delay_s > 0:
                    time.sleep(delay_s)
                try:
                    srv.shutdown()
                except Exception:
                    pass
            threading.Thread(target=_do_shutdown, name="desktop-restart-shutdown", daemon=True).start()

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
            self.pin_seq += 1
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
                "id": "P%d" % self.pin_seq,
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

    def _telemetry_log_path(self):
        explicit = getattr(self, "telemetry_log_path", None)
        if explicit:
            return explicit
        st_dir = str(os.environ.get("BAM_STATE_DIR") or "").strip()
        if st_dir:
            return os.path.join(platform_paths.bambuild_state_dir(), "client-telemetry.jsonl")
        return os.path.join(platform_paths.bambuild_cache_dir(), "client-telemetry.jsonl")

    def record_telemetry(self, payload):
        """Append client crash / WebGL / perf event to local JSONL ring log."""
        if not isinstance(payload, dict):
            return {"ok": False}
        log_path = self._telemetry_log_path()
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        rec = dict(payload)
        rec["server_ts"] = round(time.time(), 3)
        line = json.dumps(rec, separators=(",", ":"), default=str) + "\n"
        try:
            if os.path.isfile(log_path) and os.path.getsize(log_path) > 2 * 1024 * 1024:
                platform_paths.atomic_replace(log_path, log_path + ".prev")
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            pass
        return {"ok": True}

    def recent_telemetry(self, limit=50):
        log_path = self._telemetry_log_path()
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

    def ensure_project_assembly(self, expected_project_id=None):
        if expected_project_id is None:
            return self._ensure_project_assembly()
        return assembly_service.ensure_project_assembly(self, expected_project_id=expected_project_id)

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
                    pl["_slice_printer_id"] = self.orchestrator.selected_printer_id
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
        return plate_edit_service.known_parts_from_mesh(mesh)

    @staticmethod
    def _ensure_mesh_poses(mesh, bed_mm=None):
        return plate_edit_service.ensure_mesh_poses(mesh, bed_mm=bed_mm)

    ensure_mesh_poses = _ensure_mesh_poses

    @classmethod
    def _clone_mesh_meta_snapshot(cls, mesh):
        return plate_edit_service.clone_mesh_meta_snapshot(mesh)

    @classmethod
    def _apply_visibility_in_memory(cls, mesh, changed_oids, hidden):
        return plate_edit_service.apply_visibility_in_memory(mesh, changed_oids, hidden)

    @classmethod
    def _apply_bed_type_in_memory(cls, mesh, bed_type):
        return plate_edit_service.apply_bed_type_in_memory(mesh, bed_type)

    @classmethod
    def _apply_prime_tower_in_memory(cls, mesh, enabled):
        return plate_edit_service.apply_prime_tower_in_memory(mesh, enabled)

    @classmethod
    def _transform_loaded_mesh_in_memory(cls, mesh, moved_objects, bed_mm=layout.DEFAULT_BED_MM):
        return plate_edit_service.transform_loaded_mesh_in_memory(mesh, moved_objects, bed_mm=bed_mm)

    def _apply_fast_xml_plate_state_locked(self, pl, new_mesh, sess, invalidate_all_plates=False):
        return plate_edit_service.apply_fast_xml_plate_state_locked(
            self, pl, new_mesh, sess, invalidate_all_plates=invalidate_all_plates,
        )

    def _sync_plates_after_edit_locked(self, sess, preferred_plate_num=None, preloaded_meshes=None, inspected=None):
        return plate_edit_service.sync_plates_after_edit_locked(
            self, sess, preferred_plate_num=preferred_plate_num,
            preloaded_meshes=preloaded_meshes, inspected=inspected,
        )

    sync_plates_after_edit_locked = _sync_plates_after_edit_locked

    def _transform_pins_for_moved_objects_locked(self, moved_objects, wp, old_plate_id_by_pnum, new_plate_id_by_pnum, bed_mm=None):
        return plate_edit_service.transform_pins_for_moved_objects_locked(
            self, moved_objects, wp, old_plate_id_by_pnum, new_plate_id_by_pnum, bed_mm=bed_mm,
        )

    def _plate_edit_bambu_cli_arrange(self, body):
        return plate_edit_service.plate_edit_bambu_cli_arrange(self, body)

    def _dirty_plate_edit_sessions_locked(self, op, body):
        return plate_edit_service.dirty_plate_edit_sessions_locked(self, op, body)

    def _preflush_plate_edit_sessions(self, op, body):
        return plate_edit_service.preflush_plate_edit_sessions(self, op, body)

    def _finish_plate_edit_locked(
        self, op, sess, pl, res, pref_pn, preloaded_meshes,
        fast_xml_mode, fast_xml_mesh, fast_xml_all_plates,
        old_plate_id_by_pnum, pins_before_edit,
        fast_xml_assembly_only=False,
        fast_xml_pl=None,
    ):
        return plate_edit_service.finish_plate_edit_locked(
            self, op, sess, pl, res, pref_pn, preloaded_meshes,
            fast_xml_mode, fast_xml_mesh, fast_xml_all_plates,
            old_plate_id_by_pnum, pins_before_edit,
            fast_xml_assembly_only=fast_xml_assembly_only,
            fast_xml_pl=fast_xml_pl,
        )

    def plate_edit(self, op, body):
        return plate_edit_service.plate_edit(self, op, body)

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
        return slice_service.resolve_profile_paths_for_mapping(self, mapping, printer_id, project_cfg=project_cfg)

    def _snapshot_source_for_slice(self, src_path, print_sig):
        return slice_service.snapshot_source_for_slice(src_path, print_sig)

    def _execute_slice_request(self, slice_req, progress_cb):
        return slice_service.execute_slice_request(self, slice_req, progress_cb)

    def _publish_slice_result_if_current(self, live_src, plate_num, req_sig, req_key, result_pkg, plate_id=None):
        return slice_service.publish_slice_result_if_current(
            self, live_src, plate_num, req_sig, req_key, result_pkg, plate_id=plate_id,
        )

    @staticmethod
    def _extract_mesh_model_filaments(mesh, parts):
        return slice_service.extract_mesh_model_filaments(mesh, parts)

    def _derive_canonical_mapping(self, pl, parts, printer_id, status=None, mesh=None):
        return slice_service.derive_canonical_mapping(self, pl, parts, printer_id, status=status, mesh=mesh)

    def start_background_slice(self, body):
        return slice_service.start_background_slice(self, body)

    def get_print_context(self, plate_id=None, printer_id=None, manual_picks=None, fresh=False):
        """Return complete bootstrap payload for the Unified Print Drawer (non-blocking unless fresh=True)."""
        req_pid = printer_id or self.orchestrator.selected_printer_id
        has_printers = bool(self.printer_mgr.list_printers_snapshot())
        if req_pid or has_printers:
            pr = self.printer_mgr.get(req_pid)
            pr_model = str((pr or {}).get("model") or "").strip().upper()
            max_z_mm = self._printer_max_z_mm(pr)
            status = self.printer_mgr.get_status(pr, include_plug=True) if fresh else self.printer_mgr.get_status_cached(pr)
        else:
            pr = None
            pr_model = ""
            max_z_mm = 250.0
            status = {
                "connected": False,
                "online": False,
                "state": "OFFLINE",
                "busy": False,
                "drying": False,
                "ams_online": False,
                "ams_status_main": 0,
                "plug_state": None,
                "temperatures": {},
                "trays": [],
                "status_pending": False,
                "status_refreshing": False,
            }
        with self.lock:
            pl = self._active_plate_record_locked(plate_id)
            f = pl["file"] if pl else None
            pn = pl["plate_num"] if pl else 1
            src_key = self.plate_source_map.get(f, f) if f else None
            sess = self.plate_sessions.get(src_key) if src_key else None
            mesh = (pl.get("_loaded_mesh") if pl else None) or self.print_loaded_mesh
            parts = (mesh or {}).get("parts") or []
            bed_type = sess.get_bed_type(plate_num=pn) if sess else ((mesh or {}).get("bed_type") or "Textured PEI Plate")
            target_pid = pr.get("id") if pr else req_pid
            cached_sum = self._get_slice_summary_for_printer_locked(
                f, pn, printer_model=pr_model, printer_id=target_pid
            ) if f else None
            pl_slice_pid = pl.get("_slice_printer_id") if pl else None
            sel_pid = getattr(self.orchestrator, "selected_printer_id", None)
            pl_slice_matches = (not pl_slice_pid or not target_pid or str(pl_slice_pid) == str(target_pid))
            hub_slice_matches = pl_slice_matches and (not target_pid or not sel_pid or str(target_pid) == str(sel_pid))
            parsed = (pl.get("_parsed_slice") if (pl and pl_slice_matches) else None) or (self.parsed_slice if hub_slice_matches else None)
            lint_rep = (pl.get("_lint_report") if (pl and pl_slice_matches) else None) or (self.lint_report if hub_slice_matches else None)
            cached_gcode = pl.get("_cached_gcode_path") if (pl and pl_slice_matches) else None
            cached_cli = pl.get("_cached_cli_res") if (pl and pl_slice_matches) else None
            can_undo = bool(sess and sess.undo_stack)
            can_redo = bool(sess and sess.redo_stack)
            picks = manual_picks if manual_picks is not None else self.get_manual_ams_picks_locked(
                pl["id"] if pl else "", pr["id"] if pr else req_pid,
            )

        bed_mm = tuple((pr or {}).get("bed_mm") or layout.DEFAULT_BED_MM)
        excl_mm = layout.resolve_exclude_mm((pr or {}).get("exclude_mm"))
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
                cached_sum["printer_id"] = pr.get("id") if pr else None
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
                    def _bg_summarize(p_obj=parsed, cli_obj=cached_cli, pts=parts, sp=cached_gcode or f, pnum=pn, fp=f, bm=bed_mm, em=excl_mm, lr=lint_rep, sk=sum_key, mz=max_z_mm, pm=pr_model, pid=(pr.get("id") if pr else None)):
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
            mats, max_bed_temp_c=((pr or {}).get("capabilities") or {}).get("max_bed_temp_c")
        )

        sq = self.orchestrator.get_slice_queue_state()
        pl_id = pl["id"] if pl else None
        pr_id_val = pr["id"] if pr else None
        pub_printers = self.printer_mgr.list_public()
        resolved_transport = None
        if pr is not None:
            rt_fn = getattr(self.printer_mgr, "resolve_print_transport", None)
            if callable(rt_fn):
                raw_t = rt_fn(pr)
                resolved_transport = "lan_ftps" if raw_t == "lan" else raw_t
        calib_payload = self.calib_store.get_payload(pr_id_val)
        return {
            "ok": True,
            "plate": {
                "id": pl_id,
                "plate_num": pn,
                "name": pl["name"] if pl else "Plate 1",
                "has_gcode": bool(pl.get("has_gcode")) if pl else False,
                "part_count": len([p for p in parts if not p.get("hidden") and not p.get("parked")]),
            },
            "printer": next((x for x in pub_printers if x["id"] == pr_id_val), None) if pr_id_val else None,
            "printers": pub_printers,
            "resolved_transport": resolved_transport,
            "status": status,
            "owned_wake": bool(pr_id_val and pr_id_val in self.orchestrator.owned_wake_printers),
            "boot": self.orchestrator.get_boot_progress(pr_id_val, status) if pr_id_val else {"active": False, "elapsed_s": 0.0, "timeout_s": self.orchestrator.boot_timeout_s, "timed_out": False},
            "timeouts": {
                "boot_s": self.orchestrator.boot_timeout_s,
                "slice_s": self.orchestrator.slice_timeout_s,
                "verify_ams_s": 20.0,
                "send_s": 60.0,
            },
            "bed_type": bed_type,
            "bed_types": [dict(v, key=k) for k, v in plate_ops.BED_TYPES.items()],
            "prime_tower": pt_info,
            "video": self.video_mgr.get_status(pr_id_val) if pr_id_val else {"mode": "off", "ffmpeg_available": bool(self.video_mgr.ffmpeg), "recording": False, "rendering": False, "frame_count": 0},
            "auto_power": self.auto_power.get_state(pr_id_val) if pr_id_val else {"enabled": False, "armed": False},
            "calib": calib_payload["calib"],
            "calib_schema": calib_payload["calib_schema"],
            "slice_summary": cached_sum,
            "summary_pending": bool(cached_sum is None and parsed is not None),
            "lint_status": (lint_rep or {}).get("status", "ready") if parsed is not None else None,
            "slice_job": sq["by_plate"].get(pl_id) if pl_id else None,
            "slice_queue": sq,
            "pre_slice": pre_est,
            "violations": viols,
            "mappings": mappings,
            "preheat_default": preheat_def,
            "job": self.orchestrator.reconcile_job_with_status(pr_id_val, status) if pr_id_val else None,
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
            source_map_snap = dict(self.plate_source_map)

        def _plate_source_path(pl):
            fp = pl.get("file") or ""
            return pl.get("source_file") or source_map_snap.get(fp) or ""

        def _plate_gcode_path(pl):
            g_cand = pl.get("_cached_gcode_path")
            if g_cand and os.path.isfile(g_cand):
                return g_cand
            f_path = pl.get("file")
            if f_path and os.path.isfile(f_path) and _detect_capabilities(f_path)[0]:
                return f_path
            s_path = _plate_source_path(pl)
            if s_path and s_path != f_path and os.path.isfile(s_path) and _detect_capabilities(s_path)[0]:
                return s_path
            return None

        # 0. Active print_pipeline job's exact sliced_file (sent from BamBuild)
        if isinstance(job, dict) and str(job.get("state") or "").lower() in ("running", "printing", "sending"):
            jf = job.get("sliced_file")
            if jf and os.path.isfile(jf) and _detect_capabilities(jf)[0]:
                jpn = int(job.get("plate_num") or 1)
                jpl = next((x for x in plates_snap if x.get("id") == job.get("plate_id")), None)
                jf_mesh = (jpl or {}).get("file")
                m_cand = jf_mesh if (jf_mesh and os.path.isfile(jf_mesh) and _detect_capabilities(jf_mesh)[1]) else (
                    jf if _detect_capabilities(jf)[1] else None
                )
                return {
                    "gcode_path": jf,
                    "mesh_path": m_cand,
                    "plate_num": jpn,
                    "name": subtask or (jpl or {}).get("name") or ("Plate %d" % jpn),
                    "source": "job",
                    "plate_id": (jpl or {}).get("id"),
                }

        # 1. Score workspace plates by longest non-generic name match + gcode presence
        best_pl = None
        best_score = 0
        if sub_norm:
            for pl in plates_snap:
                pnm = _norm(pl.get("name"))
                fstem = _norm(os.path.basename(pl.get("file") or ""))
                s_path = _plate_source_path(pl)
                sstem = _norm(os.path.basename(s_path)) if s_path else ""
                score = 0
                if pnm and len(pnm) >= 3 and (pnm in sub_norm or sub_norm in pnm):
                    score = max(score, len(pnm) * 10)
                if fstem and len(fstem) >= 3 and (fstem in sub_norm or sub_norm in fstem):
                    score = max(score, len(fstem) * 8)
                if sstem and len(sstem) >= 3 and (sstem in sub_norm or sub_norm in sstem):
                    score = max(score, len(sstem) * 8)
                if score > 0:
                    if pl.get("_cached_gcode_path") and os.path.isfile(pl["_cached_gcode_path"]):
                        score += 50
                    elif pl.get("has_gcode"):
                        score += 30
                    elif s_path and s_path.lower().endswith(".gcode.3mf") and os.path.isfile(s_path):
                        score += 25
                    if score > best_score:
                        best_score = score
                        best_pl = pl

        if best_pl is not None:
            pn = int(best_pl.get("plate_num") or 1)
            f_path = best_pl.get("file")
            g_cand = _plate_gcode_path(best_pl)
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
            cache_dir = os.path.join(platform_paths.bambuild_state_dir(), "active_print_cache")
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

    def _capture_history_slice3d(self, printer_id):
        """Return active print's packed s3d_v5_i16 payload + bed metadata for history archiving.

        Prefers a confirmed printer gateway archive over name-based workspace matching (so an
        externally started print with a colliding name is never mis-attributed) and rejects the
        dashboard's unmatched `active_plate` workspace fallback.
        """
        try:
            pr = self.printer_mgr.get(printer_id)
            pub = self.printer_mgr.public_printer(pr)
            status = self.printer_mgr.get_status(pr, include_plug=False)
            job = self.orchestrator.reconcile_job_with_status(pr["id"], status)
        except Exception:
            return None

        src = None
        # 1. If the printer reports an authoritative gateway archive ID and no active BamBuild job owns this print,
        #    resolve the printer's actual archive first rather than risking a workspace name collision.
        aid = (status or {}).get("current_archive_id")
        is_bambuild_job = bool(job and str(job.get("state") or "").lower() in ("running", "printing", "sending", "slicing"))
        if aid is not None and not is_bambuild_job:
            try:
                cache_dir = os.path.join(platform_paths.bambuild_state_dir(), "active_print_cache")
                arch_path = self.printer_mgr.fetch_archive_source(pr, aid, cache_dir)
                if arch_path and os.path.isfile(arch_path):
                    try:
                        threemf.validate_3mf_zip(arch_path, allow_gcode_only=True)
                    except (threemf.Unsafe3MFError, zipfile.BadZipFile, OSError) as exc:
                        sys.stderr.write("[server] rejected unsafe history archive %r: %s\n" % (aid, exc))
                        try:
                            os.remove(arch_path)
                        except OSError:
                            pass
                        arch_path = None
                if arch_path and os.path.isfile(arch_path):
                    hg, hm = _detect_capabilities(arch_path)
                    if hg:
                        arch_plate_num = 1
                        try:
                            sp_map = gui_slicer.sliced_plates(arch_path)
                            if sp_map and 1 not in sp_map:
                                arch_plate_num = sorted(sp_map)[0]
                        except Exception:
                            pass
                        src = {
                            "gcode_path": arch_path,
                            "mesh_path": arch_path if hm else None,
                            "plate_num": arch_plate_num,
                            "source": "archive",
                            "plate_id": None,
                        }
            except Exception:
                src = None
            if src is None:
                # Authoritative external archive unavailable right now: skip capture so recorder can retry instead of mis-matching workspace by name
                return None

        if src is None:
            try:
                src = self._resolve_active_print_source(pr, status, job)
            except Exception:
                return None
        if not src or src.get("source") == "active_plate":
            return None
        g_path = src.get("gcode_path")
        if not g_path or not os.path.isfile(g_path):
            return None
        pn = int(src.get("plate_num") or 1)
        m_path = src.get("mesh_path")

        blob = None
        try:
            with self.lock:
                act_pl_id = self.state.get("active_plate_id")
            if src.get("plate_id") and src.get("plate_id") == act_pl_id:
                blob = self.slice_3d_payload(plate_id=act_pl_id)
            if blob is None:
                sig = "%s|%s" % (self._file_sig(g_path or ""), self._file_sig(m_path or ""))
                ck = (sig, pn)
                with self._active_3d_lock:
                    entry = self._active_3d_cache.get(ck)
                if entry and entry.get("slice3d"):
                    blob = entry.get("slice3d")
                else:
                    parsed = gc_parser.parse(g_path, plate=pn)
                    if parsed and parsed.get("layer_nums"):
                        mesh_bbox = None
                        if m_path and os.path.isfile(m_path):
                            try:
                                loaded = assembly.load(m_path, plate_num=pn)
                                if loaded and loaded.get("bbox"):
                                    mesh_bbox = list(loaded["bbox"])
                            except Exception:
                                pass
                        blob = self._pack_slice_3d_for_parsed(parsed, mesh_bbox=mesh_bbox)
        except Exception:
            return None
        if not blob:
            return None
        bed_type = None
        try:
            bed_type, _bed_temp = _read_gcode_bed_type(g_path, pn)
        except Exception:
            bed_type = None
        return {
            "blob": blob,
            "pre_gzip": self.get_slice_3d_pre_gzip(blob),
            "bed_type": bed_type,
            "bed_mm": pub.get("bed_mm"),
            "plate_family": pub.get("plate_family"),
        }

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
        req_pid = printer_id or self.orchestrator.selected_printer_id
        if not req_pid and not self.printer_mgr.list_printers_snapshot():
            raise KeyError("no printer configured")
        pr = self.printer_mgr.get(req_pid)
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
            "calib": self.calib_store.get_payload(pid)["calib"],
            "calib_schema": self.calib_store.get_payload(pid)["calib_schema"],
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

    def start_print_job(self, body, remote=False):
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
                    raw_printer_id = body.get("printer_id") or self.orchestrator.selected_printer_id
                    if not raw_printer_id and not self.printer_mgr.list_printers_snapshot():
                        raise ValueError("No printer configured — sign in to Bambu Cloud or add a LAN printer first.")
                    pr = self.printer_mgr.get(raw_printer_id)
                    printer_id = pr["id"]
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
                    snap_args = (f, print_sig, self._file_sig(f))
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
                        "remote": bool(remote),
                    }
            if sess_to_flush is not None:
                sess_to_flush.flush_to_disk(wait=True)
                continue
            f_snap, sig_snap, fsig_snap = snap_args
            snap_path, tmp_snap = slice_service.stage_snapshot_source_for_slice(f_snap, sig_snap)
            with self.lock:
                sess_now = self._session_for_file_locked(f_snap)
                verified = (
                    not (sess_now is not None and sess_now.is_dirty())
                    and self._slice_source_sig_locked(f_snap) == sig_snap
                    and self._file_sig(f_snap) == fsig_snap
                )
            if verified:
                req["source_3mf"] = slice_service.promote_staged_snapshot(snap_path, tmp_snap)
                break
            slice_service.discard_staged_snapshot(tmp_snap)
            req = None
        if req is None:
            raise RuntimeError("plate source changed concurrently while preparing print job")
        req["resolved_filament_profiles"] = self._resolve_profile_paths_for_mapping(
            prof_args[0], prof_args[1], project_cfg=prof_args[2],
        )
        is_dry_run = bool(req.get("dry_run"))
        opts = dict(body.get("options") or {})
        vid_opts = opts.get("video")
        can_record_video = bool(self.video_mgr.ffmpeg or pr.get("video_mode_file"))
        persist_vm = None
        if isinstance(vid_opts, dict) and ("mode" in vid_opts or "hifps" in vid_opts):
            vm, _ = print_pipeline.compute_video_mode(vid_opts, can_record_video)
            eff_vm = vm
            if not is_dry_run:
                persist_vm = vm
        else:
            eff_vm = self.video_mgr.get_mode(printer_id)
        merged_vid = dict(vid_opts) if isinstance(vid_opts, dict) else {}
        merged_vid["mode"] = eff_vm
        merged_vid["hifps"] = eff_vm != "off"
        merged_vid["fail_only"] = eff_vm == "hifps_fail"
        opts["video"] = merged_vid
        raw_calib = opts.get("calib")
        opts["calib"] = self.calib_store.prepare_for_print(printer_id, raw_calib)
        req["options"] = opts
        res = self.orchestrator.start_print(req, can_record_video=can_record_video)
        if not is_dry_run:
            if persist_vm is not None:
                try:
                    self.video_mgr.set_mode(printer_id, persist_vm)
                except Exception:
                    pass
            if isinstance(raw_calib, dict) and raw_calib:
                try:
                    self.calib_store.configure(printer_id, raw_calib, strict=True)
                except Exception:
                    pass
        return res

    # Public service facade aliases (avoid cross-module hub._* private reaches)
    is_stable_plate_id = _is_stable_plate_id
    make_plate_id = _make_plate_id
    file_sig = _file_sig
    session_for_file_locked = _session_for_file_locked
    project_id_for_source = _project_id_for_source
    default_project_name = _default_project_name
    plate_source_file_locked = _plate_source_file_locked
    plate_project_id_locked = _plate_project_id_locked
    project_display_name_locked = _project_display_name_locked
    record_recent_project_locked = _record_recent_project_locked
    public_projects_locked = _public_projects_locked
    plate_layout_rev_locked = _plate_layout_rev_locked
    printer_max_z_mm = _printer_max_z_mm
    sync_remembered_printer_for_plate = _sync_remembered_printer_for_plate
    public_plates = _public_plates
    sync_project_assembly_from_xml_locked = _sync_project_assembly_from_xml_locked
    build_assembly_prev_snap_locked = _build_assembly_prev_snap_locked
    prime_tower_for_plate_locked = _prime_tower_for_plate_locked
    def get_print_mesh_data(self, plate_id=None):
        return self._get_print_mesh_data(plate_id=plate_id)
    active_plate_record_locked = _active_plate_record_locked
    on_plate_save_state_change = _on_plate_save_state_change
    ensure_plate_session_locked = _ensure_plate_session_locked


HUB = WorkspaceHub()


Handler = http_routes.make_handler(
    hub_getter=lambda: HUB,
    web_dir_getter=lambda: WEB_DIR,
)


class WorkspaceHTTPServer(ThreadingHTTPServer):
    request_queue_size = 128
    daemon_threads = True
    allow_reuse_address = True


def run_server(
    port=DEFAULT_PORT,
    initial_file=None,
    initial_mode=None,
    host="127.0.0.1",
    persist_path=DEFAULT_SESSION_PATH,
    exit_on_stdin_eof=False,
    use_server_lock=True,
):
    lock_fh = _acquire_server_lock() if use_server_lock else None
    priv_stdin_fd = None
    if exit_on_stdin_eof:
        priv_stdin_fd = _detach_stdin_for_eof_watch()
    try:
        srv = WorkspaceHTTPServer((host, port), Handler)
    except Exception:
        if priv_stdin_fd is not None:
            try:
                os.close(priv_stdin_fd)
            except OSError:
                pass
        _release_server_lock(lock_fh)
        raise

    HUB.bind_host = host
    HUB.bind_port = int(srv.server_address[1])
    HUB.managed_by = "tauri" if os.environ.get("BAM_MANAGED_BY") == "tauri" else "external"
    HUB.reset_exit_code()
    HUB.attach_http_server(srv)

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
                    HUB.bump_state_rev_locked()
                HUB.broadcast("loaded", HUB.snapshot_state())

        threading.Thread(target=_bg_restore, daemon=True).start()
    HUB.cloud_sync_enabled = os.environ.get("BAM_CLOUD_SYNC", "1") != "0"
    if HUB.cloud_sync_enabled:
        HUB.sync_cloud_printers_async(force=True)
    HUB.video_mgr.start()
    HUB.auto_power.start()

    server_lifecycle.start_stdin_eof_watcher(priv_stdin_fd, srv)
    # Graceful SIGTERM/SIGHUP/SIGINT shutdown so `launchctl kickstart -k` flushes pending XML saves cleanly.
    _sig_pipe = server_lifecycle.install_signal_shutdown_pipe(
        srv, signals=(signal.SIGTERM, getattr(signal, "SIGHUP", None))
    )

    print(json.dumps({"ok": True, "url": "http://%s:%d" % (host, HUB.bind_port), "pid": os.getpid()}), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        HUB.attach_http_server(None)
        server_lifecycle.cleanup_signal_shutdown_pipe(_sig_pipe)
        HUB.flush_all_sessions()
        HUB.auto_power.stop()
        HUB.video_mgr.stop()
        HUB.printer_mgr.close()
        srv.server_close()
        _release_server_lock(lock_fh)
    return HUB.exit_code


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default=None, help="bind host (default from desktop_settings.json or 127.0.0.1)")
    ap.add_argument("--port", type=int, default=None, help="bind port (default from BAM_WORKSPACE_PORT / desktop_settings.json / 8012)")
    ap.add_argument("--file", help="optional initial .3mf/.gcode.3mf/.stl/.glb file or directory to load")
    ap.add_argument("--mode", choices=["slice", "assembly"], help="initial view mode")
    ap.add_argument("--exit-on-stdin-eof", action="store_true", help="shut down cleanly when parent stdin pipe closes")
    a = ap.parse_args()

    cfg = platform_paths.load_desktop_settings()
    eff_host = a.host if a.host is not None else cfg["bind_host"]
    if a.port is not None:
        eff_port = a.port
    elif os.environ.get("BAM_WORKSPACE_PORT"):
        eff_port = int(os.environ["BAM_WORKSPACE_PORT"])
    else:
        eff_port = int(cfg.get("port") or platform_paths.DEFAULT_WORKSPACE_PORT)

    code = run_server(
        port=eff_port,
        initial_file=a.file,
        initial_mode=a.mode,
        host=eff_host,
        exit_on_stdin_eof=bool(a.exit_on_stdin_eof),
    )
    if code:
        sys.exit(code)


if __name__ == "__main__":
    main()
