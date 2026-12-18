#!/bin/zsh
set -e
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
cd "$(dirname "$0")"

echo "=== Discord Agent Hub (macOS セットアップ) ==="
uv python install 3.11
uv sync --python 3.11
uv run python scripts/install_antigravity_config.py
uv run verify-discord
echo ""
echo "セットアップ完了！ bot-start.command / bot-stop.command / bot-status.command が使えます。"
