@echo off
rem Adds what the MetaTrader 5 mode needs. Run setup.bat first.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe goto nosetup
.venv\Scripts\python.exe -m pip install "MetaTrader5>=5.0.45"
if errorlevel 1 goto failed
echo.
echo Done. Start MetaTrader 5, sign in to your account, then run: .venv\Scripts\python -m bot mt5-check
pause
exit /b 0

:nosetup
echo Run setup.bat first.
pause
exit /b 1

:failed
echo That did not work. The MetaTrader5 package needs Windows and a Python version it supports.
pause
exit /b 1
