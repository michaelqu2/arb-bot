from bot import pick_accuracy as pa


def _m(ts, app, odd, player, stat, side, edge, ev="g1", line=1.5):
    return {"ts": ts, "app": app, "bkey": f"{ev}|{odd}|{app}|{line}|{side}", "event_id": ev, "line": line, "side": side,
            "player": player, "stat": stat, "edge": edge}


def test_groups_use_only_what_was_known_then():
    a = _m(100, "sleeper", "pts-A", "A", "points", "over", .01)
    b = _m(200, "underdog_std", "pts-A", "A", "points", "over", .02)
    c = _m(300, "sleeper", "reb-A", "A", "rebounds", "over", .00)
    late = _m(100 + 4000, "pick6", "pts-A", "A", "points", "over", .03)
    a2 = _m(500, "sleeper", "pts-A", "A", "points", "over", .04)
    by = {}
    for r in (a, b, c, late, a2):
        by.setdefault(r["bkey"], []).append(r)
    pa.tag_groups(by)
    assert a["g_apps"] == 1 and b["g_apps"] == 2          # the first app didn't know about the second yet
    assert late["g_apps"] == 1                            # 30-minute window
    assert c["g_stats"] == 2 and a["g_stats"] == 1
    assert a2["rise"] == .04 - .01 and a["rise"] == 0
