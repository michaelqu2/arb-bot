"""Favourites (80-99c) bought right after a sportsbook moved toward them (book-move recorder,
data/move_lab.db), by venue / book / size of move / league. Read-only (2026-12-02).
"""
import sqlite3, math
from collections import defaultdict
c=sqlite3.connect("file:data/move_lab.db?mode=ro", uri=True); c.row_factory=sqlite3.Row
fee=lambda p: .07*p*(1-p)
first={}
for r in c.execute("select * from moves where result in ('yes','no') and ask>=0.8 and ask<0.99 and abs(d)>=0.015 order by ts"):
    r=dict(r); k=(r["ref"], r["side"], r["book"])
    if k not in first: first[k]=r
B=[]
for r in first.values():
    s=r["side"]; won=(r["result"]=="yes")==(s>0); cost=r["ask"]+(fee(r["ask"]) if r["venue"]=="kalshi" else .11*r["ask"]*(1-r["ask"]))
    cl = None if r["close_mid"] is None else (r["close_mid"] if s>0 else 1-r["close_mid"])
    B.append(dict(g=r["event_id"], book=r["book"].replace("_owls",""), venue=r["venue"], d=abs(r["d"]), won=won, cost=cost, ask=r["ask"],
                  ret=(1 if won else 0)/cost-1, clv=None if cl is None else cl/cost-1, lg=r["league"], kind=r["kind"]))
print(len(B), "favourite buys (80-99c) right after a sportsbook moved TOWARD the favourite 1.5+ pts (first time per market/book)")
def show(lbl, sub):
    if len(sub)<25: print(f"  {lbl:40} n={len(sub)} (too few)"); return
    g=defaultdict(float)
    for b in sub: g[b["g"]]+=b["ret"]
    m=sum(b["ret"] for b in sub)/len(sub); se=math.sqrt(sum(v*v for v in g.values()))/len(sub)
    cl=[b["clv"] for b in sub if b["clv"] is not None]
    print(f"  {lbl:40} n{len(sub):4} games{len(g):4} paid {100*sum(b['ask'] for b in sub)/len(sub):.1f}c won {100*sum(b['won'] for b in sub)/len(sub):5.1f}%  own close {100*sum(cl)/max(1,len(cl)):+5.1f}%  result {100*m:+5.1f}% ({100*(m-1.96*se):+.1f}..{100*(m+1.96*se):+.1f})")
show("all", B)
for v in ("kalshi","polymarket"): show(f"on {v}", [b for b in B if b["venue"]==v])
for bk in sorted({b["book"] for b in B}): show(f"book {bk}", [b for b in B if b["book"]==bk])
for lo,hi in ((.015,.03),(.03,.05),(.05,1)): show(f"move {int(lo*1000)/10}-{int(hi*1000)/10 if hi<1 else '+'} pts", [b for b in B if lo<=b["d"]<hi])
for lg in sorted({b["lg"] for b in B}): show(f"league {lg}", [b for b in B if b["lg"]==lg])
