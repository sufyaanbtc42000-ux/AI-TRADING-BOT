@echo off
rem Start the bot whenever you sign in to Windows. Run "autostart.bat off" to undo.
set "LINK=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\ai-trading-bot.bat"
if /i "%~1"=="off" goto off
> "%LINK%" echo @start "" "%~dp0start.bat"
if not exist "%LINK%" goto failed
echo Autostart is on: the bot will start when you sign in to Windows.
goto done

:off
if exist "%LINK%" del "%LINK%"
echo Autostart is off.
goto done

:failed
echo Could not turn autostart on. See the message above.

:done
pause
