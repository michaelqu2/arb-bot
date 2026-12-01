import sys;sys.path.insert(0,'tools');sys.path.insert(0,'.')
import kalshi_backtest as K, glob,gzip,json,os
R={}
for kind,mf in(('ml',lambda p:.0175*p*(1-p)),('props',lambda p:0.0)):
    for fn in sorted(glob.glob(os.path.join(K.OUT,kind+'_*'))):
        x=json.load(gzip.open(fn));lg=K.LG[x['event'].split(':')[0]]
        for q in x['q']:
            cs=[c for c in x['c'].get(q['ref']) or [] if c[0]<=x['start']-300 and c[1]==c[1] and c[2]==c[2] and c[2]-c[1]<=.08 and c[1]>0]
            if len(cs)<30: continue
            f=[(c[0],(c[1]+c[2])/2) for c in cs]
            for r in K.simulate(x,q['ref'],f,mf,take=(),post=(.0,.01,.02,.03,.05)):
                R.setdefault(f'{lg} {kind}: post around Kalshi own midpoint',[]).append((r,x['event']))
for t,v in R.items():
    K.summary(v,t)
    for sd in('yes','no'):
        K.summary([r for r in v if r[0][2]==sd and r[0][1] in(.01,.02)],'   only buying '+sd.upper())
