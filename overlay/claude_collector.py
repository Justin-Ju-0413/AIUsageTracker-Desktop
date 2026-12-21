"""Claude Code usage collector bridge for AIUsageTracker.

Reads token usage from ~/.claude/projects/*.jsonl event logs and writes
aggregated daily usage to history.json with source_id "claude-code".

Usage:
    python claude_collector.py          # collect and merge
    python claude_collector.py --dry-run # show what would be collected
    python claude_collector.py --verbose # detailed logging
"""
import json
import logging
import os
import sys
import tempfile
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
SOURCE_ID = "claude-code"

# Logging
logger = logging.getLogger("claude_collector")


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

    def get_date_utc(self) -> str:
        """Extract YYYY-MM-DD date from ISO 8601 timestamp."""
        dt = datetime.fromisoformat(self.timestamp.replace('Z', '+00:00'))
        return dt.strftime("%Y-%m-%d")


class SessionScanner:
    """Discover Claude Code session JSONL files."""

    def __init__(self, base_path: Path):
        self.base_path = base_path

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
        try:
            # Find all .jsonl files recursively
            for jsonl_file in projects_dir.rglob("*.jsonl"):
                # Security: ensure path is under projects directory
                try:
                    jsonl_file.relative_to(projects_dir)
                    jsonl_files.append(jsonl_file)
                except ValueError:
                    logger.warning(f"Skipping file outside projects directory: {jsonl_file}")
        except Exception as e:
            logger.error(f"Error scanning {projects_dir}: {e}")

        logger.info(f"Found {len(jsonl_files)} JSONL files")
        return jsonl_files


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

                for line_num, line in enumerate(f, start=1):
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

                next_offset = f.tell()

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
            input_tokens=input_tokens + cache_creation,  # Total input including cache creation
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
            {date: {model: {tokens, input, output}}}
        """
        daily_usage = defaultdict(lambda: defaultdict(lambda: {'tokens': 0, 'input': 0, 'output': 0}))

        for event in events:
            date = event.get_date_utc()
            model = event.model

            daily_usage[date][model]['tokens'] += event.tokens
            daily_usage[date][model]['input'] += event.input_tokens
            daily_usage[date][model]['output'] += event.output_tokens

        # Convert defaultdict to regular dict for JSON serialization
        return {date: dict(models) for date, models in daily_usage.items()}


class StateTracker:
    """Manage fileOffsets for incremental parsing."""

    def __init__(self, history: dict):
        self.history = history
        self.offsets = history.get('fileOffsets', {}).get(SOURCE_ID, {})

    def get_offset(self, file_path: Path) -> int:
        """Get stored offset for a file, or 0 if first read."""
        normalized = self._normalize_path(file_path)
        offset = self.offsets.get(normalized, 0)

        # Handle file rotation: if stored offset > current file size, reset
        try:
            current_size = file_path.stat().st_size
            if offset > current_size:
                logger.warning(f"File {file_path.name} appears rotated (offset {offset} > size {current_size}), resetting")
                return 0
        except OSError:
            pass

        return offset

    def update_offset(self, file_path: Path, new_offset: int):
        """Update stored offset for a file."""
        normalized = self._normalize_path(file_path)
        self.offsets[normalized] = new_offset

    def get_all_offsets(self) -> Dict[str, int]:
        """Get all offsets for persistence."""
        return self.offsets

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

    def merge(self, history: dict, daily_usage: Dict[str, Dict[str, dict]], offsets: Dict[str, int]) -> dict:
        """
        Merge claude-code usage into history, preserving other sources.

        Strategy: Replace claude-code data for each date, keep other sources intact.
        """
        merged = history.copy()
        days = merged.setdefault('days', {})

        for date, models in daily_usage.items():
            date_sources = days.setdefault(date, {})
            # Replace claude-code data for this date
            date_sources[SOURCE_ID] = models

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

            # Atomic replace
            os.replace(temp_path, self.history_path)
            logger.info(f"History updated: {self.history_path}")

        except Exception as e:
            # Clean up temp file on error
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise RuntimeError(f"Failed to write history.json: {e}")


class ClaudeCollector:
    """Main collector orchestrator."""

    def __init__(self, claude_dir: Path, history_path: Path, dry_run: bool = False):
        self.claude_dir = claude_dir
        self.history_path = history_path
        self.dry_run = dry_run

        self.scanner = SessionScanner(claude_dir)
        self.parser = EventParser()
        self.aggregator = UsageAggregator()
        self.history_manager = HistoryManager(history_path)

    def run(self) -> dict:
        """Execute collection cycle."""
        logger.info("Starting Claude Code usage collection")

        # Read existing history
        history = self.history_manager.read()
        state_tracker = StateTracker(history)

        # Discover session files
        session_files = self.scanner.scan()
        if not session_files:
            logger.warning("No session files found")
            return {'files_processed': 0, 'tokens_collected': 0, 'errors': []}

        # Parse each file incrementally
        all_events = []
        all_errors = []
        files_processed = 0

        for file_path in session_files:
            start_offset = state_tracker.get_offset(file_path)
            logger.debug(f"Parsing {file_path.name} from offset {start_offset}")

            events, next_offset, errors = self.parser.parse_file(file_path, start_offset)

            if events:
                all_events.extend(events)
                state_tracker.update_offset(file_path, next_offset)
                files_processed += 1
                logger.debug(f"  → {len(events)} usage events")

            if errors:
                all_errors.extend(errors)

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
            merged = self.history_manager.merge(history, daily_usage, state_tracker.get_all_offsets())
            self.history_manager.write_atomic(merged)
        else:
            logger.info("DRY RUN: not writing to history.json")

        return {
            'files_processed': files_processed,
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
    args = parser.parse_args()

    # Setup logging
    level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format='%(asctime)s [%(levelname)s] %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    )

    # Run collector
    collector = ClaudeCollector(args.claude_dir, args.history, dry_run=args.dry_run)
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
