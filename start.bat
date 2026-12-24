@echo off
chcp 65001 >nul 2>&1
setlocal enabledelayedexpansion
cd /d "%~dp0"
title aistudio-api 号池网关

set "PORT_FLAG="
if not "%AISTUDIO_PORT%"=="" set "PORT_FLAG=-Port %AISTUDIO_PORT%"

set "NO_BROWSER_FLAG="
if "%AISTUDIO_NO_BROWSER%"=="1" set "NO_BROWSER_FLAG=-NoBrowser"

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\launcher.ps1" %PORT_FLAG% %NO_BROWSER_FLAG%
set "EXIT_CODE=%ERRORLEVEL%"

if %EXIT_CODE% neq 0 (
    echo.
    echo [aistudio-api] 启动器已退出，exit code %EXIT_CODE%。
    pause
)
exit /b %EXIT_CODE%
