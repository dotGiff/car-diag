# One-time setup on Windows (PowerShell): Python venv + dependencies, and a vehicles\ folder.
# Run from the repo folder:  powershell -ExecutionPolicy Bypass -File .\setup.ps1
# (or once per user: Set-ExecutionPolicy -Scope CurrentUser RemoteSigned, then .\setup.ps1)
# macOS/Linux: use setup.sh instead.
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

# Pick a Python 3.10+: $env:PYTHON, else the py launcher, else python on PATH.
if ($env:PYTHON) { $py = @($env:PYTHON) }
elseif (Get-Command py -ErrorAction SilentlyContinue) { $py = @("py", "-3") }
elseif (Get-Command python -ErrorAction SilentlyContinue) { $py = @("python") }
else {
    Write-Host "Python 3.10+ not found. Install it: winget install Python.Python.3.12 (or python.org), then open a new terminal."
    exit 1
}
$pyExe = $py[0]
$pyArgs = @()
if ($py.Count -gt 1) { $pyArgs = @($py[1..($py.Count - 1)]) }

& $pyExe @pyArgs -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)"
if ($LASTEXITCODE -ne 0) {
    Write-Host "Python 3.10 or newer is needed ($($py -join ' ') is older, or is the Microsoft Store stub)."
    exit 1
}

& $pyExe @pyArgs -m venv .venv
if ($LASTEXITCODE -ne 0) { Write-Host "Creating .venv failed."; exit 1 }
$venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
& $venvPy -m pip install --upgrade pip | Out-Null
& $venvPy -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) { Write-Host "pip install failed (see above)."; exit 1 }

New-Item -ItemType Directory -Force -Path vehicles, devlog | Out-Null

if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
    Write-Host "Note: ffmpeg not found. Only needed for drive narration: winget install Gyan.FFmpeg (then open a new terminal)."
}
Write-Host "Optional (HEIC photo conversion): .venv\Scripts\python -m pip install -r requirements-optional.txt"
Write-Host "Adapter: plug it in and check Device Manager > Ports (COM & LPT) for 'USB Serial Port (COMn)'."
Write-Host "  If it shows under 'Other devices' instead, install the FTDI VCP driver from ftdichip.com."
Write-Host "Done. Try: .\diag.cmd list"
