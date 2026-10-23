<#
.SYNOPSIS
    ADBridge 1-Click Setup & Dependency Installer for Windows
.DESCRIPTION
    Verifies Python 3.9+, installs required Python packages (paramiko, PySide6),
    checks for local Android SDK Platform-Tools (adb) and auto-installs them if missing,
    compiles the native Windows launcher (ADBridge.exe), creates a Desktop shortcut,
    and launches ADBridge.
#>

$ErrorActionPreference = "Stop"
$RepoDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
Set-Location $RepoDir

Write-Host "======================================================" -ForegroundColor Cyan
Write-Host "   ADBridge - 1-Click Windows Setup & Installer" -ForegroundColor Cyan
Write-Host "======================================================" -ForegroundColor Cyan

# 1. Check Python
if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    Write-Host "[!] Python 3 was not found in PATH." -ForegroundColor Yellow
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        Write-Host "[*] Auto-installing Python 3.12 via winget..." -ForegroundColor Cyan
        winget install -e --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements
    } else {
        Write-Host "[ERROR] Please install Python 3.9+ from https://www.python.org/downloads/ and re-run setup.ps1" -ForegroundColor Red
        exit 1
    }
}

Write-Host "[1/4] Installing / verifying Python dependencies (paramiko, PySide6) and Android Platform-Tools (adb)..." -ForegroundColor Green
python "$RepoDir\main.py" --install-deps

# 2. Generate app.ico if not present
if (-not (Test-Path "$RepoDir\app.ico")) {
    Write-Host "[2/4] Generating application icon..." -ForegroundColor Green
    python -c "import sys; from PySide6.QtWidgets import QApplication; from PySide6.QtGui import QPixmap, QPainter, QColor, QFont; from PySide6.QtCore import Qt; app=QApplication(sys.argv); pix=QPixmap(256,256); pix.fill(Qt.transparent); p=QPainter(pix); p.setRenderHint(QPainter.Antialiasing); p.setBrush(QColor('#0284c7')); p.setPen(Qt.NoPen); p.drawRoundedRect(16,16,224,224,48,48); p.setPen(QColor('#ffffff')); p.setFont(QFont('Segoe UI',68,QFont.Bold)); p.drawText(pix.rect(),Qt.AlignCenter,'ADB'); p.end(); pix.save('app.ico','ICO')"
} else {
    Write-Host "[2/4] Application icon ready." -ForegroundColor Green
}

# 3. Compile native Windows launcher executable
$CscPath = "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
$ExePath = "$RepoDir\ADBridge.exe"
if (Test-Path $CscPath) {
    Write-Host "[3/4] Building native Windows launcher (ADBridge.exe)..." -ForegroundColor Green
    & $CscPath /nologo /target:winexe /out:"$ExePath" /win32icon:"$RepoDir\app.ico" "$RepoDir\launcher.cs"
} else {
    Write-Host "[3/4] Skipping .exe compilation (.NET Framework csc.exe not found); using batch launcher." -ForegroundColor Yellow
}

# 4. Create Desktop Shortcut
Write-Host "[4/4] Creating Desktop shortcut..." -ForegroundColor Green
$DesktopDir = [Environment]::GetFolderPath("Desktop")
$ShortcutPath = Join-Path $DesktopDir "ADBridge - SSH ADB Tunnel.lnk"
$WshShell = New-Object -ComObject WScript.Shell
$Shortcut = $WshShell.CreateShortcut($ShortcutPath)
if (Test-Path $ExePath) {
    $Shortcut.TargetPath = $ExePath
} else {
    $Shortcut.TargetPath = "$RepoDir\Launch-ADBTunnel.bat"
}
$Shortcut.WorkingDirectory = $RepoDir
if (Test-Path "$RepoDir\app.ico") {
    $Shortcut.IconLocation = "$RepoDir\app.ico"
}
$Shortcut.Description = "ADBridge - Universal Android ADB over SSH Tunnel"
$Shortcut.Save()

Write-Host ""
Write-Host "Setup complete! Launching ADBridge..." -ForegroundColor Cyan
if (Test-Path $ExePath) {
    Start-Process -FilePath $ExePath
} else {
    Start-Process -FilePath "pythonw" -ArgumentList "`"$RepoDir\main.py`""
}
