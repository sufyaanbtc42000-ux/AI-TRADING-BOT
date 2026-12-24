@echo off
cd /d "%~dp0"
where py >nul 2>nul
if errorlevel 1 (
    echo Python was not found. Install Python 3.11 or newer from https://www.python.org/downloads/
    pause
    exit /b 1
)
if not exist .venv py -3 -m venv .venv
if errorlevel 1 goto failed
.venv\Scripts\python.exe -c "import sys; sys.exit(sys.version_info < (3, 11))"
if errorlevel 1 (
    echo Python 3.11 or newer is required. Install it, delete the .venv folder and try again.
    pause
    exit /b 1
)
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 goto failed
if not exist .env copy .env.example .env >nul
echo.
echo Setup finished. Next: open .env in Notepad and add your Telegram details.
pause
exit /b 0

:failed
echo Setup failed. See the message above.
pause
exit /b 1
