@echo off
chcp 65001 >nul
set "PATH=%USERPROFILE%\.local\bin;%USERPROFILE%\.cargo\bin;%PATH%"
cd /d "%~dp0"

echo === Discord Agent Hub (Windows セットアップ) ===
where uv >nul 2>nul
if errorlevel 1 (
    echo [エラー] uv が見つかりません。PowerShell で以下を実行して uv をインストールしてください:
    echo   powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
    pause
    exit /b 1
)

uv python install 3.11
if errorlevel 1 goto :err
uv sync --python 3.11
if errorlevel 1 goto :err
uv run python scripts/install_antigravity_config.py
if errorlevel 1 goto :err
uv run verify-discord

echo.
echo === セットアップ処理が完了しました ===
echo 1. .env の DISCORD_BOT_TOKEN= に MacBook と同じトークンが入っているか確認してください
echo 2. bot-start.bat / bot-stop.bat / bot-status.bat で Bot を起動・停止できます
pause
exit /b 0

:err
echo.
echo [エラー] セットアップ中に問題が発生しました。出力を確認してください。
pause
exit /b 1
