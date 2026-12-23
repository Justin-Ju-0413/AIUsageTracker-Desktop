"""Claude Code usage collector bridge for AIUsageTracker.

Reads token usage from ~/.claude/projects/*.jsonl event logs and writes
aggregated daily usage to history.json with source_id "claude-code".

Usage:
    python claude_collector.py          # collect and merge
    python claude_collector.py --dry-run # show what would be collected
    python claude_collector.py --verbose # detailed logging
    python claude_collector.py --daemon  # watch session logs in the background
"""
import contextlib
import fnmatch
import json
import logging
import os
import sys
import tempfile
import threading
import time
from argparse import ArgumentParser
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# Constants
CLAUDE_DIR = Path(os.environ.get("USERPROFILE", os.path.expanduser("~"))) / ".claude"
ROAMING_DATA = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
DEFAULT_HISTORY = os.path.join(ROAMING_DATA, "token-usage-widget", "history.json")
HISTORY_PATH = Path(os.environ.get("AI_USAGE_TRACKER_HISTORY") or DEFAULT_HISTORY)
CONFIG_PATH = Path(ROAMING_DATA) / "token-usage-widget" / "claude-collector.json"
SOURCE_ID = "claude-code"
MAX_FILE_SIZE_MB = 100  # Skip files larger than this
COLLECT_LOCK_NAME = ".claude-collector.lock"
COLLECT_LOCK_WAIT = 30.0  # Seconds to wait for a concurrent collector run

# Logging
logger = logging.getLogger("claude_collector")


class CollectBusy(RuntimeError):
    """Another collector run holds the history lock."""


_process_locks = {}
_process_locks_guard = threading.Lock()


def _process_lock(path: Path) -> threading.Lock:
    """Return the per-process lock protecting one history lock file.

    msvcrt refuses a byte-range lock for a second handle even inside the same
    process, so threads must be serialized before the file lock is attempted.
    """
    key = os.path.normcase(os.path.normpath(str(path)))
    with _process_locks_guard:
        return _process_locks.setdefault(key, threading.Lock())


@contextlib.contextmanager
def collect_lock(history_path: Path, wait: float = COLLECT_LOCK_WAIT):
    """Serialize read-merge-write collection across threads and processes.

    The daemon, the dashboard's manual collect action and a one-shot launcher
    run may overlap; without the lock two runs could read the same history,
    parse the same new events and write the deltas twice.
    """
    path = Path(history_path).parent / COLLECT_LOCK_NAME
    process_lock = _process_lock(path)
    if not process_lock.acquire(timeout=wait):
        raise CollectBusy("本机另一次采集尚未结束，请稍后重试。")
    try:
        try:
            # Never create the directory here: a history path that does not
            # exist yet means there is nothing to write either, and creating
            # it would leave stray folders behind a misconfigured run.
            stream = open(path, "a+b")
        except OSError as error:
            # A read-only or missing history directory cannot be written
            # anyway; keep the previous single-process behaviour.
            logger.warning(f"Cannot open collector lock {path}: {error}")
            yield
            return
        with stream:
            if os.name == "nt":
                import msvcrt

                stream.seek(0)
                acquire = lambda: msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                unlock = lambda: msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                acquire = lambda: fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                unlock = lambda: fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            deadline = time.monotonic() + wait
            while True:
                try:
                    acquire()
                    break
                except OSError as error:
                    if time.monotonic() >= deadline:
                        raise CollectBusy("本机另一次采集尚未结束，请稍后重试。") from error
                    time.sleep(0.05)
            try:
                yield
            finally:
                unlock()
    finally:
        process_lock.release()


