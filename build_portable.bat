@echo off
title Building Whiskey Mike's Farmin Trap single EXE...
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo Creating virtual environment...
  py -3 -m venv .venv
)

call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
python -m pip install -r requirements.txt

echo.
echo Building SINGLE-FILE exe (this can take a few minutes)...
python -m PyInstaller --noconfirm --clean ^
  --name "WhiskeyMikesFarminTrap" ^
  --windowed ^
  --onefile ^
  --icon "assets\app.ico" ^
  --add-data "assets\app.ico;assets" ^
  --add-data "assets\gengar_header.png;assets" ^
  --collect-all customtkinter ^
  --collect-all rapidocr_onnxruntime ^
  --collect-all onnxruntime ^
  --hidden-import PIL._tkinter_finder ^
  --hidden-import pynput.keyboard._win32 ^
  --hidden-import pynput.mouse._win32 ^
  --hidden-import updater ^
  main.py

if errorlevel 1 (
  echo BUILD FAILED
  pause
  exit /b 1
)

if not exist "dist\WhiskeyMikesFarminTrap.exe" (
  echo BUILD FAILED - exe missing
  pause
  exit /b 1
)

REM Friend package = a FOLDER (exe stays inside so data stays with it)
if exist "release\WhiskeyMikesFarminTrap" rmdir /s /q "release\WhiskeyMikesFarminTrap"
mkdir "release\WhiskeyMikesFarminTrap" 2>nul
copy /Y "dist\WhiskeyMikesFarminTrap.exe" "release\WhiskeyMikesFarminTrap\WhiskeyMikesFarminTrap.exe" >nul
copy /Y "HOW_TO_USE.txt" "release\WhiskeyMikesFarminTrap\HOW_TO_USE.txt" >nul
copy /Y "CreateDesktopShortcut.bat" "release\WhiskeyMikesFarminTrap\CreateDesktopShortcut.bat" >nul
copy /Y "CreateDesktopShortcut.ps1" "release\WhiskeyMikesFarminTrap\CreateDesktopShortcut.ps1" >nul
if not exist "release\WhiskeyMikesFarminTrap\assets" mkdir "release\WhiskeyMikesFarminTrap\assets"
copy /Y "assets\app.ico" "release\WhiskeyMikesFarminTrap\assets\app.ico" >nul
copy /Y "assets\gengar_header.png" "release\WhiskeyMikesFarminTrap\assets\gengar_header.png" >nul

REM Local drag-out copies
copy /Y "dist\WhiskeyMikesFarminTrap.exe" "WhiskeyMikesFarminTrap.exe" >nul

powershell -NoProfile -Command ^
  "Compress-Archive -Path '%cd%\release\WhiskeyMikesFarminTrap' -DestinationPath '%USERPROFILE%\OneDrive\Desktop\WhiskeyMikesFarminTrap_Portable.zip' -Force"

copy /Y "dist\WhiskeyMikesFarminTrap.exe" "release\WhiskeyMikesFarminTrap.exe" >nul

echo.
echo DONE
echo Friend zip: Desktop\WhiskeyMikesFarminTrap_Portable.zip  ^(folder inside^)
echo Standalone exe also in release\ and this project folder
echo.
pause
