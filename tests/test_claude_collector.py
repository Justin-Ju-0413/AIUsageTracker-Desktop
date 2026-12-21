"""Test Claude Code collector functionality."""
import json
import sys
from pathlib import Path

# Test paths
HISTORY = Path(r"C:\Users\16084\AppData\Roaming\token-usage-widget\history.json")

# ASCII-safe symbols for Windows console
OK = "[OK]"
FAIL = "[FAIL]"

def test_history_structure():
    """Verify history.json has correct structure."""
    print("Testing history.json structure...")

    if not HISTORY.exists():
        print(f"  [FAIL] history.json not found at {HISTORY}")
        return False

    with open(HISTORY, encoding='utf-8') as f:
        history = json.load(f)

    # Check required fields
    if 'days' not in history:
        print("  [FAIL] Missing 'days' field")
        return False

    if 'lastUpdated' not in history:
        print("  [FAIL] Missing 'lastUpdated' field")
        return False

    if 'fileOffsets' not in history:
        print("  [FAIL] Missing 'fileOffsets' field")
        return False

    print("  [OK] Structure valid")
    return True


def test_claude_data():
    """Verify claude-code source exists and has data."""
    print("\nTesting claude-code data...")

    with open(HISTORY, encoding='utf-8') as f:
        history = json.load(f)

    days = history.get('days', {})
    claude_found = False
    total_tokens = 0
    date_count = 0

    for date, sources in days.items():
        if 'claude-code' in sources:
            claude_found = True
            date_count += 1
            models = sources['claude-code']
            for model, measurement in models.items():
                tokens = measurement.get('tokens', 0)
                total_tokens += tokens
                print(f"  {date}: {model} = {tokens:,} tokens")

    if not claude_found:
        print("  [FAIL] No claude-code source found")
        return False

    print(f"\n  [OK] Found {date_count} days with Claude data")
    print(f"  [OK] Total: {total_tokens:,} tokens")
    return True


def test_file_offsets():
    """Verify fileOffsets for claude-code are present."""
    print("\nTesting fileOffsets...")

    with open(HISTORY, encoding='utf-8') as f:
        history = json.load(f)

    offsets = history.get('fileOffsets', {}).get('claude-code', {})

    if not offsets:
        print("  [FAIL] No fileOffsets for claude-code")
        return False

    print(f"  [OK] Tracking {len(offsets)} files")
    for path, offset in list(offsets.items())[:3]:
        print(f"    {Path(path).name}: offset {offset}")

    return True


def test_model_names():
    """Verify model names are stored correctly."""
    print("\nTesting model names...")

    with open(HISTORY, encoding='utf-8') as f:
        history = json.load(f)

    models_found = set()
    for date, sources in history.get('days', {}).items():
        if 'claude-code' in sources:
            for model in sources['claude-code'].keys():
                models_found.add(model)

    if not models_found:
        print("  [FAIL] No models found")
        return False

    print(f"  [OK] Found {len(models_found)} unique models:")
    for model in sorted(models_found):
        print(f"    - {model}")

    return True


def test_token_breakdown():
    """Verify token breakdown (input/output) is present."""
    print("\nTesting token breakdown...")

    with open(HISTORY, encoding='utf-8') as f:
        history = json.load(f)

    has_breakdown = False
    for date, sources in history.get('days', {}).items():
        if 'claude-code' in sources:
            for model, measurement in sources['claude-code'].items():
                if 'input' in measurement and 'output' in measurement:
                    has_breakdown = True
                    tokens = measurement['tokens']
                    input_tok = measurement['input']
                    output_tok = measurement['output']
                    print(f"  {date} {model}:")
                    print(f"    Total: {tokens:,} = Input: {input_tok:,} + Output: {output_tok:,}")
                    break
        if has_breakdown:
            break

    if not has_breakdown:
        print("  [FAIL] No input/output breakdown found")
        return False

    print("  [OK] Token breakdown present")
    return True


def main():
    """Run all tests."""
    print("=" * 60)
    print("Claude Code Collector Test Suite")
    print("=" * 60)

    tests = [
        test_history_structure,
        test_claude_data,
        test_file_offsets,
        test_model_names,
        test_token_breakdown,
    ]

    results = []
    for test in tests:
        try:
            results.append(test())
        except Exception as e:
            print(f"  [FAIL] Test failed with exception: {e}")
            results.append(False)

    print("\n" + "=" * 60)
    passed = sum(results)
    total = len(results)
    print(f"Results: {passed}/{total} tests passed")

    if passed == total:
        print("\n[OK] All tests passed!")
        return 0
    else:
        print(f"\n[FAIL] {total - passed} test(s) failed")
        return 1


if __name__ == '__main__':
    sys.exit(main())
