import importlib

import pytest

from bot import bet_test as bt
from bot import pick_alert as al
from bot import pick_test as pt


def pick(**k):
    p = {"app": "underdog_std", "bkey": "e1|pts-A|underdog_std|20.5|over", "event_id": "e1", "league": "NBA", "game": "A @ B",
         "start": 10_000.0, "player": "Al Player", "stat": "points", "odd_id": "pts-A", "line": 20.5, "side": "over",
         "mult": 1.871, "be": pt.breakeven("underdog_std"), "p_best": 0.56, "p_exch": 0.56, "n_best": 3, "edge": 0.04,
         "flags": 0, "seen_s": 60, "detail": {"basis": None}}
    p.update(k)
    return p


NOW = 9_000.0


def test_rule_passes_a_clean_pick():
    assert al.qualifies(pick(), NOW)


@pytest.mark.parametrize("change", [
    {"app": "sleeper"},                       # Underdog only
    {"flags": 1},                             # a sharp-check flag
    {"start": NOW + 300},                     # starts within 10 min
    {"seen_s": 10},                           # flickering on the board
    {"mult": 2.3},                            # long shot (x2.2+ per pick vs the 3.5x 2-pick break-even)
    {"p_exch": None},                         # no exchange price
    {"p_exch": 0.53},                         # exchanges don't agree
    {"edge": 0.015},                          # under the 3+ books bar (2%)
    {"n_best": 1, "edge": 0.03},              # one book: bar is 4%
])
def test_rule_rejects(change):
    assert not al.qualifies(pick(**change), NOW)


def test_placeable_needs_a_partner_from_another_game():
    a, same = pick(), pick(bkey="e1|y", player="Same Game")
    assert al.placeable([a, same]) == []                               # two entry picks, one game: can't build an entry
    b = pick(bkey="e2|x", event_id="e2", player="Bo Other", edge=0.05)
    assert len(al.placeable([a, same, b])) == 3
    s1 = pick(bkey="e3|s", event_id="e3", app="underdog", mult=1.9, be=pt.breakeven("underdog"))
    assert al.placeable([a, s1]) == [s1]                               # a lone entry pick doesn't count, a single does
    assert al.ready([s1]) and al.ready(al.placeable([a, b]))          # a lone single can go out on its own
    assert not al.ready(al.placeable([a]))


def test_message_numbers_every_pick_in_one_list():
    a, b = pick(), pick(bkey="e2|x", event_id="e2", player="Bo Other", edge=0.05)
    s1 = pick(bkey="e3|s", event_id="e3", app="underdog", player="Cy Single", mult=1.9, be=pt.breakeven("underdog"))
    txt = al.message([b, s1], [a, b, s1], NOW)
    assert txt.splitlines()[0].endswith("· $10 each") and txt.splitlines()[1] == "2 entry · 1 single"
    assert "ENTRY PICKS" in txt and "SINGLES" in txt
    assert "1 Other O20.5 points  new" in txt and "2 Player O20.5 points\n" in txt and "3 Single O20.5 points  new" in txt
    assert "pays 1.90x" in txt and "BEST 1+2: 3.50x" in txt and 'Placed? Reply "1 2"' in txt
    assert "56.0% (need 53.4%) +5.0%\n  3 books, exch 56%" in txt
    assert max(len(l) for l in txt.splitlines()) <= 30                 # fits a phone line


def _setup(tmp_path, monkeypatch, picks):
    monkeypatch.setattr(bt, "DB", str(tmp_path / "t.db"))
    monkeypatch.setattr(al, "_schema", set())
    monkeypatch.setattr(pt, "_ready_schema", set())
    monkeypatch.setitem(al.RULE, "since", 0.0)
    sent = []
    monkeypatch.setattr(al.Alerts, "_send", staticmethod(lambda text, save, new: sent.append((sorted(p["bkey"] for p in new), text))))
    monkeypatch.setattr(al.threading, "Thread", lambda target, args, daemon: type("T", (), {"start": lambda self: target(*args)})())
    monkeypatch.setattr(pt.T, "now_picks", picks)
    monkeypatch.setattr(pt.T, "scan_ts", NOW)
    return sent


