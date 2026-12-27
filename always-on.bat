@echo off
rem Keeps a PC that is plugged in awake, so that the bot can run day and night.
rem Run "always-on.bat off" to go back to sleeping after 30 minutes.
if /i "%~1"=="off" goto off
powercfg /change standby-timeout-ac 0
if errorlevel 1 goto failed
powercfg /change hibernate-timeout-ac 0
powercfg /change disk-timeout-ac 0
rem A laptop goes on with its lid closed. A desktop PC has no such setting: no harm done.
powercfg /setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0 >nul 2>nul
powercfg /setactive SCHEME_CURRENT >nul 2>nul
echo This PC now stays awake while it is plugged in. The screen may still turn off.
goto done

:off
powercfg /change standby-timeout-ac 30
powercfg /setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 1 >nul 2>nul
powercfg /setactive SCHEME_CURRENT >nul 2>nul
echo This PC sleeps again after 30 minutes without use.
goto done

:failed
echo Windows did not allow it. Set Sleep to Never under Settings, System, Power.

:done
pause
