import unittest

import numpy as np

from paper_trading.etf_rotation.gpu_research import (
    PricePanel,
    SearchParameters,
    _batch_metrics,
    _candidate_targets,
    _precompute_features,
    _simulate,
)
from paper_trading.etf_rotation.strategy import generate_decision

try:
    import torch
except ImportError:
    torch = None


class StrategyTests(unittest.TestCase):
    def setUp(self):
        self.parameters = SearchParameters(
            short_window=2,
            momentum_window=3,
            trend_window=4,
            volatility_window=2,
            holdings_per_group=1,
            rebalance_days=3,
            target_volatility=0.15,
            max_asset_volatility=0.8,
            shrinkage=0.25,
        )
        self.panel = PricePanel(
            dates=tuple(f'2026-01-{day:02d}' for day in range(1, 10)),
            symbols=('A', 'B', 'C'),
            groups=('equity', 'equity', 'bond'),
            prices=np.asarray([
                [100, 100, 100],
                [101, 102, 99],
                [102, 105, 98],
                [103, 109, 97],
                [104, 113, 96],
                [105, 117, 95],
                [106, 121, 94],
                [107, 125, 93],
                [108, 129, 92],
            ], dtype=np.float32),
        )

    def test_selects_positive_trend_assets_with_group_budget_cap(self):
        decision = generate_decision(
            self.panel,
            {'equity': 0.6, 'bond': 0.2},
            self.parameters,
            as_of_index=6,
        )

        self.assertTrue(decision.rebalance_due)
        self.assertEqual(decision.signal_date, '2026-01-07')
        self.assertAlmostEqual(decision.target_weights['B'], 0.6)
        self.assertEqual(decision.target_weights['A'], 0.0)
        self.assertEqual(decision.target_weights['C'], 0.0)
        self.assertAlmostEqual(decision.cash_weight, 0.4)
        by_symbol = {signal.symbol: signal for signal in decision.signals}
        self.assertEqual(by_symbol['B'].reason, 'selected')
        self.assertEqual(by_symbol['A'].reason, 'not_selected')
        self.assertEqual(by_symbol['C'].reason, 'nonpositive_momentum')

    def test_non_rebalance_rows_reuse_last_scheduled_signal(self):
        scheduled = generate_decision(
            self.panel, {'equity': 0.6, 'bond': 0.2}, self.parameters,
            as_of_index=6,
        )
        between = generate_decision(
            self.panel, {'equity': 0.6, 'bond': 0.2}, self.parameters,
            as_of_index=8,
        )

        self.assertTrue(scheduled.rebalance_due)
        self.assertFalse(between.rebalance_due)
        self.assertEqual(between.as_of_date, '2026-01-09')
        self.assertEqual(between.signal_date, scheduled.signal_date)
        self.assertEqual(between.target_weights, scheduled.target_weights)

    def test_insufficient_history_stays_in_cash(self):
        decision = generate_decision(
            self.panel,
            {'equity': 0.6, 'bond': 0.2},
            self.parameters,
            as_of_index=2,
        )

        self.assertEqual(set(decision.target_weights.values()), {0.0})
        self.assertEqual(decision.cash_weight, 1.0)
        self.assertTrue(all(signal.reason == 'insufficient_history'
                            for signal in decision.signals))

    def test_rejects_budgets_above_account_equity(self):
        with self.assertRaisesRegex(ValueError, 'exceed 100%'):
            generate_decision(
                self.panel,
                {'equity': 0.8, 'bond': 0.3},
                self.parameters,
            )

    @unittest.skipIf(torch is None, 'PyTorch is not installed')
    def test_targets_match_gpu_research_algorithm(self):
        budgets = {'equity': 0.6, 'bond': 0.2}
        decision = generate_decision(
            self.panel, budgets, self.parameters, as_of_index=6,
        )
        prices = torch.as_tensor(self.panel.prices, dtype=torch.float32)
        features = _precompute_features(torch, prices, [self.parameters])
        reference = _candidate_targets(
            torch, prices, self.panel.groups, budgets, self.parameters, features,
        )

        np.testing.assert_allclose(
            [decision.target_weights[symbol] for symbol in self.panel.symbols],
            reference[6],
            rtol=1e-5,
            atol=1e-6,
        )

    def test_rebalance_schedule_is_stable_when_panel_is_trimmed(self):
        complete = generate_decision(
            self.panel, {'equity': 0.6, 'bond': 0.2}, self.parameters,
            as_of_index=6,
        )
        trimmed_panel = PricePanel(
            self.panel.dates[1:],
            self.panel.symbols,
            self.panel.groups,
            self.panel.prices[1:],
        )
        trimmed = generate_decision(
            trimmed_panel, {'equity': 0.6, 'bond': 0.2}, self.parameters,
            as_of_index=5, rebalance_offset=1,
        )

        self.assertTrue(trimmed.rebalance_due)
        self.assertEqual(trimmed.signal_date, complete.signal_date)
        self.assertEqual(trimmed.target_weights, complete.target_weights)

    def test_invalid_future_prices_do_not_block_historical_decisions(self):
        prices = self.panel.prices.copy()
        prices[6, 0] = 0
        panel = PricePanel(
            self.panel.dates, self.panel.symbols, self.panel.groups, prices,
        )

        decision = generate_decision(
            panel, {'equity': 0.6, 'bond': 0.2}, self.parameters,
            as_of_index=5,
        )
        self.assertFalse(decision.rebalance_due)
        with self.assertRaisesRegex(ValueError, 'Visible observed prices'):
            generate_decision(
                panel, {'equity': 0.6, 'bond': 0.2}, self.parameters,
                as_of_index=6,
            )

    @unittest.skipIf(torch is None, 'PyTorch is not installed')
    def test_tied_scores_use_panel_order_in_strategy_and_gpu_search(self):
        symbols = ('ETF0003', 'ETF0002', 'ETF0001', 'ETF0000')
        prices = np.repeat(self.panel.prices[:, :1], len(symbols), axis=1)
        panel = PricePanel(
            self.panel.dates, symbols, ('equity',) * len(symbols), prices,
        )
        budgets = {'equity': 0.6}
        decision = generate_decision(panel, budgets, self.parameters, as_of_index=6)
        selected_by_strategy = [
            signal.symbol for signal in decision.signals if signal.selected
        ]
        self.assertEqual(selected_by_strategy, ['ETF0003'])

        devices = ['cpu']
        if torch.cuda.is_available():
            devices.append('cuda:0')
        for device in devices:
            tensor_prices = torch.as_tensor(
                prices, dtype=torch.float32, device=device,
            )
            features = _precompute_features(torch, tensor_prices, [self.parameters])
            reference = _candidate_targets(
                torch, tensor_prices, panel.groups, budgets, self.parameters, features,
            )
            selected_by_search = [
                symbol for symbol, weight in zip(symbols, reference[6]) if weight > 0
            ]
            self.assertEqual(selected_by_search, selected_by_strategy, device)

    def test_backtest_lets_holdings_drift_between_rebalances(self):
        prices = np.asarray([[100], [100], [110], [121]], dtype=np.float64)
        targets = np.full_like(prices, 0.5)
        dates = self.panel.dates[:4]

        metrics, daily_net = _simulate(
            prices, dates, targets, self.parameters, 0, 0, len(dates),
        )

        self.assertAlmostEqual(metrics['total_net_return'], 0.105, places=10)
        self.assertAlmostEqual(float(np.prod(1 + daily_net[1:]) - 1), 0.105, places=10)

    def test_backtest_charges_trading_cost_when_delayed_target_executes(self):
        parameters = SearchParameters(1, 2, 3, 1, 1, 1, 0.15)
        prices = np.asarray([[100], [100], [110], [110]], dtype=np.float64)
        targets = np.asarray([[1], [0], [0], [0]], dtype=np.float64)

        _, daily_net = _simulate(
            prices, self.panel.dates[:4], targets, parameters, 10, 1, 4,
        )

        self.assertAlmostEqual(daily_net[1], 1.10 / 1.001 - 1, places=10)
        self.assertAlmostEqual(daily_net[2], -0.001, places=10)

    def assert_backtest(self, prices, targets, cost_bps, expected_returns, traded):
        parameters = SearchParameters(1, 2, 3, 1, 1, 1, 0.15)
        dates = self.panel.dates[:len(prices)]
        prices = np.asarray(prices, dtype=np.float64)
        targets = np.asarray(targets, dtype=np.float64)
        metrics, daily_net = _simulate(
            prices, dates, targets, parameters, cost_bps, 1, len(dates),
        )
        np.testing.assert_allclose(daily_net, expected_returns, rtol=0, atol=1e-12)
        self.assertAlmostEqual(
            metrics['one_way_turnover_per_year'], traded * 252 / len(daily_net),
        )
        if torch is not None:
            devices = ['cpu', 'cuda:0'] if torch.cuda.is_available() else ['cpu']
            for device in devices:
                with self.subTest(device=device):
                    actual = _batch_metrics(
                        torch, torch.as_tensor(prices, device=device),
                        torch.as_tensor(targets, device=device).unsqueeze(0),
                        dates, [parameters], cost_bps, ((1, len(dates)),),
                    )[0][0]
                    for metric in (
                        'total_net_return', 'max_drawdown', 'one_way_turnover_per_year',
                    ):
                        self.assertAlmostEqual(actual[metric], metrics[metric])

    def test_missing_execution_quote_does_not_buy_or_charge_fees(self):
        self.assert_backtest(
            [[100], [np.nan], [100], [100]],
            [[1], [0], [0], [0]], 10, [0, 0, 0], 0,
        )

    def test_missing_quote_freezes_holding_until_it_can_be_sold(self):
        self.assert_backtest(
            [[100, 100], [100, 100], [np.nan, 100], [80, 100], [80, 110]],
            [[1, 0], [0, 1], [0, 1], [0, 0], [0, 0]],
            0, [0, 0, -0.2, 0.1], 3,
        )

    def test_fees_reduce_cash_and_change_later_turnover(self):
        correction = 0.5 / 0.995 - 0.5
        self.assert_backtest(
            [[100], [100], [100], [100]],
            [[0.5], [0.5], [0], [0]],
            100, [0, -0.005, -0.01 * correction], 0.5 + correction,
        )

    @unittest.skipIf(torch is None, 'PyTorch is not installed')
    def test_batch_backtest_matches_drift_aware_simulation(self):
        prices = np.asarray([
            [100, 100],
            [100, 101],
            [110, 102],
            [121, 104],
            [115, 106],
            [120, 108],
            [125, 110],
        ], dtype=np.float32)
        targets = np.zeros_like(prices)
        targets[0] = (0.4, 0.2)
        targets[3] = (0.2, 0.4)
        dates = self.panel.dates[:len(prices)]

        for rebalance_offset in (0, 1):
            expected, _ = _simulate(
                prices, dates, targets, self.parameters, 6.5, 0, len(dates),
                rebalance_offset,
            )
            actual = _batch_metrics(
                torch,
                torch.as_tensor(prices),
                torch.as_tensor(targets).unsqueeze(0),
                dates,
                [self.parameters],
                6.5,
                ((0, len(dates)),),
                rebalance_offset,
            )[0][0]

            for metric in (
                'total_net_return',
                'annualized_net_return',
                'max_drawdown',
                'annualized_sharpe',
                'one_way_turnover_per_year',
                'invested_day_fraction',
            ):
                self.assertAlmostEqual(
                    actual[metric], expected[metric], places=5, msg=metric,
                )

    @unittest.skipUnless(
        torch is not None and torch.cuda.is_available(),
        'CUDA is not available',
    )
    def test_cuda_batch_backtest_matches_drift_aware_simulation(self):
        prices = np.asarray([
            [100, 100],
            [100, 101],
            [110, 102],
            [121, 104],
            [115, 106],
            [120, 108],
            [125, 110],
        ], dtype=np.float32)
        targets = np.zeros_like(prices)
        targets[0] = (0.4, 0.2)
        targets[3] = (0.2, 0.4)
        dates = self.panel.dates[:len(prices)]
        expected, _ = _simulate(
            prices, dates, targets, self.parameters, 6.5, 0, len(dates), 1,
        )
        actual = _batch_metrics(
            torch,
            torch.as_tensor(prices, device='cuda:0'),
            torch.as_tensor(targets, device='cuda:0').unsqueeze(0),
            dates,
            [self.parameters],
            6.5,
            ((0, len(dates)),),
            1,
        )[0][0]

        for metric in (
            'total_net_return',
            'annualized_net_return',
            'max_drawdown',
            'annualized_sharpe',
            'one_way_turnover_per_year',
            'invested_day_fraction',
        ):
            self.assertAlmostEqual(actual[metric], expected[metric], places=5, msg=metric)


if __name__ == '__main__':
    unittest.main()
