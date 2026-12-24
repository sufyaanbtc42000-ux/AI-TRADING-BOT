@echo off
rem Start the bot whenever you sign in to Windows. Run "autostart.bat off" to undo.
set "LINK=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\ai-trading-bot.bat"
if /i "%~1"=="off" (
    if exist "%LINK%" del "%LINK%"
    echo Autostart is off.
    pause
    exit /b 0
)
> "%LINK%" echo @start "" "%~dp0start.bat"
echo Autostart is on: the bot will start when you sign in to Windows.
pause