def test_lone_pick_waits_for_a_partner(tmp_path, monkeypatch):
    sent = _setup(tmp_path, monkeypatch, [pick(), pick(bkey="e3|z", event_id="e3", app="sleeper")])
    a = al.Alerts()
    assert a.step(NOW) == [] and sent == []                            # only one placeable pick: no alert yet
    pt.T.now_picks = [pick(), pick(bkey="e2|x", event_id="e2", player="Bo")]
    assert sorted(p["bkey"] for p in a.step(NOW + 5)) == ["e1|pts-A|underdog_std|20.5|over", "e2|x"]
    assert a.step(NOW + 10) == []                                     # never twice
    assert al.Alerts().step(NOW + 20) == []                           # survives a restart (read back from the table)
    with bt._lock:
        assert al.conn().execute("SELECT COUNT(*) FROM pick_alerts").fetchone()[0] == 2


def test_no_alerts_when_book_prices_are_old(monkeypatch):
    monkeypatch.setitem(al.RULE, "since", 0.0)
    monkeypatch.setattr(pt.T, "now_picks", [pick()])
    monkeypatch.setattr(pt.T, "scan_ts", NOW - 3600)                   # the Mac slept
    assert al.Alerts().step(NOW) == []


def test_switch_off(monkeypatch):
    monkeypatch.setenv("PICK_ALERTS", "0")
    assert not importlib.reload(al).enabled()
    monkeypatch.delenv("PICK_ALERTS")
    importlib.reload(al)


def test_no_alerts_while_underdog_board_silent(monkeypatch):
    from bot import pick_alert as pa, pickem_board as pb
    monkeypatch.setattr(pb.BOARD, "ok_ts", 1000.0)
    monkeypatch.setattr(pb.BOARD_STD, "ok_ts", 1000.0)
    assert not pa._board_down(1100.0)
    assert pa._board_down(1000.0 + pa.BOARD_MAX_SILENCE_S + 1)
    monkeypatch.setattr(pb.BOARD, "ok_ts", 0.0)
    monkeypatch.setattr(pb.BOARD_STD, "ok_ts", 0.0)
    assert not pa._board_down(5000.0)      # never loaded: other checks handle it


def test_partner_rule():
    near = pick(bkey="e2|n", event_id="e2", edge=0.008, p_exch=0.54, p_best=0.54)
    assert al.is_partner(near, NOW) and not al.qualifies(near, NOW)
    assert not al.is_partner(pick(**{**near, "p_exch": 0.52}), NOW)     # exchanges below break-even
    assert not al.is_partner(pick(**{**near, "edge": -0.005}), NOW)     # under 0%
    assert not al.is_partner(pick(**{**near, "app": "underdog"}), NOW)  # singles never partner
    assert not al.is_partner(pick(**{**near, "mult": 2.3}), NOW)        # long shot
    assert not al.is_partner(pick(), NOW)                               # a pick that passes the rule isn't a "partner"


def test_partner_fills_an_entry_but_never_alerts_alone(tmp_path, monkeypatch):
    monkeypatch.setitem(al.PARTNER, "since", 0.0)
    a, same = pick(), pick(bkey="e1|y", player="Same Game")
    near = pick(bkey="e2|n", event_id="e2", player="Pa Rtner", edge=0.008, p_exch=0.54, p_best=0.54)
    sent = _setup(tmp_path, monkeypatch, [near])
    al_ = al.Alerts()
    assert al_.step(NOW) == []                                           # a partner alone: nothing
    pt.T.now_picks = [a, same, near]
    new = al_.step(NOW + 5)
    assert sorted(p["bkey"] for p in new) == sorted([a["bkey"], same["bkey"]])   # the partner isn't "new"
    with bt._lock:
        assert al.conn().execute("SELECT COUNT(*) FROM pick_alert_partners").fetchone()[0] == 1
        assert al.conn().execute("SELECT COUNT(*) FROM pick_alerts").fetchone()[0] == 2
    avail = al.placeable([a, same] + al.partners_for([a, same], [near]))
    txt = al.message(new, avail, NOW)
    assert "2 entry · 1 filler" in txt and "FILLERS (pair only)" in txt and "filler, 3 books" in txt
    assert "3 Rtner O20.5 points\n" in txt and "BEST 1+3" in txt and 'Placed? Reply "1 3"' in txt
    pair = al.best_pair([p for p in avail if p["app"] == "underdog_std"])
    assert {pair[0]["player"], pair[1]["player"]} == {"Al Player", "Pa Rtner"}


