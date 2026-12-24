@echo off
title AI Trading Bot - MetaTrader 5
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe goto nosetup

:loop
.venv\Scripts\python.exe -m bot mt5
if %errorlevel% equ 0 goto stopped
if %errorlevel% equ 2 goto stopped
rem Windows' own code for a program that was ended with Ctrl+C or Ctrl+Break.
if %errorlevel% equ -1073741510 goto stopped
echo Bot exited unexpectedly. Restarting in 60 seconds. Press Ctrl+C to cancel.
rem "timeout" refuses to work without a keyboard, so "ping" is the fallback.
timeout /t 60 /nobreak >nul 2>nul
if errorlevel 1 ping -n 61 127.0.0.1 >nul
goto loop

:nosetup
echo Run setup.bat first, then setup-mt5.bat.
pause
exit /b 1

:stopped
echo Bot stopped.
pause
