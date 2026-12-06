@echo off
cd /d "%~dp0"
if not exist "%~dp0.venv\Scripts\pythonw.exe" (
    start "" wscript.exe "%~dp0deploy\bootstrap-hidden.vbs" Proxy
    exit /b
)
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0deploy\hidden-launch.pyw" Proxy
exit /b
