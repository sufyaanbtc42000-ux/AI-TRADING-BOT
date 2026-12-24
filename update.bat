@echo off
rem Get the latest code from the main branch on GitHub.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe goto nosetup
.venv\Scripts\python.exe -m bot stopped
if errorlevel 1 goto done

git fetch origin main
if errorlevel 1 goto failed
rem Switching to a main branch without the bot would remove it from this folder.
git cat-file -e origin/main:start.bat 2>nul
if errorlevel 1 goto notmerged
rem The update may replace this very file, and Windows reads a batch file one line
rem at a time while running it. So everything from here on is a single line.
git checkout main && git merge --ff-only origin/main && .venv\Scripts\python.exe -m pip install -q -r requirements.txt && echo Updated. Run start.bat to start the bot again. || echo Update failed. See the message above. & pause & exit /b

:nosetup
echo Run setup.bat first.
goto done

:notmerged
echo The bot is not on the main branch on GitHub yet. Merge its pull request there first.
goto done

:failed
echo Update failed. See the message above.

:done
pause
