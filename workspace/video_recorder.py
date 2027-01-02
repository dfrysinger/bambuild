"""Standalone built-in print & failure video recorder (zero Home Assistant dependency).

Captures timestamp-deduplicated JPEG frames from the printer's memory-cached snapshot
endpoint during active prints (never opening an extra direct camera connection to the
printer), stores them in a rolling per-print ring buffer, and renders MP4 clips in a
background ffmpeg worker thread on print finish or failure.

Modes per printer:
- "hifps"      : record every print and save MP4 on both clean finish and failure
- "hifps_fail" : record ring during every print, save MP4 only when a print fails
- "off"        : recording disabled
"""
import gzip
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

from bambu_core import platform_paths
from bambu_core.printer_specs import BUSY_STATES
from workspace.auto_power import _load_automation_store, delete_automation_subkey, update_automation_store

_DEFAULT_VIDEOS_DIR = os.path.join(platform_paths.bambuild_state_dir(), "videos")
DEFAULT_VIDEOS_DIR = _DEFAULT_VIDEOS_DIR
# Intentionally excludes SLICING (no printable frames yet) while deriving from canonical BUSY_STATES.
ACTIVE_STATES = BUSY_STATES - {"SLICING"}
VALID_MODES = frozenset({"hifps", "hifps_fail", "off"})
_FRAME_RE = re.compile(r"^f_(\d+)\.jpg$")


def _default_videos_dir():
    if DEFAULT_VIDEOS_DIR != _DEFAULT_VIDEOS_DIR:
        return os.path.expanduser(DEFAULT_VIDEOS_DIR)
    return os.path.join(platform_paths.bambuild_state_dir(), "videos")


def _find_ffmpeg():
    return platform_paths.find_ffmpeg()


def _safe_id(val):
    return "".join(ch if (ch.isalnum() or ch in ("-", "_")) else "_" for ch in str(val or "default"))[:64] or "default"


def _to_float(val, ndigits=None):
    """Coerce int, float, or numeric string to a finite float (or None on empty/bool/invalid)."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, str):
        val = val.strip()
        if not val:
            return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return round(f, ndigits) if ndigits is not None else f


def _to_int(val):
    """Coerce int, finite float, or numeric string to int (or None on empty/bool/invalid)."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    f = _to_float(val)
    if f is None:
        return None
    return int(round(f))


