@echo off
chcp 65001 >nul
set "PATH=%USERPROFILE%\.local\bin;%USERPROFILE%\.cargo\bin;%PATH%"
cd /d "%~dp0"
uv run bot-ctl status
echo.
pause
