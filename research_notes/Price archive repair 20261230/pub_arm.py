"""usage: pub_arm.py <8k|congress|news> <cache> <out>"""
import sys; from pathlib import Path
import pandas as pd
which,c,o=sys.argv[1],Path(sys.argv[2]).expanduser(),Path(sys.argv[3]); FS=Path(__file__).resolve().parents[2]; N=FS/'research_notes/Public information tests 20261114'; sys.path.insert(0,str(N))
SRC=Path.home()/'.paper-training/public-information-20261114'; o.mkdir(parents=True,exist_ok=True)
import pubinfo_lib as L
real=L.load_market
def load(cache):
    m=real(cache)
    if any('~' in t for t in m.ticker):
        m.ticker=[t.split('~')[0] for t in m.ticker]; m.by_ticker={}
        for i,t in enumerate(m.ticker): m.by_ticker.setdefault(t,[]).append(i)
    return m
L.load_market=load
if __name__=='__main__':
    for x in ('sec','house','senate'):
        if not (o/x).exists(): (o/x).symlink_to(SRC/x)
    if which=='8k':
        import filings_8k as f; f.main(o,c)
    elif which=='congress':
        import congress_trades as f; (o/'congress').mkdir(exist_ok=True)
        if not (o/'congress/qqq.csv').exists(): (o/'congress/qqq.csv').symlink_to(SRC/'congress/qqq.csv')
        f.evaluate(o,c)
    else:
        import news_rules as f; w=o/'news_rules'; w.mkdir(exist_ok=True)
        idn=pd.read_csv(c/'identity.csv.gz',dtype=str,keep_default_na=False)
        t=pd.read_pickle(SRC/'news_rules/tone_fixed.pkl.gz')
        if idn.series.str.contains('~').any():
            idn['series2']=idn.series; idn['root']=idn.series.str.split('~').str[0]
            t=t.rename(columns={'series':'root'}).merge(idn[idn.kept=='True'][['series2','root','first_bar','last_bar']],on='root')
            d=t.date.astype(str); t=t[(d>=t.first_bar)&(d<=t.last_bar)].rename(columns={'series2':'series'}).drop(columns=['root','first_bar','last_bar'])
        t.to_pickle(w/'tone_fixed.pkl.gz')
        if not (w/'stories_fixed.pkl.gz').exists(): (w/'stories_fixed.pkl.gz').symlink_to(SRC/'news_rules/stories_fixed.pkl.gz')
        f.stage_evaluate(o,c,(FS/'artifacts/api-server/backend').resolve(),'fixed',4)
