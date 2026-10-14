"""
Risk manager. The executor MUST check this before sending any order.
Every limit here is a hard stop, not a suggestion — if you want to loosen
one, edit config.py deliberately, don't bypass this module.
"""

import json
import os
import time
from . import config, db


class RiskManager:
    def __init__(self, max_trade_size_dollars=None, max_daily_loss_dollars=None,
                 max_concurrent_positions=None, state_path=None):
        # Optional per-instance overrides, added 2026-09-16 so bot/ev_main.py
        # can run its own RiskManager with +EV's own, smaller caps
        # (config.EV_TRADE_SIZE_DOLLARS/_MAX_DAILY_LOSS_DOLLARS/
        # _MAX_CONCURRENT_POSITIONS) instead of arb's, since a +EV bet is
        # unhedged risk, not the hedged-pair risk these defaults were sized
        # for. None (the default) keeps every existing caller's behavior
        # identical - reads the same global config.MAX_* constants as before.
        self.max_trade_size_dollars = (
            max_trade_size_dollars if max_trade_size_dollars is not None
            else config.MAX_TRADE_SIZE_DOLLARS)
        self.max_daily_loss_dollars = (
            max_daily_loss_dollars if max_daily_loss_dollars is not None
            else config.MAX_DAILY_LOSS_DOLLARS)
        self.max_concurrent_positions = (
            max_concurrent_positions if max_concurrent_positions is not None
            else config.MAX_CONCURRENT_POSITIONS)
        self.kill_switch_active = False
        self.daily_loss = 0.0
        self.daily_reset_ts = self._today_start()
        # 2026-10-13: daily_loss lived only in memory, so every restart
        # (deploys, OOM kills, systemd restarts) silently reset the
        # MAX_DAILY_LOSS_DOLLARS kill switch to $0. With a state_path, the
        # day's running loss is saved on every change and reloaded on start.
        self.state_path = state_path
        self._load_state()
        self.open_position_count = 0
        # Real gap found 2026-09-16 building order placement: bot/main.py's
        # poll_once() calls execute_matched_opportunity() again every
        # cycle for every game that still clears MIN_ARB_EDGE - with no
        # tracking of "have I already tried this specific game", a
        # persistent multi-cycle opportunity (documented elsewhere in this
        # project as common, not rare) would get executed AGAIN and AGAIN,
        # stacking multiple real positions on ONE underlying game instead
        # of diversifying across MAX_CONCURRENT_POSITIONS different games
        # - exactly the concentrated-risk scenario that cap exists to
        # prevent, silently defeated. `executed_game_keys` is deliberately
        # a plain set with no expiry: once a game_key has had a real send
        # attempted (filled, partial, or failed - see mark_executed's own
        # call site), it is never retried again for the rest of this
        # process's run, full stop - the conservative starting choice for
        # a first real-money test, not a permanent architectural limit.
        self.executed_game_keys: set[str] = set()

    def has_executed(self, game_key: str) -> bool:
        return game_key in self.executed_game_keys

    def mark_executed(self, game_key: str) -> None:
        self.executed_game_keys.add(game_key)

    def unmark_executed(self, game_key: str) -> None:
        """Only for an attempt that provably opened NO position (Kalshi leg
        filled nothing, Polymarket never sent) - see bot/executor.py."""
        self.executed_game_keys.discard(game_key)

    def _today_start(self):
        # Midnight local time, naive but fine for a starter bot.
        t = time.localtime()
        return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))

    def _maybe_reset_daily(self):
        if time.time() - self.daily_reset_ts > 86400:
            self.daily_loss = 0.0
            self.daily_reset_ts = self._today_start()
            self._save_state()

    def _load_state(self):
        if not self.state_path:
            return
        try:
            with open(self.state_path) as f:
                st = json.load(f)
        except (OSError, ValueError):
            return
        if abs(float(st.get("day_start", 0)) - self.daily_reset_ts) < 1:
            self.daily_loss = float(st.get("daily_loss", 0.0))

    def _save_state(self):
        if not self.state_path:
            return
        tmp = self.state_path + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump({"day_start": self.daily_reset_ts, "daily_loss": self.daily_loss}, f)
            os.replace(tmp, self.state_path)
        except OSError:
            pass

    def kill(self, reason: str):
        self.kill_switch_active = True
        db.log_snapshot("SYSTEM", "kill_switch", None, None, None, None)
        raise SystemExit(f"KILL SWITCH ACTIVATED: {reason}")

    def can_trade(self, trade_size_dollars: float) -> tuple[bool, str]:
        self._maybe_reset_daily()

        if self.kill_switch_active:
            return False, "kill switch is active"

        if trade_size_dollars > self.max_trade_size_dollars:
            return False, (
                f"trade size ${trade_size_dollars:.2f} exceeds "
                f"MAX_TRADE_SIZE_DOLLARS ${self.max_trade_size_dollars:.2f}"
            )

        if self.daily_loss <= -self.max_daily_loss_dollars:
            return False, (
                f"daily loss ${-self.daily_loss:.2f} has hit the cap "
                f"${self.max_daily_loss_dollars:.2f}"
            )

        if self.open_position_count >= self.max_concurrent_positions:
            return False, (
                f"already at MAX_CONCURRENT_POSITIONS "
                f"({self.max_concurrent_positions})"
            )

        return True, "ok"

    def record_pnl(self, realized_pnl: float) -> None:
        """A trade that opened and closed in one go (a fully hedged arb):
        books its PnL without touching the open-position count. Before
        2026-10-11 these went through record_fill_result(position_closed=
        True), which decremented a count they had never incremented - i.e.
        silently freed a slot held by a real naked position."""
        self._maybe_reset_daily()
        self.daily_loss += realized_pnl
        self._save_state()
        if self.daily_loss <= -self.max_daily_loss_dollars:
            self.kill(
                f"Daily loss cap hit: ${-self.daily_loss:.2f} >= "
                f"${self.max_daily_loss_dollars:.2f}"
            )

    def record_fill_result(self, realized_pnl: float, position_closed: bool):
        self._maybe_reset_daily()
        self.daily_loss += realized_pnl
        self._save_state()
        if position_closed:
            self.open_position_count = max(0, self.open_position_count - 1)
        else:
            self.open_position_count += 1

        if self.daily_loss <= -self.max_daily_loss_dollars:
            self.kill(
                f"Daily loss cap hit: ${-self.daily_loss:.2f} >= "
                f"${self.max_daily_loss_dollars:.2f}"
            )
