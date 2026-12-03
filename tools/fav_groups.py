"""Which Kalshi favourites (80-99c at the ask, last minute before the start) do better than others?
Splits data/fav_longshot/markets.jsonl by price, sport/market, bid/ask gap and last-hour move, each
checked in two time halves (2026-12-02, Michael: "find the good favorite to bet"). Read-only.
    .venv/bin/python tools/fav_groups.py
"""
import json, math
from collections import defaultdict
rows=[json.loads(l) for l in open("data/fav_longshot/markets.jsonl")]
fee=lambda p: .07*p*(1-p)
cut=sorted(r["start"] for r in rows)[len(rows)//2]
B=[]
for r in rows:
    m1, m60 = r.get("m1"), r.get("m60")
    if not m1: continue
    bid, ask = m1
    for side in ("yes","no"):
        price = ask if side=="yes" else 1-bid
        if not .80 <= price < .99: continue
        mid = (bid+ask)/2 if side=="yes" else 1-(bid+ask)/2
        prev = None
        if m60:
            b6,a6 = m60; prev = (b6+a6)/2 if side=="yes" else 1-(b6+a6)/2
        won = r["result"]==side
        B.append(dict(ev=r["event"], lab=r["label"], sport=r["label"].split()[0], kind=r["label"].split()[-1],
                      price=price, spread=ask-bid, drift=None if prev is None else mid-prev, won=won,
                      ret=(1.0 if won else 0)/(price+fee(price))-1, half="A" if r["start"]<cut else "B"))
print(len(B), "favourite buys (80-99c at the ask, last minute before the start)")
def stat(sub):
    if len(sub)<40: return None
    g=defaultdict(float); 
    for x in sub: g[x["ev"]]+=x["ret"]
    m=sum(x["ret"] for x in sub)/len(sub)
    se=math.sqrt(sum((v-m*sum(1 for x in sub if x["ev"]==k))**2 for k,v in g.items()))/len(sub) if False else math.sqrt(sum(v*v for v in g.values()))/len(sub)
    return m, len(sub)
def row(lbl, f):
    sub=[x for x in B if f(x)]
    a=stat([x for x in sub if x["half"]=="A"]); b=stat([x for x in sub if x["half"]=="B"]); al=stat(sub)
    if not al: return
    fm=lambda s: "   -   " if not s else f"{100*s[0]:+5.1f}% n{s[1]}"
    flag = " <== both halves positive" if a and b and a[0]>0 and b[0]>0 else ""
    print(f"  {lbl:40} all {fm(al):16} | 1st half {fm(a):16} | 2nd half {fm(b):16}{flag}")
row("every favourite", lambda x: True)
print("by price"); 
for lo,hi in ((.80,.85),(.85,.90),(.90,.95),(.95,.99)): row(f"{lo:.2f}-{hi:.2f}", lambda x,lo=lo,hi=hi: lo<=x["price"]<hi)
print("by sport / market")
for k in sorted({x["sport"] for x in B}): row(f"sport {k}", lambda x,k=k: x["sport"]==k)
for k in sorted({x["kind"] for x in B}): row(f"market {k}", lambda x,k=k: x["kind"]==k)
for k in sorted({x["lab"] for x in B}): row(f"  {k}", lambda x,k=k: x["lab"]==k)
print("by bid/ask gap (tight = liquid)")
for lo,hi in ((0,.015),(.015,.03),(.03,.06),(.06,1)): row(f"gap {int(lo*100)}-{int(hi*100)}c", lambda x,lo=lo,hi=hi: lo<=x["spread"]<hi)
print("by how the price moved in the last hour")
for lo,hi,l in ((-1,-.03,"fell 3c+"),(-.03,-.005,"fell a little"),(-.005,.005,"flat"),(.005,.03,"rose a little"),(.03,1,"rose 3c+")):
    row(f"favourite {l}", lambda x,lo=lo,hi=hi: x["drift"] is not None and lo<=x["drift"]<hi)
print("\nwith 95% ranges (counted per game):")
def ci(lbl, f):
    sub=[x for x in B if f(x)]
    g=defaultdict(list)
    for x in sub: g[x["ev"].split("-",1)[-1]].append(x["ret"])
    m=sum(x["ret"] for x in sub)/len(sub); n=len(sub)
    se=math.sqrt(sum((sum(v)-m*len(v))**2 for v in g.values()))/n
    w=sum(x["won"] for x in sub)/n; p=sum(x["price"] for x in sub)/n
    print(f"  {lbl:44} n{n:5} games{len(g):4}  paid {100*p:.1f}c won {100*w:.1f}%  result {100*m:+.1f}% ({100*(m-1.96*se):+.1f}..{100*(m+1.96*se):+.1f})")
ci("NBA moneyline favourites", lambda x: x["lab"]=="NBA ml")
ci("EPL total favourites", lambda x: x["lab"]=="EPL ou")
ci("tight gap 0-1c", lambda x: x["spread"]<.015)
ci("tight gap, not risen 3c+", lambda x: x["spread"]<.015 and (x["drift"] is None or x["drift"]<.03))
ci("game lines (not props), tight gap", lambda x: x["spread"]<.015 and x["kind"]!="prop")
ci("game lines, tight, not risen", lambda x: x["spread"]<.015 and x["kind"]!="prop" and (x["drift"] is None or x["drift"]<.03))
ci("moneyline favourites, all sports", lambda x: x["kind"]=="ml" and x["sport"]!="tennis")
ci("rose 3c+ in last hour", lambda x: x["drift"] is not None and x["drift"]>=.03)
