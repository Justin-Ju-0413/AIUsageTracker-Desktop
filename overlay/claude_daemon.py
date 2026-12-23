"""Optional background watcher for the Claude Code usage collector.

Polls ~/.claude/projects for *.jsonl changes and runs an incremental
collection once the writes have been quiet for a debounce period, so a burst
of appends costs one collection instead of one per line. Standard library
only: a stat sweep every poll is cheap even with hundreds of session files,
and no extra dependency has to ship with the overlay.

The mode is off by default (``daemon_enabled`` in claude-collector.json).
The settings panel can start it, and the launcher starts it at login when
that setting is on.

Usage:
    python claude_daemon.py              # watch until SIGINT/SIGTERM or the stop file
    python claude_daemon.py --managed    # also exit when daemon_enabled turns false
    python claude_daemon.py --once       # run one collection and exit
    python claude_daemon.py --status     # print the status file as JSON
"""
import contextlib
import json
import logging
import logging.handlers
import os
import signal
import sys
import tempfile
import threading
import time
from argparse import ArgumentParser
from datetime import datetime, timezone
from pathlib import Path

import claude_collector as cc

DAEMON_LOCK_NAME = ".claude-daemon.lock"
DAEMON_STATUS_NAME = "claude-daemon.json"
DAEMON_LOG_NAME = "claude-daemon.log"
DAEMON_STOP_NAME = "claude-daemon.stop"

logger = logging.getLogger("claude_daemon")


def _status_path(status_path=None) -> Path:
    return Path(status_path) if status_path is not None else cc.HISTORY_PATH.parent / DAEMON_STATUS_NAME


def _lock_path(lock_path=None, status_path=None) -> Path:
    if lock_path is not None:
        return Path(lock_path)
    return _status_path(status_path).parent / DAEMON_LOCK_NAME


def _stop_path(status_path=None) -> Path:
    return _status_path(status_path).parent / DAEMON_STOP_NAME


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _lock(stream) -> bool:
    """Try to take a non-blocking exclusive lock on the open file."""
    if os.name == "nt":
        import msvcrt

        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    import fcntl

    try:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(stream):
    if os.name == "nt":
        import msvcrt

        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:
        import fcntl

        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass


@contextlib.contextmanager
def daemon_lock(path=None, wait: float = 0.0):
    """Yield True when this process holds the single-instance watcher lock."""
    path = _lock_path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        stream = open(path, "a+b")
    except OSError as error:
        logger.warning("Cannot open watcher lock %s: %s", path, error)
        # Still watch, but never spawn a second copy from the settings panel:
        # daemon_running() reports True whenever it cannot probe the lock.
        yield True
        return

    with stream:
        deadline = time.monotonic() + max(0.0, wait)
        while not _lock(stream):
            if time.monotonic() >= deadline:
                yield False
                return
            time.sleep(0.05)
        try:
            yield True
        finally:
            _unlock(stream)


def daemon_running(path=None) -> bool:
    """Probe the watcher lock without keeping it."""
    path = _lock_path(path)
    if not path.exists():
        return False
    try:
        with open(path, "a+b") as stream:
            if _lock(stream):
                _unlock(stream)
                return False
            return True
    except OSError:
        # The file exists but cannot be opened or probed; assume a live owner
        # so the settings panel does not spawn a duplicate watcher.
        return True


def request_stop(status_path=None) -> Path:
    """Ask a running watcher to exit at its next poll."""
    path = _stop_path(status_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_iso_now(), encoding="utf-8")
    return path


