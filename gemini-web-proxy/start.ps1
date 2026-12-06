# Gemini Web Proxy launcher (Windows / PowerShell)
# Creates an isolated .venv (does not touch system Python) and starts the proxy.

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
Set-Location $root
if ($env:GEMINI_BOOTSTRAP_HIDDEN -eq '1') {
    New-Item -ItemType Directory -Force -Path (Join-Path $root 'data') | Out-Null
    Start-Transcript -Path (Join-Path $root 'data\bootstrap.log') -Append | Out-Null
}

if (-not $env:LOCALAPPDATA) { $env:LOCALAPPDATA = Join-Path $env:USERPROFILE 'AppData\Local' }

function Find-RealPython {
    $candidates = @()
    $base = Join-Path $env:LOCALAPPDATA 'Programs\Python'
    if (Test-Path $base) {
        Get-ChildItem $base -Directory -ErrorAction SilentlyContinue | ForEach-Object {
            $p = Join-Path $_.FullName 'python.exe'
            if (Test-Path $p) { $candidates += $p }
        }
    }
    $candidates += 'py'
    $candidates += 'python'
    foreach ($c in $candidates) {
        try {
            $out = & $c -c "import venv,sys;print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $out) { return [string]$out }
        } catch { }
    }
    return $null
}

if (-not (Test-Path "$root\config.yaml")) {
    Copy-Item "$root\config.example.yaml" "$root\config.yaml"
    Write-Host "[i] config.yaml generated. Fill GEM-ID / Cookies then run again." -ForegroundColor Yellow
    notepad "$root\config.yaml"
    exit 0
}

$sysPy = Find-RealPython
if (-not $sysPy) {
    Write-Host "[X] No usable Python with venv module found." -ForegroundColor Red
    Write-Host "    Install Python 3.11+ from https://www.python.org/downloads/ (check 'Add to PATH')."
    if ($env:GEMINI_BOOTSTRAP_HIDDEN -ne '1') { Read-Host "Press Enter to exit" }
    exit 1
}
Write-Host "[i] Using Python: $sysPy"

$venvPy = "$root\.venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    Write-Host "[i] Creating virtual environment..."
    & $sysPy -m venv "$root\.venv"
}
if (-not (Test-Path $venvPy)) {
    Write-Host "[X] venv creation failed." -ForegroundColor Red
    if ($env:GEMINI_BOOTSTRAP_HIDDEN -ne '1') { Read-Host "Press Enter to exit" }
    exit 1
}

Write-Host "[i] Installing dependencies..."
# PIP_USER=1 may be set globally (toolchain); it breaks venv installs
$env:PIP_USER = '0'
& $venvPy -m pip install -r "$root\requirements.txt" --quiet
if ($LASTEXITCODE -ne 0) {
    Write-Host "[!] pip install failed, retrying with tsinghua mirror..." -ForegroundColor Yellow
    & $venvPy -m pip install -r "$root\requirements.txt" --quiet -i https://pypi.tuna.tsinghua.edu.cn/simple
}
if ($LASTEXITCODE -ne 0) {
    Write-Host "[X] pip install failed. Check network." -ForegroundColor Red
    if ($env:GEMINI_BOOTSTRAP_HIDDEN -ne '1') { Read-Host "Press Enter to exit" }
    exit 1
}

Write-Host "[i] Starting gemini-web-proxy at http://127.0.0.1:8102 ..."
& (Join-Path $root 'deploy\run-at-logon.ps1') -Component Proxy
exit $LASTEXITCODE
