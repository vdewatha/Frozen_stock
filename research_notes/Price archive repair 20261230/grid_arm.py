"""Grid study on a repaired arm. usage (from artifacts/api-server/backend): grid_arm.py run <arm pickle> <out dir> <procs> | verify <n> <seed>
Series whose bars do not change keep the saved run, cut at the last good session (the backtest never looks ahead);
changed series, and those with a trade open on the last day, are run again."""
import sys,json,pickle,time; from pathlib import Path
import numpy as np,pandas as pd
sys.path.insert(0,'.'); G=Path.home()/'.paper-training/experiment-grid-whole-market-20261229'; SRC=Path.home()/'.paper-training/dip-rules-full-market-20261112'
sys.path.insert(0,str(G)); CUT='2026-11-11'; F=['open','high','low','close','volume']
import grid_check as gc  # the 2026-12-29 study's own script, kept with its data and not in the repo
WORK=Path.home()/'.paper-training/price-archive-repair-20261230/work'
def init(): 
    gc._init(str(SRC),str(G)); s=gc._STATE['spy']; gc._STATE['spy']=s[s.date<=CUT].reset_index(drop=True)
def bt(symbol,frame):
    from app.services.backtester import run_backtest,strategy_backtest_config
    closes=dict(zip(frame.date,frame.close)); res={}
    for st in gc._STATE['plan']['settings']:
        slug,par=st['strategy'],st['parameters']
        r=run_backtest(symbol,slug,frame,strategy_backtest_config(slug,par),par,benchmark_prices=gc._STATE['spy'],market_prices=gc._STATE['spy'])
        dates=[x['date'] for x in r['equity_curve']]; v=np.array([100_000.0]+[x['value'] for x in r['equity_curve']]); pos={d:k for k,d in enumerate(dates)}; ex=np.zeros(len(dates)); tr=[]
        for t in r['trades']:
            a,b=pos.get(t['entry_date']),pos.get(t['exit_date'])
            if a is not None and b is not None:
                for k in range(a,b): ex[k]=t['quantity']*closes[dates[k]]/v[k+1]
            tr.append((t['entry_date'],t['exit_date'],float(t['profit_loss']),float(t['profit_loss_pct']),t['exit_reason']))
        res[st['key']]=dict(dates=dates,returns=v[1:]/v[:-1]-1,exposure=ex,trades=tr,alone_rejected=bool(r['rejected']),alone_trades=int(r['number_of_trades']),run_average_exposure=float(r['average_exposure']))
    return res
def one(a):
    i,name,parts,out=a; sym=name.split(':')[-1]; rs=[bt(sym,p) for p in parts]; m=rs[0]
    for r in rs[1:]:
        for k in m:
            x,y=m[k],r[k]; m[k]=dict(dates=x['dates']+y['dates'],returns=np.r_[x['returns'],y['returns']],exposure=np.r_[x['exposure'],y['exposure']],trades=x['trades']+y['trades'],alone_rejected=x['alone_rejected'] and y['alone_rejected'],alone_trades=x['alone_trades']+y['alone_trades'],run_average_exposure=0.)
    pickle.dump(m,open(Path(out)/f'{i}.pkl','wb')); return i
def cut(r):
    o={}
    for k,x in r.items():
        n=sum(d<=CUT for d in x['dates']); o[k]=dict(x,dates=x['dates'][:n],returns=x['returns'][:n],exposure=x['exposure'][:n],trades=[t for t in x['trades'] if t[1]<=CUT])
    return o