def _pid_alive(pid) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == 0x00000102  # WAIT_TIMEOUT
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _atomic_json(path: Path, payload: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".claude-daemon-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(5):
            try:
                os.replace(temporary, path)
                temporary = None
                break
            except PermissionError:
                # A reader (dashboard status poll) can hold the file briefly
                if attempt == 4:
                    raise
                time.sleep(0.025 * (attempt + 1))
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def read_status(status_path=None, lock_path=None) -> dict:
    """Read the watcher status file, tolerant of a missing or damaged file."""
    path = _status_path(status_path)
    try:
        with open(path, "r", encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}

    state = data.get("state")
    running = daemon_running(_lock_path(lock_path, path)) or (
        state == "running" and _pid_alive(data.get("pid"))
    )

    result = data.get("last_result")
    return {
        "running": running,
        "state": state if isinstance(state, str) else "stopped",
        "pid": data.get("pid") if isinstance(data.get("pid"), int) else None,
        "managed": data.get("managed") is True,
        "started_at": data.get("started_at") if isinstance(data.get("started_at"), str) else None,
        "stopped_at": data.get("stopped_at") if isinstance(data.get("stopped_at"), str) else None,
        "last_collect_at": data.get("last_collect_at") if isinstance(data.get("last_collect_at"), str) else None,
        "last_error": data.get("last_error") if isinstance(data.get("last_error"), str) else None,
        "last_result": result if isinstance(result, dict) else None,
        "collect_count": data.get("collect_count") if isinstance(data.get("collect_count"), int) else 0,
        "debounce_seconds": data.get("debounce_seconds"),
        "poll_seconds": data.get("poll_seconds"),
        "interval_seconds": data.get("interval_seconds"),
    }


class ClaudeDaemon:
    """Poll session logs and collect once a burst of writes has settled."""

    def __init__(self, claude_dir=None, history_path=None, config_path=None,
                 status_path=None, managed=False, clock=time.monotonic,
                 collector_factory=None):
        self.claude_dir = Path(claude_dir) if claude_dir is not None else cc.CLAUDE_DIR
        self.history_path = Path(history_path) if history_path is not None else cc.HISTORY_PATH
        self.config_path = Path(config_path) if config_path is not None else cc.CONFIG_PATH
        self.status_path = _status_path(status_path) if status_path is not None else (
            self.history_path.parent / DAEMON_STATUS_NAME)
        self.stop_path = _stop_path(self.status_path)
        self.managed = managed
        self.clock = clock
        self.collector_factory = collector_factory or cc.ClaudeCollector

        self.config = cc.CollectorConfig(self.config_path)
        self.config_stamp = self._stamp()
        self.started_at = _iso_now()
        self.last_snapshot = None
        self.pending_since = None
        self.last_tick = None
        self.last_collect = None
        self.last_collect_at = None
        self.last_error = None
        self.last_result = None
        self.collect_count = 0

    def _stamp(self):
        try:
            return self.config_path.stat().st_mtime_ns
        except OSError:
            return None

    def _config(self) -> cc.CollectorConfig:
        """Reload the config whenever the file changes on disk."""
        stamp = self._stamp()
        if stamp != self.config_stamp:
            self.config = cc.CollectorConfig(self.config_path)
            self.config_stamp = stamp
        return self.config

    def options(self) -> dict:
        config = self._config()
        return {
            "enabled": bool(config["enabled"]),
            "daemon_enabled": bool(config["daemon_enabled"]),
            "debounce": float(config["daemon_debounce_seconds"]),
            "poll": float(config["daemon_poll_seconds"]),
            "interval": float(config["daemon_interval_seconds"]),
        }

    def snapshot(self) -> dict:
        """Map each session log to (mtime_ns, size); tolerant of vanished files."""
        projects = self.claude_dir / "projects"
        state = {}
        try:
            for path in projects.rglob("*.jsonl"):
                try:
                    info = path.stat()
                except OSError:
                    continue
                state[os.path.normcase(str(path))] = (info.st_mtime_ns, info.st_size)
        except OSError:
            pass
        return state

    def _wait_seconds(self, options: dict) -> float:
        """Sleep until the next poll or the pending debounce expiry, whichever is first."""
        wait = options["poll"]
        if self.pending_since is not None:
            remaining = options["debounce"] - (self.clock() - self.pending_since)
            wait = min(wait, max(0.0, remaining))
        return wait

    def tick(self, now=None):
        """Run one poll cycle. Returns "stop" when the watcher must exit."""
        now = self.clock() if now is None else now
        previous_tick = self.last_tick
        self.last_tick = now
        if self.last_collect is None:
            self.last_collect = now
        if self.stop_path.exists():
            try:
                self.stop_path.unlink()
            except OSError:
                pass
            logger.info("Stop requested via %s", self.stop_path)
            return "stop"
        options = self.options()
        if self.managed and not options["daemon_enabled"]:
            return "stop"

        snapshot = self.snapshot()
        if self.last_snapshot is None:
            self.last_snapshot = snapshot
        elif snapshot != self.last_snapshot:
            self.last_snapshot = snapshot
            # The write happened between the previous poll and now. Start the
            # quiet period at the previous poll so a single write is collected
            # within debounce seconds of landing, and restart it on every
            # further write so a burst is merged into one collection.
            self.pending_since = previous_tick if previous_tick is not None else now

        interval_due = options["interval"] > 0 and now - self.last_collect >= options["interval"]
        if self.pending_since is not None:
            if now - self.pending_since >= options["debounce"]:
                self.pending_since = None
                self.collect("change")
                self.last_collect = now
            elif interval_due:
                # A session that never goes quiet still gets collected eventually
                self.pending_since = None
                self.collect("interval")
                self.last_collect = now
            return None

        if interval_due:
            self.collect("interval")
            self.last_collect = now
        return None

    def collect(self, reason="change"):
        """Run one incremental collection; never raises."""
        config = self._config()
        if not config["enabled"]:
            logger.debug("Collector disabled in configuration; skipping %s run", reason)
            return None
        try:
            result = self.collector_factory(self.claude_dir, self.history_path, config).run()
        except cc.CollectBusy as error:
            logger.info("Another collection is in progress: %s", error)
            self.last_error = str(error)
            self.write_status("running")
            return None
        except Exception as error:  # keep watching even after a failed run
            logger.warning("Collection failed: %s", error, exc_info=True)
            self.last_error = f"{type(error).__name__}: {error}"
            self.write_status("running")
            return None

        errors = result.get("errors") or []
        self.last_error = errors[0] if errors else None
        self.last_result = {
            "files_processed": int(result.get("files_processed", 0) or 0),
            "files_skipped": int(result.get("files_skipped", 0) or 0),
            "tokens_collected": int(result.get("tokens_collected", 0) or 0),
            "errors": len(errors),
        }
        self.collect_count += 1
        self.last_collect_at = _iso_now()
        logger.info(
            "Collected %s tokens from %s files (%s run)",
            f"{self.last_result['tokens_collected']:,}",
            self.last_result["files_processed"],
            reason,
        )
        self.write_status("running")
        return result

    def status_payload(self, state: str) -> dict:
        options = self.options()
        return {
            "pid": os.getpid(),
            "state": state,
            "managed": self.managed,
            "started_at": self.started_at,
            "stopped_at": _iso_now() if state != "running" else None,
            "last_collect_at": self.last_collect_at,
            "last_error": self.last_error,
            "last_result": self.last_result,
            "collect_count": self.collect_count,
            "debounce_seconds": options["debounce"],
            "poll_seconds": options["poll"],
            "interval_seconds": options["interval"],
        }

    def write_status(self, state: str):
        try:
            _atomic_json(self.status_path, self.status_payload(state))
        except OSError as error:
            logger.warning("Cannot write watcher status %s: %s", self.status_path, error)

    def run(self, stop_event: threading.Event):
        """Watch until ``stop_event`` is set (or the watcher is asked to stop)."""
        self.write_status("running")
        self.last_snapshot = self.snapshot()
        options = self.options()
        if self.managed and not options["daemon_enabled"]:
            logger.info("Background watcher is disabled in the collector settings")
            self.write_status("stopped")
            return
        if options["enabled"]:
            self.collect("startup")
        self.last_collect = self.clock()

        while not stop_event.wait(self._wait_seconds(options)):
            if self.tick() == "stop":
                logger.info("Background watcher stopping")
                break
            options = self.options()
        logger.info("Background watcher stopped")
        self.write_status("stopped")


def setup_logging(verbose=False, log_dir=None):
    level = logging.DEBUG if verbose else logging.INFO
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    handlers = []
    try:
        log_path = (Path(log_dir) if log_dir is not None else cc.HISTORY_PATH.parent) / DAEMON_LOG_NAME
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.handlers.RotatingFileHandler(
            log_path, maxBytes=512 * 1024, backupCount=1, encoding="utf-8"))
    except OSError:
        pass
    if sys.stderr is not None:  # pythonw has no console; the file log carries on
        handlers.append(logging.StreamHandler())
    root = logging.getLogger()
    root.setLevel(level)
    for handler in handlers:
        handler.setFormatter(formatter)
        root.addHandler(handler)


