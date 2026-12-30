"""Use StockDB's existing updater and download lock for the single missing date."""
from datetime import datetime, timezone, timedelta
from pathlib import Path
import sys


def main():
    now = datetime.now(timezone(timedelta(hours=8)))
    if not '202612301500'<=now.strftime('%Y%m%d%H%M')<'202612310915':
        return
    sys.path.insert(0,str(Path('E:/股票数据集')))
    import stockdb
    import tushare_store
    stockdb.setup_logging('full_a_valuation_20261230')
    conn = stockdb.connect()
    try:
        result = tushare_store.run(conn,stages=['daily_basic'],start='20261230',end='20261230',
                                   incremental=True,force=True)
        return 1 if result['error'] else 0
    except tushare_store.AlreadyRunning:
        return 2
    finally:
        conn.close()


if __name__=='__main__':
    sys.exit(main())
