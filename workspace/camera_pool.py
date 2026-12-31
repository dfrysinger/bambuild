"""On-demand camera stream worker pool, single-client :6000 sharing, and frame cache.

Cohesive leaf service extracted from workspace/printers.py (never imports printers.py or server.py).
"""
import hashlib
import threading
import time

from cloud import camera as cloud_camera


def src_signature(src):
    """Build a secret-safe source signature tuple (hashes access code so credential rotation restarts worker)."""
    code = src.get("code")
    code_hash = hashlib.sha256(str(code).encode("utf-8")).hexdigest()[:12] if code else ""
    return (src.get("type"), src.get("ip"), src.get("port"), src.get("cam"), src.get("url"), code_hash)


class _CameraStreamWorker:
    """On-demand lingering frame worker for RTSPS (:322) streams.

    Keeps the stream warm for `LINGER_S` after the last snapshot/stream request so live frames and
    multi-camera angle switches return in <5 ms, then cleanly closes `ffmpeg` when idle — including
    when a stalled stream produces zero frames.
    """

    LINGER_S = 15.0

    def __init__(self, src, src_sig, cache=None, cache_key=None, on_frame=None):
        self._src = dict(src)
        self._src_sig = src_sig
        self._cache = cache
        self._cache_key = cache_key
        self._on_frame = on_frame
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self._stop = threading.Event()
        self._last_used = time.monotonic()
        self._latest = None  # (unix_ts, jpg_bytes, stamp)
        self._seq = 0
        self._proc = None
        self._failed = False
        self._thread = None
        self._watchdog_thread = None

    @staticmethod
    def _terminate_proc(proc):
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=0.3)
                except Exception:
                    if proc.poll() is None:
                        proc.kill()
                        try:
                            proc.wait(timeout=0.3)
                        except Exception:
                            pass
        except OSError:
            pass

    def _set_proc(self, proc):
        should_kill = False
        with self._cv:
            self._proc = proc
            if proc is not None and self._stop.is_set():
                should_kill = True
        if should_kill:
            self._terminate_proc(proc)

    def is_alive_for(self, src_sig):
        with self._lock:
            if self._src_sig != src_sig or self._stop.is_set() or self._failed:
                return False
            return bool(self._thread is not None and self._thread.is_alive())

    def start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._failed = False
            self._last_used = time.monotonic()
            self._thread = threading.Thread(target=self._run, name="cam-stream", daemon=True)
            self._watchdog_thread = threading.Thread(target=self._idle_watchdog, name="cam-watchdog", daemon=True)
            self._thread.start()
            self._watchdog_thread.start()

    def _idle_watchdog(self):
        """Enforce LINGER_S even if the upstream stream stalls with zero frames arriving."""
        while not self._stop.is_set():
            with self._cv:
                if self._failed or self._stop.is_set():
                    return
                linger = max(0.02, float(self.LINGER_S))
                idle_s = time.monotonic() - self._last_used
            if idle_s > linger:
                self.stop()
                return
            wait_s = max(0.01, min(linger - idle_s + 0.01, 1.0))
            if self._stop.wait(timeout=wait_s):
                return

    def stop(self):
        self._stop.set()
        with self._cv:
            proc = self._proc
            self._cv.notify_all()
        if proc is not None:
            self._terminate_proc(proc)

    def wait_frame(self, timeout=5.0):
        deadline = time.monotonic() + max(0.2, float(timeout))
        with self._cv:
            self._last_used = time.monotonic()
            if self._latest and (time.time() - self._latest[0]) < 8.0:
                return self._latest[1], self._latest[2]
            while not self._stop.is_set() and not self._failed:
                if self._latest and (time.time() - self._latest[0]) < 8.0:
                    return self._latest[1], self._latest[2]
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._cv.wait(timeout=min(rem, 0.25))
            if self._latest:
                return self._latest[1], self._latest[2]
            return None, None

    def wait_next_frame(self, last_seq=0, timeout=15.0):
        deadline = time.monotonic() + max(0.2, float(timeout))
        with self._cv:
            self._last_used = time.monotonic()
            while not self._stop.is_set() and not self._failed:
                if self._latest and self._seq != last_seq:
                    return self._seq, self._latest[1], self._latest[2]
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._cv.wait(timeout=min(rem, 0.25))
            if self._latest and self._seq != last_seq:
                return self._seq, self._latest[1], self._latest[2]
            return last_seq, None, None

    def _run(self):
        gen = None
        try:
            try:
                gen = cloud_camera.open_camera_frames(self._src, timeout=12.0, on_proc=self._set_proc)
            except TypeError:
                gen = cloud_camera.open_camera_frames(self._src, timeout=12.0)
            for jpg in gen:
                if self._stop.is_set():
                    break
                if (time.monotonic() - self._last_used) > self.LINGER_S:
                    break
                if jpg:
                    now_ts = time.time()
                    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts))
                    entry = (now_ts, jpg, stamp)
                    with self._cv:
                        self._latest = entry
                        self._seq += 1
                        if self._on_frame is None and self._cache is not None and self._cache_key is not None:
                            self._cache[self._cache_key] = entry
                        self._cv.notify_all()
                    if self._on_frame is not None and self._cache_key is not None:
                        self._on_frame(self._cache_key, self, entry)
        except Exception as e:
            safe_err = cloud_camera.redact_credentials(str(e), secret=self._src.get("code"))
            print("[cam-stream] %s/%s failed: %s" % (
                (self._cache_key[0] if self._cache_key else "?"),
                (self._cache_key[1] if self._cache_key else "?"),
                safe_err[:240],
            ), flush=True)
            with self._cv:
                self._failed = True
                self._cv.notify_all()
        finally:
            self._stop.set()
            if gen is not None:
                try:
                    gen.close()
                except Exception:
                    pass
            with self._cv:
                self._proc = None
                self._failed = True
                self._cv.notify_all()