def _install_signal_handlers(stop: threading.Event):
    """Turn SIGINT/SIGTERM/SIGBREAK into a graceful stop; returns the handler."""
    def handler(signum, frame):
        logger.info("Received signal %s; stopping", signum)
        stop.set()

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        signum = getattr(signal, name, None)
        if signum is not None:
            try:
                signal.signal(signum, handler)
            except (OSError, ValueError):
                pass
    return handler


def main(argv=None) -> int:
    parser = ArgumentParser(description="Watch Claude Code session logs and collect incrementally.")
    parser.add_argument('--managed', action='store_true',
                        help='Exit when daemon_enabled is turned off in the collector settings')
    parser.add_argument('--once', action='store_true', help='Run one collection and exit')
    parser.add_argument('--status', action='store_true', help='Print the watcher status as JSON and exit')
    parser.add_argument('--verbose', '-v', action='store_true', help='Enable debug logging')
    parser.add_argument('--claude-dir', type=Path, default=None, help='Claude directory (default: ~/.claude)')
    parser.add_argument('--history', type=Path, default=None, help='history.json path')
    parser.add_argument('--config', type=Path, default=None, help='Config file path')
    args = parser.parse_args(argv)

    if args.status:
        print(json.dumps(read_status(), ensure_ascii=False, indent=2))
        return 0

    daemon = ClaudeDaemon(args.claude_dir, args.history, args.config, managed=args.managed)
    setup_logging(args.verbose, daemon.history_path.parent)

    if args.once:
        result = daemon.collect("manual")
        if result is None:
            return 1
        print(f"\n[OK] Processed {result['files_processed']} files, "
              f"collected {result['tokens_collected']:,} tokens")
        return 0

    lock_path = daemon.status_path.parent / DAEMON_LOCK_NAME
    with daemon_lock(lock_path) as acquired:
        if not acquired:
            logger.info("Another Claude background watcher is already running")
            return 0

        stop = threading.Event()
        _install_signal_handlers(stop)

        try:
            daemon.run(stop)
        except KeyboardInterrupt:
            daemon.write_status("stopped")
    return 0


if __name__ == '__main__':
    sys.exit(main())
