@echo off
REM Quick verification script for Claude Code collector
echo ============================================================
echo Claude Code Collector - Quick Check
echo ============================================================
echo.

echo [1/4] Checking Python installation...
python --version
if %ERRORLEVEL% NEQ 0 (
    echo [FAIL] Python not found
    exit /b 1
)
echo [OK] Python available
echo.

echo [2/4] Running diagnostic report...
python overlay\claude_collector.py --diagnose
if %ERRORLEVEL% NEQ 0 (
    echo [FAIL] Diagnostic failed
    exit /b 1
)
echo.

echo [3/4] Running collector in dry-run mode...
python overlay\claude_collector.py --dry-run
if %ERRORLEVEL% NEQ 0 (
    echo [FAIL] Collector failed
    exit /b 1
)
echo.

echo [4/4] Running tests...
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
echo To see diagnostics, run:
echo   python overlay\claude_collector.py --diagnose
echo.
echo Or start the full dashboard with:
echo   pythonw launch.pyw
echo.
