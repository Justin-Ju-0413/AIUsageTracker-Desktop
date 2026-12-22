#!/usr/bin/env python3
"""Test Claude collector UI integration."""

import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'overlay'))

from claude_collector import ClaudeCollector, CollectorConfig, DiagnosticReport
from claude_collector import CLAUDE_DIR, HISTORY_PATH

def test_status_api():
    """Test /claude-collector/status endpoint logic."""
    print("Testing status API...")

    config = CollectorConfig()
    diagnostic = DiagnosticReport(CLAUDE_DIR, HISTORY_PATH, config)
    report = diagnostic.generate()

    # Simplify for UI
    status = {
        "enabled": config['enabled'],
        "claude_exists": report['claude_directory']['exists'],
        "projects_exists": report['claude_directory']['projects_exists'],
        "history_writable": report['history_file']['writable'],
        "total_files": report['session_files']['total_files'],
        "total_size_mb": report['session_files']['total_size_mb'],
        "newest_session": report['session_files']['newest_session'],
        "recommendations": report['recommendations'],
    }

    print(f"  Enabled: {status['enabled']}")
    print(f"  Claude exists: {status['claude_exists']}")
    print(f"  Projects exists: {status['projects_exists']}")
    print(f"  History writable: {status['history_writable']}")
    print(f"  Total files: {status['total_files']}")
    print(f"  Total size: {status['total_size_mb']:.2f} MB")
    print(f"  Newest: {status['newest_session']}")
    print(f"  Recommendations: {status['recommendations']}")
    print("[OK] Status API works\n")
    return status

def test_collect_api():
    """Test /claude-collector/collect endpoint logic."""
    print("Testing collect API...")

    config = CollectorConfig()
    if not config['enabled']:
        print("  [WARN] Collector disabled in config")
        return None

    collector = ClaudeCollector(CLAUDE_DIR, HISTORY_PATH, config, dry_run=True)
    result = collector.run()

    response = {
        "ok": True,
        "files_processed": result['files_processed'],
        "files_skipped": result.get('files_skipped', 0),
        "tokens_collected": result['tokens_collected'],
        "errors": result['errors'][:5] if result['errors'] else [],
    }

    print(f"  Files processed: {response['files_processed']}")
    print(f"  Files skipped: {response['files_skipped']}")
    print(f"  Tokens collected: {response['tokens_collected']:,}")
    print(f"  Errors: {len(result['errors'])}")
    print("[OK] Collect API works\n")
    return response

if __name__ == '__main__':
    print("=" * 60)
    print("Claude Collector UI Integration Test")
    print("=" * 60 + "\n")

    try:
        status = test_status_api()
        result = test_collect_api()

        print("=" * 60)
        print("All tests passed!")
        print("=" * 60)
    except Exception as e:
        print(f"\n[FAIL] Test failed: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
