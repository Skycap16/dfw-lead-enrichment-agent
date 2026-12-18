@echo off
setlocal
title DFW Lead Enrichment Dashboard
cd /d "%~dp0"

echo ============================================================
echo   DFW Lead Enrichment Dashboard
echo ============================================================
echo.

rem ---- Step 1: find Python ----------------------------------------
echo [1/4] Checking for Python...
set "PY="
python --version >nul 2>&1 && set "PY=python"
if not defined PY (
    py -3 --version >nul 2>&1 && set "PY=py -3"
)
if not defined PY (
    echo.
    echo [ERROR] Python was not found on this computer.
    echo         Install Python 3 from https://www.python.org/downloads/
    echo         and tick "Add python.exe to PATH" during setup.
    goto :end
)
for /f "delims=" %%v in ('%PY% --version 2^>^&1') do echo       Found %%v

rem ---- Step 2: virtual environment ---------------------------------
echo [2/4] Checking virtual environment...
if exist ".venv\Scripts\python.exe" (
    echo       .venv already exists.
) else (
    echo       Creating .venv - first run only, this takes a moment...
    %PY% -m venv .venv
    if errorlevel 1 (
        echo.
        echo [ERROR] Could not create the virtual environment.
        goto :end
    )
)

rem ---- Step 3: dependencies -----------------------------------------
echo [3/4] Checking dependencies...
".venv\Scripts\python.exe" -c "import requests, bs4, google.genai, dotenv" >nul 2>&1
if errorlevel 1 (
    echo       Installing packages from requirements.txt...
    ".venv\Scripts\python.exe" -m pip install --upgrade pip --quiet --disable-pip-version-check
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt --disable-pip-version-check
    if errorlevel 1 (
        echo.
        echo [ERROR] Package installation failed. Check your internet connection and try again.
        goto :end
    )
) else (
    echo       All packages installed.
)

rem ---- Step 4: start the dashboard -----------------------------------
echo [4/4] Starting the dashboard...
echo       Your browser will open at http://localhost:8080
echo       Keep this window open while you use it. Close it or press Ctrl+C to stop.
echo ============================================================
echo.
".venv\Scripts\python.exe" ui.py
if errorlevel 1 (
    echo.
    echo [!] The dashboard stopped with an error. See the message above.
)

:end
echo.
pause
endlocal
