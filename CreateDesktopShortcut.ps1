$ErrorActionPreference = "Stop"
$AppDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Exe = Join-Path $AppDir "WhiskeyMikesFarminTrap.exe"
$Ico = Join-Path $AppDir "assets\app.ico"
if (-not (Test-Path $Ico)) {
    $Ico = Join-Path $AppDir "_internal\assets\app.ico"
}
if (-not (Test-Path $Exe)) {
    Write-Host "Could not find WhiskeyMikesFarminTrap.exe next to this script."
    exit 1
}

$Desktop = [Environment]::GetFolderPath("Desktop")
$ShortcutPath = Join-Path $Desktop "Whiskey Mike's Farmin Trap.lnk"
$Wsh = New-Object -ComObject WScript.Shell
$Shortcut = $Wsh.CreateShortcut($ShortcutPath)
$Shortcut.TargetPath = $Exe
$Shortcut.WorkingDirectory = $AppDir
$Shortcut.WindowStyle = 1
$Shortcut.Description = "Whiskey Mike's Farmin Trap"
if (Test-Path $Ico) {
    $Shortcut.IconLocation = "$Ico,0"
} else {
    $Shortcut.IconLocation = "$Exe,0"
}
$Shortcut.Save()
Write-Host "Desktop shortcut created:"
Write-Host $ShortcutPath
