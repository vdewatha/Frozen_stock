"""One frame of every kept series. usage: load.py <work dir>  (writes all.pkl)"""
import sys,time
import pandas as pd
from pathlib import Path
C=Path.home()/'.paper-training/dip-rules-full-market-20261112'
t=time.time()
idn=pd.read_csv(C/'identity.csv.gz',dtype=str); kept=set(idn[idn.kept=='True'].series)
s=pd.read_csv(C/'series.csv',dtype=str); s=s[s.series.isin(kept)]
out=[]
for asof,rows in s.groupby('asof'):
    p=C/'bars'/f'{asof}.pkl.gz'
    if not p.exists(): continue
    f=pd.read_pickle(p); m=dict(zip(rows.ticker,rows.series))
    assert len(m)==len(rows)
    f=f[f.ticker.isin(m)].copy(); f['series']=f.ticker.map(m); out.append(f)
b=pd.concat(out); b['date']=b.date.astype(str); b=b.sort_values(['series','date'],kind='stable').reset_index(drop=True)
b['series']=b.series.astype('category')
W=Path(sys.argv[1]).expanduser(); W.mkdir(parents=True,exist_ok=True); b.to_pickle(W/'all.pkl')
print(time.time()-t,b.shape,b.columns.tolist(),b.series.nunique(),b.date.min(),b.date.max(),b.date.nunique())
