<#
.SYNOPSIS
    Baut eine eigenständige Windows-EXE mit PyInstaller.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\build_exe.ps1
#>
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    python -m venv .venv
}

& ".\.venv\Scripts\python.exe" -m pip install --upgrade pip
& ".\.venv\Scripts\python.exe" -m pip install -r requirements-dev.txt

if (Test-Path "build") { Remove-Item -Recurse -Force "build" }
if (Test-Path "dist") { Remove-Item -Recurse -Force "dist" }

& ".\.venv\Scripts\python.exe" -m PyInstaller `
    --noconfirm `
    --clean `
    --windowed `
    --name "ProtonPhotosMirror" `
    --collect-all customtkinter `
    --collect-all pystray `
    --hidden-import "PIL._tkinter_finder" `
    run.py

Write-Host ""
Write-Host "Fertig: dist\ProtonPhotosMirror\ProtonPhotosMirror.exe" -ForegroundColor Green
