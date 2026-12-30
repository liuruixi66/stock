import re, json, sys
from pathlib import Path
p=Path(r'C:\Users\lrx14\Desktop\每日论文')
out=[]
for f in sorted(p.glob('stock-paper-batch-*.md'))[-15:]:
    t=f.read_text(encoding='utf-8',errors='replace')
    titles=re.findall(r'^##\s+(.*?\(Crossref:.*?\))\s*$',t,flags=re.M)
    header=re.findall(r'^- (生成时间|模型|论文数|来源|筛选|定位)：.*$',t,flags=re.M)
    out.append({'file':f.name,'header':header,'titles':titles})
    print(f.name, 'papers=',len(titles))
    for x in titles: print('  ',x[:220])