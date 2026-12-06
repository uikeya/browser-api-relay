$ErrorActionPreference = 'Stop'
$runner = Join-Path $PSScriptRoot 'run-at-logon.ps1'
$powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$pythonw = Join-Path (Split-Path -Parent $PSScriptRoot) '.venv\Scripts\pythonw.exe'
$launcher = Join-Path $PSScriptRoot 'hidden-launch.pyw'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$currentSid = $identity.User.Value
$userName = $identity.Name

function Resolve-UserSid([string]$Name) {
    try {
        if ($Name -match '^S-1-') { return $Name }
        $account = New-Object Security.Principal.NTAccount -ArgumentList $Name
        return $account.Translate([Security.Principal.SecurityIdentifier]).Value
    } catch {
        return ''
    }
}

if (-not (Test-Path -LiteralPath $runner -PathType Leaf) -or
    -not (Test-Path -LiteralPath $powershell -PathType Leaf) -or
    -not (Test-Path -LiteralPath $pythonw -PathType Leaf) -or
    -not (Test-Path -LiteralPath $launcher -PathType Leaf)) {
    throw 'The logon runner or Windows PowerShell is missing.'
}

$tasks = @(
    @{ Name = 'Browser API Relay Proxy'; Component = 'Proxy' },
    @{ Name = 'Browser API Relay Chrome'; Component = 'Browser' }
)

foreach ($task in $tasks) {
    $existing = Get-ScheduledTask -TaskName $task.Name -TaskPath '\' -ErrorAction SilentlyContinue
    if ($existing) {
        $actions = @($existing.Actions)
        $owner = Resolve-UserSid ([string]$existing.Principal.UserId)
        $sameRunner = $actions.Count -eq 1 -and
            [string]$actions[0].Execute -ieq $powershell -and
            [string]$actions[0].Arguments -match ('(?i)(?:^|\s)-File\s+"?' + [regex]::Escape($runner) + '"?(?:\s|$)') -and
            [string]$actions[0].Arguments -match ('(?i)(?:^|\s)-Component\s+' + $task.Component + '(?:\s|$)')
        $sameHidden = $actions.Count -eq 1 -and
            [string]$actions[0].Execute -ieq $pythonw -and
            [string]$actions[0].Arguments -match ('(?i)^"?' + [regex]::Escape($launcher) + '"?\s+' + $task.Component + '\s*$')
        if ($owner -ne $currentSid -or -not ($sameRunner -or $sameHidden)) {
            throw ("Task name is already used by a different owner or program: {0}" -f $task.Name)
        }
    }
}

$trigger = New-ScheduledTaskTrigger -AtLogOn -User $userName
$principal = New-ScheduledTaskPrincipal -UserId $userName -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

foreach ($task in $tasks) {
    $arguments = '"{0}" {1}' -f $launcher, $task.Component
    $action = New-ScheduledTaskAction -Execute $pythonw -Argument $arguments -WorkingDirectory (Split-Path -Parent $PSScriptRoot)
    Register-ScheduledTask -TaskName $task.Name -TaskPath '\' -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
    Write-Output ("Registered {0}" -f $task.Name)
}
