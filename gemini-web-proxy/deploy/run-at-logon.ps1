param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('Proxy', 'Browser', 'InspectBrowser')]
    [string]$Component,
    [ValidateRange(1, 3600)]
    [int]$WaitForNetworkSec = 300
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$chromeProfilePath = Join-Path $root 'data\chrome-profile'
$main = Join-Path $root 'main.py'

function Start-TrayManager {
    $tray = Join-Path $PSScriptRoot 'gemini-tray.ps1'
    if (-not (Test-Path -LiteralPath $tray -PathType Leaf)) { throw 'The Gemini tray manager is missing.' }
    $ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $trayArgs = '-NoProfile -STA -ExecutionPolicy Bypass -File "{0}"' -f $tray
    Start-Process -FilePath $ps -ArgumentList $trayArgs -WindowStyle Hidden | Out-Null
}

function Get-Listener([int]$Port) {
    return @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
}

function Test-HttpEndpoint([string]$Uri, [string]$Kind) {
    try {
        $result = Invoke-RestMethod -Uri $Uri -TimeoutSec 2
        if ($Kind -eq 'Proxy') { return $result.ok -eq $true }
        return [string]$result.Browser -match '^Chrome/'
    } catch {
        return $false
    }
}

function Test-ProjectListener($Listeners, [string]$Kind) {
    if (@($Listeners).Count -ne 1 -or $Listeners[0].LocalAddress -ne '127.0.0.1') { return $false }
    $proc = Get-CimInstance Win32_Process -Filter ("ProcessId = {0}" -f $Listeners[0].OwningProcess)
    if (-not $proc) { return $false }
    $line = [string]$proc.CommandLine
    if ($Kind -eq 'Proxy') {
        return $proc.Name -match '^pythonw?\.exe$' -and
            $line -match ('(?i)(?:^|\s)(?:"' + [regex]::Escape($main) + '"|' + [regex]::Escape($main) + ')(?:\s|$)') -and
            (Test-HttpEndpoint 'http://127.0.0.1:8102/health' 'Proxy')
    }
    return $proc.Name -ieq 'chrome.exe' -and
        $line -match ('(?i)(?:^|\s)--user-data-dir=(?:"' + [regex]::Escape($chromeProfilePath) + '"|' + [regex]::Escape($chromeProfilePath) + ')(?:\s|$)') -and
        $line -match '(?:^|\s)--remote-debugging-port=9222(?:\s|$)' -and
        (Test-HttpEndpoint 'http://127.0.0.1:9222/json/version' 'Browser')
}

