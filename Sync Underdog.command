#!/bin/zsh
# Double-click: log in to Underdog in the window that opens; every entry is then synced.
cd "$(dirname "$0")" || exit 1
echo "Underdog: log in in the Chrome window that opens. It closes by itself."
.venv/bin/python -m bot.underdog_login && .venv/bin/python -m bot.underdog_sync
echo ""
echo "Done - you can close this window."
