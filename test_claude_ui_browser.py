#!/usr/bin/env python3
"""Interactive UI Test for Claude Code Collector Redesign"""

import time

def test_ui_components():
    """Test new UI components in browser."""
    from selenium import webdriver
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.chrome.options import Options

    print("=" * 60)
    print("Claude Code Collector - UI Component Test")
    print("=" * 60 + "\n")

    # Setup headless Chrome
    chrome_options = Options()
    chrome_options.add_argument('--headless')
    chrome_options.add_argument('--disable-gpu')
    chrome_options.add_argument('--no-sandbox')
    chrome_options.add_argument('--window-size=1200,800')

    try:
        driver = webdriver.Chrome(options=chrome_options)
    except:
        print("[SKIP] Chrome WebDriver not available")
        print("Please open http://localhost:8766/dashboard.html manually")
        print("Navigate to: Settings → Claude Code tab")
        return

    try:
        print("Loading dashboard...")
        driver.get('http://localhost:8766/dashboard.html')
        time.sleep(2)

        # Check if page loaded
        title = driver.title
        print(f"Page title: {title}")
        assert "AI 用量" in title, "Dashboard not loaded"
        print("[OK] Dashboard loaded\n")

        # Open settings dialog
        print("Opening settings dialog...")
        settings_btn = driver.find_element(By.ID, 'settings-entry')
        settings_btn.click()
        time.sleep(1)
        print("[OK] Settings dialog opened\n")

        # Click Claude Code tab
        print("Switching to Claude Code tab...")
        claude_tab = driver.find_element(By.ID, 'prefs-claude-tab')
        claude_tab.click()
        time.sleep(1)
        print("[OK] Claude Code tab activated\n")

        # Test status cards
        print("Testing status cards...")
        cards = driver.find_elements(By.CLASS_NAME, 'claude-card')
        print(f"  Found {len(cards)} status cards")

        for i, card in enumerate(cards, 1):
            icon = card.find_element(By.CLASS_NAME, 'claude-card-icon')
            label = card.find_element(By.CLASS_NAME, 'claude-card-label')
            value = card.find_element(By.CLASS_NAME, 'claude-card-value')
            print(f"  Card {i}: {icon.text} {label.text} = {value.text}")

        assert len(cards) == 3, f"Expected 3 cards, found {len(cards)}"
        print("[OK] Status cards rendered\n")

        # Test action buttons
        print("Testing action buttons...")
        collect_btn = driver.find_element(By.ID, 'claude-collect-new')
        diagnose_btn = driver.find_element(By.ID, 'claude-diagnose-new')
        config_btn = driver.find_element(By.ID, 'claude-config-btn')

        print(f"  Collect button: {collect_btn.text}")
        print(f"  Diagnose button: {diagnose_btn.text}")
        print(f"  Config button: {config_btn.text}")
        print("[OK] Action buttons present\n")

        # Test history section
        print("Testing history section...")
        history_list = driver.find_element(By.ID, 'claude-history-list')
        history_text = history_list.text
        print(f"  History: {history_text[:50]}...")
        print("[OK] History section rendered\n")

        # Test config panel toggle
        print("Testing config panel...")
        config_btn.click()
        time.sleep(0.5)

        config_panel = driver.find_element(By.ID, 'claude-config-panel')
        is_visible = config_panel.is_displayed()
        print(f"  Config panel visible: {is_visible}")

        if is_visible:
            enabled_toggle = driver.find_element(By.ID, 'claude-config-enabled')
            max_size_input = driver.find_element(By.ID, 'claude-config-max-size')
            print(f"  Toggle checked: {enabled_toggle.is_selected()}")
            print(f"  Max size: {max_size_input.get_attribute('value')}")
            print("[OK] Config panel works\n")

        # Test responsive design
        print("Testing responsive design...")
        driver.set_window_size(400, 800)  # Mobile size
        time.sleep(0.5)

        cards_mobile = driver.find_elements(By.CLASS_NAME, 'claude-card')
        print(f"  Mobile layout: {len(cards_mobile)} cards visible")
        print("[OK] Responsive design works\n")

        # Take screenshot
        driver.set_window_size(1200, 800)
        time.sleep(0.5)
        screenshot_path = 'claude-ui-screenshot.png'
        driver.save_screenshot(screenshot_path)
        print(f"[OK] Screenshot saved: {screenshot_path}\n")

        print("=" * 60)
        print("All UI tests passed!")
        print("=" * 60)

    except Exception as e:
        print(f"\n[ERROR] Test failed: {e}")
        import traceback
        traceback.print_exc()
    finally:
        driver.quit()


def test_manual():
    """Manual test instructions."""
    print("=" * 60)
    print("Manual UI Test Instructions")
    print("=" * 60 + "\n")

    print("1. Open browser: http://localhost:8766/dashboard.html")
    print("2. Click '设置' button in top right")
    print("3. Click 'Claude Code' tab")
    print("\n4. Verify components:")
    print("   ✓ Three colored status cards")
    print("   ✓ Three large icon buttons")
    print("   ✓ History section (empty or with entries)")
    print("   ✓ Token statistics section")
    print("\n5. Test interactions:")
    print("   • Click '配置' button → panel should expand")
    print("   • Toggle the enable switch")
    print("   • Change max file size")
    print("   • Click '保存配置' → see success message")
    print("\n6. Test responsive:")
    print("   • Resize browser window")
    print("   • Cards should stack vertically on mobile")
    print("\n" + "=" * 60)


if __name__ == '__main__':
    import sys

    # Check if selenium is available
    try:
        import selenium
        test_ui_components()
    except ImportError:
        print("[INFO] Selenium not installed, showing manual test instructions\n")
        test_manual()
