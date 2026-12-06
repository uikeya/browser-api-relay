[CmdletBinding()]
param(
    [string]$LauncherPath = (Join-Path $PSScriptRoot '..\gemini-web-proxy\deploy\GeminiLauncher.exe')
)

$ErrorActionPreference = 'Stop'
$launcher = (Resolve-Path -LiteralPath $LauncherPath).ProviderPath
$chrome = Join-Path $env:ProgramFiles 'Google\Chrome\Application\chrome.exe'
if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) { throw 'The Gemini Launcher executable was not found.' }
if (-not (Test-Path -LiteralPath $chrome -PathType Leaf)) { throw 'Google Chrome was not found in Program Files.' }

$desktop = [Environment]::GetFolderPath('DesktopDirectory')
if (-not (Test-Path -LiteralPath $desktop -PathType Container)) { throw 'The current Windows desktop folder was not found.' }

$path = Join-Path $desktop 'Gemini Launcher.lnk'
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($path)
$icon = "$chrome,0"
if (Test-Path -LiteralPath $path) {
    if ($shortcut.TargetPath -eq $launcher -and $shortcut.IconLocation -eq $icon -and -not $shortcut.Arguments) {
        Write-Output $path
        return
    }
    throw 'A different Gemini Launcher shortcut already exists on this desktop.'
}

$shortcut.TargetPath = $launcher
$shortcut.WorkingDirectory = Split-Path -Parent $launcher
$shortcut.IconLocation = $icon
$shortcut.Description = 'Start Gemini Web Proxy and its dedicated Chrome browser'
$shortcut.Save()
Write-Output $path
