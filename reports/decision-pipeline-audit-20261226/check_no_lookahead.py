"""Rule decisions with and without later data, and on the 260-bar paper frame against full history.

Run from artifacts/api-server/backend: PYTHONPATH=. python3.11 <this file>
(a) prefix vs full (future rows removed / corrupted), (b) 260-bar paper frame vs full history, for rule features, library+frozen rule decisions, meta_label replicas and the live classes."""
import json, inspect
import numpy as np, pandas as pd
from app.db import schema  # noqa
from app.services.strategies import rules as rl
from app.services import meta_label_primary as mp, strategy_discovery as sd, gate_replay as gr
def mk(seed,n=900):
    r=np.random.default_rng(seed); c=60*np.exp(np.cumsum(r.normal(0.0004,0.017,n))); o=np.r_[c[0],c[:-1]]*np.exp(r.normal(0,.006,n))
    g=pd.DataFrame({'date':pd.bdate_range('2022-01-03',periods=n).strftime('%Y-%m-%d'),'open':o,'close':c})
    g['high']=g[['open','close']].max(axis=1)*(1+abs(r.normal(0,.005,n))); g['low']=g[['open','close']].min(axis=1)*(1-abs(r.normal(0,.005,n))); g['volume']=r.integers(1e6,9e6,n).astype(float)
    g['sector_close']=40*np.exp(np.cumsum(r.normal(0.0003,0.01,n))); g['news_tone']=r.normal(0,.3,n)*(r.random(n)<.3); g['news_articles']=(g.news_tone!=0)*2.0; g['earn_surprise']=np.where(np.arange(n)%63==20,r.normal(3,5,n),np.nan)
    return g
spec_syms=['SPY','QQQ','AAPL','MSFT','NVDA','XLK']; lib=[]
for name in ('candidate_library','rule_library','default_library','library'):
    fn=getattr(sd,name,None)
    if callable(fn):
        try: lib=[getattr(x,'rule',None) or (x.get('rule') if isinstance(x,dict) else None) or x for x in (fn(list(spec_syms)).values() if isinstance(fn(list(spec_syms)),dict) else fn(list(spec_syms)))]; print('library via',name,len(lib))
        except Exception as e: print(name,e)
frozen=[c['rule'] for c in json.load(open('app/services/data/forward-experiments-20261110.json'))['candidates'] if c['rule']]
R=[r for r in lib if isinstance(r,dict) and 'entry' in r]+frozen
feats=sorted({c['f'] for r in R for c in [*r['entry'],*r.get('exit',[])]}); print(len(R),'rules',len(feats),'features')
base={'ret_5','rsi_2','rsi_14','dist_sma_200','ibs','gap','bb_pctb_20','atr_pct_14','vol_ratio_20_100','down_streak','up_streak','at_low_20','rel_ret_5','rel_rsi_2','rel_z_5','news_tone_1','tdom','tdays_left','earn_surprise','dist_sma_5','ret_1'}
feats=sorted(set(feats)|base)
pf=d260=n=0; worst={}
rd=rp=r2=0
for s in range(3):
    f=mk(s); full={k:rl.feature(f,k).to_numpy() for k in feats}
    E=[(rl.entry_signals(f,r),rl.exit_signals(f,r)) for r in R]
    for t in range(300,900,37):
        pre=f.iloc[:t+1].reset_index(drop=True); tail=f.iloc[t-259:t+1].reset_index(drop=True)
        for k in feats:
            a=full[k][t]; p=rl.feature(pre,k).iloc[-1]; q=rl.feature(tail,k).iloc[-1]; n+=1
            pf+= not np.isclose(a,p,rtol=1e-10,atol=1e-12,equal_nan=True)
            if not np.isclose(a,q,rtol=1e-6,atol=1e-9,equal_nan=True): d260+=1; worst[k]=max(worst.get(k,0),abs(a-q))
        for r,(e,x) in zip(R,E):
            rd+=1; rp+= bool(rl.entry_signals(pre,r)[-1])!=bool(e[t]) or bool(rl.exit_signals(pre,r)[-1])!=bool(x[t])
            r2+= bool(rl.entry_signals(tail,r)[-1])!=bool(e[t]) or bool(rl.exit_signals(tail,r)[-1])!=bool(x[t])
print('feature checks',n,'prefix mismatches',pf,'260-bar mismatches',d260,worst); print('rule decisions',rd,'prefix mismatches',rp,'260-bar mismatches',r2)
from app.services.strategies.registry import get_strategy
S=(*mp.REPLAYABLE_STRATEGIES,'sector_reversal'); out={}
for s in range(3):
    f=mk(10+s); rep=mp.replay_signals(f,S)
    for name in S:
        kw={'entry_threshold':10} if name=='rsi2_pullback' else {}
        ex=mp.replay_exit_signals(f,name); live=get_strategy(name,{'entry_threshold':0.2} if name=='ibs_mean_reversion' else {})
        o=out.setdefault(name,[0,0,0,0,0])
        for t in range(300,900,23):
            tail=f.iloc[t-259:t+1].reset_index(drop=True); o[0]+=1
            try: l=live.generate_signal('AAPL',tail)
            except Exception as e: o[4]=repr(e)[:80]; continue
            a=rep[name]['action'].iloc[t]; o[1]+=(l.action=='BUY')!=(a=='BUY'); o[2]+=abs(l.confidence-rep[name]['confidence'].iloc[t])>1e-3
            if ex is not None: o[3]+=bool(live.exit_signal('AAPL',tail,200))!=bool(ex[t])
print('live class on the 260-bar frame vs replica on full history [checks, BUY diff, conf diff>1e-3, exit diff, err]')
for k,v in out.items(): print('  ',k,v)
