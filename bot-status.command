#!/bin/zsh
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
cd "$(dirname "$0")" || exit 1
uv run bot-ctl status
echo ""
read -k 1 "?キーを押すとウィンドウを閉じます..."