def test_no_partner_needed_when_rule_picks_span_two_games():
    a, b = pick(), pick(bkey="e2|x", event_id="e2")
    near = pick(bkey="e3|n", event_id="e3", edge=0.008, p_exch=0.54)
    assert al.partners_for([a, b], [near]) == []


def test_wide_rule_broader_5pct_singles_and_entries():
    now = al.WIDE_ENTRY_SINCE + 100
    single = dict(app="underdog", mult=1.9, be=1.0, start=now + 3600, p_best=0.55, n_best=3, edge=0.045)
    # main rule: exchange 2%+ (0.54 x 1.9 = +2.6%)
    assert al.rule_of(pick(**single, p_exch=0.54), now) == "main"
    # exchange only 0%+ (0.53 x 1.9 = +0.7%): that route was dropped 2026-12-17
    assert al.rule_of(pick(**single, p_exch=0.53), now) is None
    # exchange below break-even, but Broader at 5%+ (DraftKings 2%+): wide
    s5 = dict(single, edge=0.06, p_best=0.558)
    assert al.rule_of(pick(**s5, p_exch=0.50, detail={"books": {"draftkings": 0.55}}), now) == "wide"
    # same at 4.5%: not enough
    assert al.rule_of(pick(**single, p_exch=0.50, detail={"books": {"draftkings": 0.55}}), now) is None
    # entry picks get the Broader 5%+ route too, but only from WIDE_ENTRY_SINCE
    e5 = dict(app="underdog_std", start=now + 3600, p_best=0.57, n_best=3, edge=0.06, p_exch=0.50, detail={"books": {"draftkings": 0.57}})
    assert al.rule_of(pick(**e5), now) == "wide"
    early = al.WIDE_ENTRY_SINCE - 100
    assert al.rule_of(pick(**dict(e5, start=early + 3600)), early) is None
    # before the wide rule's start: nothing for singles either
    assert al.rule_of(pick(**dict(s5, start=al.WIDE["since"]), p_exch=0.50, detail={"books": {"draftkings": 0.55}}), al.WIDE["since"] - 5000) is None


def test_message_marks_wide_singles():
    s = pick(app="underdog", mult=1.9, be=1.0, edge=0.03, rule="wide", bkey="k1", event_id="e2")
    t = al.message([s], [s], NOW)
    assert "1 ○ Player O20.5 points  new" in t and "○ = lower confidence" in t


def test_update_when_alerted_picks_are_gone(tmp_path, monkeypatch):
    a, b = pick(), pick(bkey="e2|x", event_id="e2", player="Bo Other", odd_id="pts-B", edge=0.05)
    c = pick(bkey="e3|z", event_id="e3", player="Cy Third", odd_id="pts-C", edge=0.03)
    sent = _setup(tmp_path, monkeypatch, [a, b])
    monkeypatch.setattr(pt.T, "board", {})
    monkeypatch.setattr(pt.T, "scan_ts", 0.0)
    al_ = al.Alerts()
    al_.step(NOW)
    assert len(sent) == 1 and sent[0][0] == sorted([a["bkey"], b["bkey"]])
    # b's line moves; c shows up (new -> a normal alert, not an update)
    pt.T.board = {"e2|pts-B|underdog_std": {"line": 21.5, "mult_over": 1.871, "mult_under": 1.871, "start": 10_000.0}}
    pt.T.now_picks = [a]
    al_.step(NOW + 30)
    assert len(sent) == 1                                           # missing, but still within the grace period
    al_.step(NOW + 130)
    assert len(sent) == 2 and sent[1][0] == []                      # an update: nothing new (Michael: not paced)
    assert "GONE\n#1 Other: line moved" in sent[1][1]
    assert "Nothing to place now" in sent[1][1] and "off the board" not in sent[1][1]
    assert "NO PARTNER YET\nPlayer O20.5 points\n" in sent[1][1] and "· +4.0%" in sent[1][1]
    al_.step(NOW + 260)
    assert len(sent) == 2                                           # reported once only
    pt.T.now_picks = [a, c]
    al_.step(NOW + 300)
    assert len(sent) == 3, al_.last
    assert sent[2][0] == [c["bkey"]] and "BEST 1+2" in sent[2][1] and "New: " in sent[2][1]


