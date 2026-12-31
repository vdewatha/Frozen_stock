"""Repaired copies of the November price archive, by RULES.md. The source is never written to.

usage: build.py <work dir with all.pkl and yahoo/> <out dir> <flags.csv from forensic_audit.py bars>
(writes repaired/, strict/ and changes.csv to <out dir>)"""
import sys,json,shutil,warnings; warnings.filterwarnings('ignore')
import numpy as np,pandas as pd
from pathlib import Path
W,OUT,FLAGS=(Path(a).expanduser() for a in sys.argv[1:4]);H=Path.home();SRC=H/'.paper-training/dip-rules-full-market-20261112';CUT='2026-11-11'
P=['open','high','low','close']
b=pd.read_pickle(W/'all.pkl'); b['series']=b.series.astype(str); log=[]
def note(s,d,rule,**k): log.append(dict(series=s,date=d,rule=rule,**k))
n0=len(b); b=b[b.date<=CUT]; print('1 cutoff dropped',n0-len(b))
bad=b[(b[P]<=0).any(axis=1)].series.unique()
for s in bad: note(s,'','2 non-positive prices: series dropped',rows=int((b.series==s).sum()))
b=b[~b.series.isin(bad)]
a=(b.series=='0001603978:AQB')&(b.date<'2017-01-19'); note('0001603978:AQB','2017-01-19','3 bars before listing dropped',rows=int(a.sum())); b=b[~a].reset_index(drop=True)
z=(b.raw_volume==0); run=((z!=z.shift())|(b.series!=b.series.shift())).cumsum(); size=run.map(run.value_counts()); dead=z&(size>=20)
for s,r in b[dead].groupby('series'): note(s,r.date.iloc[0],'4 carried-forward zero-volume bars dropped',rows=len(r))
print('4 carried-forward rows',dead.sum(),'series',b[dead].series.nunique()); b=b[~dead].reset_index(drop=True)
cal={d:i for i,d in enumerate(pd.read_pickle(SRC/'spy.pkl.gz').sort_values('date').date.astype(str))}
g=b.groupby('series',sort=False); b['pos']=b.date.map(cal); b['gap']=b.pos-g.pos.shift()-1
b['ar']=np.log(b.close/g.close.shift()); b['rr']=np.log(b.raw_close/g.raw_close.shift()); b['pdate']=g.date.shift(); b['fac']=b.ar-b.rr
# rule 5
ys=[pd.read_pickle(f) for f in sorted((W/'yahoo').glob('*.pkl'))]
y=pd.concat(ys); y['date']=y.Date.dt.strftime('%Y-%m-%d'); y=y.drop_duplicates(['yticker','date']).sort_values(['yticker','date']); gy=y.groupby('yticker')
y=y[y['Adj Close']>0]; gy=y.groupby('yticker'); y['yr']=np.log(y['Adj Close']/gy['Adj Close'].shift()); y['ypd']=gy['date'].shift()
b['yt']=b.series.str.split(':').str[1].str.replace('.','-',regex=False)
m=b.reset_index()[['index','series','date','pdate','ar','fac','raw_close','yt']].merge(y[['yticker','date','yr','ypd','Dividends','Stock Splits']],left_on=['yt','date'],right_on=['yticker','date'])
m=m[m.pdate==m.ypd].sort_values(['series','date']); m['d']=m.ar-m.yr; q=m.groupby('series').d.agg(lambda x:x.abs().median()); same=set(q[q<1e-3].index)
m=m[m.series.isin(same)].copy(); m['L']=m.groupby('series').d.cumsum()
r5=m.groupby('series').L.rolling(5,min_periods=2).median().reset_index(level=0,drop=True); m['pre']=r5.groupby(m.series).shift(1)
rv=m[::-1]; m['post']=rv.groupby('series').L.rolling(5,min_periods=2).median().reset_index(level=0,drop=True)
m['step']=m.post-m.pre; st=m[(m.step.abs()>.02)&(m.d.abs()>.02)&(np.sign(m.d)==np.sign(m.step))].copy()
cnt=st.series.value_counts(); other=set(cnt[cnt>6].index); st=st[~st.series.isin(other)]
print('5 same company',len(same),'steps',len(st),'series',st.series.nunique(),'treated as different company',len(other))
fix=(st['Stock Splits']>0)&(st.Dividends<=.05*st.raw_close)&(st.yr.abs()<abs(np.log(1.35)))
fx=st[fix]; un=st[~fix]; brk={}
shift=pd.Series(0.0,index=b.index)
for r in fx.itertuples(): 
    shift.at[r.index]=r.d; note(r.series,r.date,'5 return taken from Yahoo',alpaca=round(np.expm1(r.ar),4),corrected=round(np.expm1(r.yr),4))
