[CmdletBinding()]
param([string]$OutputPath)

$ErrorActionPreference = 'Stop'
if (-not $OutputPath) {
    $OutputPath = Join-Path (Split-Path -Parent $PSScriptRoot) 'gemini-web-proxy\deploy\GeminiLauncher.exe'
}
$framework = Join-Path $env:SystemRoot 'Microsoft.NET\Framework64\v4.0.30319'
if (-not (Test-Path -LiteralPath (Join-Path $framework 'csc.exe') -PathType Leaf)) {
    $framework = Join-Path $env:SystemRoot 'Microsoft.NET\Framework\v4.0.30319'
}
$compiler = Join-Path $framework 'csc.exe'
$chrome = Join-Path $env:ProgramFiles 'Google\Chrome\Application\chrome.exe'
if (-not (Test-Path -LiteralPath $compiler -PathType Leaf)) { throw 'The .NET Framework C# compiler was not found.' }
if (-not (Test-Path -LiteralPath $chrome -PathType Leaf)) { throw 'Google Chrome was not found in Program Files.' }

$output = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputPath)
$outputDirectory = Split-Path -Parent $output
if (-not (Test-Path -LiteralPath $outputDirectory -PathType Container)) {
    New-Item -ItemType Directory -Path $outputDirectory -Force | Out-Null
}

Add-Type -AssemblyName System.Drawing
$iconPath = Join-Path ([IO.Path]::GetTempPath()) ('gemini-launcher-' + [guid]::NewGuid().ToString('N') + '.ico')
$icon = [Drawing.Icon]::ExtractAssociatedIcon($chrome)
if (-not $icon) { throw 'The Google Chrome icon could not be extracted.' }
try {
    $stream = [IO.File]::Create($iconPath)
    try { $icon.Save($stream) } finally { $stream.Dispose() }
    & $compiler /nologo /target:winexe /platform:anycpu /optimize+ /codepage:65001 `
        /reference:Microsoft.CSharp.dll /reference:System.Windows.Forms.dll `
        "/win32icon:$iconPath" "/out:$output" (Join-Path $PSScriptRoot 'GeminiLauncher.cs')
    if ($LASTEXITCODE -ne 0) { throw "Gemini Launcher build failed ($LASTEXITCODE)." }
} finally {
    $icon.Dispose()
    if (Test-Path -LiteralPath $iconPath -PathType Leaf) { Remove-Item -LiteralPath $iconPath -Force }
}

Get-FileHash -LiteralPath $output -Algorithm SHA256