def test_gone_reasons():
    q = pick()
    k = "e1|pts-A|underdog_std"
    assert al.gone_reason(q, {}, None, NOW).endswith("off the board")
    assert al.gone_reason(q, {k: {"line": 20.5, "mult_over": 1.7}}, None, NOW).endswith("pays less 1.87x → 1.70x")
    assert al.gone_reason(q, {k: {"line": 20.5, "mult_over": 1.871}}, None, NOW).endswith("books moved, no edge now")
    assert al.gone_reason(q, {k: {"line": 20.5, "mult_over": 1.871}}, pick(edge=0.01), NOW).endswith("edge +4.0% → +1.0% (bar 2%)")
    assert al.gone_reason(q, {}, None, 20_000).endswith("game started")
    ok = {k: {"line": 20.5, "mult_over": 1.871}}
    assert al.gone_why(q, ok, pick(p_exch=0.53), NOW) == "exch now 53% (needs 55%)"
    assert al.gone_why(q, ok, pick(flags=1), NOW) == "books disagree (flagged)"
    assert al.gone_why(q, {k: {"line": 21.5}}, None, NOW) == "line moved 20.5 → 21.5"
    assert al.gone_why(q, ok, None, q["start"] - 300) == "starts in under 10 min"


def test_filler_shows_its_numbers_and_gone_reason():
    a, b = pick(), pick(bkey="e2|x", event_id="e2", player="Bo Other", mult=1.95)
    f = pick(bkey="e3|f", event_id="e3", player="Fi Ller", partner=True, edge=0.008, p_exch=0.54, n_best=2)
    txt = al.message([a], [a, b, f], NOW)
    assert "+0.8%\n  filler, 2 books, exch 54%" in txt
    assert "pays 1.95x (std 1.87)" in txt
    assert not any(ord(ch) > 0x2600 for ch in txt)                     # no emoji
    w = pick(bkey="e5|w", event_id="e5", app="underdog", mult=1.9, be=1.0, rule="wide", p_exch=None, depth={"usd_at_price": 40, "usd_ev": 120})
    t2 = al.message([w], [w], NOW)
    assert "○" in t2 and "size $40 ($120 +EV)" in t2 and max(len(l) for l in t2.splitlines()) <= 30
    assert al.gone_why(w, {"e5|pts-A|underdog": {"line": 20.5, "mult_over": 1.9}}, pick(**{**w, "edge": 0.03}), NOW) == "books no longer agree"
    k = "e3|pts-A|underdog_std"
    assert al.gone_why(f, {k: {"line": 20.5, "mult_over": 1.871}}, pick(**{**f, "edge": 0.01}), NOW) == "not needed to pair now"
    assert al.gone_why(f, {k: {"line": 20.5, "mult_over": 1.871}}, pick(**{**f, "edge": -0.01}), NOW) == "edge +0.8% → -1.0%"


