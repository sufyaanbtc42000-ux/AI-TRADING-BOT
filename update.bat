@echo off
rem Get the latest code from GitHub. Restart the bot afterwards.
cd /d "%~dp0"
git pull --ff-only
if errorlevel 1 goto failed
.venv\Scripts\python.exe -m pip install -q -r requirements.txt
if errorlevel 1 goto failed
echo Updated. Close the bot window with Ctrl+C and run start.bat again.
pause
exit /b 0

:failed
echo Update failed. See the message above.
pause
exit /b 1
