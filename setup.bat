@echo off
setlocal
cd /d "%~dp0"

if exist .venv\Scripts\python.exe goto install

rem Find Python: the "py" launcher from python.org, or else "python".
set "PY=py -3"
%PY% -c "import venv" >nul 2>nul
if errorlevel 1 set "PY=python"
%PY% -c "import venv" >nul 2>nul
if errorlevel 1 goto nopython
%PY% -m venv .venv
if errorlevel 1 goto failed

:install
.venv\Scripts\python.exe -c "import sys; sys.exit(sys.version_info < (3, 11))"
if errorlevel 1 goto oldpython
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 goto failed
if not exist .env copy .env.example .env >nul
if not exist config.toml copy config.default.toml config.toml >nul
echo.
echo Setup finished. Next: open .env in Notepad and add your Telegram details.
pause
exit /b 0

:nopython
echo Python was not found. Install Python 3.11 or newer from https://www.python.org/downloads/
echo Then close this window and run setup.bat again.
pause
exit /b 1

:oldpython
echo Python 3.11 or newer is needed. Install it, delete the .venv folder and run setup.bat again.
pause
exit /b 1

:failed
echo Setup failed. See the message above.
pause
exit /b 1