def test_short_version_and_more(tmp_path, monkeypatch):
    a, b = pick(), pick(bkey="e2|x", event_id="e2", player="Bo Other", edge=0.05)
    w = pick(bkey="e5|w", event_id="e5", app="underdog", player="Ki Cker", mult=2.02, be=1.0, rule="wide", p_exch=None, edge=0.12)
    t = al.short_message([w], [a, b, w], NOW)
    assert "1 Other O20.5 points\n" in t and "3 ○ Cker O20.5 points" in t and "2.02x · +12.0%" in t and "New: 3" in t
    assert "BEST 1+2: 3.50x (" in t and 'Reply "1 2" if placed' in t and al.CMDS in t and 'if placed' not in al.for_viewer(t) and al.CMDS in al.for_viewer(t)
    assert "books" not in t and max(len(l) for l in t.splitlines()) <= 30
    u = al.short_message([], [w], NOW, title="UPDATE", gone=[(1, "Other O20.5 points", "pays less 1.87x → 1.70x", False)])
    assert "GONE\n#1 Other: pays less" in u
    monkeypatch.setattr(al, "DETAILS", str(tmp_path / "d.txt"))
    al.set_details("FULL TEXT")
    from bot import text_replies as tr
    assert tr.parse("more") == {"cmd": "more"} and al.details() == "FULL TEXT"


def test_view_only_stream(tmp_path, monkeypatch):
    a, b = pick(start=NOW + 4 * 3600), pick(bkey="e2|x", event_id="e2", player="Bo Other", odd_id="pts-B", edge=0.05, start=NOW + 4 * 3600)
    c = pick(bkey="e3|z", event_id="e3", player="Cy Third", odd_id="pts-C", edge=0.03, start=NOW + 4 * 3600)
    sent = _setup(tmp_path, monkeypatch, [a, b])
    monkeypatch.setattr(pt.T, "board", {})
    monkeypatch.setattr(pt.T, "scan_ts", 0.0)
    view = []
    monkeypatch.setattr(al, "VIEW_TO", ["+15550002222"])
    monkeypatch.setattr(al, "_imessage", lambda t, to=None: view.append(t) or list(to or []))
    al_ = al.Alerts()
    al_.step(NOW)
    assert len(sent) == 1 and len(view) == 1 and "if placed" not in view[0] and al.CMDS in view[0]
    pt.T.now_picks = [a]                                             # b gone: Michael gets an update, the viewer nothing
    al_.step(NOW + 30)
    al_.step(NOW + 130)
    assert len(sent) == 2 and len(view) == 1
    pt.T.now_picks = [a, c]                                          # a new pick: the viewer's text lists b as gone
    al_.step(NOW + 140)
    assert len(view) == 2 and "New: " in view[1] and "GONE" in view[1] and "Other" in view[1]
    assert al_.fresh_view(NOW + 150).startswith("PICKS NOW")


def test_discord_gets_the_full_view_stream(tmp_path, monkeypatch):
    a, b = pick(start=NOW + 4 * 3600), pick(bkey="e2|x", event_id="e2", player="Bo Other", odd_id="pts-B", edge=0.05, start=NOW + 4 * 3600)
    sent = _setup(tmp_path, monkeypatch, [a, b])
    monkeypatch.setattr(pt.T, "board", {})
    monkeypatch.setattr(pt.T, "scan_ts", 0.0)
    posts = []
    monkeypatch.setattr(al, "VIEW_TO", [])
    monkeypatch.setattr(al, "WEBHOOK", "https://example.invalid/hook")
    monkeypatch.setattr(al, "WEBHOOK_LONG", "")
    monkeypatch.setattr(al, "_discord", lambda t, hook=None: posts.append(t) or True)
    al.Alerts().step(NOW)
    assert len(sent) == 1 and len(posts) == 1
    assert "BEST 1+2" in posts[0] and "Placed" not in posts[0] and "more" not in posts[0] and "both hit" in posts[0]


def test_discord_chunks():
    t = "\n\n".join("x" * 500 for _ in range(10))
    cs = al.discord_chunks(t)
    assert len(cs) > 1 and all(len(c) <= 2000 and c.startswith("```") for c in cs)
    assert al.discord_chunks("short") == ["```\nshort\n```"]


