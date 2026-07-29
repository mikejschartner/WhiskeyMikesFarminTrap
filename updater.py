"""GitHub auto-update for the PC Farmin Trap (separate from the phone APK)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

# ★ KEYSTONE = 1.5.45 (farm + dual-OCR PvP). Prefer staying on this baseline.
# Don't regress farm without a deliberate tested change.
APP_VERSION_CODE = 73
APP_VERSION_NAME = "1.5.49"
KEYSTONE_VERSION_NAME = "1.5.45"
KEYSTONE_VERSION_CODE = 69
GITHUB_OWNER = "mikejschartner"
GITHUB_REPO = "WhiskeyMikesFarminTrap"
LATEST_API = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases/latest"


@dataclass
class UpdateInfo:
    version_code: int
    version_name: str
    download_url: str
    is_exe: bool
    notes: str = ""


def _http_get(url: str) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"WhiskeyMikesFarminTrap/{APP_VERSION_NAME}",
            "Accept": "application/vnd.github+json",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read()


def check_for_update() -> UpdateInfo | None:
    raw = json.loads(_http_get(LATEST_API).decode("utf-8"))
    tag = str(raw.get("tag_name", "")).lstrip("v")
    notes = str(raw.get("body") or "")
    assets = raw.get("assets") or []
    exe_url = None
    zip_url = None
    meta_code = None
    meta_name = None
    for asset in assets:
        name = str(asset.get("name") or "")
        url = str(asset.get("browser_download_url") or "")
        lower = name.lower()
        if lower.endswith(".json") and "latest" in lower:
            meta = json.loads(_http_get(url).decode("utf-8"))
            meta_code = int(meta.get("versionCode") or 0)
            meta_name = str(meta.get("versionName") or tag)
        elif lower.endswith(".exe") and "whiskey" in lower and exe_url is None:
            exe_url = url
        elif lower.endswith(".zip") and zip_url is None:
            zip_url = url
        elif lower.endswith(".json") and meta_code is None:
            try:
                meta = json.loads(_http_get(url).decode("utf-8"))
                meta_code = int(meta.get("versionCode") or 0)
                meta_name = str(meta.get("versionName") or tag)
            except Exception:
                pass

    remote_code = meta_code or 0
    if remote_code <= 0:
        import re

        m = re.search(r"versionCode\s*[=:]\s*(\d+)", notes, re.I)
        if m:
            remote_code = int(m.group(1))

    # Prefer the standalone .exe for silent in-place updates.
    download_url = exe_url or zip_url
    if remote_code <= APP_VERSION_CODE or not download_url:
        return None
    return UpdateInfo(
        version_code=remote_code,
        version_name=meta_name or tag or str(remote_code),
        download_url=download_url,
        is_exe=bool(exe_url),
        notes=notes.strip(),
    )


def download_update(info: UpdateInfo, dest_dir: Path) -> Path:
    """Download the new build into dest_dir (FarminTrap_Data/updates)."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    if info.is_exe:
        out = dest_dir / f"WhiskeyMikesFarminTrap_{info.version_name}.exe"
    else:
        out = dest_dir / f"WhiskeyMikesFarminTrap_{info.version_name}.zip"
    req = urllib.request.Request(
        info.download_url,
        headers={"User-Agent": f"WhiskeyMikesFarminTrap/{APP_VERSION_NAME}"},
    )
    with urllib.request.urlopen(req, timeout=180) as resp, out.open("wb") as fh:
        shutil.copyfileobj(resp, fh)
    return out


def resolve_update_exe(downloaded: Path, dest_dir: Path) -> Path:
    """Return a path to the new .exe (extract from zip if needed)."""
    if downloaded.suffix.lower() == ".exe":
        return downloaded
    if downloaded.suffix.lower() != ".zip":
        raise ValueError(f"Unsupported update file: {downloaded}")
    dest_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(downloaded, "r") as zf:
        candidates = [
            n
            for n in zf.namelist()
            if n.lower().endswith("whiskeymikesfarmintrap.exe")
            or n.lower().endswith("/whiskeymikesfarmintrap.exe")
        ]
        if not candidates:
            candidates = [n for n in zf.namelist() if n.lower().endswith(".exe")]
        if not candidates:
            raise FileNotFoundError("No .exe found inside update zip")
        name = candidates[0]
        out = dest_dir / f"WhiskeyMikesFarminTrap_extracted.exe"
        with zf.open(name) as src, out.open("wb") as dst:
            shutil.copyfileobj(src, dst)
        return out


def apply_exe_update(
    downloaded_exe: Path,
    current_exe: Path,
    wait_pid: int | None = None,
) -> Path:
    """Write a helper script that waits for this process to exit, then swaps the exe.

    FarminTrap_Data / config are never touched.
    """
    if not downloaded_exe.exists():
        raise FileNotFoundError(str(downloaded_exe))
    install_dir = current_exe.parent
    bat = install_dir / "_apply_update.bat"
    pid = int(wait_pid or os.getpid())
    new_exe = str(downloaded_exe.resolve())
    old_exe = str(current_exe.resolve())
    # Robust: wait for PID to die, retry copy until the file lock is gone, then relaunch.
    lines = [
        "@echo off",
        "setlocal EnableExtensions",
        "echo Applying Farmin Trap update - please wait...",
        f"set TARGET_PID={pid}",
        "set /a TRIES=0",
        ":waitpid",
        'tasklist /FI "PID eq %TARGET_PID%" 2>nul | findstr /C:"%TARGET_PID%" >nul',
        "if not errorlevel 1 (",
        "  timeout /t 1 /nobreak >nul",
        "  set /a TRIES+=1",
        "  if %TRIES% LSS 90 goto waitpid",
        ")",
        "timeout /t 2 /nobreak >nul",
        "set /a COPYTRIES=0",
        ":copyloop",
        f'copy /Y "{new_exe}" "{old_exe}" >nul',
        "if not errorlevel 1 goto launch",
        "timeout /t 1 /nobreak >nul",
        "set /a COPYTRIES+=1",
        "if %COPYTRIES% LSS 60 goto copyloop",
        "echo Update failed to replace the exe. Your settings are still safe.",
        "echo FarminTrap_Data / config.json was NOT touched.",
        "echo You can copy the new exe manually from:",
        f'echo {new_exe}',
        "pause",
        "exit /b 1",
        ":launch",
        "echo Update applied. Calibrations in FarminTrap_Data were kept.",
        f'start "" "{old_exe}"',
        'del "%~f0" >nul 2>&1',
        "exit /b 0",
        "",
    ]
    bat.write_text("\r\n".join(lines), encoding="utf-8")
    return bat


def launch_apply_and_exit(bat_path: Path) -> None:
    """Start the apply script detached; caller should exit immediately after."""
    # Use START so this process can quit while the bat keeps running.
    subprocess.Popen(
        ["cmd.exe", "/c", "start", "", "/min", str(bat_path)],
        cwd=str(bat_path.parent),
        close_fds=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        | getattr(subprocess, "DETACHED_PROCESS", 0x00000008),
    )


def download_update_zip(info: UpdateInfo, dest_dir: Path) -> Path:
    return download_update(info, dest_dir)

