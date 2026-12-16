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
# Safety guard, added 2026-12-08 after the Mac froze twice (disk filled to 3 GB free with swap):
# every 15 s, log each bot's memory + free disk + swap to logs/mem.log, kill any bot over
# MEM_LIMIT_MB (it is restarted on the next pass), and stop every bot if free disk falls
# under DISK_STOP_GB (none is restarted until there is room again).
MEM_LIMIT_MB=${MEM_LIMIT_MB:-3000}
DISK_STOP_GB=${DISK_STOP_GB:-12}
BOTS="ev_main ev_live dashboard move_lab combo_watch live_rec combo_quote pm_combo_watch share_proxy combo_buy spread_lab"
guard() {
  local free_gb=$(df -g /System/Volumes/Data | awk 'NR==2{print $4}')
  local swap=$(sysctl -n vm.swapusage | awk '{print $6}')
  local line="$(date '+%F %T') free_disk=${free_gb}G swap_used=${swap}"
  for b in ${=BOTS}; do
    local pid=$(pgrep -f "ython -m bot[.]${b}( |$)" | head -1)
    [ -z "$pid" ] && continue
    local mb=$(( $(ps -o rss= -p $pid 2>/dev/null || echo 0) / 1024 ))
    line="$line ${b}=${mb}M"
    if [ "$mb" -gt "$MEM_LIMIT_MB" ]; then
      echo "$(date '+%F %T') KILLED bot.$b: using ${mb} MB (limit ${MEM_LIMIT_MB})" | tee -a logs/mem.log
      kill $pid; sleep 3; kill -9 $pid 2>/dev/null
    fi
  done
  echo "$line" >> logs/mem.log
  if [ "$free_gb" -lt "$DISK_STOP_GB" ]; then
    echo "$(date '+%F %T') DISK NEARLY FULL (${free_gb} GB free) - stopping every bot" | tee -a logs/mem.log
    for b in ${=BOTS}; do pkill -f "ython -m bot[.]${b}( |$)"; done
    osascript -e "display notification \"Disk nearly full (${free_gb} GB free). Bots stopped.\" with title \"arb-bot\"" 2>/dev/null
    return 1
  fi
  return 0
}
# Hourly tidy-up (2026-12-08): Owls cache files over a day old (no entry is kept longer than
# 6 h) are deleted, and log files untouched for a day are gzipped (gunzip brings them back).
tidy() {
  find data/owls_cache -type f -mmin +1440 ! -name state.json ! -name .lock -delete 2>/dev/null
  find logs -type f -name "*.log" -mtime +1 -size +1M -print0 2>/dev/null | xargs -0 gzip -6 2>/dev/null
}
LAST_TIDY=0
# Match only the Python process (a shell whose command text merely mentions
# "bot.ev_main" fooled the old pattern on 2026-11-28).
while true; do
  if [ $(( $(date +%s) - LAST_TIDY )) -gt 3600 ]; then tidy; LAST_TIDY=$(date +%s); fi
  if guard; then
    pgrep -f 'ython -m bot[.]ev_main( |$)' > /dev/null || start bot.ev_main
    pgrep -f 'ython -m bot[.]ev_live( |$)' > /dev/null || start bot.ev_live
    pgrep -f 'ython -m bot[.]dashboard( |$)' > /dev/null || start bot.dashboard "--port 8765"
    pgrep -f 'ython -m bot[.]move_lab( |$)' > /dev/null || start bot.move_lab
    pgrep -f 'ython -m bot[.]combo_watch( |$)' > /dev/null || start bot.combo_watch
    pgrep -f 'ython -m bot[.]live_rec( |$)' > /dev/null || start bot.live_rec
    pgrep -f 'ython -m bot[.]combo_quote( |$)' > /dev/null || start bot.combo_quote
    pgrep -f 'ython -m bot[.]pm_combo_watch( |$)' > /dev/null || start bot.pm_combo_watch
    pgrep -f 'ython -m bot[.]share_proxy( |$)' > /dev/null || start bot.share_proxy
    pgrep -f 'ython -m bot[.]combo_buy( |$)' > /dev/null || start bot.combo_buy
    pgrep -f 'ython -m bot[.]spread_lab( |$)' > /dev/null || start bot.spread_lab --run
  fi
  for i in 1 2 3; do sleep 15; guard > /dev/null || break; done
done
