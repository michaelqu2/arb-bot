#!/bin/zsh
# Keeps the +EV bots (paper: EV_DRY_RUN=1 in .env) and the Bet Tracker running on
# this Mac: every 60 s, restarts any of them that stopped. Started 2026-11-28
# (Michael: "keep the +ev bot running"). Run with:
#   nohup caffeinate -i tools/keep_ev_running.sh > logs/keep_ev_running.log 2>&1 &
# Doesn't survive a reboot or logout - start it again after one.
cd "$(dirname "$0")/.." || exit 1
start() {   # $1 = module, $2 = extra args
  local ts=$(date +%Y%m%d_%H%M%S)
  local log="logs/${1#bot.}_${ts}.log"
  [ "$1" = "bot.dashboard" ] && log="logs/dashboard.log"
  echo "$(date '+%F %T') starting $1"
  nohup caffeinate -i env -u ARB_DB_PATH .venv/bin/python -m $1 ${=2} > "$log" 2>&1 &
}
# Match only the Python process (a shell whose command text merely mentions
# "bot.ev_main" fooled the old pattern on 2026-11-28).
while true; do
  pgrep -f 'ython -m bot[.]ev_main( |$)' > /dev/null || start bot.ev_main
  pgrep -f 'ython -m bot[.]ev_live( |$)' > /dev/null || start bot.ev_live
  pgrep -f 'ython -m bot[.]dashboard( |$)' > /dev/null || start bot.dashboard "--port 8765"
  pgrep -f 'ython -m bot[.]move_lab( |$)' > /dev/null || start bot.move_lab
  pgrep -f 'ython -m bot[.]combo_watch( |$)' > /dev/null || start bot.combo_watch
  pgrep -f 'ython -m bot[.]live_rec( |$)' > /dev/null || start bot.live_rec
  pgrep -f 'ython -m bot[.]combo_quote( |$)' > /dev/null || start bot.combo_quote
  pgrep -f 'ython -m bot[.]pm_combo_watch( |$)' > /dev/null || start bot.pm_combo_watch
  sleep 60
done
