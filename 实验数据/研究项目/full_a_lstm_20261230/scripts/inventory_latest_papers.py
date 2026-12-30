import re
from pathlib import Path
p=Path(r'C:\Users\lrx14\Desktop\每日论文')
for f in sorted(p.glob('stock-paper-batch-*.md'))[-4:]:
    t=f.read_text(encoding='utf-8',errors='replace')
    print(f.name)
    for x in re.findall(r'^##\s+(.*?\(Crossref:.*?\))\s*$',t,flags=re.M):
        print('  ',x[:220].encode('gbk',errors='replace').decode('gbk'))