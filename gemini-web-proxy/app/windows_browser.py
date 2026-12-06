"""Windows window handling for the dedicated local Chrome."""

import ctypes
from ctypes import wintypes


def restore_window_behind(pid: int) -> bool:
    """Restore this dedicated process's minimized windows behind all other windows."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    signatures = {
        "FindWindowExW": ((wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR), wintypes.HWND),
        "GetWindowThreadProcessId": ((wintypes.HWND, ctypes.POINTER(wintypes.DWORD)), wintypes.DWORD),
        "GetWindow": ((wintypes.HWND, wintypes.UINT), wintypes.HWND),
        "IsWindowVisible": ((wintypes.HWND,), wintypes.BOOL),
        "IsIconic": ((wintypes.HWND,), wintypes.BOOL),
        "SetWindowPos": ((wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                          ctypes.c_int, ctypes.c_int, wintypes.UINT), wintypes.BOOL),
        "ShowWindowAsync": ((wintypes.HWND, ctypes.c_int), wintypes.BOOL),
    }
    for name, (arguments, result) in signatures.items():
        function = getattr(user32, name)
        function.argtypes = arguments
        function.restype = result

    gw_owner = 4
    hwnd = None
    candidates = []
    while True:
        hwnd = user32.FindWindowExW(None, hwnd, "Chrome_WidgetWin_1", None)
        if not hwnd:
            break
        owner_pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner_pid))
        if (owner_pid.value == pid and user32.IsWindowVisible(hwnd) and user32.IsIconic(hwnd)
                and not user32.GetWindow(hwnd, gw_owner)):
            candidates.append(hwnd)

    hwnd_bottom = 1
    swp_nosize, swp_nomove, swp_noactivate, swp_asyncwindowpos = 0x1, 0x2, 0x10, 0x4000
    sw_shownoactivate = 4
    restored = False
    for candidate in candidates:
        if user32.IsIconic(candidate) and user32.SetWindowPos(candidate, hwnd_bottom, 0, 0, 0, 0,
                               swp_nosize | swp_nomove | swp_noactivate | swp_asyncwindowpos):
            restored = bool(user32.ShowWindowAsync(candidate, sw_shownoactivate)) or restored
    return restored