def test_flicker_kept_and_grace(tmp_path, monkeypatch):
    a, b = pick(start=NOW + 4 * 3600), pick(bkey="e2|x", event_id="e2", player="Bo Other", odd_id="pts-B", edge=0.05, start=NOW + 4 * 3600)
    sent = _setup(tmp_path, monkeypatch, [a, b])
    monkeypatch.setattr(pt.T, "board", {})
    monkeypatch.setattr(pt.T, "scan_ts", 0.0)
    al_ = al.Alerts()
    al_.step(NOW)
    assert len(sent) == 1
    # b's edge dips just under its bar (2%) and its exchange to +1.5%: kept, no update
    pt.T.now_picks = [a, dict(b, edge=0.015, p_exch=0.543)]
    al_.step(NOW + 200)
    assert len(sent) == 1
    # b gone for one scan, then back: no update
    pt.T.now_picks = [a]
    al_.step(NOW + 400)
    pt.T.now_picks = [a, b]
    al_.step(NOW + 450)
    pt.T.now_picks = [a]
    al_.step(NOW + 500)
    assert len(sent) == 1
    # really gone (well under the bar): reported after the grace period
    pt.T.now_picks = [a, dict(b, edge=0.005)]
    al_.step(NOW + 600)
    assert len(sent) == 2 and "GONE" in sent[1][1]


def test_keeps():
    now = NOW
    p = pick(start=now + 3600)
    assert al.keeps(dict(p, edge=0.011, p_exch=0.55), "main", now)
    assert not al.keeps(dict(p, edge=0.009), "main", now)
    assert not al.keeps(dict(p, p_exch=0.53), "main", now)
    assert al.keeps(dict(p, edge=0.045, p_exch=None), "wide", now)
    assert not al.keeps(dict(p, edge=0.035, p_exch=None), "wide", now)
    assert not al.keeps(dict(p, start=now + 300), "main", now)


def test_placed_picks_leave_my_list_and_get_fillers(tmp_path, monkeypatch):
    t = NOW + 4 * 3600
    a = pick(start=t)
    b = pick(bkey="e2|x", event_id="e2", player="Bo Other", odd_id="pts-B", edge=0.05, start=t)
    c = pick(bkey="e1|y", event_id="e1", player="Cy Same", odd_id="pts-C", edge=0.03, start=t)
    f = pick(bkey="e3|f", event_id="e3", player="Fi Ller", odd_id="pts-F", edge=0.005, p_exch=0.54, start=t)
    sent = _setup(tmp_path, monkeypatch, [a, b, c, f])
    monkeypatch.setattr(pt.T, "board", {})
    monkeypatch.setattr(pt.T, "scan_ts", 0.0)
    monkeypatch.setitem(al.PARTNER, "since", 0.0)
    placed = set()
    monkeypatch.setattr(al, "placed_keys", lambda now: set(placed))
    al_ = al.Alerts()
    al_.step(NOW)
    assert len(sent) == 1 and "Fi Ller" not in sent[0][1]          # 3 rule picks over 2 games: no filler needed
    placed |= {al.pick_key(a), al.pick_key(b)}                       # Michael places 1 + 2
    _, ok, avail = al_.current(NOW + 60)
    assert {p["bkey"] for p in avail} == {c["bkey"], f["bkey"]}      # c is left, paired with the filler
    assert {p["bkey"] for p in al_.view_cur[1]} >= {a["bkey"], b["bkey"], c["bkey"]}   # viewers still see everything
    al_.step(NOW + 300)
    al_.step(NOW + 500)
    assert all("GONE" not in s[1] for s in sent)                    # placed picks are never reported gone


def test_picks_listed_once(tmp_path, monkeypatch):
    t = NOW + 4 * 3600
    a = pick(start=t, player="Cale Makar")
    b = pick(bkey="e2|x", event_id="e2", player="Bo Other", odd_id="pts-B", edge=0.05, start=t)
    c = pick(bkey="e3|z", event_id="e3", player="Immanuel Quickley", odd_id="pts-C", edge=0.08, start=t)
    sent = _setup(tmp_path, monkeypatch, [a, b])
    monkeypatch.setattr(pt.T, "board", {})
    monkeypatch.setattr(pt.T, "scan_ts", 0.0)
    al_ = al.Alerts()
    al_.shown = set()
    al_.step(NOW)
    assert "Makar" in sent[0][1] and "Other" in sent[0][1]
    pt.T.now_picks = [a, b, c]
    al_.step(NOW + 60)
    t2 = sent[1][1]
    assert "1 Quickley O20.5 points\n   Wed" in t2                      # new pick: full listing
    assert "STILL OPEN (posted earlier)\n2 Other O20.5 points · +5.0%\n3 Makar O20.5 points · +4.0%" in t2
    assert t2.count("Makar") == 1 and t2.count("Other") == 1          # older picks: one short line each
    assert al_.fresh(NOW + 70)[0].count("O20.5") == 3                 # "picks" still shows everything