class CollectorConfig:
    """Configuration manager for Claude collector."""

    DEFAULT_CONFIG = {
        'enabled': True,
        'exclude_patterns': [],
        'max_file_size_mb': MAX_FILE_SIZE_MB,
        'collect_subagents': True,
        'max_offset_entries': 1000,
        # Optional background watcher (claude_daemon.py); off unless opted in.
        'daemon_enabled': False,
        'daemon_debounce_seconds': 5.0,
        'daemon_poll_seconds': 1.0,
        'daemon_interval_seconds': 300.0,
    }

    def __init__(self, config_path: Path = None):
        self.config_path = Path(config_path) if config_path is not None else CONFIG_PATH
        self.config = self._load_config()

    def _load_config(self) -> dict:
        """Load configuration from file, or use defaults."""
        if not self.config_path.exists():
            logger.debug(f"Config file not found: {self.config_path}, using defaults")
            return self.DEFAULT_CONFIG.copy()

        try:
            with open(self.config_path, 'r', encoding='utf-8') as f:
                user_config = json.load(f)
                if not isinstance(user_config, dict):
                    raise ValueError("Config must be a JSON object")

                # Merge with defaults
                config = self.DEFAULT_CONFIG.copy()
                config.update(user_config)

                # Validate
                self._validate_config(config)
                logger.debug(f"Loaded config from {self.config_path}")
                return config

        except (OSError, json.JSONDecodeError, ValueError) as e:
            logger.warning(f"Failed to load config: {e}, using defaults")
            return self.DEFAULT_CONFIG.copy()

    def _validate_config(self, config: dict):
        """Validate configuration values."""
        if not isinstance(config.get('enabled'), bool):
            raise ValueError("'enabled' must be boolean")

        if not isinstance(config.get('exclude_patterns'), list) or not all(
                isinstance(pattern, str) and pattern for pattern in config['exclude_patterns']):
            raise ValueError("'exclude_patterns' must be a list of non-empty strings")

        max_size = config.get('max_file_size_mb')
        if not isinstance(max_size, (int, float)) or max_size <= 0:
            raise ValueError("'max_file_size_mb' must be positive number")

        max_offsets = config.get('max_offset_entries')
        if not isinstance(max_offsets, int) or max_offsets < 0:
            raise ValueError("'max_offset_entries' must be non-negative integer")

        if not isinstance(config.get('daemon_enabled'), bool):
            raise ValueError("'daemon_enabled' must be boolean")

        limits = (
            ('daemon_debounce_seconds', 0.0, 600.0),
            ('daemon_poll_seconds', 0.2, 60.0),
            ('daemon_interval_seconds', 0.0, 86400.0),
        )
        for key, low, high in limits:
            value = config.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
                raise ValueError(f"'{key}' must be a number between {low} and {high}")

    def save(self) -> bool:
        """Atomically save the current configuration to file."""
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix=".claude-collector-", suffix=".tmp",
                                             dir=self.config_path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(self.config, f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                for attempt in range(6):
                    try:
                        os.replace(temporary, self.config_path)
                        temporary = None
                        break
                    except PermissionError:
                        if attempt == 5:
                            raise
                        time.sleep(0.025 * (attempt + 1))
            finally:
                if temporary is not None:
                    try:
                        os.unlink(temporary)
                    except OSError:
                        pass
            logger.info(f"Config saved to {self.config_path}")
            return True
        except OSError as e:
            logger.error(f"Failed to save config: {e}")
            return False

    def update(self, changes: dict) -> bool:
        """Validate and persist a partial configuration change.

        Raises ValueError when the merged configuration is invalid; the
        in-memory configuration is left untouched in that case.
        """
        if not isinstance(changes, dict) or not changes:
            raise ValueError("配置内容无效")
        unknown = sorted(set(changes) - set(self.DEFAULT_CONFIG))
        if unknown:
            raise ValueError(f"未知配置项: {', '.join(unknown)}")
        merged = self.config.copy()
        merged.update(changes)
        self._validate_config(merged)
        previous = self.config
        self.config = merged
        if not self.save():
            self.config = previous
            return False
        return True

    def __getitem__(self, key):
        return self.config[key]

    def get(self, key, default=None):
        return self.config.get(key, default)


class DiagnosticReport:
    """Generate diagnostic report for troubleshooting."""

    def __init__(self, claude_dir: Path, history_path: Path, config: CollectorConfig):
        self.claude_dir = claude_dir
        self.history_path = history_path
        self.config = config

    def generate(self) -> dict:
        """Generate comprehensive diagnostic report."""
        report = {
            'claude_directory': self._check_claude_dir(),
            'history_file': self._check_history(),
            'configuration': self._check_config(),
            'session_files': self._check_sessions(),
            'recommendations': []
        }

        # Generate recommendations based on findings
        if not report['claude_directory']['exists']:
            report['recommendations'].append(
                "Claude directory not found. Ensure Claude Code is installed and has been run at least once."
            )
        elif report['session_files']['total_files'] == 0:
            report['recommendations'].append(
                "No session files found. Start a Claude Code session to generate usage data."
            )

        if not report['history_file']['writable']:
            report['recommendations'].append(
                f"Cannot write to {self.history_path}. Check file permissions."
            )

        if report['session_files'].get('corrupted_files', 0) > 0:
            report['recommendations'].append(
                f"{report['session_files']['corrupted_files']} corrupted JSONL files found. "
                "Consider running with --reset-offsets to skip them."
            )

        return report

    def _check_claude_dir(self) -> dict:
        """Check Claude directory status."""
        exists = self.claude_dir.exists()
        projects_dir = self.claude_dir / "projects"
        projects_exists = projects_dir.exists() if exists else False

        return {
            'path': str(self.claude_dir),
            'exists': exists,
            'projects_exists': projects_exists,
        }

    def _check_history(self) -> dict:
        """Check history.json status."""
        exists = self.history_path.exists()
        writable = False
        valid = False
        size = 0

        if exists:
            try:
                size = self.history_path.stat().st_size
                # Test write access
                test_path = self.history_path.parent / f".test_write_{os.getpid()}"
                try:
                    test_path.touch()
                    test_path.unlink()
                    writable = True
                except OSError:
                    pass

                # Test JSON validity
                with open(self.history_path, 'r', encoding='utf-8-sig') as f:
                    data = json.load(f)
                    valid = isinstance(data, dict) and 'days' in data
            except (OSError, json.JSONDecodeError):
                pass
        else:
            # Check if parent directory is writable
            try:
                self.history_path.parent.mkdir(parents=True, exist_ok=True)
                writable = os.access(self.history_path.parent, os.W_OK)
            except OSError:
                pass

        return {
            'path': str(self.history_path),
            'exists': exists,
            'size_bytes': size,
            'writable': writable,
            'valid_json': valid,
        }

    def _check_config(self) -> dict:
        """Check configuration status."""
        return {
            'path': str(self.config.config_path),
            'exists': self.config.config_path.exists(),
            'enabled': self.config['enabled'],
            'exclude_patterns': self.config['exclude_patterns'],
            'max_file_size_mb': self.config['max_file_size_mb'],
            'daemon_enabled': self.config['daemon_enabled'],
            'daemon_debounce_seconds': self.config['daemon_debounce_seconds'],
            'daemon_poll_seconds': self.config['daemon_poll_seconds'],
            'daemon_interval_seconds': self.config['daemon_interval_seconds'],
        }

    def _check_sessions(self) -> dict:
        """Check session files statistics."""
        projects_dir = self.claude_dir / "projects"
        if not projects_dir.exists():
            return {
                'total_files': 0,
                'total_size_mb': 0,
                'oldest_session': None,
                'newest_session': None,
            }

        jsonl_files = list(projects_dir.rglob("*.jsonl"))
        total_size = 0
        oldest_time = None
        newest_time = None
        corrupted = 0

        for f in jsonl_files:
            try:
                stat = f.stat()
                total_size += stat.st_size
                mtime = stat.st_mtime

                if oldest_time is None or mtime < oldest_time:
                    oldest_time = mtime
                if newest_time is None or mtime > newest_time:
                    newest_time = mtime

                # Quick corruption check: try to parse first line
                with open(f, 'r', encoding='utf-8') as file:
                    first_line = file.readline().strip()
                    if first_line:
                        json.loads(first_line)
            except (OSError, json.JSONDecodeError):
                corrupted += 1

        return {
            'total_files': len(jsonl_files),
            'total_size_mb': round(total_size / 1024 / 1024, 2),
            'corrupted_files': corrupted,
            'oldest_session': datetime.fromtimestamp(oldest_time).isoformat() if oldest_time else None,
            'newest_session': datetime.fromtimestamp(newest_time).isoformat() if newest_time else None,
        }

    def print_report(self, report: dict):
        """Print formatted diagnostic report."""
        print("\n" + "=" * 60)
        print("Claude Code Collector - Diagnostic Report")
        print("=" * 60)

        # Claude Directory
        print("\n[Claude Directory]")
        cd = report['claude_directory']
        print(f"  Path: {cd['path']}")
        print(f"  Exists: {'YES' if cd['exists'] else 'NO'}")
        print(f"  Projects folder: {'YES' if cd['projects_exists'] else 'NO'}")

        # History File
        print("\n[History File]")
        hf = report['history_file']
        print(f"  Path: {hf['path']}")
        print(f"  Exists: {'YES' if hf['exists'] else 'NO'}")
        if hf['exists']:
            print(f"  Size: {hf['size_bytes']:,} bytes")
            print(f"  Valid JSON: {'YES' if hf['valid_json'] else 'NO'}")
        print(f"  Writable: {'YES' if hf['writable'] else 'NO'}")

        # Configuration
        print("\n[Configuration]")
        cfg = report['configuration']
        print(f"  Path: {cfg['path']}")
        print(f"  Exists: {'YES' if cfg['exists'] else 'NO (using defaults)'}")
        print(f"  Enabled: {cfg['enabled']}")
        print(f"  Max file size: {cfg['max_file_size_mb']} MB")
        if cfg['exclude_patterns']:
            print(f"  Exclude patterns: {', '.join(cfg['exclude_patterns'])}")
        print(f"  Background watcher: {'ON' if cfg['daemon_enabled'] else 'OFF'} "
              f"(debounce {cfg['daemon_debounce_seconds']}s, poll {cfg['daemon_poll_seconds']}s, "
              f"interval {cfg['daemon_interval_seconds']}s)")

        # Session Files
        print("\n[Session Files]")
        sf = report['session_files']
        print(f"  Total files: {sf['total_files']}")
        print(f"  Total size: {sf['total_size_mb']} MB")
        if sf['corrupted_files'] > 0:
            print(f"  Corrupted files: {sf['corrupted_files']} [WARNING]")
        if sf['oldest_session']:
            print(f"  Oldest session: {sf['oldest_session']}")
        if sf['newest_session']:
            print(f"  Newest session: {sf['newest_session']}")

        # Recommendations
        if report['recommendations']:
            print("\n[Recommendations]")
            for i, rec in enumerate(report['recommendations'], 1):
                print(f"  {i}. {rec}")

        print("\n" + "=" * 60)
        print()


class UsageEvent:
    """Parsed token usage event from Claude Code logs."""

    def __init__(self, timestamp: str, model: str, tokens: int, input_tokens: int,
                 output_tokens: int, cache_creation: int, cache_read: int):
        self.timestamp = timestamp
        self.model = model
        self.tokens = tokens
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cache_creation = cache_creation
        self.cache_read = cache_read

        # Validate token composition
        self._validate_tokens()

    def _validate_tokens(self):
        """Validate token counts follow Claude API rules.

        According to Anthropic API:
        - input_tokens: non-cached input tokens
        - cache_creation_input_tokens: tokens written to cache
        - cache_read_input_tokens: tokens read from cache (not counted in total)
        - output_tokens: response tokens
        - Total charged = input_tokens + cache_creation_input_tokens + output_tokens
        """
        # All values should be non-negative
        if any(v < 0 for v in [self.tokens, self.input_tokens, self.output_tokens,
                                self.cache_creation, self.cache_read]):
            logger.warning(f"Negative token count detected for {self.model}")
            return

        # Total should equal input + cache_creation + output
        expected_total = self.input_tokens + self.cache_creation + self.output_tokens
        if expected_total != self.tokens:
            logger.warning(
                f"Token mismatch for {self.model}: "
                f"total={self.tokens} but input({self.input_tokens}) + "
                f"cache_creation({self.cache_creation}) + output({self.output_tokens}) = {expected_total}"
            )

        # Note: cache_read can be much larger than a single request's input
        # because it represents cumulative cache hits across the conversation.
        # We don't validate its upper bound here.

    def get_date_utc(self) -> str:
        """Extract YYYY-MM-DD date from ISO 8601 timestamp."""
        dt = datetime.fromisoformat(self.timestamp.replace('Z', '+00:00'))
        return dt.strftime("%Y-%m-%d")

    def get_cached_input(self) -> int:
        """Return cache read tokens for detailed analytics."""
        return self.cache_read


class SessionScanner:
    """Discover Claude Code session JSONL files."""

    def __init__(self, base_path: Path, config: CollectorConfig = None):
        self.base_path = base_path
        self.config = config or CollectorConfig()

    def scan(self) -> List[Path]:
        """Recursively find all .jsonl files under projects directory."""
        if not self.base_path.exists():
            logger.warning(f"Claude projects directory not found: {self.base_path}")
            return []

        projects_dir = self.base_path / "projects"
        if not projects_dir.exists():
            logger.warning(f"Projects subdirectory not found: {projects_dir}")
            return []

        jsonl_files = []
        max_size_bytes = self.config['max_file_size_mb'] * 1024 * 1024
        exclude_patterns = self.config['exclude_patterns']

        try:
            # Find all .jsonl files recursively
            for jsonl_file in projects_dir.rglob("*.jsonl"):
                # Security: ensure path is under projects directory
                try:
                    jsonl_file.relative_to(projects_dir)
                except ValueError:
                    logger.warning(f"Skipping file outside projects directory: {jsonl_file}")
                    continue

                # Check exclusion patterns
                if self._is_excluded(jsonl_file, exclude_patterns):
                    logger.debug(f"Excluding {jsonl_file.name} (matches exclude pattern)")
                    continue

                # Check file size
                try:
                    file_size = jsonl_file.stat().st_size
                    if file_size > max_size_bytes:
                        logger.warning(f"Skipping large file {jsonl_file.name} ({file_size / 1024 / 1024:.1f} MB)")
                        continue
                except OSError:
                    logger.warning(f"Cannot stat {jsonl_file.name}, skipping")
                    continue

                jsonl_files.append(jsonl_file)
        except Exception as e:
            logger.error(f"Error scanning {projects_dir}: {e}")

        logger.info(f"Found {len(jsonl_files)} JSONL files")
        return jsonl_files

    def _is_excluded(self, path: Path, patterns: List[str]) -> bool:
        """Check if path matches any exclusion pattern."""
        path_str = str(path)
        for pattern in patterns:
            if fnmatch.fnmatch(path_str, pattern) or fnmatch.fnmatch(path.name, pattern):
                return True
        return False


class EventParser:
    """Parse Claude Code event logs and extract token usage."""

    def parse_file(self, file_path: Path, start_offset: int = 0) -> Tuple[List[UsageEvent], int, List[str]]:
        """
        Parse JSONL file from given byte offset.

        Returns:
            (events, next_offset, errors)
        """
        events = []
        errors = []
        next_offset = start_offset

        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                f.seek(start_offset)

                line_num = 0
                while True:
                    line = f.readline()
                    if not line:
                        break
                    if not line.endswith('\n'):
                        # Claude Code appends to session logs while they are
                        # being read; leave an incomplete trailing line for the
                        # next run instead of erroring on it or skipping it.
                        break
                    # Advance only past complete lines
                    next_offset = f.tell()
                    line_num += 1
                    line = line.strip()
                    if not line:
                        continue

                    try:
                        event = json.loads(line)
                        usage_event = self._extract_usage(event)
                        if usage_event:
                            events.append(usage_event)
                    except json.JSONDecodeError as e:
                        errors.append(f"{file_path.name}:{line_num}: JSON decode error: {e}")
                    except Exception as e:
                        errors.append(f"{file_path.name}:{line_num}: Parse error: {e}")

        except FileNotFoundError:
            errors.append(f"File not found: {file_path}")
        except OSError as e:
            errors.append(f"Cannot read {file_path}: {e}")

        return events, next_offset, errors

    def _extract_usage(self, event: dict) -> Optional[UsageEvent]:
        """Extract usage data from a single event."""
        # Only process assistant events with token usage
        if event.get('type') != 'assistant':
            return None

        message = event.get('message', {})
        usage = message.get('usage', {})

        if not usage:
            return None

        timestamp = event.get('timestamp')
        model = message.get('model') or event.get('requestedModel') or 'unknown'

        if not timestamp:
            return None

        # Extract token counts
        input_tokens = usage.get('input_tokens', 0) or 0
        cache_creation = usage.get('cache_creation_input_tokens', 0) or 0
        cache_read = usage.get('cache_read_input_tokens', 0) or 0
        output_tokens = usage.get('output_tokens', 0) or 0

        # Total tokens = input (non-cache) + cache_creation + output
        # Note: cache_read is not counted in total (it's reuse of cached)
        tokens = input_tokens + cache_creation + output_tokens

        return UsageEvent(
            timestamp=timestamp,
            model=model,
            tokens=tokens,
            input_tokens=input_tokens,  # Non-cached input tokens
            output_tokens=output_tokens,
            cache_creation=cache_creation,
            cache_read=cache_read
        )


class UsageAggregator:
    """Aggregate usage events by date and model."""

    def aggregate(self, events: List[UsageEvent]) -> Dict[str, Dict[str, dict]]:
        """
        Group usage events by (date, model) and sum tokens.

        Returns:
            {date: {model: {tokens, input, output, cached_input}}}
        """
        daily_usage = defaultdict(lambda: defaultdict(
            lambda: {'tokens': 0, 'input': 0, 'output': 0, 'cached_input': 0}
        ))

        for event in events:
            date = event.get_date_utc()
            model = event.model

            daily_usage[date][model]['tokens'] += event.tokens
            # input field stores total input (non-cache + cache_creation)
            daily_usage[date][model]['input'] += event.input_tokens + event.cache_creation
            daily_usage[date][model]['output'] += event.output_tokens
            daily_usage[date][model]['cached_input'] += event.get_cached_input()

        # Convert defaultdict to regular dict for JSON serialization
        return {date: dict(models) for date, models in daily_usage.items()}


class StateTracker:
    """Manage fileOffsets and modification times for incremental parsing."""

    def __init__(self, history: dict):
        self.history = history
        # Support both old format (int) and new format (dict with offset and mtime)
        raw_offsets = history.get('fileOffsets', {}).get(SOURCE_ID, {})
        self.offsets = {}

        # Normalize to new format: {path: {'offset': int, 'mtime': float}}
        for path, value in raw_offsets.items():
            if isinstance(value, int):
                # Old format: just offset
                self.offsets[path] = {'offset': value, 'mtime': None}
            elif isinstance(value, dict):
                # New format
                self.offsets[path] = value
            else:
                logger.warning(f"Invalid offset format for {path}, skipping")

        # With stored offsets, new events are incremental deltas and must be added
        # to existing daily totals; without them the scan is a full rebuild.
        self.had_offsets = bool(self.offsets)

    def get_offset(self, file_path: Path) -> int:
        """Get stored offset for a file, or 0 if first read."""
        normalized = self._normalize_path(file_path)
        entry = self.offsets.get(normalized, {})
        offset = entry.get('offset', 0) if isinstance(entry, dict) else 0

        # Handle file rotation: if stored offset > current file size, reset
        if self.is_rotated(file_path):
            try:
                current_size = file_path.stat().st_size
            except OSError:
                current_size = 0
            logger.warning(f"File {file_path.name} appears rotated (offset {offset} > size {current_size}), resetting")
            return 0

        return offset

    def is_rotated(self, file_path: Path) -> bool:
        """Return True if the stored offset lies beyond the current file size.

        This happens when a session log is truncated or replaced by a shorter
        file. The already-stored offset is then meaningless and the whole
        collection has to be rebuilt from offset 0.
        """
        normalized = self._normalize_path(file_path)
        entry = self.offsets.get(normalized)
        if not isinstance(entry, dict):
            return False
        offset = entry.get('offset', 0)
        if not isinstance(offset, int) or offset <= 0:
            return False
        try:
            return offset > file_path.stat().st_size
        except OSError:
            return False

    def should_scan_file(self, file_path: Path) -> bool:
        """Check if file should be scanned based on mtime and rotation."""
        normalized = self._normalize_path(file_path)
        entry = self.offsets.get(normalized)

        if entry is None:
            # New file, always scan
            return True

        stored_mtime = entry.get('mtime') if isinstance(entry, dict) else None
        if stored_mtime is None:
            # No mtime stored (old format), scan to be safe
            return True

        # A truncated/rotated file must be rescanned even if its mtime is old
        if self.is_rotated(file_path):
            return True

        try:
            current_mtime = file_path.stat().st_mtime
            # Scan if file was modified after last seen time
            # Use small epsilon to handle float precision issues
            return current_mtime > stored_mtime + 0.001
        except OSError:
            # Cannot stat file, skip it
            return False

    def update_offset(self, file_path: Path, new_offset: int):
        """Update stored offset and mtime for a file."""
        normalized = self._normalize_path(file_path)
        try:
            mtime = file_path.stat().st_mtime
        except OSError:
            mtime = None

        self.offsets[normalized] = {
            'offset': new_offset,
            'mtime': mtime
        }

    def get_all_offsets(self) -> Dict[str, dict]:
        """Get all offsets for persistence."""
        return self.offsets

    def cleanup_old_offsets(self, max_entries: int):
        """Prune offset entries for files that no longer exist.

        Offsets are deduplication state: re-scanning a file whose usage is
        already in history would count that usage again. Entries for files
        that still exist are therefore never evicted, even when their count
        exceeds ``max_entries``. Only entries whose file is gone are removed.
        """
        if len(self.offsets) <= max_entries:
            return

        missing = [path for path in self.offsets if not Path(path).exists()]
        for path in missing:
            del self.offsets[path]

        if missing:
            logger.info(f"Cleaned up {len(missing)} offsets for deleted files")
        if len(self.offsets) > max_entries:
            logger.warning(
                f"{len(self.offsets)} tracked files exceed max_offset_entries ({max_entries}); "
                "keeping offsets for existing files to avoid double counting"
            )

    @staticmethod
    def _normalize_path(path: Path) -> str:
        """Normalize path for Windows case-insensitivity."""
        return os.path.normcase(os.path.normpath(str(path.absolute())))


class HistoryManager:
    """Atomic read/merge/write operations on history.json."""

    def __init__(self, history_path: Path):
        self.history_path = history_path

    def read(self) -> dict:
        """Read existing history.json or return empty structure."""
        if not self.history_path.exists():
            logger.info(f"History file not found, will create: {self.history_path}")
            return {'days': {}}

        try:
            with open(self.history_path, 'r', encoding='utf-8-sig') as f:
                history = json.load(f)
                if not isinstance(history, dict):
                    raise ValueError("History is not a JSON object")
                if 'days' not in history:
                    history['days'] = {}
                return history
        except FileNotFoundError:
            return {'days': {}}
        except (OSError, ValueError, json.JSONDecodeError) as e:
            logger.error(f"Cannot read history.json: {e}")
            return {'days': {}}

    def merge(self, history: dict, daily_usage: Dict[str, Dict[str, dict]], offsets: Dict[str, int],
              accumulate: bool = False) -> dict:
        """
        Merge claude-code usage into history, preserving other sources.

        Strategy: replace claude-code data for each date on a full rebuild, or
        add incremental deltas to existing totals when offsets already existed.
        """
        merged = history.copy()
        days = merged.setdefault('days', {})

        for date, models in daily_usage.items():
            date_sources = days.setdefault(date, {})
            if not accumulate or not isinstance(date_sources.get(SOURCE_ID), dict):
                date_sources[SOURCE_ID] = models
                continue
            existing = date_sources[SOURCE_ID]
            for model, values in models.items():
                if not isinstance(existing.get(model), dict):
                    existing[model] = values
                    continue
                for key in ('tokens', 'input', 'output', 'cached_input'):
                    existing[model][key] = existing[model].get(key, 0) + values.get(key, 0)

        # Update fileOffsets
        file_offsets = merged.setdefault('fileOffsets', {})
        file_offsets[SOURCE_ID] = offsets

        # Update lastUpdated timestamp (milliseconds)
        merged['lastUpdated'] = int(datetime.now(timezone.utc).timestamp() * 1000)

        return merged

    def write_atomic(self, history: dict):
        """Write history.json atomically using temp file + rename."""
        # Ensure parent directory exists
        self.history_path.parent.mkdir(parents=True, exist_ok=True)

        # Write to temp file in same directory
        fd, temp_path = tempfile.mkstemp(
            suffix='.tmp',
            prefix='.history_',
            dir=self.history_path.parent,
            text=True
        )

        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(history, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())

            # Atomic replace. On Windows a reader holding history.json open
            # (the dashboard, an editor, a backup tool) blocks it briefly.
            for attempt in range(6):
                try:
                    os.replace(temp_path, self.history_path)
                    break
                except PermissionError:
                    if attempt == 5:
                        raise
                    time.sleep(0.025 * (attempt + 1))
            temp_path = None
            logger.info(f"History updated: {self.history_path}")

        except Exception as e:
            # Clean up temp file on error
            if temp_path is not None:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
            raise RuntimeError(f"Failed to write history.json: {e}")


class ClaudeCollector:
    """Main collector orchestrator."""

    def __init__(self, claude_dir: Path, history_path: Path, config: CollectorConfig = None, dry_run: bool = False):
        self.claude_dir = claude_dir
        self.history_path = history_path
        self.config = config or CollectorConfig()
        self.dry_run = dry_run

        self.scanner = SessionScanner(claude_dir, self.config)
        self.parser = EventParser()
        self.aggregator = UsageAggregator()
        self.history_manager = HistoryManager(history_path)

    def run(self) -> dict:
        """Execute collection cycle."""
        logger.info("Starting Claude Code usage collection")
        with collect_lock(self.history_path):
            return self._collect()

    def _collect(self) -> dict:
        """Read, parse and merge while the caller holds the collect lock."""
        # Read existing history
        history = self.history_manager.read()
        state_tracker = StateTracker(history)

        # Discover session files
        all_session_files = self.scanner.scan()
        if not all_session_files:
            logger.warning("No session files found")
            return {'files_processed': 0, 'tokens_collected': 0, 'errors': [], 'files_skipped': 0}

        # Detect rotation/truncation before choosing a scan strategy. A rotated
        # file invalidates the incremental state: the replaced content may be
        # gone, so the only consistent result is a full rebuild of the
        # claude-code data from every session file, starting at offset 0.
        rotated_files = [f for f in all_session_files if state_tracker.is_rotated(f)]
        rebuild = bool(rotated_files)

        session_files = []
        files_skipped = 0
        if rebuild:
            logger.warning(
                f"Detected {len(rotated_files)} rotated/truncated session file(s); "
                "rebuilding claude-code usage from scratch"
            )
            session_files = list(all_session_files)
        else:
            # Smart incremental scan: only process changed files
            for file_path in all_session_files:
                if state_tracker.should_scan_file(file_path):
                    session_files.append(file_path)
                else:
                    files_skipped += 1
                    logger.debug(f"Skipping unchanged file: {file_path.name}")

        if files_skipped > 0:
            logger.info(f"Skipped {files_skipped} unchanged files (smart incremental scan)")

        if not session_files:
            logger.info("No new or modified files to process")
            return {'files_processed': 0, 'tokens_collected': 0, 'errors': [], 'files_skipped': files_skipped}

        # Parse each file incrementally (or from the start on a rebuild)
        all_events = []
        all_errors = []
        files_processed = 0

        for file_path in session_files:
            start_offset = 0 if rebuild else state_tracker.get_offset(file_path)
            logger.debug(f"Parsing {file_path.name} from offset {start_offset}")

            events, next_offset, errors = self.parser.parse_file(file_path, start_offset)

            if events:
                all_events.extend(events)
                files_processed += 1
                logger.debug(f"  → {len(events)} usage events")

            # Always update offset and mtime, even if no new events
            state_tracker.update_offset(file_path, next_offset)

            if errors:
                all_errors.extend(errors)

        # Cleanup old offsets if needed
        max_offsets = self.config.get('max_offset_entries', 1000)
        state_tracker.cleanup_old_offsets(max_offsets)

        # Aggregate by date and model
        daily_usage = self.aggregator.aggregate(all_events)
        total_tokens = sum(
            sum(model['tokens'] for model in models.values())
            for models in daily_usage.values()
        )

        logger.info(f"Collected {total_tokens:,} tokens from {files_processed} files")
        for date in sorted(daily_usage.keys()):
            models_summary = ', '.join(f"{model}: {data['tokens']:,}" for model, data in daily_usage[date].items())
            logger.info(f"  {date}: {models_summary}")

        if all_errors:
            logger.warning(f"Encountered {len(all_errors)} errors")
            for error in all_errors[:10]:  # Log first 10 errors
                logger.warning(f"  {error}")

        # Write updated history (unless dry-run)
        if not self.dry_run:
            # A rebuild replaces claude-code daily data; otherwise new events are
            # incremental deltas added to the existing totals (if offsets existed).
            accumulate = state_tracker.had_offsets and not rebuild
            merged = self.history_manager.merge(history, daily_usage, state_tracker.get_all_offsets(),
                                                accumulate=accumulate)
            self.history_manager.write_atomic(merged)
        else:
            logger.info("DRY RUN: not writing to history.json")

        return {
            'files_processed': files_processed,
            'files_skipped': files_skipped,
            'tokens_collected': total_tokens,
            'errors': all_errors,
            'daily_usage': daily_usage
        }


def main():
    """CLI entry point."""
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true', help='Show what would be collected without writing')
    parser.add_argument('--verbose', '-v', action='store_true', help='Enable debug logging')
    parser.add_argument('--claude-dir', type=Path, default=CLAUDE_DIR, help='Claude directory (default: ~/.claude)')
    parser.add_argument('--history', type=Path, default=HISTORY_PATH, help='history.json path')
    parser.add_argument('--diagnose', action='store_true', help='Run diagnostic report and exit')
    parser.add_argument('--reset-offsets', action='store_true', help='Reset file offsets and re-collect from start')
    parser.add_argument('--config', type=Path, default=CONFIG_PATH, help='Config file path')
    parser.add_argument('--daemon', action='store_true',
                        help='Watch session logs in the background and collect incrementally')
    args = parser.parse_args()

    if args.daemon:
        # Imported lazily: claude_daemon imports this module for its classes.
        import claude_daemon

        return claude_daemon.main([
            '--claude-dir', str(args.claude_dir),
            '--history', str(args.history),
            '--config', str(args.config),
        ] + (['--verbose'] if args.verbose else []))

    # Setup logging
    level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format='%(asctime)s [%(levelname)s] %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    )

    # Load configuration
    config = CollectorConfig(args.config)

    # Check if collector is enabled
    if not config['enabled']:
        logger.info("Collector is disabled in configuration")
        return 0

    # Run diagnostic mode
    if args.diagnose:
        diagnostic = DiagnosticReport(args.claude_dir, args.history, config)
        report = diagnostic.generate()
        diagnostic.print_report(report)
        return 0

    # Reset offsets if requested
    if args.reset_offsets:
        try:
            history_manager = HistoryManager(args.history)
            history = history_manager.read()
            if 'fileOffsets' in history and SOURCE_ID in history['fileOffsets']:
                del history['fileOffsets'][SOURCE_ID]
                history_manager.write_atomic(history)
                logger.info("File offsets reset successfully")
            else:
                logger.info("No offsets to reset")
            return 0
        except Exception as e:
            logger.error(f"Failed to reset offsets: {e}")
            return 1

    # Run collector
    collector = ClaudeCollector(args.claude_dir, args.history, config, dry_run=args.dry_run)
    try:
        result = collector.run()
        print(f"\n[OK] Processed {result['files_processed']} files, collected {result['tokens_collected']:,} tokens")
        if result['errors']:
            print(f"[WARNING] {len(result['errors'])} errors encountered (see log)")
            return 1
        return 0
    except Exception as e:
        logger.error(f"Collection failed: {e}", exc_info=True)
        return 1


if __name__ == '__main__':
    sys.exit(main())
