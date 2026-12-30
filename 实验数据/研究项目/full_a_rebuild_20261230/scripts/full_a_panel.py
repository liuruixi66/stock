# -*- coding: utf-8 -*-
"""从全A宽矩阵构造回测引擎需要的数据字典，等价于引擎prepare_panel的必要输出（无行业中性路径）。"""
from __future__ import annotations
import numpy as np, pandas as pd
from pathlib import Path

def prepare_full_a_panel(matrices_dir, dates, symbols, eligible_path, risk_excluded_path, name_known_path, start='20240101'):
    mat = Path(matrices_dir); idx = pd.Index(list(dates), name='trade_date'); cols = pd.Index(list(symbols), name='ts_code')
    data = {'dates': idx, 'symbols': cols, 'output_mask': np.asarray(np.asarray(dates) >= start)}
    for field in ('open','high','low','close','pre_close','amount','adj_factor','adj_close','pb'):
        arr = np.load(mat / (field + '.npy'), mmap_mode='r', allow_pickle=False)
        if arr.shape != (len(dates), len(symbols)):
            raise ValueError('matrix shape mismatch: ' + field + ' ' + str(arr.shape))
        data[field] = pd.DataFrame(arr, index=idx, columns=cols, copy=False)
    def bool_frame(name, path):
        arr = np.load(path, mmap_mode='r', allow_pickle=False)
        if arr.dtype != np.bool_ or arr.shape != (len(dates), len(symbols)):
            raise ValueError('bool matrix mismatch: ' + name)
        return pd.DataFrame(arr, index=idx, columns=cols, copy=False)
    pool = bool_frame('eligible', eligible_path)
    data['pool'] = pool
    data['raw_eligible_pool'] = pool.copy()
    data['risk_excluded'] = bool_frame('risk_excluded', risk_excluded_path)
    data['name_known'] = bool_frame('name_known', name_known_path)
    data['status_known'] = data['name_known']
    for name, path in (('up_limit', mat / 'up_limit.npy'), ('down_limit', mat / 'down_limit.npy')):
        arr = np.load(path, mmap_mode='r', allow_pickle=False)
        data[name] = pd.DataFrame(arr, index=idx, columns=cols, copy=False)
    suspended = bool_frame('suspended', mat / 'suspended.npy')
    data['suspended'] = suspended
    data['adj_open'] = pd.DataFrame(np.asarray(data['open']) * np.asarray(data['adj_factor']), index=idx, columns=cols, copy=False)
    ret = data['adj_close'].pct_change(fill_method=None).replace([np.inf, -np.inf], np.nan)
    data['ret'] = ret
    previous_pool = data['pool'].shift(1, fill_value=False)
    market_return = ret.fillna(0.0).where(previous_pool).sum(axis=1).div(previous_pool.sum(axis=1).replace(0, np.nan))
    market_vol = market_return.rolling(20, min_periods=20).std(ddof=0)
    threshold = market_vol.shift(1).rolling(252, min_periods=126).quantile(.60)
    data['market_vol'] = market_vol
    data['vol_threshold'] = threshold
    data['lowvol'] = (market_vol <= threshold).fillna(False)
    data['industry'] = None
    data['industry_note'] = 'full-A static industry used only for factor normalization; engine neutral path disabled'
    data['industry_pool'] = pool.copy()
    data['excluded_special_symbols'] = pd.Index([])
    data['special_lot_rule'] = '全A含科创板/北交所；回测引擎暂统一按100股整手近似（科创板200股起、北交所规则未单独建模）'
    data['availability'] = {'limit_rows': int(np.isfinite(np.asarray(data['up_limit'])).sum()), 'suspensions_loaded': bool(np.asarray(suspended).any()), 'source': 'local_Tushare_matrices'}
    return data