def test_view_stream_survives_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(al, "VIEW_STATE", str(tmp_path / "view.json"))
    a, b = pick(start=NOW + 4 * 3600), pick(bkey="e2|x", event_id="e2", player="Bo Other", odd_id="pts-B", edge=0.05, start=NOW + 4 * 3600)
    sent = _setup(tmp_path, monkeypatch, [a, b])
    monkeypatch.setattr(pt.T, "board", {})
    monkeypatch.setattr(pt.T, "scan_ts", 0.0)
    view = []
    monkeypatch.setattr(al, "VIEW_TO", ["+15550002222"])
    monkeypatch.setattr(al, "_imessage", lambda t, to=None: view.append(t) or list(to or []))
    monkeypatch.setattr(al.time, "time", lambda: NOW)
    al.Alerts().step(NOW)
    assert len(view) == 1
    al.Alerts().step(NOW + 60)                                          # "restart": a fresh Alerts, same picks
    assert len(view) == 1


def test_two_discord_channels(tmp_path, monkeypatch):
    monkeypatch.setattr(al, "VIEW_STATE", str(tmp_path / "view.json"))
    a, b = pick(start=NOW + 4 * 3600), pick(bkey="e2|x", event_id="e2", player="Bo Other", odd_id="pts-B", edge=0.05, start=NOW + 4 * 3600)
    _setup(tmp_path, monkeypatch, [a, b])
    monkeypatch.setattr(pt.T, "board", {})
    monkeypatch.setattr(pt.T, "scan_ts", 0.0)
    posts = {}
    monkeypatch.setattr(al, "VIEW_TO", [])
    monkeypatch.setattr(al, "WEBHOOK", "short")
    monkeypatch.setattr(al, "WEBHOOK_LONG", "long")
    monkeypatch.setattr(al, "_discord", lambda t, hook=None: posts.setdefault(hook, []).append(t) or True)
    al.Alerts().step(NOW)
    assert len(posts["short"]) == 1 and len(posts["long"]) == 1
    assert "both hit" in posts["long"][0] and "both hit" not in posts["short"][0]
    assert "Placed" not in posts["short"][0] and "more" not in posts["short"][0] and "BEST 1+2" in posts["short"][0]


def test_singles_channel(tmp_path, monkeypatch):
    monkeypatch.setattr(al, "VIEW_STATE", str(tmp_path / "view.json"))
    s1 = pick(app="underdog", mult=1.9, start=NOW + 4 * 3600)
    e1 = pick(bkey="e2|x", event_id="e2", player="Bo Other", odd_id="pts-B", edge=0.05, start=NOW + 4 * 3600)
    _setup(tmp_path, monkeypatch, [s1, e1])
    monkeypatch.setattr(pt.T, "board", {})
    monkeypatch.setattr(pt.T, "scan_ts", 0.0)
    posts = {}
    monkeypatch.setattr(al, "WEBHOOK_SINGLES", "singles")
    monkeypatch.setattr(al, "_discord", lambda t, hook=None: posts.setdefault(hook, []).append(t) or True)
    a_ = al.Alerts()
    a_.step(NOW)
    assert len(posts["singles"]) == 1
    t = posts["singles"][0]
    assert t.startswith("SINGLE ") and "pays 1.90x" in t and "Other" not in t     # singles only
    a_.step(NOW + 60)
    assert len(posts["singles"]) == 1                                          # posted once
    assert all("pays 1.90x" not in t for h, ts in posts.items() if h != "singles" for t in ts)


