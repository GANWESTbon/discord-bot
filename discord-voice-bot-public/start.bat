@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [1/2] Creating virtual environment .venv ...
    python -m venv .venv
    if errorlevel 1 (
        echo Failed to create .venv. Make sure Python 3.10+ is installed and available as "python".
        pause
        exit /b 1
    )
    echo [2/2] Installing dependencies ...
    ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
    if errorlevel 1 (
        echo Failed to install dependencies. Check your internet connection and try again.
        pause
        exit /b 1
    )
)

".venv\Scripts\python.exe" bot.py
pause
