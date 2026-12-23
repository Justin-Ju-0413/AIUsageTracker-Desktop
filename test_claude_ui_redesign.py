#!/usr/bin/env python3
"""Test Claude Collector UI Redesign - Feature Validation"""

import json
import os

def test_html_structure():
    """Validate HTML structure of new UI."""
    print("Testing HTML structure...")

    with open('overlay/dashboard.html', 'r', encoding='utf-8') as f:
        content = f.read()

    # Check for new components
    checks = {
        'Status Cards': 'claude-card-primary',
        'Files Card': 'claude-card-info',
        'Tokens Card': 'claude-card-success',
        'Collect Button': 'claude-collect-new',
        'Diagnose Button': 'claude-diagnose-new',
        'Config Button': 'claude-config-btn',
        'History List': 'claude-history-list',
        'Stats Chart': 'claude-stats-chart',
        'Config Panel': 'claude-config-panel',
        'Success Message': 'claude-message-success',
        'Error Message': 'claude-message-error',
        'Claude Tab': 'prefs-claude-tab',
        'Claude Section': 'prefs-claude',
    }

    passed = 0
    for name, element_id in checks.items():
        if element_id in content:
            print(f"  [OK] {name}")
            passed += 1
        else:
            print(f"  [FAIL] {name} - '{element_id}' not found")

    print(f"\nHTML Structure: {passed}/{len(checks)} checks passed\n")
    return passed == len(checks)


def test_css_styles():
    """Validate CSS styles for new components."""
    print("Testing CSS styles...")

    with open('overlay/dashboard.html', 'r', encoding='utf-8') as f:
        content = f.read()

    styles = [
        '.claude-dashboard',
        '.claude-cards',
        '.claude-card',
        '.claude-btn',
        '.claude-btn-primary',
        '.claude-history',
        '.claude-history-item',
        '.claude-config-panel',
        '.claude-toggle',
        '.claude-message',
        '@keyframes slideIn',
        '@media(max-width:600px)',
    ]

    passed = 0
    for style in styles:
        if style in content:
            print(f"  [OK] {style}")
            passed += 1
        else:
            print(f"  [FAIL] {style} not found")

    print(f"\nCSS Styles: {passed}/{len(styles)} checks passed\n")
    return passed == len(styles)


def test_javascript_functions():
    """Validate JavaScript functionality."""
    print("Testing JavaScript functions...")

    with open('overlay/dashboard.html', 'r', encoding='utf-8') as f:
        content = f.read()

    functions = [
        'claudeState',
        'updateStatus',
        'updateTokenStats',
        'loadHistory',
        'saveHistory',
        'addHistoryEntry',
        'renderHistory',
        'runCollection',
        'runDiagnose',
        'toggleConfigPanel',
        'saveConfig',
        'resetConfig',
    ]

    passed = 0
    for func in functions:
        if func in content:
            print(f"  [OK] {func}")
            passed += 1
        else:
            print(f"  [FAIL] {func} not found")

    print(f"\nJavaScript: {passed}/{len(functions)} checks passed\n")
    return passed == len(functions)


def test_features():
    """Test feature completeness."""
    print("Testing feature completeness...")

    with open('overlay/dashboard.html', 'r', encoding='utf-8') as f:
        content = f.read()

    features = {
        'Status Cards': 'claude-card-value',
        'History Tracking': 'localStorage',
        'Config Management': 'claude-config-enabled',
        'Animated Messages': '@keyframes slideIn',
        'Responsive Design': '@media(max-width:600px)',
        'Tab Integration': 'prefs-claude-tab',
        'Button Icons': 'claude-btn-icon',
        'Loading States': '⏳',
    }

    passed = 0
    for name, marker in features.items():
        if marker in content:
            print(f"  [OK] {name}")
            passed += 1
        else:
            print(f"  [FAIL] {name} - '{marker}' not found")

    print(f"\nFeatures: {passed}/{len(features)} checks passed\n")
    return passed == len(features)


def test_documentation():
    """Validate documentation."""
    print("Testing documentation...")

    if not os.path.exists('docs/claude-ui-redesign.md'):
        print("  [FAIL] claude-ui-redesign.md not found")
        return False

    with open('docs/claude-ui-redesign.md', 'r', encoding='utf-8') as f:
        content = f.read()

    sections = [
        '## 设计概述',
        '## 主要改进',
        '## UI 组件详解',
        '## 技术实现',
        '## 响应式设计',
        '## 未来扩展',
    ]

    passed = 0
    for section in sections:
        if section in content:
            print(f"  [OK] {section}")
            passed += 1
        else:
            print(f"  [FAIL] {section} not found")

    print(f"\nDocumentation: {passed}/{len(sections)} sections found\n")
    return passed == len(sections)


def main():
    print("=" * 60)
    print("Claude Collector UI Redesign - Validation Test")
    print("=" * 60 + "\n")

    # Run from the script's directory so relative paths work from any cwd
    os.chdir(os.path.dirname(os.path.abspath(__file__)))

    results = {
        'HTML Structure': test_html_structure(),
        'CSS Styles': test_css_styles(),
        'JavaScript Functions': test_javascript_functions(),
        'Features': test_features(),
        'Documentation': test_documentation(),
    }

    print("=" * 60)
    print("Summary:")
    print("=" * 60)

    for name, passed in results.items():
        status = '[OK]' if passed else '[FAIL]'
        print(f"{status} {name}")

    all_passed = all(results.values())

    print("\n" + "=" * 60)
    if all_passed:
        print("All tests passed!")
    else:
        print("Some tests failed.")
    print("=" * 60)

    return 0 if all_passed else 1


if __name__ == '__main__':
    exit(main())
