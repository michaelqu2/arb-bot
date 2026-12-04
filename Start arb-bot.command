#!/bin/zsh
# Starts the arb-bot watchdog (it then starts and keeps up the six recorders). Opened automatically at login
# (System Settings > General > Login Items). Safe to double-click any time: does nothing if it's already running.
cd /Users/michaelqu/Downloads/arb-bot || exit 1
if pgrep -f "keep_ev_running.sh" > /dev/null; then
  echo "arb-bot watchdog is already running."
else
  nohup caffeinate -i tools/keep_ev_running.sh >> logs/keep_ev_running.log 2>&1 &
  echo "arb-bot watchdog started $(date). The recorders come up within a minute."
fi
echo "You can close this window."