try {
    Set-Location -LiteralPath $root
    if ($Component -eq 'Proxy') {
        if (-not (Test-Path -LiteralPath (Join-Path $root 'config.yaml') -PathType Leaf)) {
            throw 'The project config.yaml is missing.'
        }
        $existing = @(Get-Listener 8102)
        if ($existing.Count) {
            if (Test-ProjectListener $existing 'Proxy') { Start-TrayManager; exit 0 }
            throw 'Port 8102 is occupied by another process or its health check failed.'
        }
        $python = Join-Path $root '.venv\Scripts\python.exe'
        if (-not (Test-Path -LiteralPath $python -PathType Leaf) -or
            -not (Test-Path -LiteralPath $main -PathType Leaf)) {
            throw 'The proxy Python environment or main.py is missing.'
        }
        Start-TrayManager
        & $python -B $main
        exit $LASTEXITCODE
    }

    $existing = @(Get-Listener 9222)
    if ($Component -eq 'InspectBrowser') {
        if (-not (Test-ProjectListener $existing 'Browser')) {
            throw 'The dedicated Chrome listener could not be verified.'
        }
        $browserPid = $existing[0].OwningProcess
        $os = Get-CimInstance Win32_OperatingSystem
        $all = @(Get-CimInstance Win32_Process -Filter "Name='chrome.exe'")
        $owned = @($all | Where-Object ProcessId -eq $browserPid)
        $ids = @($browserPid)
        do {
            $previous = $ids.Count
            $children = @($all | Where-Object {
                $_.ParentProcessId -in $ids -and $_.ProcessId -notin $ids
            })
            $owned += $children
            $ids += @($children | ForEach-Object ProcessId)
        } while ($ids.Count -gt $previous)
        [pscustomobject]@{
            pid = $browserPid
            processes = $owned.Count
            workingMiB = [int](($owned | Measure-Object WorkingSetSize -Sum).Sum / 1MB)
            freeMiB = [int]($os.FreePhysicalMemory / 1024)
            totalMiB = [int]($os.TotalVisibleMemorySize / 1024)
        } | ConvertTo-Json -Compress
        exit 0
    }
    if ($existing.Count) {
        if (Test-ProjectListener $existing 'Browser') { Start-TrayManager; exit 0 }
        throw 'Port 9222 is occupied by another process or its browser check failed.'
    }
    $chrome = Join-Path $env:ProgramFiles 'Google\Chrome\Application\chrome.exe'
    if (-not (Test-Path -LiteralPath $chrome -PathType Leaf)) {
        throw 'Chrome was not found in Program Files.'
    }
    $deadline = (Get-Date).AddSeconds($WaitForNetworkSec)
    do {
        $networkReady = @(Get-Listener 7890 | Where-Object LocalAddress -eq '127.0.0.1').Count -gt 0
        if ($networkReady) { break }
        Start-Sleep -Milliseconds 500
    } while ((Get-Date) -lt $deadline)
    if (-not $networkReady) { throw 'The local network proxy on port 7890 did not become ready.' }

    $existing = @(Get-Listener 9222)
    if ($existing.Count) {
        if (Test-ProjectListener $existing 'Browser') { Start-TrayManager; exit 0 }
        throw 'Port 9222 became occupied by another process.'
    }
    $chromeArgs = @(
        '--remote-debugging-port=9222',
        ('--user-data-dir="{0}"' -f $chromeProfilePath),
        '--no-startup-window',
        '--proxy-server=http://127.0.0.1:7890',
        '--disable-background-timer-throttling',
        '--disable-backgrounding-occluded-windows',
        '--disable-renderer-backgrounding',
        '--disable-features=CalculateNativeWinOcclusion,IntensiveWakeUpThrottling'
    )
    # The proxy creates the first Gemini tab through CDP without activating Chrome.
    Start-Process -FilePath $chrome -ArgumentList $chromeArgs -WindowStyle Hidden | Out-Null
    $deadline = (Get-Date).AddSeconds($WaitForNetworkSec)
    do {
        $existing = @(Get-Listener 9222)
        if ($existing.Count) {
            if (Test-ProjectListener $existing 'Browser') { Start-TrayManager; exit 0 }
            # The Chrome process can bind its debugging port before HTTP is ready.
            $proc = Get-CimInstance Win32_Process -Filter ("ProcessId = {0}" -f $existing[0].OwningProcess)
            if ($existing.Count -ne 1 -or $existing[0].LocalAddress -ne '127.0.0.1' -or
                -not $proc -or $proc.Name -ine 'chrome.exe' -or
                ([string]$proc.CommandLine) -notmatch ('(?i)(?:^|\s)--user-data-dir=(?:"' + [regex]::Escape($chromeProfilePath) + '"|' + [regex]::Escape($chromeProfilePath) + ')(?:\s|$)') -or
                ([string]$proc.CommandLine) -notmatch '(?:^|\s)--remote-debugging-port=9222(?:\s|$)') {
                throw 'Port 9222 became occupied by another process.'
            }
        }
        Start-Sleep -Milliseconds 500
    } while ((Get-Date) -lt $deadline)
    throw 'The dedicated Chrome debugging endpoint did not become ready.'
} catch {
    $message = $_.Exception.Message
    [Console]::Error.WriteLine($message)
    try {
        $logPath = Join-Path $root ('data\startup-{0}.log' -f $Component)
        $line = '{0:o} {1}{2}' -f (Get-Date), ($message -replace '\r?\n', ' '), [Environment]::NewLine
        [IO.File]::AppendAllText($logPath, $line)
    } catch { }
    exit 1
}
