# Stop Gemini Web Proxy
# Closes: (1) proxy python process on port 8102, (2) its launcher PowerShell window,
#         (3) the dedicated Chrome started by 启动浏览器登录.bat (CDP 9222).
# Everything is matched strictly against this project so unrelated programs are left alone.

$ErrorActionPreference = 'SilentlyContinue'

$port          = 8102
$root          = $PSScriptRoot
$chromeProfile = "$root\data\chrome-profile"

$stopped = @()

function Get-CommandLine {
    param([int]$ProcessId)
    $p = Get-CimInstance Win32_Process -Filter "ProcessId = $ProcessId"
    if ($p) { return [string]$p.CommandLine }
    return ''
}

# ---------- 1. Proxy process listening on 8102 ----------
$proxyPids = @()
$netstatLines = netstat -ano | Select-String ":$port\s+.*LISTENING"
foreach ($line in $netstatLines) {
    $fields = ($line.ToString().Trim() -split '\s+')
    $parsed = 0
    if ([int]::TryParse($fields[-1], [ref]$parsed)) { $proxyPids += $parsed }
}

# Fallback: python running this project's main.py (covers transient port states)
Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" | ForEach-Object {
    $cl = [string]$_.CommandLine
    if ($cl -match 'gemini-web-proxy' -and $cl -match 'main\.py') {
        $proxyPids += [int]$_.ProcessId
    }
}

foreach ($p in ($proxyPids | Sort-Object -Unique)) {
    $proc = Get-Process -Id $p -ErrorAction SilentlyContinue
    if (-not $proc) { continue }
    $cl = Get-CommandLine -ProcessId $p
    # Safety gate: only python processes belonging to this project
    if ($proc.ProcessName -match '^(python|pythonw)$' -and ($cl -match 'gemini-web-proxy' -or $cl -match 'main\.py')) {
        Stop-Process -Id $p -Force -ErrorAction SilentlyContinue
        $stopped += "proxy service (PID $p)"
    }
}

# ---------- 2. Launcher PowerShell that runs start.ps1 ----------
Get-CimInstance Win32_Process -Filter "Name = 'powershell.exe'" | ForEach-Object {
    $cl = [string]$_.CommandLine
    if ($cl -match 'gemini-web-proxy' -and $cl -match 'start\.ps1') {
        $p = [int]$_.ProcessId
        Stop-Process -Id $p -Force -ErrorAction SilentlyContinue
        $stopped += "launcher shell (PID $p)"
    }
}

# ---------- 3. Dedicated Chrome (CDP 9222 + this project's profile) ----------
$chromePids = @()
Get-CimInstance Win32_Process -Filter "Name = 'chrome.exe'" | ForEach-Object {
    $cl = [string]$_.CommandLine
    if ($cl -match 'remote-debugging-port=9222' -and $cl -match [regex]::Escape($chromeProfile)) {
        $chromePids += [int]$_.ProcessId
    }
}
foreach ($p in ($chromePids | Sort-Object -Unique)) {
    & taskkill /PID $p /T /F > $null 2>&1
    if ($LASTEXITCODE -eq 0) { $stopped += "dedicated Chrome (PID $p)" }
}

# ---------- Report ----------
if ($stopped.Count -eq 0) {
    Write-Host "[i] Nothing to stop - the proxy was not running." -ForegroundColor DarkGray
} else {
    $stopped | ForEach-Object { Write-Host "[x] Stopped $_" -ForegroundColor Yellow }
}

Start-Sleep -Milliseconds 800
$stillListening = @(netstat -ano | Select-String ":$port\s+.*LISTENING")
if ($stillListening.Count -gt 0) {
    Write-Host "[!] Port $port is still in use - check manually." -ForegroundColor Red
} else {
    Write-Host "[OK] Port $port released." -ForegroundColor Green
}