def last_day(r): return any(t[1]>CUT for x in r.values() for t in x['trades'])
if __name__=='__main__':
    import multiprocessing as mp
    plan=json.load(open(G/'plan.json')); t0=time.time()
    if sys.argv[1]=='verify':
        # (a) unchanged code+data gives the saved run; (b) cutting equals re-running on cut bars
        init(); rng=np.random.default_rng(int(sys.argv[3])); n=0; old=pd.read_pickle(WORK/'all.pkl'); old['series']=old.series.astype(str); old=old[old.series.isin(set(plan['names']))]
        S=gc._STATE['spy']; full=pd.read_pickle(SRC/'spy.pkl.gz').sort_values('date')
        for i in rng.permutation(len(plan['names'])):
            nm=plan['names'][i]; f=old[old.series==nm]; yrs=plan['members'][nm]; d=f.date.to_numpy(); s0=int(np.searchsorted(d,f'{yrs[0]}-01-01')); z=int(np.searchsorted(d,f'{yrs[-1]+1}-01-01'))
            f=f.iloc[max(0,s0-gc.WARMUP):z][['date',*F]].reset_index(drop=True)
            r=pickle.load(open(G/'out'/f'{i}.pkl','rb'))
            if last_day(r) or f.date.iloc[-1]<=CUT or len(f)>900: continue
            x=bt(plan['names'][i],f[f.date<=CUT].reset_index(drop=True)); c=cut(r)
            print(plan['names'][i],all(c[k]['dates']==x[k]['dates'] and np.allclose(c[k]['returns'],x[k]['returns'],atol=1e-9) and c[k]['trades']==x[k]['trades'] for k in c),flush=True); n+=1
            if n>=int(sys.argv[2]): break
    else:
        o=pd.read_pickle(sys.argv[2]); old=pd.read_pickle(WORK/'all.pkl'); names=set(plan['names'])
        o=o[o.root.isin(names)]; old=old[old.series.astype(str).isin(names)]; og=dict(tuple(old.groupby(old.series.astype(str)))); ng=dict(tuple(o.groupby('root')))
        out=Path(sys.argv[3]); (out/'out').mkdir(parents=True,exist_ok=True); (out/'frames').mkdir(exist_ok=True); jobs=[]; kept=0
        for i,name in enumerate(plan['names']):
            yrs=plan['members'][name]; f=og[name]; d=f.date.to_numpy(); a=int(np.searchsorted(d,f'{yrs[0]}-01-01')); z=int(np.searchsorted(d,f'{yrs[-1]+1}-01-01'))
            f=f.iloc[max(0,a-gc.WARMUP):z]; lo,hi=f.date.iloc[0],f.date.iloc[-1]; f=f[f.date<=CUT]
            q=ng.get(name); q=q[(q.date>=lo)&(q.date<=hi)] if q is not None else None
            r=pickle.load(open(G/'out'/f'{i}.pkl','rb'))
            # a constant rescale of all prices changes nothing the rules see; compare returns
            sm=q is not None and len(q)==len(f) and q.series.nunique()==1 and np.allclose(q.close/q.close.iloc[0],f.close/f.close.iloc[0],rtol=1e-9) and np.allclose(q.volume,f.volume)
            fr=pd.concat([p for _,p in q.groupby('series',sort=False)]); fr.assign(seg=fr.series)[['date','close','seg']].reset_index(drop=True).to_pickle(out/'frames'/f'{i}.pkl')
            if sm and not last_day(r): pickle.dump(cut(r),open(out/'out'/f'{i}.pkl','wb')); kept+=1
            else:
                ps=[p[['date',*F]].reset_index(drop=True) for _,p in q.groupby('series',sort=False) if len(p)>=60]
                if (out/'out'/f'{i}.pkl').exists(): continue
                jobs.append((i,name,ps,str(out/'out')))
        print('kept',kept,'re-run',len(jobs),'bars',sum(len(p) for j in jobs for p in j[2]),flush=True); jobs.sort(key=lambda j:-sum(map(len,j[2])))
        with mp.get_context('spawn').Pool(int(sys.argv[4]),initializer=init) as pool:
            for n,_ in enumerate(pool.imap_unordered(one,jobs),1):
                if n%20==0: print(n,round(time.time()-t0),flush=True)
        print('finished',round(time.time()-t0))
