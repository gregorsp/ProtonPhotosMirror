<#
.SYNOPSIS
    Baut eine eigenständige Windows-EXE mit PyInstaller.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\build_exe.ps1
#>
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

function Assert-ExitCode {
    param([string]$Step)
    if ($LASTEXITCODE -ne 0) {
        throw "$Step fehlgeschlagen (Exitcode $LASTEXITCODE)"
    }
}

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    python -m venv .venv
    Assert-ExitCode "venv anlegen"
}

& ".\.venv\Scripts\python.exe" -m pip install --upgrade pip --quiet
Assert-ExitCode "pip aktualisieren"

& ".\.venv\Scripts\python.exe" -m pip install -r requirements-dev.txt --quiet
Assert-ExitCode "Abhängigkeiten installieren"

if (Test-Path "build") { Remove-Item -Recurse -Force "build" }
if (Test-Path "dist") { Remove-Item -Recurse -Force "dist" }

$iconArgs = @()
if (Test-Path "assets\app.ico") {
    $iconArgs = @("--icon", "assets\app.ico")
}

& ".\.venv\Scripts\python.exe" -m PyInstaller `
    --noconfirm `
    --clean `
    --windowed `
    --name "ProtonPhotosMirror" `
    --collect-all customtkinter `
    --collect-all pystray `
    --hidden-import "PIL._tkinter_finder" `
    @iconArgs `
    run.py
Assert-ExitCode "PyInstaller"

Write-Host ""
Write-Host "Fertig: dist\ProtonPhotosMirror\ProtonPhotosMirror.exe" -ForegroundColor Green
exit 0
