"""usage: pool_arm.py A|B|C : the study's own pool() on an arm. Close paths are made continuous at cuts so the held-stock comparison skips them."""
import sys,json,shutil; from pathlib import Path
import numpy as np,pandas as pd
sys.path.insert(0,'.'); W=Path.home()/'.paper-training/price-archive-repair-20261230/work'; G=Path.home()/'.paper-training/experiment-grid-whole-market-20261229'; sys.path.insert(0,str(G)); import grid_check as gc
arm=sys.argv[1]; w=W/f'grid{arm}'; w.mkdir(exist_ok=True); (w/'frames').mkdir(exist_ok=True); shutil.copy(G/'plan.json',w/'plan.json'); plan=json.load(open(G/'plan.json'))
if arm=='A':
    if not (w/'out').exists(): (w/'out').symlink_to(G/'out')
    o=pd.read_pickle(W/'all.pkl'); o['series']=o.series.astype(str); o=o[o.series.isin(set(plan['names']))]
    parts=dict(tuple(o.groupby('series')))
    for i,n in enumerate(plan['names']):
        f=parts[n]; y=plan['members'][n]; d=f.date.to_numpy(); a=int(np.searchsorted(d,f'{y[0]}-01-01')); z=int(np.searchsorted(d,f'{y[-1]+1}-01-01'))
        f.iloc[max(0,a-gc.WARMUP):z][['date','close']].reset_index(drop=True).to_pickle(w/'frames'/f'{i}.pkl')
    cache=Path.home()/'.paper-training/dip-rules-full-market-20261112'
else:
    for i,n in enumerate(plan['names']):
        p=w/'frames'/f'{i}.pkl'; f=pd.read_pickle(p)
        if 'seg' in f:
            c=f.close.to_numpy(float).copy()
            for k in np.flatnonzero((f.seg!=f.seg.shift()).to_numpy())[1:]: c[k:]*=c[k-1]/c[k]
            f=f.assign(close=c).drop(columns='seg'); f.to_pickle(p)
    cache=Path.home()/'.paper-training/price-archive-repair-20261230'/{'B':'repaired','C':'strict'}[arm]
gc.pool(cache,w)
