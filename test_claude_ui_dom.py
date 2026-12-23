#!/usr/bin/env python3
"""Automated DOM and CSS validation for Claude UI redesign."""

import os
from html.parser import HTMLParser

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))

class ClaudeUIValidator(HTMLParser):
    def __init__(self):
        super().__init__()
        self.results = {
            'status_cards': 0,
            'action_buttons': 0,
            'history_section': False,
            'config_panel': False,
            'claude_tab': False,
            'styles_found': [],
            'errors': []
        }
        self.in_style = False
        self.style_content = ''

    def handle_starttag(self, tag, attrs):
        attrs_dict = dict(attrs)

        # Check for status cards (exact class token, not sub-elements like claude-card-icon)
        if 'class' in attrs_dict:
            classes = attrs_dict['class']
            if 'claude-card' in classes.split():
                self.results['status_cards'] += 1

        # Check for specific IDs
        if 'id' in attrs_dict:
            elem_id = attrs_dict['id']
            if elem_id == 'claude-collect-new':
                self.results['action_buttons'] += 1
            elif elem_id == 'claude-diagnose-new':
                self.results['action_buttons'] += 1
            elif elem_id == 'claude-config-btn':
                self.results['action_buttons'] += 1
            elif elem_id == 'claude-history-list':
                self.results['history_section'] = True
            elif elem_id == 'claude-config-panel':
                self.results['config_panel'] = True
            elif elem_id == 'prefs-claude-tab':
                self.results['claude_tab'] = True

        # Track style tag
        if tag == 'style':
            self.in_style = True

    def handle_data(self, data):
        if self.in_style:
            self.style_content += data

    def handle_endtag(self, tag):
        if tag == 'style':
            self.in_style = False

    def validate_styles(self):
        """Check for required CSS classes."""
        required_styles = [
            '.claude-dashboard',
            '.claude-cards',
            '.claude-card',
            '.claude-btn',
            '.claude-btn-primary',
            '.claude-history',
            '.claude-config-panel',
            '.claude-toggle',
            '.claude-message',
            '@keyframes slideIn',
            '@media(max-width:600px)',
        ]

        for style in required_styles:
            if style in self.style_content:
                self.results['styles_found'].append(style)
            else:
                self.results['errors'].append(f"Missing style: {style}")

    def report(self):
        """Generate validation report."""
        print("=" * 60)
        print("Claude UI Redesign - DOM Validation Report")
        print("=" * 60 + "\n")

        # Status cards
        if self.results['status_cards'] == 3:
            print(f"[OK] Status cards: {self.results['status_cards']}/3")
        else:
            print(f"[FAIL] Status cards: {self.results['status_cards']}/3 (expected 3)")

        # Action buttons
        if self.results['action_buttons'] == 3:
            print(f"[OK] Action buttons: {self.results['action_buttons']}/3")
        else:
            print(f"[FAIL] Action buttons: {self.results['action_buttons']}/3 (expected 3)")

        # Other elements
        checks = [
            ('History section', self.results['history_section']),
            ('Config panel', self.results['config_panel']),
            ('Claude tab', self.results['claude_tab']),
        ]

        for name, present in checks:
            status = "[OK]" if present else "[FAIL]"
            print(f"{status} {name}: {'Present' if present else 'Missing'}")

        # CSS styles
        print(f"\n[OK] CSS styles: {len(self.results['styles_found'])}/11")
        for style in self.results['styles_found']:
            print(f"  + {style}")

        # Errors
        if self.results['errors']:
            print("\n[ERRORS]")
            for error in self.results['errors']:
                print(f"  - {error}")

        # Summary
        total_checks = 5 + len(self.results['styles_found'])
        passed = (
            (1 if self.results['status_cards'] == 3 else 0) +
            (1 if self.results['action_buttons'] == 3 else 0) +
            sum(1 for _, v in checks if v) +
            len(self.results['styles_found'])
        )

        print("\n" + "=" * 60)
        print(f"Summary: {passed}/{total_checks + len(self.results['errors'])} checks passed")
        print("=" * 60)

        return len(self.results['errors']) == 0 and passed == total_checks


def main():
    # Read dashboard.html (path relative to this script, not the current directory)
    dashboard_path = os.path.join(REPO_ROOT, 'overlay', 'dashboard.html')
    with open(dashboard_path, 'r', encoding='utf-8') as f:
        html_content = f.read()

    # Parse and validate
    validator = ClaudeUIValidator()
    validator.feed(html_content)
    validator.validate_styles()

    # Generate report
    success = validator.report()

    return 0 if success else 1


if __name__ == '__main__':
    import sys
    sys.exit(main())