class VideoRecorderManager:
    """Per-printer rolling ring capture + ffmpeg MP4 renderer + clip library."""

    def __init__(self, printer_mgr, videos_dir=None, config_path=None, poll_s=5.0, slice3d_provider=None):
        self.printer_mgr = printer_mgr
        self.videos_dir = os.path.expanduser(videos_dir or os.environ.get("BAM_VIDEOS_DIR") or _default_videos_dir())
        self.config_path = config_path
        self.poll_s = float(poll_s)
        self.slice3d_provider = slice3d_provider
        self.ffmpeg = _find_ffmpeg()
        self._lock = threading.Lock()
        self._render_lock = threading.Lock()
        self._poster_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._modes = {}
        self._auto_off_no_ffmpeg = set()
        self._state = {}
        self._pending_stage_jobs = []
        self._last_tele_err_at = {}
        self._load_modes()
        self._recover_from_disk()

    def _default_mode_for_printer(self, pr=None):
        """SSOT default video mode: record all prints ('hifps') whenever ffmpeg is available."""
        if pr and pr.get("builtin_video_mode"):
            cand = str(pr["builtin_video_mode"]).strip().lower()
            if cand in VALID_MODES:
                return cand
        return "hifps" if self.ffmpeg else "off"

    def _load_modes(self):
        store = _load_automation_store(self.config_path)
        vm_map = store.get("video_mode") if isinstance(store.get("video_mode"), dict) else {}
        for pid, raw_mode in vm_map.items():
            if not pid or raw_mode is None:
                continue
            cand = str(raw_mode).strip().lower()
            if cand in VALID_MODES:
                self._modes[str(pid)] = cand
        for pr in self.printer_mgr.printers:
            pid = pr["id"]
            if pid not in self._modes:
                default_mode = self._default_mode_for_printer(pr)
                self._modes[pid] = default_mode
                if default_mode == "off" and not self.ffmpeg and not pr.get("builtin_video_mode"):
                    self._auto_off_no_ffmpeg.add(pid)
            self._state.setdefault(pid, self._new_printer_state())

    def on_ffmpeg_installed(self, ff_path):
        """Activate freshly installed ffmpeg and restore printers stuck in 'off' solely due to missing ffmpeg."""
        if not ff_path:
            return []
        switched = []
        with self._lock:
            self.ffmpeg = ff_path
            for pid in list(self._auto_off_no_ffmpeg):
                if self._modes.get(pid) == "off":
                    self._modes[pid] = "hifps"
                    switched.append(pid)
                self._auto_off_no_ffmpeg.discard(pid)
            for pr in list(getattr(self.printer_mgr, "printers", ()) or ()):
                pid = pr["id"]
                if pid not in self._modes:
                    mode = self._default_mode_for_printer(pr)
                    self._modes[pid] = mode
                    if mode != "off":
                        switched.append(pid)
        return switched

    @staticmethod
    def _new_printer_state():
        return {
            "recording": False,
            "rendering": False,
            "frame_count": 0,
            "sample_count": 0,
            "last_stamp": None,
            "last_state": None,
            "print_name": "",
            "started_at": None,
            "last_layer": 0,
            "total_layers": 0,
            "last_failure_clip_id": None,
            "last_failure_at": None,
            "last_error": None,
            "slice3d_captured": False,
            "slice3d_in_flight": False,
            "slice3d_attempts": 0,
            "bed_type": None,
            "bed_mm": None,
            "plate_family": None,
        }

    def _save_modes_locked(self, printer_id=None):
        if printer_id is not None:
            pid = str(printer_id)
            if pid not in self._auto_off_no_ffmpeg and pid in self._modes:
                update_automation_store("video_mode", self._modes[pid], path=self.config_path, subkey=pid)
            return
        for pid, mode in self._modes.items():
            if pid not in self._auto_off_no_ffmpeg:
                update_automation_store("video_mode", mode, path=self.config_path, subkey=str(pid))

    def remove_printer_state(self, printer_id):
        """Drop in-memory mode/recording state and persisted video_mode entry for a deleted printer."""
        pid = str(printer_id or "").strip()
        if not pid:
            return
        with self._lock:
            self._modes.pop(pid, None)
            self._auto_off_no_ffmpeg.discard(pid)
            self._state.pop(pid, None)
            self._last_tele_err_at.pop(pid, None)
        delete_automation_subkey("video_mode", pid, path=self.config_path)

    def _printer_dir(self, printer_id):
        return os.path.join(self.videos_dir, _safe_id(printer_id))

    def _ring_dir(self, printer_id):
        return os.path.join(self._printer_dir(printer_id), ".ring")

    def get_mode(self, printer_id):
        with self._lock:
            if printer_id in self._modes:
                return self._modes[printer_id]
        pr = None
        if hasattr(self.printer_mgr, "get"):
            try:
                pr = self.printer_mgr.get(printer_id)
            except Exception:
                pr = None
        return self._default_mode_for_printer(pr)

    def set_mode(self, printer_id, mode):
        m = mode.strip().lower() if isinstance(mode, str) else ""
        if m not in VALID_MODES:
            raise ValueError("invalid video mode %r (expected hifps, hifps_fail, or off)" % mode)
        with self._lock:
            self._modes[printer_id] = m
            self._auto_off_no_ffmpeg.discard(printer_id)
            self._save_modes_locked(printer_id)
            st = self._state.setdefault(printer_id, self._new_printer_state())
            if m == "off":
                st["recording"] = False
        # Also mirror to optional host video_mode_file if configured
        try:
            pr = self.printer_mgr.get(printer_id)
            if pr.get("video_mode_file"):
                self.printer_mgr.write_video_mode(pr, m, "dashboard")
        except Exception:
            pass
        return self.get_status(printer_id)

    def get_status(self, printer_id):
        mode = self.get_mode(printer_id)
        with self._lock:
            st = dict(self._state.get(printer_id) or self._new_printer_state())
        return {
            "mode": mode,
            "ffmpeg_available": bool(self.ffmpeg),
            "recording": bool(st["recording"]),
            "rendering": bool(st["rendering"]),
            "frame_count": int(st["frame_count"]),
            "print_name": st["print_name"],
            "last_error": st["last_error"],
        }

    def is_failure_clip_ready(self, printer_id):
        """Used by AutoPowerManager before powering off after a failure."""
        mode = self.get_mode(printer_id)
        if mode == "off" or not self.ffmpeg:
            return True
        with self._lock:
            st = self._state.get(printer_id) or {}
            if st.get("rendering"):
                return False
            return bool(st.get("last_failure_clip_id"))

    @staticmethod
    def _fnum(val, ndigits=1):
        return _to_float(val, ndigits=ndigits)

    def _log_telemetry_error(self, printer_id, exc, min_interval_s=30.0):
        now = time.monotonic()
        last = self._last_tele_err_at.get(printer_id)
        if last is None or (now - last) >= min_interval_s:
            self._last_tele_err_at[printer_id] = now
            sys.stderr.write("[video_recorder] telemetry sample error (%s): %s\n" % (printer_id, exc))

    @classmethod
    def _sample_telemetry(cls, status, frame_idx, started_at, prev_sample=None):
        st = status if isinstance(status, dict) else {}
        temps = st.get("temperatures") if isinstance(st.get("temperatures"), dict) else {}
        fans = st.get("fans") if isinstance(st.get("fans"), dict) else {}
        ams_units = st.get("ams_units") if isinstance(st.get("ams_units"), list) else []
        if not ams_units and isinstance(st.get("ams"), list):
            ams_units = st.get("ams")
        ams0 = ams_units[0] if (ams_units and isinstance(ams_units[0], dict)) else {}
        now_ts = time.time()
        started_f = _to_float(started_at)
        t_rel = max(0.0, now_ts - (started_f if started_f is not None else now_ts))
        ams_compact = []
        for u in ams_units:
            if not isinstance(u, dict):
                continue
            uid = _to_int(u.get("id"))
            ut = _to_float(u.get("temp"), 1)
            uh = _to_float(u.get("humidity_pct"), 1)
            ud = _to_int(u.get("dry_time")) or 0
            if uid is not None and (ut is not None or uh is not None or ud > 0):
                rec = {"id": uid}
                if ut is not None:
                    rec["t"] = ut
                if uh is not None:
                    rec["h"] = uh
                if ud > 0:
                    rec["d"] = ud
                ams_compact.append(rec)

        events = []
        cur_slot = st.get("active_slot")
        prev_slot = prev_sample.get("sl") if isinstance(prev_sample, dict) else None
        if cur_slot and prev_slot and str(cur_slot) != str(prev_slot):
            events.append({"kind": "swap", "label": f"Swap {prev_slot}→{cur_slot}"})
        hms = st.get("hms_errors") or []
        prev_hms_n = int(prev_sample.get("_hms_n") or 0) if isinstance(prev_sample, dict) else 0
        if hms and len(hms) != prev_hms_n:
            first = hms[0] if isinstance(hms[0], dict) else {}
            events.append({"kind": "hms", "label": str(first.get("msg") or first.get("code") or "HMS Alert")[:48]})
        perr = _to_int(st.get("print_error")) or 0
        prev_perr = int(prev_sample.get("_perr") or 0) if isinstance(prev_sample, dict) else 0
        if perr and perr != prev_perr:
            events.append({"kind": "error", "label": f"Error {perr}"})

        raw = {
            "f": _to_int(frame_idx),
            "t": _to_float(t_rel, 1),
            "l": _to_int(st.get("layer_num")),
            "p": _to_float(st.get("progress"), 1),
            "n": _to_float(temps.get("nozzle"), 1),
            "nt": _to_float(temps.get("nozzle_target"), 1),
            "n2": _to_float(temps.get("nozzle_right"), 1),
            "nt2": _to_float(temps.get("nozzle_right_target"), 1),
            "b": _to_float(temps.get("bed"), 1),
            "bt": _to_float(temps.get("bed_target"), 1),
            "c": _to_float(temps.get("chamber"), 1),
            "ct": _to_float(temps.get("chamber_target"), 1),
            "at": _to_float(ams0.get("temp"), 1),
            "ah": _to_float(ams0.get("humidity_pct"), 1),
            "ams": ams_compact if (len(ams_compact) > 1 or any(u.get("d", 0) > 0 for u in ams_compact)) else None,
            "fp": _to_float(fans.get("part"), 1),
            "fa": _to_float(fans.get("aux"), 1),
            "fc": _to_float(fans.get("chamber"), 1),
            "sp": _to_float(st.get("speed_pct"), 1),
            "sl": cur_slot,
            "an": _to_int(st.get("active_nozzle")),
            "st": st.get("stage_label"),
            "ev": events if events else None,
        }
        return {k: v for k, v in raw.items() if v is not None}

    def _printer_name(self, printer_id):
        try:
            pr = self.printer_mgr.get(printer_id)
            return pr.get("name") or printer_id
        except Exception:
            return printer_id

    def _load_meta_entry(self, printer_id, fn, require_video=False):
        pdir = self._printer_dir(printer_id)
        jpath = os.path.join(pdir, fn)
        try:
            with open(jpath, encoding="utf-8") as fh:
                meta = json.load(fh)
        except (OSError, ValueError):
            return None
        if not isinstance(meta, dict) or fn.endswith(".telemetry.json"):
            return None
        cid = meta.get("clip_id") or fn[:-5]
        safe_pr = _safe_id(printer_id)
        mp4 = os.path.join(pdir, cid + ".mp4")
        has_video = os.path.isfile(mp4) and os.path.getsize(mp4) > 0
        if require_video and not has_video:
            return None
        tpath = os.path.join(pdir, cid + ".telemetry.json")
        has_telemetry = bool(meta.get("has_telemetry")) or os.path.isfile(tpath)
        poster = os.path.join(pdir, cid + ".jpg")
        has_poster = os.path.isfile(poster) or (has_video and bool(self.ffmpeg))
        s3d_path = os.path.join(pdir, cid + ".slice3d.gz")
        has_slice3d = os.path.isfile(s3d_path) and os.path.getsize(s3d_path) > 0
        entry = dict(meta)
        entry["clip_id"] = cid
        entry["printer_id"] = entry.get("printer_id") or printer_id
        entry["printer_name"] = entry.get("printer_name") or self._printer_name(printer_id)
        entry["has_video"] = has_video
        entry["size_bytes"] = os.path.getsize(mp4) if has_video else 0
        entry["url"] = ("/api/videos/%s/%s.mp4" % (safe_pr, cid)) if has_video else None
        entry["poster_url"] = ("/api/videos/%s/%s.jpg" % (safe_pr, cid)) if has_poster else None
        entry["has_telemetry"] = has_telemetry
        entry["has_slice3d"] = has_slice3d
        entry["slice3d_url"] = ("/api/history/%s/%s/slice3d" % (safe_pr, cid)) if has_slice3d else None
        entry["fps"] = int(entry.get("fps") or 12)
        return entry

    def list_clips(self, printer_id, limit=15):
        pdir = self._printer_dir(printer_id)
        if not os.path.isdir(pdir):
            return []
        clips = []
        for fn in os.listdir(pdir):
            if not fn.endswith(".json") or fn.endswith(".telemetry.json"):
                continue
            entry = self._load_meta_entry(printer_id, fn, require_video=True)
            if entry:
                clips.append(entry)
        clips.sort(key=lambda c: float(c.get("created_at") or 0), reverse=True)
        return clips[:limit]

    def list_history(self, printer_id=None, kind=None, limit=50):
        pids = [printer_id] if printer_id else [pr["id"] for pr in self.printer_mgr.printers]
        items = []
        for pid in pids:
            pdir = self._printer_dir(pid)
            if not os.path.isdir(pdir):
                continue
            for fn in os.listdir(pdir):
                if not fn.endswith(".json") or fn.endswith(".telemetry.json"):
                    continue
                entry = self._load_meta_entry(pid, fn, require_video=False)
                if not entry:
                    continue
                if kind and entry.get("kind") != kind:
                    continue
                items.append(entry)
        items.sort(key=lambda c: float(c.get("created_at") or 0), reverse=True)
        return items if limit is None else items[:limit]

    def get_history_detail(self, printer_id, clip_id):
        safe_pr = _safe_id(printer_id)
        safe_clip = _safe_id(clip_id)
        base = os.path.abspath(self.videos_dir)
        pdir = os.path.abspath(os.path.join(base, safe_pr))
        if not pdir.startswith(base + os.sep) or not os.path.isdir(pdir):
            return None
        entry = self._load_meta_entry(printer_id, safe_clip + ".json", require_video=False)
        if not entry:
            return None
        tpath = os.path.abspath(os.path.join(pdir, safe_clip + ".telemetry.json"))
        samples = []
        if tpath.startswith(base + os.sep) and os.path.isfile(tpath):
            try:
                with open(tpath, encoding="utf-8") as fh:
                    tdata = json.load(fh)
                if isinstance(tdata, dict) and isinstance(tdata.get("samples"), list):
                    samples = tdata["samples"]
                elif isinstance(tdata, list):
                    samples = tdata
            except (OSError, ValueError):
                samples = []
        entry["telemetry"] = {
            "fps": int(entry.get("fps") or 12),
            "samples": samples,
        }
        return entry

    def resolve_clip_path(self, printer_id, clip_id):
        safe_pr = _safe_id(printer_id)
        safe_clip = _safe_id(clip_id)
        base = os.path.abspath(self.videos_dir)
        path = os.path.abspath(os.path.join(base, safe_pr, safe_clip + ".mp4"))
        if not path.startswith(base + os.sep) or not os.path.isfile(path):
            return None
        return path

    def resolve_slice3d_path(self, printer_id, clip_id):
        safe_pr = _safe_id(printer_id)
        safe_clip = _safe_id(clip_id)
        base = os.path.abspath(self.videos_dir)
        path = os.path.abspath(os.path.join(base, safe_pr, safe_clip + ".slice3d.gz"))
        if not path.startswith(base + os.sep) or not os.path.isfile(path):
            return None
        return path

    def resolve_poster_path(self, printer_id, clip_id):
        safe_pr = _safe_id(printer_id)
        safe_clip = _safe_id(clip_id)
        base = os.path.abspath(self.videos_dir)
        pdir = os.path.abspath(os.path.join(base, safe_pr))
        if not pdir.startswith(base + os.sep):
            return None
        jpg = os.path.abspath(os.path.join(pdir, safe_clip + ".jpg"))
        if jpg.startswith(base + os.sep) and os.path.isfile(jpg) and os.path.getsize(jpg) > 0:
            return jpg
        mp4 = os.path.abspath(os.path.join(pdir, safe_clip + ".mp4"))
        if not (mp4.startswith(base + os.sep) and os.path.isfile(mp4) and self.ffmpeg):
            return None
        # Lazily extract a single poster frame near the end of an existing MP4 clip
        tmp_jpg = "%s.tmp.%d.%d.jpg" % (jpg, os.getpid(), threading.get_ident())
        try:
            with self._poster_lock:
                if os.path.isfile(jpg) and os.path.getsize(jpg) > 0:
                    return jpg
                proc = subprocess.run(
                    [self.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                     "-sseof", "-2", "-i", mp4, "-frames:v", "1", "-q:v", "4", tmp_jpg],
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15,
                    **platform_paths.popen_hidden_kwargs(),
                )
                if proc.returncode != 0 or not os.path.isfile(tmp_jpg):
                    proc = subprocess.run(
                        [self.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                         "-i", mp4, "-frames:v", "1", "-q:v", "4", tmp_jpg],
                        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15,
                        **platform_paths.popen_hidden_kwargs(),
                    )
                if os.path.isfile(tmp_jpg) and os.path.getsize(tmp_jpg) > 0:
                    platform_paths.atomic_replace(tmp_jpg, jpg)
                    return jpg
        except Exception:
            try:
                if os.path.exists(tmp_jpg):
                    os.remove(tmp_jpg)
            except OSError:
                pass
        return None

    def _ring_meta_path(self, printer_id):
        return os.path.join(self._ring_dir(printer_id), "ring_meta.json")

    def _ring_slice3d_path(self, printer_id):
        return os.path.join(self._ring_dir(printer_id), "slice3d.gz")

    def _save_ring_meta(self, printer_id, st):
        rdir = self._ring_dir(printer_id)
        os.makedirs(rdir, exist_ok=True)
        meta = {
            "print_name": st.get("print_name") or "",
            "started_at": st.get("started_at"),
            "last_layer": int(st.get("last_layer") or 0),
            "total_layers": int(st.get("total_layers") or 0),
            "last_stamp": st.get("last_stamp"),
            "bed_type": st.get("bed_type"),
            "bed_mm": st.get("bed_mm"),
            "plate_family": st.get("plate_family"),
        }
        dst = self._ring_meta_path(printer_id)
        tmp = "%s.tmp.%d.%d" % (dst, os.getpid(), threading.get_ident())
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(meta, fh, separators=(",", ":"))
            platform_paths.atomic_replace(tmp, dst)
        except OSError:
            pass

    @staticmethod
    def _scan_and_compact_frames(folder):
        """Return contiguous frame count in `folder`, pruning any 0-byte/partial frames and closing index gaps."""
        if not os.path.isdir(folder):
            return 0, None
        found = []
        for fn in os.listdir(folder):
            if fn.endswith(".tmp"):
                try:
                    os.remove(os.path.join(folder, fn))
                except OSError:
                    pass
                continue
            m = _FRAME_RE.match(fn)
            if not m:
                continue
            fpath = os.path.join(folder, fn)
            try:
                sr = os.stat(fpath)
                if sr.st_size <= 0:
                    os.remove(fpath)
                    continue
                found.append((int(m.group(1)), fn, sr.st_mtime))
            except OSError:
                continue
        if not found:
            return 0, None
        found.sort(key=lambda x: x[0])
        earliest_mtime = min(x[2] for x in found)
        # Ensure strictly contiguous 0..N-1 numbering so ffmpeg `-i f_%06d.jpg` never stops at a gap
        for new_idx, (old_idx, fn, _mt) in enumerate(found):
            if old_idx != new_idx:
                src = os.path.join(folder, fn)
                dst = os.path.join(folder, "f_%06d.jpg" % new_idx)
                try:
                    platform_paths.atomic_replace(src, dst)
                except OSError:
                    pass
        return len(found), earliest_mtime

    def _recover_from_disk(self):
        """Auto-recover in-progress `.ring/` recordings and orphaned `.stage_*` renders after a host restart."""
        for pr in self.printer_mgr.printers:
            pid = pr["id"]
            # 1. Recover in-progress .ring/ frames + telemetry (missing wall-clock frames during restart are OK!)
            rdir = self._ring_dir(pid)
            if os.path.isdir(rdir):
                fcnt, first_mt = self._scan_and_compact_frames(rdir)
                samples = self._read_staged_telemetry(rdir)
                if fcnt > 0 or samples:
                    rmeta = {}
                    mpath = self._ring_meta_path(pid)
                    if os.path.isfile(mpath):
                        try:
                            with open(mpath, encoding="utf-8") as fh:
                                d = json.load(fh)
                            if isinstance(d, dict):
                                rmeta = d
                        except (OSError, ValueError):
                            rmeta = {}
                    last_s = samples[-1] if samples else {}
                    started_at = rmeta.get("started_at") or first_mt or time.time()
                    st = self._state.setdefault(pid, self._new_printer_state())
                    st["recording"] = True
                    st["last_state"] = "RUNNING"  # Enables finish/failure detection if print ended during downtime
                    st["frame_count"] = fcnt
                    st["sample_count"] = len(samples)
                    st["print_name"] = str(rmeta.get("print_name") or "")
                    st["started_at"] = float(started_at)
                    st["last_layer"] = int(rmeta.get("last_layer") or last_s.get("l") or 0)
                    st["total_layers"] = int(rmeta.get("total_layers") or 0)
                    st["last_stamp"] = rmeta.get("last_stamp")
                    st["bed_type"] = rmeta.get("bed_type")
                    st["bed_mm"] = rmeta.get("bed_mm")
                    st["plate_family"] = rmeta.get("plate_family")
                    s3d_ring = self._ring_slice3d_path(pid)
                    st["slice3d_captured"] = os.path.isfile(s3d_ring) and os.path.getsize(s3d_ring) > 0

            # 2. Queue orphaned .stage_<clip_id>/ renders interrupted mid-ffmpeg
            pdir = self._printer_dir(pid)
            if os.path.isdir(pdir):
                for fn in sorted(os.listdir(pdir)):
                    if not fn.startswith(".stage_"):
                        continue
                    sdir = os.path.join(pdir, fn)
                    if not os.path.isdir(sdir):
                        continue
                    job_path = os.path.join(sdir, "render_job.json")
                    job = None
                    if os.path.isfile(job_path):
                        try:
                            with open(job_path, encoding="utf-8") as fh:
                                job = json.load(fh)
                        except (OSError, ValueError):
                            job = None
                    fcnt, first_mt = self._scan_and_compact_frames(sdir)
                    samples = self._read_staged_telemetry(sdir)
                    if job is None:
                        if fcnt < 2 and len(samples) < 2:
                            shutil.rmtree(sdir, ignore_errors=True)
                            continue
                        cid = fn[len(".stage_"):]
                        job = {
                            "printer_id": pid,
                            "printer_name": pr.get("name") or pid,
                            "clip_id": cid,
                            "kind": "failure" if cid.startswith("failure_") else "print",
                            "want_video": bool(fcnt >= 2 and self.ffmpeg),
                            "stage_dir": sdir,
                            "name": "Recovered Print",
                            "frame_count": fcnt,
                            "sample_count": len(samples),
                            "layer_num": int((samples[-1].get("l") if samples else 0) or 0),
                            "total_layers": 0,
                            "started_at": first_mt or time.time(),
                        }
                    else:
                        job["stage_dir"] = sdir
                        job["frame_count"] = fcnt
                        job["sample_count"] = len(samples)
                        job["want_video"] = bool(job.get("want_video") and fcnt >= 2 and self.ffmpeg)
                    self._pending_stage_jobs.append(job)

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        with self._lock:
            pending = list(self._pending_stage_jobs)
            self._pending_stage_jobs.clear()
        for job in pending:
            pid = job["printer_id"]
            with self._lock:
                st = self._state.setdefault(pid, self._new_printer_state())
                if job.get("want_video"):
                    st["rendering"] = True
            threading.Thread(target=self._render_worker, args=(job,), daemon=True).start()
        self._thread = threading.Thread(target=self._loop, name="bam-video-recorder", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _loop(self):
        while not self._stop.wait(self.poll_s):
            for pr in list(self.printer_mgr.printers):
                try:
                    self.tick_printer(pr)
                except Exception:
                    pass

    def _clear_ring(self, printer_id):
        rdir = self._ring_dir(printer_id)
        if os.path.isdir(rdir):
            shutil.rmtree(rdir, ignore_errors=True)
        os.makedirs(rdir, exist_ok=True)

    def _append_telemetry_line(self, printer_id, sample):
        rdir = self._ring_dir(printer_id)
        os.makedirs(rdir, exist_ok=True)
        tlog = os.path.join(rdir, "telemetry.jsonl")
        with open(tlog, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(sample, separators=(",", ":")) + "\n")

    def _capture_frame(self, pr, printer_id, st, status, snap=None):
        if snap is None:
            jpg, stamp = self.printer_mgr.fetch_camera_snapshot(pr)
        else:
            jpg, stamp = snap
        if not jpg:
            return False
        if stamp and stamp == st.get("last_stamp"):
            return False
        rdir = self._ring_dir(printer_id)
        os.makedirs(rdir, exist_ok=True)
        idx = int(st.get("frame_count") or 0)
        fname = os.path.join(rdir, "f_%06d.jpg" % idx)
        tmp_f = "%s.tmp.%d.%d" % (fname, os.getpid(), threading.get_ident())
        with open(tmp_f, "wb") as fh:
            fh.write(jpg)
        platform_paths.atomic_replace(tmp_f, fname)
        st["frame_count"] = idx + 1
        st["last_stamp"] = stamp or ("%.3f" % time.time())
        try:
            sample = self._sample_telemetry(status, idx, st.get("started_at"), prev_sample=st.get("_last_sample"))
            self._append_telemetry_line(printer_id, sample)
            st["_last_sample"] = dict(sample, _hms_n=len(status.get("hms_errors") or []),
                                      _perr=int(status.get("print_error") or 0))
            st["sample_count"] = int(st.get("sample_count") or 0) + 1
        except Exception as e:
            self._log_telemetry_error(printer_id, e)
        if idx == 0 or (idx % 10 == 0):
            self._save_ring_meta(printer_id, st)
        return True

    def tick_printer(self, pr):
        pid = pr["id"]
        mode = self.get_mode(pid)
        status = self.printer_mgr.get_status(pr, include_plug=False)
        if not status.get("connected"):
            return
        cur_state = str(status.get("state") or "").upper()
        task_name = str(status.get("subtask_name") or "").strip()

        # Perform camera snapshot HTTP I/O outside self._lock so status/API readers never stall.
        snap = None
        snap_err = None
        if cur_state in ACTIVE_STATES and mode != "off":
            try:
                snap = self.printer_mgr.fetch_camera_snapshot(pr)
            except Exception as e:
                snap_err = e

        render_job = None
        need_slice3d_started_at = None
        with self._lock:
            st = self._state.setdefault(pid, self._new_printer_state())
            prev_state = st.get("last_state")
            st["last_state"] = cur_state

            if cur_state in ACTIVE_STATES:
                if not st["recording"] or (task_name and st["print_name"] and task_name != st["print_name"]):
                    self._clear_ring(pid)
                    st["recording"] = True
                    st["frame_count"] = 0
                    st["sample_count"] = 0
                    st["last_stamp"] = None
                    st["print_name"] = task_name or "Print"
                    st["started_at"] = time.time()
                    st["last_failure_clip_id"] = None
                    st["slice3d_captured"] = False
                    st["slice3d_in_flight"] = False
                    st["slice3d_attempts"] = 0
                    st["bed_type"] = None
                    st["bed_mm"] = None
                    st["plate_family"] = None
                    self._save_ring_meta(pid, st)
                if (
                    self.slice3d_provider
                    and not st.get("slice3d_captured")
                    and not st.get("slice3d_in_flight")
                    and int(st.get("slice3d_attempts") or 0) < 3
                ):
                    st["slice3d_in_flight"] = True
                    st["slice3d_attempts"] = int(st.get("slice3d_attempts") or 0) + 1
                    need_slice3d_started_at = st["started_at"]
                prev_layer = int(st.get("last_layer") or 0)
                cur_layer = _to_int(status.get("layer_num"))
                if cur_layer is not None:
                    st["last_layer"] = cur_layer
                cur_total_layers = _to_int(status.get("total_layers"))
                if cur_total_layers is not None:
                    st["total_layers"] = cur_total_layers
                if task_name and task_name != st.get("print_name"):
                    st["print_name"] = task_name
                    self._save_ring_meta(pid, st)
                elif st["last_layer"] != prev_layer:
                    self._save_ring_meta(pid, st)
                captured = False
                if mode != "off":
                    if snap_err is not None:
                        st["last_error"] = str(snap_err)
                    elif snap is not None:
                        try:
                            captured = self._capture_frame(pr, pid, st, status, snap=snap)
                        except Exception as e:
                            st["last_error"] = str(e)
                if not captured:
                    # Still record telemetry sample even when video mode is off or frame stamp didn't advance
                    try:
                        f_ref = max(0, int(st.get("frame_count") or 0) - 1) if mode != "off" else None
                        sample = self._sample_telemetry(status, f_ref, st.get("started_at"),
                                                        prev_sample=st.get("_last_sample"))
                        self._append_telemetry_line(pid, sample)
                        st["_last_sample"] = dict(sample, _hms_n=len(status.get("hms_errors") or []),
                                                  _perr=int(status.get("print_error") or 0))
                        st["sample_count"] = int(st.get("sample_count") or 0) + 1
                    except Exception as e:
                        self._log_telemetry_error(pid, e)
            elif st["recording"] and prev_state in ACTIVE_STATES:
                st["recording"] = False
                want_video = (
                    (cur_state == "FAILED" and mode in ("hifps", "hifps_fail"))
                    or (cur_state == "FINISH" and mode == "hifps")
                ) and st["frame_count"] >= 2 and bool(self.ffmpeg)
                want_history = want_video or (cur_state in ("FINISH", "FAILED") and int(st.get("sample_count") or 0) >= 2)
                if want_history:
                    kind = "failure" if cur_state == "FAILED" else "print"
                    clip_id = "%s_%s" % (kind, time.strftime("%Y%m%d_%H%M%S"))
                    stage_dir = os.path.join(self._printer_dir(pid), ".stage_" + clip_id)
                    rdir = self._ring_dir(pid)
                    if os.path.isdir(rdir):
                        shutil.move(rdir, stage_dir)
                    st["rendering"] = bool(want_video)
                    render_job = {
                        "printer_id": pid,
                        "printer_name": pr.get("name") or pid,
                        "clip_id": clip_id,
                        "kind": kind,
                        "want_video": want_video,
                        "stage_dir": stage_dir,
                        "name": st["print_name"] or "Print",
                        "frame_count": int(st["frame_count"]),
                        "sample_count": int(st.get("sample_count") or 0),
                        "layer_num": int(st["last_layer"] or 0),
                        "total_layers": int(st["total_layers"] or 0),
                        "started_at": st["started_at"],
                        "bed_type": st.get("bed_type"),
                        "bed_mm": st.get("bed_mm"),
                        "plate_family": st.get("plate_family"),
                    }
                    try:
                        os.makedirs(stage_dir, exist_ok=True)
                        with open(os.path.join(stage_dir, "render_job.json"), "w", encoding="utf-8") as fh:
                            json.dump(render_job, fh, separators=(",", ":"))
                    except OSError:
                        pass
                else:
                    self._clear_ring(pid)
                st["frame_count"] = 0
                st["sample_count"] = 0
                st["slice3d_captured"] = False
                st["slice3d_in_flight"] = False
                st["slice3d_attempts"] = 0

        if need_slice3d_started_at is not None and self.slice3d_provider:
            threading.Thread(
                target=self._try_capture_ring_slice3d,
                args=(pid, need_slice3d_started_at),
                name=f"bam-slice3d-{_safe_id(pid)}",
                daemon=True,
            ).start()

        if render_job:
            threading.Thread(target=self._render_worker, args=(render_job,), daemon=True).start()

    def wait_slice3d_idle(self, printer_id=None, timeout_s=5.0):
        """Wait until any background slice3d archive capture finishes (used by tests)."""
        deadline = time.monotonic() + float(timeout_s)
        while time.monotonic() < deadline:
            with self._lock:
                if printer_id is not None:
                    busy = bool((self._state.get(printer_id) or {}).get("slice3d_in_flight"))
                else:
                    busy = any(bool(s.get("slice3d_in_flight")) for s in self._state.values())
            if not busy:
                return True
            time.sleep(0.01)
        return False

    def _try_capture_ring_slice3d(self, printer_id, expected_started_at):
        """Fetch & compress active print's slice3d off the polling thread and stage in .ring/slice3d.gz."""
        try:
            try:
                res = self.slice3d_provider(printer_id)
            except Exception:
                return False
            if not res:
                return False
            if isinstance(res, (bytes, bytearray)):
                blob = bytes(res)
                pre_gz = None
                bed_type = None
                bed_mm = None
                plate_family = None
            elif isinstance(res, dict):
                blob = res.get("blob")
                pre_gz = res.get("pre_gzip")
                bed_type = res.get("bed_type")
                bed_mm = res.get("bed_mm")
                plate_family = res.get("plate_family")
            else:
                return False
            if not blob and not pre_gz:
                return False
            try:
                if isinstance(pre_gz, (bytes, bytearray)) and len(pre_gz) >= 2 and pre_gz[:2] == b"\x1f\x8b":
                    gz_bytes = bytes(pre_gz)
                elif isinstance(blob, (bytes, bytearray)) and len(blob) >= 2 and blob[:2] == b"\x1f\x8b":
                    gz_bytes = bytes(blob)
                else:
                    gz_bytes = gzip.compress(bytes(blob), compresslevel=6)
            except Exception:
                return False
            if not gz_bytes:
                return False
            # Write compressed payload to a temp file OUTSIDE self._lock so slow disk I/O never stalls fleet polling
            pdir = self._printer_dir(printer_id)
            os.makedirs(pdir, exist_ok=True)
            tmp = os.path.join(pdir, ".slice3d.tmp.%d.%d.%s.gz" % (os.getpid(), threading.get_ident(), uuid.uuid4().hex[:8]))
            try:
                with open(tmp, "wb") as fh:
                    fh.write(gz_bytes)
            except OSError:
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass
                return False
            published = False
            try:
                with self._lock:
                    st = self._state.get(printer_id)
                    rdir = self._ring_dir(printer_id)
                    if not st or not st.get("recording") or st.get("started_at") != expected_started_at or not os.path.isdir(rdir):
                        return False
                    dst = self._ring_slice3d_path(printer_id)
                    platform_paths.atomic_replace(tmp, dst)
                    published = True
                    st["slice3d_captured"] = True
                    if bed_type is not None:
                        st["bed_type"] = bed_type
                    if bed_mm is not None:
                        st["bed_mm"] = bed_mm
                    if plate_family is not None:
                        st["plate_family"] = plate_family
                    self._save_ring_meta(printer_id, st)
                    return True
            except OSError:
                return False
            finally:
                if not published:
                    try:
                        if os.path.exists(tmp):
                            os.remove(tmp)
                    except OSError:
                        pass
        finally:
            with self._lock:
                st = self._state.get(printer_id)
                if st and st.get("started_at") == expected_started_at:
                    st["slice3d_in_flight"] = False

    @staticmethod
    def _read_staged_telemetry(stage_dir):
        tlog = os.path.join(stage_dir, "telemetry.jsonl")
        if not os.path.isfile(tlog):
            return []
        samples = []
        try:
            with open(tlog, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        samples.append(json.loads(line))
                    except ValueError:
                        pass
        except OSError:
            return []
        return samples

    def _render_worker(self, job):
        pid = job["printer_id"]
        cid = job["clip_id"]
        stage_dir = job["stage_dir"]
        want_video = bool(job.get("want_video", True))
        pdir = self._printer_dir(pid)
        os.makedirs(pdir, exist_ok=True)
        out_mp4 = os.path.join(pdir, cid + ".mp4")
        tmp_tag = "%d.%d.%s" % (os.getpid(), threading.get_ident(), uuid.uuid4().hex[:8])
        tmp_mp4 = "%s.tmp.%s.mp4" % (out_mp4, tmp_tag)
        out_jpg = os.path.join(pdir, cid + ".jpg")
        tmp_jpg = "%s.tmp.%s.jpg" % (out_jpg, tmp_tag)
        meta_path = os.path.join(pdir, cid + ".json")
        tmp_meta = "%s.tmp.%s" % (meta_path, tmp_tag)
        tele_path = os.path.join(pdir, cid + ".telemetry.json")
        tmp_tele = "%s.tmp.%s" % (tele_path, tmp_tag)
        out_s3d = os.path.join(pdir, cid + ".slice3d.gz")
        tmp_s3d = "%s.tmp.%s.gz" % (out_s3d, tmp_tag)
        fps = 12
        try:
            samples = self._read_staged_telemetry(stage_dir)
            with self._render_lock:
                has_video = False
                if want_video:
                    cmd = [
                        self.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                        "-framerate", str(fps),
                        "-i", os.path.join(stage_dir, "f_%06d.jpg"),
                        "-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p",
                        "-c:v", "libx264", "-profile:v", "main", "-level", "3.1",
                        "-pix_fmt", "yuv420p", "-color_range", "tv", "-colorspace", "bt709",
                        "-g", str(fps * 2),
                        "-movflags", "+faststart",
                        "-preset", "veryfast", "-crf", "26",
                        "-maxrate", "1800k", "-bufsize", "3600k",
                        tmp_mp4,
                    ]
                    proc = subprocess.run(
                        cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=1800,
                        **platform_paths.popen_hidden_kwargs(),
                    )
                    if proc.returncode != 0 or not os.path.isfile(tmp_mp4):
                        raise RuntimeError(proc.stderr.strip() or ("ffmpeg exit %d" % proc.returncode))
                    platform_paths.atomic_replace(tmp_mp4, out_mp4)
                    has_video = True
                    # Copy representative poster frame (~80% through print) atomically
                    p_idx = max(0, min(job["frame_count"] - 1, int(job["frame_count"] * 0.8)))
                    p_src = os.path.join(stage_dir, "f_%06d.jpg" % p_idx)
                    if os.path.isfile(p_src):
                        shutil.copy2(p_src, tmp_jpg)
                        platform_paths.atomic_replace(tmp_jpg, out_jpg)
                if samples:
                    with open(tmp_tele, "w", encoding="utf-8") as fh:
                        json.dump({"fps": fps, "samples": samples}, fh, separators=(",", ":"))
                    platform_paths.atomic_replace(tmp_tele, tele_path)
                has_slice3d = False
                staged_s3d = os.path.join(stage_dir, "slice3d.gz")
                if os.path.isfile(staged_s3d) and os.path.getsize(staged_s3d) > 0:
                    shutil.copy2(staged_s3d, tmp_s3d)
                    platform_paths.atomic_replace(tmp_s3d, out_s3d)
                    has_slice3d = True
                now = time.time()
                started_at = float(job.get("started_at") or now)
                meta = {
                    "clip_id": cid,
                    "printer_id": pid,
                    "printer_name": job.get("printer_name") or self._printer_name(pid),
                    "kind": job["kind"],
                    "name": job["name"],
                    "created_at": now,
                    "started_at": started_at,
                    "print_duration_s": round(max(0.0, now - started_at), 1),
                    "has_video": has_video,
                    "fps": fps,
                    "duration_s": round(job["frame_count"] / float(fps), 1) if has_video else 0.0,
                    "frame_count": job["frame_count"] if has_video else 0,
                    "has_telemetry": bool(samples),
                    "sample_count": len(samples),
                    "has_slice3d": has_slice3d,
                    "layer_num": job["layer_num"],
                    "total_layers": job["total_layers"],
                }
                if job.get("bed_type"):
                    meta["bed_type"] = job["bed_type"]
                if job.get("bed_mm"):
                    meta["bed_mm"] = job["bed_mm"]
                if job.get("plate_family"):
                    meta["plate_family"] = job["plate_family"]
                with open(tmp_meta, "w", encoding="utf-8") as fh:
                    json.dump(meta, fh, indent=2)
                platform_paths.atomic_replace(tmp_meta, meta_path)
                self._prune_old(pid)
            with self._lock:
                st = self._state.setdefault(pid, self._new_printer_state())
                st["last_error"] = None
                if job["kind"] == "failure":
                    st["last_failure_clip_id"] = cid
                    st["last_failure_at"] = time.time()
        except Exception as e:
            with self._lock:
                st = self._state.setdefault(pid, self._new_printer_state())
                st["last_error"] = str(e)[:240]
            for tmp_f in (tmp_mp4, tmp_jpg, tmp_tele, tmp_s3d, tmp_meta):
                try:
                    if os.path.exists(tmp_f):
                        os.remove(tmp_f)
                except OSError:
                    pass
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)
            with self._lock:
                st = self._state.setdefault(pid, self._new_printer_state())
                st["rendering"] = False

    def _prune_old(self, printer_id, keep_print=10, keep_failure=5, keep_history=30):
        clips = self.list_clips(printer_id, limit=200)
        prints = [c for c in clips if c.get("kind") != "failure"]
        fails = [c for c in clips if c.get("kind") == "failure"]
        pdir = self._printer_dir(printer_id)
        for victim in prints[keep_print:] + fails[keep_failure:]:
            cid = victim.get("clip_id")
            if not cid:
                continue
            for ext in (".mp4", ".jpg"):
                try:
                    os.remove(os.path.join(pdir, cid + ext))
                except OSError:
                    pass
        all_hist = self.list_history(printer_id=printer_id, limit=200)
        for victim in all_hist[keep_history:]:
            cid = victim.get("clip_id")
            if not cid:
                continue
            for ext in (".mp4", ".jpg", ".json", ".telemetry.json", ".slice3d.gz"):
                try:
                    os.remove(os.path.join(pdir, cid + ext))
                except OSError:
                    pass
