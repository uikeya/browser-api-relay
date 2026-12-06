$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$profile = Join-Path $root 'data\chrome-profile'
$main = Join-Path $root 'main.py'
$created = $false
$mutex = New-Object Threading.Mutex($true, 'Local\GeminiWebProxyTray', [ref]$created)
if (-not $created) { $mutex.Dispose(); exit }

Add-Type -AssemblyName System.Windows.Forms, System.Drawing
Add-Type -TypeDefinition @"
using System;
using System.Text;
using System.Runtime.InteropServices;
public static class GeminiWindow {
    public delegate bool EnumCallback(IntPtr hwnd, IntPtr data);
    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumCallback callback, IntPtr data);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetClassName(IntPtr hwnd, StringBuilder name, int count);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hwnd);
    [DllImport("user32.dll")] public static extern IntPtr GetWindow(IntPtr hwnd, uint command);
    [DllImport("user32.dll", EntryPoint="GetWindowLongPtrW")] static extern IntPtr GetLongPtr(IntPtr hwnd, int index);
    [DllImport("user32.dll", EntryPoint="SetWindowLongPtrW")] static extern IntPtr SetLongPtr(IntPtr hwnd, int index, IntPtr value);
    [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr hwnd, IntPtr after, int x, int y, int width, int height, uint flags);
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hwnd, int command);
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hwnd);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] static extern bool IsIconic(IntPtr hwnd);
    [StructLayout(LayoutKind.Sequential)] struct Rect { public int Left, Top, Right, Bottom; }
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr hwnd, out Rect rect);
    [DllImport("user32.dll")] static extern uint GetMenuState(IntPtr menu, uint id, uint flags);
    [DllImport("user32.dll")] static extern IntPtr GetSystemMenu(IntPtr hwnd, bool revert);
    [DllImport("user32.dll")] static extern bool EnableMenuItem(IntPtr menu, uint item, uint enable);
    [DllImport("user32.dll")] static extern bool DrawMenuBar(IntPtr hwnd);
    public static IntPtr[] Find(uint pid) {
        var list = new System.Collections.Generic.List<IntPtr>();
        EnumWindows((hwnd, data) => {
            uint owner; GetWindowThreadProcessId(hwnd, out owner);
            var name = new StringBuilder(128); GetClassName(hwnd, name, name.Capacity);
            if (owner == pid && IsWindowVisible(hwnd) && GetWindow(hwnd, 4) == IntPtr.Zero && name.ToString() == "Chrome_WidgetWin_1") list.Add(hwnd);
            return true;
        }, IntPtr.Zero);
        return list.ToArray();
    }
    public static void Protect(IntPtr hwnd) {
        long ex = GetLongPtr(hwnd, -20).ToInt64();
        long style = GetLongPtr(hwnd, -16).ToInt64();
        long desiredEx = ex & ~0x80L, desiredStyle = style & ~0x20000L;
        bool changed = ex != desiredEx || style != desiredStyle;
        if (ex != desiredEx) SetLongPtr(hwnd, -20, new IntPtr(desiredEx));
        if (style != desiredStyle) SetLongPtr(hwnd, -16, new IntPtr(desiredStyle));
        IntPtr menu = GetSystemMenu(hwnd, false);
        if (menu != IntPtr.Zero && (GetMenuState(menu, 0xF060, 0) & 3) != 3) {
            EnableMenuItem(menu, 0xF060, 3); DrawMenuBar(hwnd);
        }
        if (changed) SetWindowPos(hwnd, IntPtr.Zero, 0, 0, 0, 0, 0x20 | 0x2 | 0x1 | 0x4 | 0x10);
        if (!IsIconic(hwnd)) {
            Rect rect; GetWindowRect(hwnd, out rect);
            var area = System.Windows.Forms.Screen.FromHandle(hwnd).WorkingArea;
            int width = Math.Min(1280, area.Width), height = Math.Min(900, area.Height);
            int x = Math.Max(area.Left, Math.Min(rect.Left, area.Right - width));
            int y = Math.Max(area.Top, Math.Min(rect.Top, area.Bottom - height));
            if (rect.Right - rect.Left != width || rect.Bottom - rect.Top != height || rect.Left != x || rect.Top != y)
                SetWindowPos(hwnd, IntPtr.Zero, x, y, width, height, 0x4 | 0x10);
        }
    }
}
"@ -ReferencedAssemblies System.Windows.Forms,System.Drawing