def test_singles_left_out_of_alert_channels(tmp_path, monkeypatch):
    monkeypatch.setattr(al, "VIEW_STATE", str(tmp_path / "view.json"))
    s1 = pick(app="underdog", mult=1.9, start=NOW + 4 * 3600)
    a, b = (pick(bkey=f"e{i}|x", event_id=f"e{i}", player=f"Bo P{i}", odd_id=f"pts-{i}", edge=0.05, start=NOW + 4 * 3600) for i in (2, 3))
    _setup(tmp_path, monkeypatch, [s1, a, b])
    monkeypatch.setattr(pt.T, "board", {})
    monkeypatch.setattr(pt.T, "scan_ts", 0.0)
    posts = {}
    monkeypatch.setattr(al, "VIEW_TO", [])
    for h in ("WEBHOOK", "WEBHOOK_LONG", "WEBHOOK_SINGLES"):
        monkeypatch.setattr(al, h, h)
    monkeypatch.setattr(al, "_discord", lambda t, hook=None: posts.setdefault(hook, []).append(t) or True)
    al.Alerts().step(NOW)
    assert "pays 1.90x" in posts["WEBHOOK_SINGLES"][0]
    for h in ("WEBHOOK", "WEBHOOK_LONG"):
        assert "P2" in posts[h][0] and "SINGLE" not in posts[h][0] and "1.90x" not in posts[h][0]


def test_singles_channel_reports_gone(tmp_path, monkeypatch):
    monkeypatch.setattr(al, "VIEW_STATE", str(tmp_path / "view.json"))
    s1 = pick(app="underdog", mult=1.9, start=NOW + 4 * 3600)
    _setup(tmp_path, monkeypatch, [s1])
    monkeypatch.setattr(pt.T, "board", {})
    monkeypatch.setattr(pt.T, "scan_ts", 0.0)
    posts = []
    monkeypatch.setattr(al, "WEBHOOK_SINGLES", "singles")
    monkeypatch.setattr(al, "_discord", lambda t, hook=None: posts.append(t) or True)
    a_ = al.Alerts()
    a_.step(NOW)
    assert len(posts) == 1
    pt.T.now_picks = []
    a_.step(NOW + 30)
    assert len(posts) == 1                      # grace: not gone yet
    a_.step(NOW + 130)
    assert len(posts) == 2 and posts[1].startswith("SINGLES UPDATE") and "GONE" in posts[1] and "Player O20.5" in posts[1]
    a_.step(NOW + 200)
    assert len(posts) == 2                      # reported once


def test_singles_broader_any_edge(monkeypatch):
    monkeypatch.setattr(al.pa, "broad", lambda q: True)
    monkeypatch.setattr(al, "qualifies", lambda p, now: False)
    later = al.WIDE_SINGLE_ANY_SINCE + 10
    s = pick(app="underdog", mult=1.9, edge=0.03, start=later + 4 * 3600)
    e = pick(edge=0.03, start=later + 4 * 3600)
    assert al.rule_of(s, later) == "wide"            # singles: any edge Broader passes
    assert al.rule_of(e, later) is None              # entry picks still need 5%+
    assert al.keeps({**s, "edge": 0.012}, "wide", later) and not al.keeps({**s, "edge": 0.005}, "wide", later)


def test_gone_reason_shows_how_books_moved():
    q = pick(app="underdog", mult=1.9, edge=0.045, start=NOW + 4 * 3600)
    q["p_best"] = 0.55
    q["detail"] = {"books": {"fanduel": 0.56, "draftkings": 0.55, "pinnacle": 0.54}}
    board = {f"{q['event_id']}|{q['odd_id']}|{q['app']}": {"line": q["line"], "mult_over": 1.9, "start": q["start"],
             "books": {"fanduel": 0.51, "draftkings": 0.53}, "p_over": 0.52}}
    why = al.gone_why(q, board, None, NOW)
    assert why.startswith("books moved, no edge now: edge +4.5% → ")
    assert "books 55% → 52%" in why and "FD 56→51" in why and "DK 55→53" in why and "Pin gone" in why
    assert why.index("FD") < why.index("DK")            # biggest move first
    u = {**q, "side": "under", "detail": {"books": {"fanduel": 0.44}}}
    assert "FD 44→49" in al.book_moves(u, board[f"{q['event_id']}|{q['odd_id']}|{q['app']}"])
