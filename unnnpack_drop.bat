@echo off
setlocal enabledelayedexpansion

:: unnnpack_drop.bat -- drag-and-drop nested archive unpacker
:: Drag a .zip / .tar.gz / .tar.bz2 / .tar.xz file onto this icon

if "%~1"=="" (
    echo.
    echo   [unnnpack] Nested Archive Unpacker
    echo   -----------------------------------------
    echo.
    echo   Usage: Drag an archive file onto this bat icon.
    echo     Or: unnnpack_drop.bat "C:\path\to\archive.zip"
    echo.
    pause
    exit /b 0
)

set "TARGET=%~1"
set "SCRIPT_DIR=%~dp0"
set "PYTHONIOENCODING=utf-8"

echo.
echo   [unnnpack] Processing...
echo   Input: %TARGET%
echo.

cd /d "%SCRIPT_DIR%"

uv run python "%SCRIPT_DIR%unnnpack.py" "%TARGET%"

echo.
echo   -----------------------------------------
echo   Press any key to exit...
pause >nul