function Get-OwnedListener([int]$port, [string]$kind) {
    $listeners = @(Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue)
    if ($listeners.Count -ne 1 -or $listeners[0].LocalAddress -ne '127.0.0.1') { return $null }
    $process = Get-CimInstance Win32_Process -Filter ("ProcessId = {0}" -f $listeners[0].OwningProcess)
    if (-not $process) { return $null }
    $line = [string]$process.CommandLine
    if ($kind -eq 'Browser') {
        if ($process.Name -ine 'chrome.exe' -or $line -notmatch ('(?i)(?:^|\s)--user-data-dir=(?:"' + [regex]::Escape($profile) + '"|' + [regex]::Escape($profile) + ')(?:\s|$)') -or
            $line -notmatch '(?:^|\s)--remote-debugging-port=9222(?:\s|$)') { return $null }
    } else {
        if ($process.Name -notmatch '^pythonw?\.exe$' -or $line -notmatch ('(?i)(?:^|\s)(?:"' + [regex]::Escape($main) + '"|' + [regex]::Escape($main) + ')(?:\s|$)')) { return $null }
    }
    return $process
}

$script:browserProcess = $null
function Update-Windows {
    if ($script:browserProcess) {
        $live = Get-Process -Id $script:browserProcess.Id -ErrorAction SilentlyContinue
        if (-not $live -or $live.StartTime -ne $script:browserProcess.StartTime) { $script:browserProcess = $null }
    }
    if (-not $script:browserProcess) {
        $owned = Get-OwnedListener 9222 'Browser'
        if (-not $owned) { return @() }
        $script:browserProcess = Get-Process -Id $owned.ProcessId -ErrorAction Stop
    }
    $windows = @([GeminiWindow]::Find([uint32]$script:browserProcess.Id))
    foreach ($window in $windows) {
        [GeminiWindow]::Protect($window)
    }
    return $windows
}

