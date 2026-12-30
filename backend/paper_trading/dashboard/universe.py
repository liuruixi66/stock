"""Describe the running strategy and its latest recorded signal, without importing models."""

import json
import re


# Match the strategy in the ledger, not the URL or the experiment's display name.
# Numbers in the descriptions are frozen asset sizes or strategy parameters.
_RULES = {
    'transformer_small_tick_v1': (
        'Transformer 小资金', '沪深主板与创业板', '从 Transformer 前 100 名中按整手预算筛选',
        '最多 2 只 · 50% 仓位', '每 20 个交易日', 'TRANSFORMER_SIGNAL'),
    'transformer_step2000_qmt_approx_v1': (
        'Transformer', '沪深主板与创业板', '剔除风险标的，要求行业数据和完整的 60 日窗口',
        '前 100 名 · 50% 仓位', '每日选股', 'TRANSFORMER_SIGNAL'),
    'equal_weight_k9_diagnostic_v1': (
        'K9 因子诊断', '沪深主板与创业板', '剔除风险标的，20 日均成交额至少 2,000 万元且因子有效',
        '目标 100 只 · 50% 仓位', '每日选股', 'SIGNAL'),
    'factor_combo_20261209_v1': (
        '三因子组合', '沪深主板与创业板', '剔除风险标的，20 日均成交额至少 2,000 万元且因子有效',
        '目标 20 只 · 保留合格旧仓', '每日选股', 'SIGNAL'),
    'etf5000_factor_lab': (
        'ETF 组合', '固定 16 只 ETF', '仅投资基金，按行情、因子和每份预算筛选',
        '最多 2 只 ETF', '每 10 个交易日', 'ETF5000_SIGNAL'),
    'tfregime25a/router_fixed90/preview-v1': (
        'TFRegime25a 主板', '沪深主板', '固定 3,447 只，按模型评分和单笔预算筛选',
        '按权益分配 2 至 20 个名额', '每 20 个交易日', None),
    'tfregime25a/full_a_daily_v2': (
        'TFRegime25a 全 A v2', '沪深京 A 股', '固定 5,880 只历史证券，含创业板、科创板和北交所',
        '目标 12 只 · 单只上限 20%', '每 5 个交易日', 'TF_FULL_A_SIGNAL'),
}

# Quote events dominate these append-only ledgers. Keep only the previous high
# water mark and the signal row id, never reuse a payload across transactions.
_cursors = {}


def latest_signal(db, ledger, kind):
    key = (ledger, kind)
    end = db.execute('SELECT MAX(id) FROM events').fetchone()[0] or 0
    seen, previous = _cursors.get(key, (0, None))
    if end < seen:
        seen, previous = 0, None
    row = db.execute(
        'SELECT timestamp, body, id FROM events WHERE id > ? AND kind = ? ORDER BY id DESC LIMIT 1',
        (seen, kind)).fetchone()
    if row is None and previous is not None:
        row = db.execute('SELECT timestamp, body, id FROM events WHERE id = ? AND kind = ?',
                         (previous, kind)).fetchone()
        if row is None:
            _cursors.pop(key, None)
            return latest_signal(db, ledger, kind)
    _cursors[key] = (end, row[2] if row else None)
    return row


def describe(db, ledger, state):
    strategy = state['settings']['strategy'].split('|', 1)[0]
    if strategy not in _RULES:
        return None, None
    title, scope, filters, allocation, cycle, kind = _RULES[strategy]
    pool = dict(title=title, scope=scope, filters=filters, allocation=allocation, cycle=cycle,
                mode='日线' if kind == 'TF_FULL_A_SIGNAL' else 'Tick')
    row = latest_signal(db, ledger, kind) if kind else None
    if row:
        signal = json.loads(row[1])
        day = signal.get('previous_day') or signal.get('signal_day')
        count = signal.get('candidate_count', signal.get('eligible_count'))
        if re.fullmatch(r'[0-9]{8}', str(day)) and type(count) is int and count >= 0:
            pool.update(day=str(day), count=count)
    if kind is None:
        preview = (state.get('tf_preview') or {}).get('plan') or {}
        slots = preview.get('budget', {}).get('slots')
        if type(slots) is int:
            pool['allocation'] = f'最近预案 {slots} 个名额 · 按权益调整'
    return pool, row
