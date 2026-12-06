@echo off
chcp 65001 >nul
title 关闭 Gemini Web Proxy
echo.
echo   正在关闭 Gemini Web Proxy ...
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop.ps1"
echo.
echo   操作已完成，窗口将在 3 秒后自动关闭。
timeout /t 3 >nul