class _TlsStreamCancel:
    """Thread-safe cancellation handle for an active :6000 TLS camera stream socket."""

    def __init__(self):
        self._lock = threading.Lock()
        self._stopped = False
        self._sock = None

    def set_sock(self, sock):
        close_now = False
        with self._lock:
            self._sock = sock
            if sock is not None and self._stopped:
                close_now = True
        if close_now:
            try:
                sock.close()
            except OSError:
                pass

    def stop(self):
        with self._lock:
            self._stopped = True
            sock = self._sock
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


class CameraPool:
    """Manages per-printer camera stream workers, single-client :6000 leader/follower locks, and frame cache."""

    def __init__(self):
        self._cam_cache = {}            # (printer_id, cam) -> (unix_ts, jpeg_bytes, stamp)
        self._cam_frame_seq = {}        # (printer_id, cam) -> monotonic int frame sequence
        self._cam_locks = {}            # (printer_id, cam) -> threading.Lock (single-client safety)
        self._cam_locks_guard = threading.Lock()
        self._cam_stream_cond = threading.Condition(self._cam_locks_guard)
        self._active_tls_streams = {}   # (printer_id, cam) -> bool (True while leader stream holds :6000)
        self._tls_cancels = {}          # (printer_id, cam) -> _TlsStreamCancel
        self._evict_gen = {}            # printer_id -> monotonic int eviction counter
        self._cam_workers = {}          # (printer_id, cam) -> _CameraStreamWorker (on-demand lingering RTSPS)
        self._cam_workers_guard = threading.Lock()

    def _camera_lock(self, printer_id, cam_id):
        key = (str(printer_id or ""), str(cam_id or "liveview"))
        with self._cam_locks_guard:
            lk = self._cam_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._cam_locks[key] = lk
            return lk

    def _store_worker_frame(self, cache_key, worker, entry):
        """Record a worker frame only if `worker` is still active for `cache_key` (prevents post-evict resurrection)."""
        with self._cam_workers_guard:
            if self._cam_workers.get(cache_key) is not worker:
                return
            with self._cam_locks_guard:
                self._cam_cache[cache_key] = entry
                self._cam_frame_seq[cache_key] = self._cam_frame_seq.get(cache_key, 0) + 1
                self._cam_stream_cond.notify_all()

    def get_or_start_worker(self, cache_key, src):
        """Return an on-demand lingering RTSPS frame worker, stopping any replaced worker outside the guard lock."""
        sig = src_signature(src)
        old_worker = None
        with self._cam_workers_guard:
            w = self._cam_workers.get(cache_key)
            if w is not None and w.is_alive_for(sig):
                return w
            if w is not None:
                old_worker = self._cam_workers.pop(cache_key, None)
            w = _CameraStreamWorker(
                src,
                sig,
                cache_key=cache_key,
                on_frame=self._store_worker_frame,
            )
            self._cam_workers[cache_key] = w
            w.start()
        if old_worker is not None:
            try:
                old_worker.stop()
            except Exception:
                pass
        return w

    def evict_printer_collect(self, pid):
        """Remove all camera workers/locks/cache/streams for `pid` and return popped handles to stop outside locks."""
        with self._cam_workers_guard:
            drop_keys = [k for k in self._cam_workers if k[0] == pid]
            workers = [self._cam_workers.pop(k) for k in drop_keys]
        with self._cam_locks_guard:
            self._evict_gen[pid] = self._evict_gen.get(pid, 0) + 1
            tls_cancels = [self._tls_cancels.pop(k) for k in [k for k in self._tls_cancels if k[0] == pid]]
            for k in [k for k in self._cam_locks if k[0] == pid]:
                self._cam_locks.pop(k, None)
            for k in [k for k in self._cam_cache if k[0] == pid]:
                self._cam_cache.pop(k, None)
            for k in [k for k in self._cam_frame_seq if k[0] == pid]:
                self._cam_frame_seq.pop(k, None)
            for k in [k for k in self._active_tls_streams if k[0] == pid]:
                self._active_tls_streams.pop(k, None)
            self._cam_stream_cond.notify_all()
        return workers + tls_cancels

    @staticmethod
    def stop_workers(workers):
        for w in workers or ():
            try:
                w.stop()
            except Exception:
                pass

    def evict_printer(self, pid):
        """Evict all camera state for `pid` and stop its workers outside all locks."""
        workers = self.evict_printer_collect(pid)
        self.stop_workers(workers)

    def close(self):
        """Pop and stop all active camera workers and TLS stream handles outside all locks."""
        with self._cam_workers_guard:
            workers = list(self._cam_workers.values())
            self._cam_workers.clear()
        with self._cam_locks_guard:
            for k in set(list(self._active_tls_streams.keys()) + list(self._tls_cancels.keys())):
                self._evict_gen[k[0]] = self._evict_gen.get(k[0], 0) + 1
            tls_cancels = list(self._tls_cancels.values())
            self._tls_cancels.clear()
            self._active_tls_streams.clear()
            self._cam_stream_cond.notify_all()
        self.stop_workers(workers + tls_cancels)

    def evict_gen_for(self, printer_id):
        """Return the current eviction generation counter for `printer_id`."""
        with self._cam_stream_cond:
            return self._evict_gen.get(str(printer_id or ""), 0)

    def iter_mjpeg_frames(self, cache_key, src, timeout=15.0, expected_evict_gen=None):
        """Yield JPEG frames for any resolved camera source (RTSPS worker, shared :6000 TLS, or HTTP/RTSP)."""
        stype = src.get("type")
        if stype == "bambu_rtsps":
            w = self.get_or_start_worker(cache_key, src)
            last_seq = 0
            while True:
                seq, jpg, _ = w.wait_next_frame(last_seq=last_seq, timeout=timeout)
                if not jpg:
                    break
                last_seq = seq
                yield jpg
            return
        pid = cache_key[0]
        if stype == "bambu_tls_jpeg":
            is_leader = False
            cancel_handle = None
            with self._cam_stream_cond:
                cur_gen = self._evict_gen.get(pid, 0)
                if expected_evict_gen is not None and cur_gen != expected_evict_gen:
                    return
                start_evict_gen = cur_gen
                if not self._active_tls_streams.get(cache_key):
                    self._active_tls_streams[cache_key] = True
                    cancel_handle = _TlsStreamCancel()
                    self._tls_cancels[cache_key] = cancel_handle
                    is_leader = True
            if not is_leader:
                last_seq = 0
                wait_s = max(0.5, float(timeout))
                while True:
                    deadline = time.monotonic() + wait_s
                    jpg = None
                    with self._cam_stream_cond:
                        while True:
                            if self._evict_gen.get(pid, 0) != start_evict_gen:
                                break
                            cur_seq = self._cam_frame_seq.get(cache_key, 0)
                            cached = self._cam_cache.get(cache_key)
                            if cached and cached[1] and cur_seq > last_seq:
                                last_seq = cur_seq
                                jpg = cached[1]
                                break
                            if not self._active_tls_streams.get(cache_key):
                                break
                            rem = deadline - time.monotonic()
                            if rem <= 0:
                                break
                            self._cam_stream_cond.wait(timeout=min(rem, 0.25))
                    if not jpg:
                        break
                    yield jpg
                return
            cam_lock = self._camera_lock(cache_key[0], cache_key[1])
            if not cam_lock.acquire(timeout=max(0.5, float(timeout))):
                with self._cam_stream_cond:
                    if self._tls_cancels.get(cache_key) is cancel_handle:
                        self._tls_cancels.pop(cache_key, None)
                    if self._evict_gen.get(pid, 0) == start_evict_gen:
                        self._active_tls_streams.pop(cache_key, None)
                    self._cam_stream_cond.notify_all()
                return
            gen = None
            try:
                with self._cam_stream_cond:
                    if self._evict_gen.get(pid, 0) != start_evict_gen:
                        return
                try:
                    gen = cloud_camera.open_camera_frames(src, timeout=timeout, on_sock=cancel_handle.set_sock)
                except TypeError:
                    gen = cloud_camera.open_camera_frames(src, timeout=timeout)
                for jpg in gen:
                    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    with self._cam_stream_cond:
                        if self._evict_gen.get(pid, 0) != start_evict_gen:
                            break
                        self._cam_cache[cache_key] = (time.time(), jpg, stamp)
                        self._cam_frame_seq[cache_key] = self._cam_frame_seq.get(cache_key, 0) + 1
                        self._cam_stream_cond.notify_all()
                    yield jpg
            finally:
                if gen is not None:
                    try:
                        gen.close()
                    except Exception:
                        pass
                with self._cam_stream_cond:
                    if self._tls_cancels.get(cache_key) is cancel_handle:
                        self._tls_cancels.pop(cache_key, None)
                    if self._evict_gen.get(pid, 0) == start_evict_gen:
                        self._active_tls_streams.pop(cache_key, None)
                    self._cam_stream_cond.notify_all()
                cam_lock.release()
            return
        with self._cam_locks_guard:
            start_evict_gen = self._evict_gen.get(pid, 0)
        gen = cloud_camera.open_camera_frames(src, timeout=timeout)
        try:
            for jpg in gen:
                stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                with self._cam_locks_guard:
                    if self._evict_gen.get(pid, 0) != start_evict_gen:
                        break
                    self._cam_cache[cache_key] = (time.time(), jpg, stamp)
                yield jpg
        finally:
            try:
                gen.close()
            except Exception:
                pass

    def fetch_snapshot(self, cache_key, src, timeout=5.0):
        """Return (jpeg_bytes, timestamp_str) using the worker pool, shared :6000 stream, or direct snapshot."""
        if src["type"] == "gateway":
            try:
                return cloud_camera.fetch_camera_snapshot(src, timeout=timeout)
            except Exception:
                return None, None
        # On-demand lingering stream worker for Bambu RTSPS (:322) makes live frames & angle switches instant (<5 ms)
        if src["type"] == "bambu_rtsps":
            w = self.get_or_start_worker(cache_key, src)
            jpg, stamp = w.wait_frame(timeout=max(float(timeout), 10.0))
            if jpg:
                return jpg, stamp
            return None, None
        now = time.time()
        pid = cache_key[0]
        with self._cam_locks_guard:
            start_evict_gen = self._evict_gen.get(pid, 0)
            cached = self._cam_cache.get(cache_key)
        if cached and (now - cached[0]) < 1.5 and cached[1]:
            return cached[1], cached[2]
        # If an MJPEG stream is actively holding single-client :6000, wait on its fresh cached frames
        if src["type"] == "bambu_tls_jpeg":
            deadline = time.monotonic() + max(0.2, float(timeout))
            cam_lock = self._camera_lock(cache_key[0], cache_key[1])
            while True:
                with self._cam_stream_cond:
                    while self._active_tls_streams.get(cache_key):
                        if self._evict_gen.get(pid, 0) != start_evict_gen:
                            return None, None
                        cached = self._cam_cache.get(cache_key)
                        if cached and (time.time() - cached[0]) < 8.0 and cached[1]:
                            return cached[1], cached[2]
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            return None, None
                        self._cam_stream_cond.wait(timeout=min(rem, 0.25))
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return None, None
                if cam_lock.acquire(timeout=min(rem, 0.25)):
                    break
            try:
                with self._cam_locks_guard:
                    if self._evict_gen.get(pid, 0) != start_evict_gen:
                        return None, None
                    cached = self._cam_cache.get(cache_key)
                if cached and (time.time() - cached[0]) < 1.5 and cached[1]:
                    return cached[1], cached[2]
                try:
                    jpg, stamp = cloud_camera.fetch_camera_snapshot(src, timeout=timeout)
                    if jpg:
                        with self._cam_stream_cond:
                            if self._evict_gen.get(pid, 0) == start_evict_gen:
                                self._cam_cache[cache_key] = (time.time(), jpg, stamp)
                                self._cam_frame_seq[cache_key] = self._cam_frame_seq.get(cache_key, 0) + 1
                                self._cam_stream_cond.notify_all()
                        return jpg, stamp
                except Exception:
                    pass
            finally:
                cam_lock.release()
            return None, None
        cam_lock = self._camera_lock(cache_key[0], cache_key[1])
        if not cam_lock.acquire(timeout=max(0.2, float(timeout))):
            return None, None
        try:
            with self._cam_locks_guard:
                if self._evict_gen.get(pid, 0) != start_evict_gen:
                    return None, None
                cached = self._cam_cache.get(cache_key)
            if cached and (time.time() - cached[0]) < 1.5 and cached[1]:
                return cached[1], cached[2]
            try:
                jpg, stamp = cloud_camera.fetch_camera_snapshot(src, timeout=timeout)
                if jpg:
                    with self._cam_locks_guard:
                        if self._evict_gen.get(pid, 0) == start_evict_gen:
                            self._cam_cache[cache_key] = (time.time(), jpg, stamp)
                    return jpg, stamp
            except Exception:
                pass
        finally:
            cam_lock.release()
        return None, None