for r in un.itertuples(): brk[r.index]=('5 unresolved: cut',r.ar,r.yr)
# rule 6
j=(b.fac.abs()>np.log(1.1))&(b.ar.abs()>b.rr.abs()+np.log(1.1))
for i in b.index[j]:
    if shift.at[i]==0 and i not in brk: brk[i]=('6 adjustment-made jump: cut',b.ar[i],np.nan)
med=b.groupby('series',sort=False).raw_volume.transform(lambda x:x.shift().rolling(20,min_periods=5).median())
for i in b.index[(b.ar>np.log(6))&(b.raw_volume<20*med)]:
    if i not in brk and shift.at[i]==0: brk[i]=('6b relisted equity: cut',b.ar[i],np.nan)
for i in b.index[b.gap>=20]: brk[i]=('7 gap of 20+ sessions: cut',b.ar[i],np.nan)
# rescale earlier prices: multiply bars before day t by exp(d) so the return equals Yahoo's
rev=shift[::-1].groupby(b.series[::-1]).cumsum()[::-1]; later=rev-shift
for c in P: b[c]=b[c]*np.exp(later)
b['volume']=b.volume*1.0
for i,(why,x,yv) in brk.items(): note(b.series[i],b.date[i],why,alpaca=round(float(np.expm1(x)),4),corrected=None if yv!=yv else round(float(np.expm1(yv)),4))
fl=pd.read_csv(FLAGS); fl=fl[fl.kind.isin(['unadjusted_split','adjustment_error'])]
key=pd.Series(b.index,index=pd.MultiIndex.from_arrays([b.series,b.date])); extra=[key[k] for k in zip(fl.series,fl.date) if k in key.index]; extra=[i for i in extra if i not in brk and shift.at[i]==0]
print('strict-only cuts',len(extra))
L=pd.DataFrame(log); L.to_csv(OUT/'changes.csv',index=False); print(L.groupby('rule').agg(n=('series','size'),series=('series','nunique')))
idn=pd.read_csv(SRC/'identity.csv.gz',dtype=str,keep_default_na=False).set_index('series'); ser=pd.read_csv(SRC/'series.csv',dtype=str,keep_default_na=False).set_index('series')
for arm,cuts in (('repaired',list(brk)),('strict',list(brk)+extra)):
    f=pd.Series(0,index=b.index); f[cuts]=1; f[b.series!=b.series.shift()]=0; seg=f.groupby(b.series).cumsum()
    o=b[['ticker','date',*P,'volume','raw_close','raw_volume','series']].copy(); suf=np.where(seg>0,'~'+(seg+1).astype(str),'')
    o['ticker']=o.ticker.astype(str)+suf; o['root']=o.series; o['series']=o.series+suf
    A=OUT/arm; (A/'bars').mkdir(parents=True,exist_ok=True)
    u=o.drop_duplicates('series')[['series','root','ticker']].set_index('series')
    s2=ser.loc[u.root].reset_index(drop=True); s2.insert(0,'series',u.index); s2['ticker']=u.ticker.values; s2.to_csv(A/'series.csv',index=False)
    ag=o.groupby('series').date.agg(['first','last','size']).loc[u.index]; i2=idn.loc[u.root].reset_index(drop=True); i2.insert(0,'series',u.index)
    i2['ticker']=u.ticker.values; i2['first_bar']=ag['first'].values; i2['last_bar']=ag['last'].values; i2['bars']=ag['size'].values; i2.to_csv(A/'identity.csv.gz',index=False)
    asof=o.series.map(dict(zip(s2.series,s2["asof"])))
    for k,p in o.drop(columns=['series','root']).groupby(asof): p.to_pickle(A/'bars'/f'{k}.pkl.gz',compression={'method':'gzip','compresslevel':1})
    spy=pd.read_pickle(SRC/'spy.pkl.gz'); spy[spy.date.astype(str)<=CUT].to_pickle(A/'spy.pkl.gz')
    for x in ('vix.csv','bankruptcies.csv'): shutil.copy(SRC/x,A/x)
    o.to_pickle(W/f'{arm}.pkl'); print(arm,'segments',len(u),'rows',len(o))
