import unittest

import numpy as np

from tools.stress_fixed_baseline import simulate


class FixedBaselineStressTests(unittest.TestCase):
    def test_flat_prices_only_lose_initial_costs(self):
        result = simulate(np.zeros((100, 3)), [100, 100, 100],
                          paths=10, days=60)
        np.testing.assert_allclose(result['balance'], 999610)
        np.testing.assert_array_equal(result['trades'], 3)
        np.testing.assert_allclose(result['cost'], 390)

    def test_reproducible_sampling(self):
        returns = np.random.default_rng(1).normal(0, 0.005, (100, 3))
        first = simulate(returns, [5, 140, 8], paths=15, days=60)
        second = simulate(returns, [5, 140, 8], paths=15, days=60)
        for key in first:
            np.testing.assert_array_equal(first[key], second[key])

    def test_joint_shock_produces_losses_and_drawdown(self):
        result = simulate(np.full((100, 3), -0.01), [5, 140, 8],
                          paths=10, days=60)
        self.assertTrue(np.all(result['balance'] < 1000000))
        self.assertTrue(np.all(result['drawdown'] > 0.20))

    def test_bad_returns_fail(self):
        with self.assertRaises(ValueError):
            simulate(np.full((100, 3), -1), [1, 1, 1], days=10)