$menu = New-Object System.Windows.Forms.ContextMenuStrip
$showItem = $menu.Items.Add('显示/前置 Gemini 窗口')
$logItem = $menu.Items.Add('打开代理日志')
$statusItem = $menu.Items.Add('查看代理状态')
$closeItem = $menu.Items.Add('安全关闭专用浏览器与代理')
$icon = New-Object System.Windows.Forms.NotifyIcon
$chromeIcon = $null
try {
    $chrome = Join-Path $env:ProgramFiles 'Google\Chrome\Application\chrome.exe'
    $chromeIcon = [System.Drawing.Icon]::ExtractAssociatedIcon($chrome)
} catch { }
$icon.Icon = if ($chromeIcon) { $chromeIcon } else { [System.Drawing.SystemIcons]::Application }
$icon.Text = 'Gemini 网页代理'
$icon.ContextMenuStrip = $menu
$icon.Visible = $true
$logForm = New-Object System.Windows.Forms.Form
$logForm.Text = 'Gemini 网页代理日志'
$logForm.Size = New-Object System.Drawing.Size(900, 600)
$logText = New-Object System.Windows.Forms.TextBox
$logText.Multiline = $true
$logText.ReadOnly = $true
$logText.ScrollBars = 'Both'
$logText.WordWrap = $false
$logText.Dock = 'Fill'
$logForm.Controls.Add($logText)
$logForm.Add_Resize({
    if ($logForm.WindowState -eq 'Minimized') { $logForm.Hide() }
})
$logForm.Add_FormClosing({
    if ($_.CloseReason -eq 'UserClosing') { $_.Cancel = $true; $logForm.Hide() }
})
function Update-LogWindow {
    if (-not $logForm.Visible) { return }
    $path = Join-Path $root 'data\proxy.log'
    try {
        $stream = New-Object IO.FileStream($path, [IO.FileMode]::Open, [IO.FileAccess]::Read, ([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete))
        try {
            if ($stream.Length -gt 131072) { [void]$stream.Seek(-131072, [IO.SeekOrigin]::End) }
            $reader = New-Object IO.StreamReader($stream, [Text.Encoding]::UTF8)
            try { $content = $reader.ReadToEnd() } finally { $reader.Dispose() }
        } finally { $stream.Dispose() }
        if ($logText.Text -ne $content) { $logText.Text = $content; $logText.SelectionStart = $logText.TextLength; $logText.ScrollToCaret() }
    } catch { $logText.Text = '暂时无法读取代理日志。' }
}
$logItem.Add_Click({
    $logForm.Show()
    $logForm.WindowState = 'Normal'
    Update-LogWindow
    $logForm.Activate()
})
$showItem.Add_Click({
    try {
        $windows = @(Update-Windows)
        if ($windows.Count -eq 0) { [System.Windows.Forms.MessageBox]::Show('专用浏览器未运行。') | Out-Null; return }
        [GeminiWindow]::ShowWindow($windows[0], 9) | Out-Null
        [GeminiWindow]::Protect($windows[0])
        $foreground = [GeminiWindow]::SetForegroundWindow($windows[0])
        if (-not $foreground -or [GeminiWindow]::GetForegroundWindow() -ne $windows[0]) {
            [System.Windows.Forms.MessageBox]::Show('窗口无法前置，可能位于其他虚拟桌面。请切换到专用浏览器所在的桌面。') | Out-Null
        }
    } catch { [System.Windows.Forms.MessageBox]::Show($_.Exception.Message) | Out-Null }
})
$icon.Add_DoubleClick({ $showItem.PerformClick() })
$statusItem.Add_Click({
    $browser = Get-OwnedListener 9222 'Browser'
    $proxy = Get-OwnedListener 8102 'Proxy'
    $browserText = if ($browser) { '运行中' } else { '未运行' }
    $proxyText = if ($proxy) { '运行中' } else { '未运行' }
    [System.Windows.Forms.MessageBox]::Show("专用浏览器：$browserText`n代理：$proxyText", 'Gemini 网页代理状态') | Out-Null
})
$closeItem.Add_Click({
    try {
        $browser = Get-OwnedListener 9222 'Browser'
        $proxy = Get-OwnedListener 8102 'Proxy'
        if ($proxy -and @(Get-NetTCPConnection -LocalPort 8102 -State Established -ErrorAction SilentlyContinue | Where-Object OwningProcess -eq $proxy.ProcessId).Count) {
            $answer = [System.Windows.Forms.MessageBox]::Show('代理仍有客户端连接，可能正在处理请求。确定关闭吗？', 'Gemini 网页代理', 'YesNo', 'Question')
            if ($answer -ne 'Yes') { return }
        }
        $proxy = Get-OwnedListener 8102 'Proxy'
        if ($proxy) {
            $proxyProcess = Get-Process -Id $proxy.ProcessId -ErrorAction Stop
            Stop-Process -InputObject $proxyProcess -ErrorAction Stop
            if (-not $proxyProcess.WaitForExit(10000)) { throw '代理未能停止，专用浏览器仍在运行。' }
        }
        $browser = Get-OwnedListener 9222 'Browser'
        if ($browser) {
            $python = Join-Path $root '.venv\Scripts\python.exe'
            $code = @'
import asyncio
from playwright.async_api import async_playwright
async def close():
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp("http://127.0.0.1:9222")
        session = await browser.new_browser_cdp_session()
        await session.send("Browser.close")
asyncio.run(close())
'@
            $code | & $python -
            if ($LASTEXITCODE -ne 0) { throw '代理已停止，但专用浏览器关闭失败。' }
        }
        $icon.Visible = $false
        [System.Windows.Forms.Application]::ExitThread()
    } catch { [System.Windows.Forms.MessageBox]::Show($_.Exception.Message, '关闭失败') | Out-Null }
})
$timer = New-Object System.Windows.Forms.Timer
$timer.Interval = 3000
$startedAt = [DateTime]::UtcNow
$timer.Add_Tick({
    try {
        Update-Windows | Out-Null
        Update-LogWindow
        if (([DateTime]::UtcNow - $startedAt).TotalSeconds -gt 300 -and -not $script:browserProcess -and -not (Get-OwnedListener 8102 'Proxy')) {
            $icon.Visible = $false
            [System.Windows.Forms.Application]::ExitThread()
        }
    } catch { }
})
try {
    Update-Windows | Out-Null
    $timer.Start()
    [System.Windows.Forms.Application]::Run()
} finally {
    $timer.Stop(); $timer.Dispose(); $logForm.Dispose(); $icon.Visible = $false; $icon.Dispose(); $menu.Dispose()
    if ($chromeIcon) { $chromeIcon.Dispose() }
    $mutex.ReleaseMutex(); $mutex.Dispose()
}
