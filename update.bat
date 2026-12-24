@echo off
rem Get the latest code from the main branch on GitHub.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe goto nosetup
.venv\Scripts\python.exe -m bot stopped
if errorlevel 1 goto done

git fetch origin main
if errorlevel 1 goto failed
git checkout main
if errorlevel 1 goto failed
git merge --ff-only origin/main
if errorlevel 1 goto failed
.venv\Scripts\python.exe -m pip install -q -r requirements.txt
if errorlevel 1 goto failed
echo Updated. Run start.bat to start the bot again.
goto done

:nosetup
echo Run setup.bat first.
goto done

:failed
echo Update failed. See the message above.

:done
pause
