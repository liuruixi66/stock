import test from 'node:test';
import assert from 'node:assert/strict';
import { compareHistory, cumulativeReturn, dailyReturn } from './shared.js';

test('deposits do not hide losses or inflate returns and drawdowns', () => {
  const history = [
    { day: '20261225', equity: 900000, unit_nav: .9 },
    { day: '20261228', equity: 1200000, unit_nav: .9 },
    { day: '20261229', equity: 1080000, unit_nav: .81 },
  ];
  const row = { id: 'tf', initial_cash: 1000000, equity: 1080000, funding: { unit_nav: .81 }, history };
  const curve = compareHistory([row], true).series.get(row.id);
  assert.equal(curve.values[1], 0);
  assert.equal(curve.drawdown.toFixed(2), '-0.10');
  assert.equal(curve.change.toFixed(2), '-0.10');
  assert.equal(dailyReturn(history.slice(0, 2)), 0);
  assert.equal(dailyReturn(history).toFixed(2), '-0.10');
  assert.equal(cumulativeReturn(row).toFixed(2), '-0.19');
  assert.equal(cumulativeReturn({ ...row, funding: undefined }).toFixed(2), '0.08');
  assert.equal(cumulativeReturn({ ...row, history: [] }), null);
  assert.equal(dailyReturn([{ equity: 80 }, { equity: 84 }]).toFixed(2), '0.05');
});
