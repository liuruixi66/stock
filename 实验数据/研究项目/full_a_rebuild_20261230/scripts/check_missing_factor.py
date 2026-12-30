import numpy as np, json
from pathlib import Path
root=Path(r'E:\量化\stock\实验数据\研究项目\full_a_rebuild_20261230')
m=root/'data'/'matrices'
dates=json.loads((root/'data'/'dates.json').read_text(encoding='utf-8'))
syms=json.loads((root/'data'/'symbols.json').read_text(encoding='utf-8'))
close=np.load(m/'close.npy'); af=np.load(m/'adj_factor.npy')
r,c=np.where(np.isfinite(close)&~np.isfinite(af))
print('missing factor rows',len(r),'symbols',len(set(c)))
if len(r):
    print('date range',dates[r.min()],dates[r.max()])
    from collections import Counter
    print('top symbols',[(syms[k],v) for k,v in Counter(c).most_common(10)])
    print('sample',[(dates[i],syms[j]) for i,j in list(zip(r,c))[:10]])
print('close rows',int(np.isfinite(close).sum()),'adj_close rows',int(np.isfinite(close*af).sum()))