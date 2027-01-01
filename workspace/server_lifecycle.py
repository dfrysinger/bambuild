"""Single-instance server locking, stdin-EOF watcher, and signal shutdown helpers.

Leaf module extracted from `workspace.server`. Never imports `workspace.server`.
"""
import os
import signal
import threading

from bambu_core import platform_paths

RESTART_EXIT_CODE = 75


class ServerLockError(RuntimeError):
    """Raised when another BamBuild server instance already owns the state directory lock."""


def acquire_server_lock(state_dir=None):
    """Acquire non-blocking exclusive advisory lock on `<state_dir>/server.lock`."""
    sdir = os.path.abspath(os.path.expanduser(state_dir or platform_paths.bambuild_state_dir()))
    os.makedirs(sdir, exist_ok=True)
    lock_path = os.path.join(sdir, "server.lock")
    fh = open(lock_path, "a+", encoding="utf-8")
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise ServerLockError("another BamBuild server already owns %s" % lock_path) from exc
        else:
            import fcntl
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise ServerLockError("another BamBuild server already owns %s" % lock_path) from exc
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        return fh
    except Exception:
        try:
            fh.close()
        except OSError:
            pass
        raise


_acquire_server_lock = acquire_server_lock


def release_server_lock(fh):
    """Release and close a file handle previously acquired by `acquire_server_lock()`."""
    if fh is None:
        return
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        fh.close()
    except OSError:
        pass


_release_server_lock = release_server_lock


def detach_stdin_for_eof_watch():
    """Move fd 0 to a private non-inheritable fd and repoint fd 0 to os.devnull.

    Prevents Windows child processes (`slicer`, `ffmpeg`) from deadlocking on an
    inherited synchronous stdin pipe and avoids CPython BufferedReader aborts on
    dedicated restart exit code 75.
    """
    priv_fd = os.dup(0)
    os.set_inheritable(priv_fd, False)
    devnull_fd = os.open(os.devnull, os.O_RDONLY)
    try:
        os.dup2(devnull_fd, 0)
    finally:
        os.close(devnull_fd)
    return priv_fd


_detach_stdin_for_eof_watch = detach_stdin_for_eof_watch


def start_stdin_eof_watcher(priv_stdin_fd, srv):
    """Start a daemon thread that shuts down `srv` when `priv_stdin_fd` reaches EOF."""
    if priv_stdin_fd is None:
        return None

    def _stdin_eof_watcher(fd):
        try:
            while True:
                chunk = os.read(fd, 1)
                if not chunk:
                    break
        except OSError:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                srv.shutdown()
            except Exception:
                pass

    th = threading.Thread(
        target=_stdin_eof_watcher,
        args=(priv_stdin_fd,),
        name="stdin-eof-watcher",
        daemon=True,
    )
    th.start()
    return th


def install_signal_shutdown_pipe(srv, signals=None):
    """Install async-signal-safe 1-byte pipe shutdown handlers on the main thread."""
    if threading.current_thread() is not threading.main_thread():
        return None
    sigs = (signal.SIGTERM, getattr(signal, "SIGHUP", None)) if signals is None else signals
    r_fd, w_fd = os.pipe()
    if hasattr(os, "set_blocking"):
        os.set_blocking(w_fd, False)
    sig_sent = [False]

    def _shutdown_watcher():
        try:
            if os.read(r_fd, 1) == b"1":
                srv.shutdown()
        except OSError:
            pass
        finally:
            try:
                os.close(r_fd)
            except OSError:
                pass

    threading.Thread(target=_shutdown_watcher, name="sig-shutdown-watcher", daemon=True).start()

    def _handle_term(_signum, _frame):
        if not sig_sent[0]:
            sig_sent[0] = True
            try:
                os.write(w_fd, b"1")
            except OSError:
                pass

    for sig in sigs:
        if sig is None:
            continue
        try:
            signal.signal(sig, _handle_term)
        except Exception:
            pass
    return (r_fd, w_fd)


def cleanup_signal_shutdown_pipe(sig_pipe):
    """Wake and close the signal shutdown pipe created by `install_signal_shutdown_pipe()`."""
    if sig_pipe is None:
        return
    try:
        os.write(sig_pipe[1], b"0")
    except OSError:
        pass
    try:
        os.close(sig_pipe[1])
    except OSError:
        pass
