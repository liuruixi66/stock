"""Replay saved forecasts on screened nominal-price candidate subsamples.

Run from backend with:
python -m tools.replay_fractional_execution RESULT.json --output REPLAY.json

Results use Chinese field names. Input may use the original English schema or
the Chinese schema, but must include saved forecasts. Price digests must match
the training run. The post-hoc split/tick screen is NOT a prospective stock
selection rule. Dividend payment dates and historical price limits are absent:
dividends remain non-spendable receivables, and price limits are not simulated.
"""

import argparse
from contextlib import closing
from datetime import date
import json
import logging
from pathlib import Path
import sqlite3

import numpy as np
import pandas as pd

from config.runtime import STOCKS_DATABASE_PATH
from research_backtest.fractional_execution import simulate_cash_shares
from research_backtest.fractional_forecast import (
    DatabaseRandomUniverse, DifferencingError, simulate_long_only, validate_prices,
)
from research_backtest.fractional_results import chinese_result
from market_data.price_basis import (
    ACTION_COLUMNS, ADJUSTED_BASIS, PRICE_COLUMNS, VENDOR_OHLC_BASIS,
    adjusted_ohlc, frame_digest, research_price_contract,
)


def replay(
    source: Path, database: Path, commission_rate: float = 0.0003,
    minimum_commission: float = 5.0, transfer_fee_rate: float = 0.00001,
    stamp_duty_rate: float = 0.0005,
) -> dict:
    data = chinese_result(json.loads(source.read_text(encoding='utf-8')))
    if '逐日预测' not in data:
        raise DifferencingError('Result lacks saved forecasts; use a newly completed experiment')
    provenance = data['数据溯源']
    contract = data.get('价格口径约定')
    if contract is not None:
        if (contract != chinese_result(research_price_contract())
                or provenance.get('价格口径约定') != contract):
            raise DifferencingError('Unsupported or inconsistent experiment price contract')
        for key in ('供应商OHLC行情SHA256', '公司行动SHA256'):
            if key not in provenance:
                raise DifferencingError(f'Versioned experiment lacks required digest: {key}')
    else:
        logging.warning(
            'Legacy research result: nominal OHLC and corporate actions were not '
            'fingerprinted during training; replay is unverified sensitivity only.',
        )
    parameters = data['实验参数']
    start = date.fromisoformat(parameters['测试开始日期'])
    end = date.fromisoformat(parameters['测试结束日期'])
    selected = provenance['入选股票']
    codes = [symbol.removesuffix('.SH') for symbol in selected]
    marks = ','.join('?' for _ in codes)
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as connection:
        connection.execute('BEGIN')
        rows = connection.execute(
            f'''SELECT t.code, d.date, d.open, d.high, d.low, d.close,
                       d.adj_close, d.volume, d.dividends, d.splits
                FROM cn_tickers t CROSS JOIN cn_daily d
                WHERE t.symbol=d.symbol AND t.code IN ({marks}) AND d.date >= ?
                ORDER BY t.code,d.date''',
            [*codes, parameters['训练开始日期']],
        ).fetchall()
    raw = pd.DataFrame(rows, columns=[
        'instrument', 'date', 'open', 'high', 'low', 'close',
        'adj_close', 'volume', 'dividends', 'splits',
    ])
    raw['instrument'] = raw['instrument'].map(lambda code: f'{str(code).zfill(6)}.SH')
    raw = validate_prices(raw)
    historical = raw[raw['date'] <= end].copy()
    adjusted = historical[['date', 'instrument', 'open', 'high', 'low', 'close', 'volume']].copy()
    try:
        adjusted_values = [
            adjusted_ohlc(*point)
            for point in historical[['open', 'high', 'low', 'close', 'adj_close']].itertuples(index=False, name=None)
        ]
    except ValueError as exc:
        raise DifferencingError(f'Invalid adjusted-close factors in replay database: {exc}') from exc
    adjusted[['open', 'high', 'low', 'close']] = adjusted_values
    adjusted.attrs['price_basis'] = ADJUSTED_BASIS
    raw.attrs['price_basis'] = VENDOR_OHLC_BASIS
    digest = frame_digest(adjusted, PRICE_COLUMNS)
    if digest != provenance['所选行情SHA256']:
        raise DifferencingError('Replay database differs from the saved training price digest')
    vendor_digest = frame_digest(historical, PRICE_COLUMNS)
    action_digest = frame_digest(historical, ACTION_COLUMNS)
    for key, current in (
        ('供应商OHLC行情SHA256', vendor_digest), ('公司行动SHA256', action_digest),
    ):
        if key in provenance and current != provenance[key]:
            raise DifferencingError(f'Replay database differs from the saved {key} digest')
    kept, excluded = [], []
    for symbol in selected:
        stock = raw[(raw['instrument'] == symbol) & (raw['date'] >= start)]
        reasons = []
        if stock.empty:
            reasons.append('缺少测试期行情')
        actions = stock[['dividends', 'splits']].to_numpy(dtype=float)
        if not np.isfinite(actions).all() or (actions < 0).any():
            reasons.append('公司行动字段缺失或无效')
        if (stock['splits'].fillna(0) != 0).any():
            reasons.append('测试期或其后存在拆股，不能直接使用数据库价格计算历史整手')
        values = stock[['open', 'high', 'low', 'close']].to_numpy(dtype=float)
        if (np.abs(values * 100 - np.round(values * 100)) > 0.002).any():
            reasons.append('存在非分币价格，无法确认原价口径')
        if reasons:
            excluded.append({'股票代码': symbol, '排除原因': reasons})
        else:
            kept.append(symbol)
    if not kept:
        raise DifferencingError('No nominal-price candidates remain after data checks')
    universe = DatabaseRandomUniverse(
        kept, date.fromisoformat(provenance['股票池抽样日期']),
        parameters['随机种子'], provenance['合格股票数量'],
    )
    raw_test = raw[
        raw['instrument'].isin(kept) & (raw['date'] >= start) & (raw['date'] <= end)
    ]
    adjusted = adjusted[adjusted['instrument'].isin(kept)]
    options = {
        'initial_capital': parameters['初始资金'],
        'signal_threshold': parameters['信号阈值'],
    }
    controls, constrained = {}, {}
    for method in ('分数差分LSTM', '普通收益率LSTM', '随机股票池等权基准'):
        benchmark = method == '随机股票池等权基准'
        forecasts = {}
        if not benchmark:
            for point in data['逐日预测'][method]:
                symbol = point['股票代码']
                key = (date.fromisoformat(point['日期']), symbol)
                if key in forecasts:
                    raise DifferencingError('Duplicate forecast in replay result')
                if symbol in kept:
                    forecasts[key] = point['预测收益率']
        control_options = {
            **options,
            'buy_cost': commission_rate + transfer_fee_rate,
            'sell_cost': commission_rate + transfer_fee_rate + stamp_duty_rate,
        }
        controls[method] = simulate_long_only(
            adjusted, forecasts, universe, start, end, benchmark=benchmark,
            **control_options,
        )
        constrained[method] = simulate_cash_shares(
            raw_test, forecasts, universe, start, end, benchmark=benchmark,
            commission_rate=commission_rate, minimum_commission=minimum_commission,
            transfer_fee_rate=transfer_fee_rate, stamp_duty_rate=stamp_duty_rate,
            **options,
        )
    return chinese_result({
        '价格口径约定': research_price_contract(),
        '来源口径状态': '版本化研究口径' if contract is not None else '旧版未声明口径，仅供敏感性分析',
        'vendor_ohlc_sha256': vendor_digest,
        'corporate_actions_sha256': action_digest,
        'live_trading_eligible': False,
        '来源结果文件': str(source.resolve()), '股票池随机种子': parameters['随机种子'],
        '股票池筛选': {
            '原股票数量': len(selected), '通过检查股票数量': len(kept),
            '入选股票': kept, '排除股票': excluded,
            '原始行情SHA256核验通过': True,
        },
        '规则假设': {
            '买入整手股数': 100, '最低每笔佣金元': minimum_commission,
            '佣金率': commission_rate,
            '佣金费率说明': '万三，单笔最低5元；按用户选择视为已含经手费和证管费',
            '上海过户费率': transfer_fee_rate, '上海过户费方向': '买卖双向',
            '股票卖出印花税率': stamp_duty_rate, '印花税方向': '仅卖出',
            '费率来源': [
                '印花税：财政部、税务总局2023年第39号公告，自2023-08-28起减半征收，股票卖出税率0.05%。',
                '过户费：中国结算2025-12收费一览表，A股成交金额0.001%，买卖双方收取。',
                '经手费：上交所2025-12收费表列示0.00341%双向；按用户确认纳入万三佣金，避免重复计费。',
                '佣金万三、最低5元是本次用户指定的账户模拟假设，不是所有券商统一佣金。',
            ],
            'T+1': '仅允许卖出前一交易日已持有的股份；每日先卖后买',
            '分红处理': '除息日记应收资产，不可用于买入；未扣股息税',
            '原价口径': '仅按无拆股及分币价格检查筛选，未获外部原价验证',
            '涨跌停': '未验证，也不限制涨跌停日成交',
            '交易所经手费': '按用户确认的佣金包含经手费和证管费，不重复计费',
            '历史适用范围': '当前费率统一应用于整个历史测试期，不代表各历史时期实际费率。',
        },
        '子样本原模拟': controls, '有限交易约束模拟': constrained,
        '解释限制': [
            '筛选依据包含测试期间及其后的拆股信息，只是事后数据质量敏感性测试，不是可部署的事前选股规则。',
            '比较包含价格和分红记账口径的变化，差异不能全归因于佣金、整手或T+1。',
            '控制组和约束组使用相同子样本、相同已保存预测；未重新训练或按测试结果选模型。',
            '10万元资金分散配置时，100股门槛可能导致部分股票无法买入。',
        ],
    })


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('results', type=Path, nargs='+')
    parser.add_argument('--database', type=Path, default=STOCKS_DATABASE_PATH)
    parser.add_argument('--commission-rate', type=float, default=0.0003)
    parser.add_argument('--minimum-commission', type=float, default=5.0)
    parser.add_argument('--transfer-fee-rate', type=float, default=0.00001)
    parser.add_argument('--stamp-duty-rate', type=float, default=0.0005)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.exit(1, 'Refusing to overwrite an existing replay\n')
    try:
        report = {'交易规则敏感性测试': [
            replay(
                source, args.database, args.commission_rate, args.minimum_commission,
                args.transfer_fee_rate, args.stamp_duty_rate,
            ) for source in args.results
        ]}
        with args.output.open('x', encoding='utf-8') as output:
            json.dump(report, output, ensure_ascii=False, allow_nan=False, indent=2)
    except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
        parser.exit(1, f'Execution sensitivity stopped: {exc}\n')
    print(args.output)


if __name__ == '__main__':
    main()
