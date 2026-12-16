from bot import spread_lab as sl


def _row(ev, team, line, bid, ask, result, start=1797400000.0):
    return {"ticker": f"{ev}-{team}{int(line + 0.5)}", "event": ev, "series": ev.split("-")[0], "team": team, "line": line,
            "start": start, "first_ts": start - 7200, "first_bid": bid, "first_ask": ask, "last_ts": start - 600,
            "last_bid": bid, "last_ask": ask, "n_snap": 3, "result": result}


def test_team_line():
    assert sl.team_line("KXNHLSPREAD-26DEC16NYRPHI-NYR3") == ("NYR", 2.5)
    assert sl.team_line("KXNCAAMBSPREAD-X-DUKE12") == ("DUKE", 11.5)


def test_full_spread_only():
    assert sl.is_full_spread("KXNCAAMBSPREAD-26DEC16DUKEUNC")
    assert not sl.is_full_spread("KXNCAAMB1HSPREAD-26DEC16DUKEUNC")


def test_favourite_and_leg_kinds():
    ev = "KXNCAAMBSPREAD-26DEC16AAABBB"
    rows = [_row(ev, "AAA", 4.5, 0.60, 0.62, "yes"), _row(ev, "BBB", 4.5, 0.10, 0.12, "no")]
    assert sl.fav_teams(rows) == {ev: "AAA"}
    lg = sl.legs(rows)
    kinds = {(round(x["p"], 2), x["kind"], x["won"]) for x in lg}
    assert (0.61, "Favourite -L", 1) in kinds
    assert (0.39, "Underdog +L", 0) in kinds
    assert (0.11, "Underdog -L (wins by L)", 0) in kinds
    assert (0.89, "Favourite +L", 1) in kinds


def test_summary_runs_every_category():
    rows = []
    for i in range(40):
        ev = f"KXNHLSPREAD-26DEC16G{i:03d}X"
        rows.append(_row(ev, "AAA", 1.5, 0.78, 0.80, "yes" if i % 5 else "no", start=1797400000.0 + i * 3600))
    out = sl.summarize(sl.legs(rows))
    assert len(out) == len(sl.CATEGORIES)
    core = next(s for s in out if s["name"].startswith("Core rule (") )
    assert core["n"] == 40 and core["games"] == 40
    sl.verdict(core)
