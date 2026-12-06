@echo off
cd /d "%~dp0"
if not exist "%~dp0.venv\Scripts\pythonw.exe" (
    start "" wscript.exe "%~dp0deploy\bootstrap-hidden.vbs" Browser
    exit /b
)
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0deploy\hidden-launch.pyw" Browser
exit /b
