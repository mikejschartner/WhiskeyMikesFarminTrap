@echo off
REM Creates a Desktop shortcut so you can launch like a normal program.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0CreateDesktopShortcut.ps1"
pause
