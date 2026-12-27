@echo off
rem Get the latest code from the main branch on GitHub.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe goto nosetup
rem 3 means the bot is running. After any other fault, the update may be the cure.
.venv\Scripts\python.exe -m bot stopped 2>nul
if %errorlevel% equ 3 goto done

git fetch origin +refs/heads/main:refs/remotes/origin/main
if errorlevel 1 goto failed
rem Switching to a main branch without the bot would remove it from this folder.
git cat-file -e origin/main:start.bat 2>nul
if errorlevel 1 goto notmerged
rem A copy made from one branch only has no main branch of its own yet.
git show-ref --verify --quiet refs/heads/main
if errorlevel 1 git branch main origin/main
rem The update may replace this very file, and Windows reads a batch file one line
rem at a time while running it. So everything from here on is a single line.
git checkout main && git merge --ff-only origin/main && .venv\Scripts\python.exe -m pip install -q -r requirements.txt && echo Updated. Now start the bot again, with start.bat or start-mt5.bat. || echo Update failed. See the message above. & pause & exit /b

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
