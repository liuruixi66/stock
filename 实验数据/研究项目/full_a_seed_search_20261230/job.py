"""Log a single supervised Windows task locally even under pythonw."""
from pathlib import Path
import os
import sys
import traceback
from datetime import datetime

BASE = Path(__file__).resolve().parent
os.chdir(BASE)
name = sys.argv[1]
if name not in ('0', '1', 'publish', 'repair', 'shadow'):
    raise ValueError(name)
if name in ('0','1') and all((BASE/'runs'/f'{i:03d}'/'complete.json').is_file()
                             for i in range(int(name),256,2)):
    sys.exit(0)
if name=='shadow':
    import json
    if not (BASE/'selected.json').exists():
        sys.exit(0)
    previous = BASE/'shadow.json'
    if previous.is_file():
        day = json.loads(previous.read_text(encoding='utf-8'))['through']
        if day==datetime.now().strftime('%Y%m%d') or 9.5<=datetime.now().hour+datetime.now().minute/60<15:
            sys.exit(0)
log = (BASE/f'job_{name}.log').open('a',encoding='utf-8',buffering=1)
sys.stdout = sys.stderr = log
print(datetime.now(), 'begin', name, os.getpid())
try:
    if name in ('publish', 'repair', 'shadow'):
        import importlib
        importlib.import_module(name).main()
        if name=='shadow':
            import publish
            publish.main()
    else:
        import train
        train.main()
except BaseException:
    traceback.print_exc()
    sys.exit(1)
print(datetime.now(), 'complete', name)
