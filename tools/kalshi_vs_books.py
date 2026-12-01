import sys;sys.path.insert(0,'tools');sys.path.insert(0,'.')
import kalshi_backtest as K, prop_backtest as pb, glob,gzip,json,os,math,collections as C
from bot import devig
for mins in (180,60,10):
    rows=[]
    for fn in sorted(glob.glob(os.path.join(K.OUT,'props_*'))):
        x=json.load(gzip.open(fn));lg=K.LG[x['event'].split(':')[0]]
        hr=json.load(gzip.open(os.path.join(K.ROOT,'data','owls_hist',x['event'].replace('/','_').replace(':','_')+'.json.gz')))['rows']
        cut=x['start']-mins*60;last={}
        for p,c,bk,ln,o,u,t in hr:
            st=K.PROP_STAT[lg].get(c);tt=pb.ts(t)
            if st and tt<=cut and tt>=last.get((pb.norm(p),st,bk),(0,))[0]:last[(pb.norm(p),st,bk)]=(tt,ln,pb.two_way(o,u))
        for q in x['q']:
            r=x['res'].get(q['ref']);cs=[c for c in x['c'].get(q['ref']) or [] if c[0]<=cut]
            if r not in('yes','no') or not cs:continue
            b,a=cs[-1][1],cs[-1][2]
            if a!=a or b!=b or a-b>.06 or cut-cs[-1][0]>600:continue
            bk=[v[2] for n in('fanduel','draftkings') if (v:=last.get((q['player'],q['stat'],n))) and v[1]==q['line'] and v[2] and cut-v[0]<4*3600]
            pin=last.get((q['player'],q['stat'],'pinnacle'));pin=pin[2] if pin and pin[1]==q['line'] and pin[2] else None
            if len(bk)<2:continue
            rows.append((lg,x['event'],q['player'],(a+b)/2,pb.mean(bk),pin,r=='yes',a,b))
    for lg in('NBA','NFL'):
        R=[r for r in rows if r[0]==lg]
        if not R:continue
        def ll(i,R):return pb.mean([pb.ll(r[i],r[6]) for r in R])
        g=C.defaultdict(float)
        for r in R:g[(r[1],r[2])]+=pb.ll(r[4],r[6])-pb.ll(r[3],r[6])
        z=sum(g.values())/math.sqrt(sum(v*v for v in g.values()))
        mix=pb.mean([pb.ll(pb.sig(.5*pb.logit(r[3])+.5*pb.logit(r[4])),r[6]) for r in R])
        print(mins,'min',lg,len(R),'lines',len(g),'player-games | log loss Kalshi',round(ll(3,R),4),'FD+DK',round(ll(4,R),4),'50/50',round(mix,4),'| Kalshi better by z',round(z,1),'| over rate',round(pb.mean([r[6] for r in R]),3),'kalshi says',round(pb.mean([r[3] for r in R]),3),'books say',round(pb.mean([r[4] for r in R]),3))
        for lo,hi in((.0,.02),(.02,.04),(.04,.2)):
            d=[r for r in R if lo<=abs(r[4]-r[3])<hi]
            if len(d)<40:continue
            up=lambda r:r[4]>r[3];f=lambda p,r:p if up(r) else 1-p
            print(f"     books {100*lo:.0f}-{100*hi:.0f} pts away from Kalshi: {len(d)} lines  books said {100*pb.mean([f(r[4],r) for r in d]):.1f}%  Kalshi said {100*pb.mean([f(r[3],r) for r in d]):.1f}%  happened {100*pb.mean([r[6]==up(r) for r in d]):.1f}%   (books higher on the over {100*pb.mean([up(r) for r in d]):.0f}%)")
