@echo off
rem Start the MetaTrader 5 bot whenever you sign in to Windows. Run "autostart-mt5.bat off" to undo.
cd /d "%~dp0"
if /i "%~1"=="off" goto off
if not exist .venv\Scripts\python.exe goto nosetup
.venv\Scripts\python.exe -m bot autostart mt5
goto done

:off
del "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\ai-trading-bot-mt5.bat" 2>nul
echo Autostart is off.
goto done

:nosetup
echo Run setup.bat first, then setup-mt5.bat.

:done
pause
