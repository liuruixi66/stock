#!/usr/bin/env python
# -*- coding: utf-8 -*-
import hashlib,json,sys,importlib.util
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]; DATA=ROOT/'data'
def sha256(p):
    h=hashlib.sha256()
    with open(p,'rb') as f:
        for b in iter(lambda:f.read(8*1024*1024),b''): h.update(b)
    return h.hexdigest()
sys.path.insert(0,str(ROOT/'scripts'))
import factor_catalog_20261125 as fc
ps=json.loads((DATA/'prepared_summary.json').read_text(encoding='utf-8'))
cat=fc.catalog()
(ROOT/'catalog.json').write_text(json.dumps(cat,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')
protocol={'experiment_id':'factor_sweep_20261230_full_a_r1','data':{'shape':ps['shape'],'prepared_cache_sha256':ps['sha256'],'prepared_data':ps['path'],'eligible_file':str((ROOT/'universe'/'eligible.npy').resolve()),'eligible_sha256':sha256(ROOT/'universe'/'eligible.npy') if (ROOT/'universe'/'eligible.npy').exists() else None},'factors':{'source_sha256':sha256(ROOT/'scripts'/'factor_catalog_20261125.py'),'count':len(cat),'direction_applied_once':True,'score_dtype':'float32'},'models':{'gpu_required':True,'cpu_fallback':False,'device':'CUDA','normalization':'industry robust z then cross-section robust z, direction once'},'historical_scope':{'factor_warmup_start':'20060104','end':'20261104'},'catalog_json':'catalog.json'}
(ROOT/'protocol.json').write_text(json.dumps(protocol,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')
print(json.dumps(protocol,ensure_ascii=False,indent=2))