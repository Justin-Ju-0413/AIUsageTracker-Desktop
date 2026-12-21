@echo off
REM Quick verification script for Claude Code collector
echo ============================================================
echo Claude Code Collector - Quick Check
echo ============================================================
echo.

echo [1/3] Checking Python installation...
python --version
if %ERRORLEVEL% NEQ 0 (
    echo [FAIL] Python not found
    exit /b 1
)
echo [OK] Python available
echo.

echo [2/3] Running collector in dry-run mode...
python overlay\claude_collector.py --dry-run
if %ERRORLEVEL% NEQ 0 (
    echo [FAIL] Collector failed
    exit /b 1
)
echo.

echo [3/3] Running tests...
python tests\test_claude_collector.py
if %ERRORLEVEL% NEQ 0 (
    echo [FAIL] Tests failed
    exit /b 1
)
echo.

echo ============================================================
echo All checks passed!
echo ============================================================
echo.
echo To collect Claude usage now, run:
echo   python overlay\claude_collector.py
echo.
echo Or start the full dashboard with:
echo   pythonw launch.pyw
echo.
