"""Dip/breakout study's own evaluate on a prepared cache. usage: dip_arm.py <cache> <out>"""
import sys,shutil,importlib.util,os
from pathlib import Path
import pandas as pd
FS=Path(__file__).resolve().parents[2]; p=FS/'research_notes/Dip rules full market 20261112/dip_rules_check.py'
spec=importlib.util.spec_from_file_location('dip_rules_check',p); d=importlib.util.module_from_spec(spec); sys.modules['dip_rules_check']=d; spec.loader.exec_module(d)
if __name__=='__main__':
    c,o=Path(sys.argv[1]).expanduser(),Path(sys.argv[2]); o.mkdir(parents=True,exist_ok=True)
    for x in ('bars','series.csv','spy.pkl.gz','vix.csv','bankruptcies.csv'):
        if not (o/x).exists(): (o/x).symlink_to(c/x)
    idn=pd.read_csv(c/'identity.csv.gz',dtype=str,keep_default_na=False); k=idn[idn.kept=='True']
    d.identity_check=lambda bars,series,work:({s:(bars[s],{y for y in b.split(',') if y}) for s,b in zip(k.series,k.blocked_years) if s in bars},idn.drop(columns=['duplicate_of','kept']).copy())
    d.remove_duplicates=lambda kept,cal:(kept,{})
    d.stage_evaluate(o,4)
