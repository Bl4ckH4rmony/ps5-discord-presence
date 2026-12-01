@echo off
setlocal
cd /d "%~dp0"

echo ==========================================
echo   PS5 Rich Presence - build
echo ==========================================
echo.

rem --- find a Python interpreter ---------------------------------------------
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY (
    echo [X] Python 3 was not found on PATH.
    echo     Install it from https://www.python.org/downloads/ ^(tick "Add to PATH"^).
    exit /b 1
)

rem --- build in a throwaway venv so nothing is installed globally ------------
set "VENV=%TEMP%\ps5rpc-build-venv"
set "VPY=%VENV%\Scripts\python.exe"

if not exist "%VPY%" (
    echo [1/4] Creating a build environment in %VENV%
    %PY% -m venv "%VENV%" || exit /b 1
) else (
    echo [1/4] Reusing the build environment in %VENV%
)

echo [2/4] Installing dependencies...
"%VPY%" -m pip install --disable-pip-version-check --quiet --upgrade pip || exit /b 1
"%VPY%" -m pip install --disable-pip-version-check --quiet -r requirements.txt pyinstaller || exit /b 1

echo [3/4] Building PS5RichPresence.exe ...
"%VPY%" -m PyInstaller --clean --noconfirm PS5RichPresence.spec || exit /b 1

echo [4/4] Tidying up intermediate files...
if exist build rmdir /s /q build

echo.
echo   Done!  Portable test build:
echo          %CD%\dist\PS5RichPresence.exe
echo   For redistribution, follow the GPL-3.0 notice in README.md.
echo.
