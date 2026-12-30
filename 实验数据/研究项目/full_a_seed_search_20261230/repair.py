"""Bounded fallback for the existing 20261230 valuation import only."""
from contextlib import closing
from datetime import datetime
from pathlib import Path
import subprocess
import sys
from prepare import HERE

sys.path.insert(0,str(HERE.parents[2]/'backend'))
from paper_trading import tfregime_full_a_data as data

DAY = '20261230'


def missing():
    with closing(data.connect_market_db()) as conn, conn.cursor() as cur:
        cur.execute('START TRANSACTION READ ONLY')
        _, codes = data.read_research_index()
        total, unpaired = 0,0
        for start in range(0,len(codes),400):
            cur.execute('SELECT COUNT(*), COUNT(b._fetched_at) FROM ts_daily d FORCE INDEX(PRIMARY) '
                        'LEFT JOIN ts_daily_basic b ON d.ts_code=b.ts_code AND d.trade_date=b.trade_date '
                        'WHERE d.ts_code IN %s AND d.trade_date=%s',(tuple(codes[start:start+400]),DAY))
            a,b = cur.fetchone()
            total += a
            unpaired += a-b
        print('closed bars',total,'missing daily_basic',unpaired)
        return total >= data.MIN_DAILY_ROWS and unpaired>0


def main():
    if datetime.now(data.CHINA).strftime('%Y%m%d%H%M') >= '202612310915' or not missing():
        return
    stock = Path('E:/股票数据集')
    python = Path.home()/'anaconda3/python.exe'
    # Use the project's standard exclusive importer and its normal retry policy.
    result = subprocess.run([str(python),'-B','-X','utf8',str(HERE/'valuation_job.py')],
                            cwd=stock,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    print('StockDB is active, retry on the next schedule' if result.returncode==2
          else 'valuation importer exit '+str(result.returncode))
    missing()
