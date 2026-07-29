@echo off
setlocal
title Whiskey Mike's Farmin Trap

cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Creating Python environment...
    py -3 -m venv .venv 2>nul
    if errorlevel 1 (
        python -m venv .venv
    )
)

call ".venv\Scripts\activate.bat"

echo Checking required packages...
python -m pip install --upgrade pip >nul
python -m pip install -r requirements.txt

if errorlevel 1 (
    echo.
    echo Installation failed. Make sure Python 3.10 or newer is installed.
    pause
    exit /b 1
)

echo Starting Whiskey Mike's Farmin Trap...
python main.py

if errorlevel 1 (
    echo.
    echo The program closed with an error.
    pause
)
endlocal
