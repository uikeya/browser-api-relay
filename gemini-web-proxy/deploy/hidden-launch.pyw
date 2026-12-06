"""Run a project component without creating a console window."""
import os
from pathlib import Path
import subprocess
import sys

if len(sys.argv) != 2 or sys.argv[1] not in ("Proxy", "Browser"):
    sys.exit(2)

runner = Path(__file__).with_name("run-at-logon.ps1")
powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
result = subprocess.run(
    [str(powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
     "-File", str(runner), "-Component", sys.argv[1]],
    creationflags=subprocess.CREATE_NO_WINDOW,
)
sys.exit(result.returncode)
