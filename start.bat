@echo off
title AI Trading Bot
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
    echo Run setup.bat first.
    pause
    exit /b 1
)

:loop
.venv\Scripts\python.exe -m bot run
if %errorlevel% equ 0 goto stopped
if %errorlevel% equ 2 goto stopped
echo Bot exited unexpectedly. Restarting in 60 seconds. Press Ctrl+C to cancel.
timeout /t 60 /nobreak >nul
goto loop

:stopped
echo Bot stopped.
pause
