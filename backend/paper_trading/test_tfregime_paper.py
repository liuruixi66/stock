import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import call, patch

from paper_trading.dashboard.server import ROOT, load_experiments, read_ledger
from paper_trading import run_tfregime25a_paper as tf
from paper_trading.local_paper import CHINA, Ledger, writer_lock
from paper_trading.run_k9_factor_paper import create_model
from paper_trading.run_local_paper import read_report
from paper_trading.start_paper_at_logon import RUNNERS, pending
from tfregime25a import strategy


DAY = '20261225'
CODE = '600000.SH'
EXIT = '000002.SZ'
DATES = [(datetime(2026, 11, 4) + timedelta(days=i)).strftime('%Y%m%d')
         for i in range(52) if (datetime(2026, 11, 4) + timedelta(days=i)).weekday() < 5]


def stamp(time='09:36:00'):
    return int(datetime.fromisoformat('2026-12-25T' + time).replace(tzinfo=CHINA).timestamp() * 1000)


def tick(at, **overrides):
    return dict({'time': at, 'open': 10., 'lastPrice': 10., 'lastClose': 10.,
                 'stockStatus': 3, 'volume': 10000, 'bidPrice': [9.99], 'askPrice': [10.01],
                 'bidVol': [500], 'askVol': [500]}, **overrides)


class Feed:
    def __init__(self):
        self.name = '普通股'
        self.xtdata = self
        self.ticks = {}
        self.subscriptions = set()
        self.action = False
        self.client = object()

    def get_client(self):
        return self.client

    def subscribe(self, symbols):
        self.subscriptions.update(symbols)

    def get_instrument_detail(self, symbol):
        return dict(InstrumentName=self.name, InstrumentID=symbol[:6], TradingDay=DAY,
                    UpStopPrice=11., DownStopPrice=9., PriceTick=.01, PreClose=10.)

    def get_full_tick(self, symbols):
        return {s: self.ticks[s] for s in symbols if s in self.ticks}

    def check_actions(self, symbols, start, end):
        if self.action and symbols:
            raise RuntimeError('corporate action')


class TFRegimeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'tfregime25a_paper.sqlite3'
        self.ledger = Ledger(self.path, create_model(10_000), strategy.MODE + '|test-tf')
        self.addCleanup(self.ledger.close)
        self.feed = Feed()

    def test_separate_ledger_supervised_and_visible(self):
        self.assertEqual(RUNNERS.get('tfregime25a_paper'), (tf.__name__, '--run'))
        experiments = load_experiments(ROOT / 'experiments.toml')
        self.assertEqual(experiments['tfregime25a'].ledger, tf.DB)
        self.assertEqual(len({e.ledger for e in experiments.values()}), len(experiments))
        runners = {'tfregime25a_paper': RUNNERS['tfregime25a_paper']}
        self.assertEqual(len(pending(self.path.parent, runners)), 1)
        with writer_lock(self.path):
            self.assertFalse(pending(self.path.parent, runners))
        self.assertNotEqual(tf.DB, tf.LOG)

    def test_exact_twenty_session_cycle_cannot_skip_missed_rebalance(self):
        self.assertTrue(tf.due(DATES, None))
        self.assertTrue(tf.due(DATES, DATES[-21]))
        self.assertFalse(tf.due(DATES, DATES[-20]))
        self.assertFalse(tf.due(DATES, DAY))
        for last in ['20261001', DATES[-22]]:
            with self.assertRaises(ValueError):
                tf.due(DATES, last)

    def test_weekly_cash_once_per_china_week_including_restart_and_missed_weeks(self):
        friday = stamp('11:00:00')
        day = 86_400_000
        with patch('random.randint', side_effect=[1000, 5000, 2345, 1399]) as draw:
            tf.fund_weekly(self.ledger, DATES, friday)
            self.assertEqual(self.ledger.available_cash(), 1_100_000)
            self.ledger.close()
            ledger = Ledger(self.path, create_model(10_000), strategy.MODE + '|test-tf')
            self.addCleanup(ledger.close)
            tf.fund_weekly(ledger, DATES, friday + 1000)
            tf.fund_weekly(ledger, DATES, friday + 3 * day)
            self.assertEqual(draw.call_count, 1)  # calendar does not yet confirm Monday
            monday = stamp('00:01:00') + 3 * day
            tf.fund_weekly(ledger, DATES + ['20261228'], monday)
            self.assertEqual(ledger.available_cash(), 1_600_000)
            tf.fund_weekly(ledger, DATES + ['20261228', '20270112'], friday + 18 * day)
            tf.fund_weekly(ledger, DATES, friday)
            self.assertEqual(draw.call_args_list, [call(1000, 5000)] * 4)
        deposits = ledger.state['tf_deposits']
        self.assertEqual([d['week'] for d in deposits], ['20261221', '20261228', '20270104', '20270111'])
        self.assertEqual(ledger.available_cash(), 1_974_400)
        self.assertEqual(ledger.db.execute(
            "SELECT count(*) FROM events WHERE kind='TF_WEEKLY_DEPOSIT'").fetchone()[0], 4)
        self.assertIsNone(ledger.state['last_signal_day'])
        self.assertFalse(ledger.state['orders'])

    def test_weekly_cash_is_included_before_premarket_inference(self):
        with (patch.object(tf, 'calendar', return_value=DATES),
              patch.object(tf, 'clock_ms', return_value=stamp('08:05:00')),
              patch.object(tf.time, 'sleep', side_effect=StopIteration),
              patch('random.randint', return_value=3254),
              patch.object(tf, 'ThreadPoolExecutor') as pool):
            with self.assertRaises(StopIteration):
                tf.run(self.ledger, self.feed, 'test')
            submit = pool.return_value.__enter__.return_value.submit
            self.assertEqual(submit.call_args.args[2]['cash'], 13254)

    def test_weekly_cash_waits_for_frozen_preview_and_outstanding_orders(self):
        plan = self.preview()
        tf.fund_weekly(self.ledger, DATES, stamp('09:31:00'))
        self.assertEqual(tf.wallet(self.ledger, DAY), plan['plan']['account'])
        self.step(stamp())
        self.assertTrue(self.ledger.open_orders())
        tf.fund_weekly(self.ledger, DATES, stamp('09:45:00'))
        self.assertEqual(self.ledger.state['cash'], 1_000_000)
        self.step(stamp('09:45:00'))
        tf.fund_weekly(self.ledger, DATES, stamp('09:45:01'))
        self.assertGreaterEqual(self.ledger.available_cash(), 1_100_000)
        self.assertEqual(self.ledger.state['tf_preview'], plan)
        self.assertEqual(self.ledger.state['last_signal_day'], DAY)

    def test_failed_deposit_event_rolls_back_cash_and_week(self):
        self.ledger.db.execute("""CREATE TRIGGER reject_deposit BEFORE INSERT ON events
            WHEN NEW.kind='TF_WEEKLY_DEPOSIT' BEGIN SELECT RAISE(ABORT, 'reject'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            tf.fund_weekly(self.ledger, DATES, stamp())
        self.assertFalse(self.ledger.state.get('tf_deposits'))
        self.assertEqual(self.ledger.available_cash(), 1_000_000)
        self.assertEqual(read_ledger(self.path)['account']['available_cash'], 1_000_000)

    def test_unit_nav_excludes_deposits_with_prior_loss_and_new_day_before_first_tick(self):
        ledger = self.ledger
        now = stamp('11:24:00')
        ledger.heartbeat(now, DAY)
        ledger.state['cash'] = 900_000
        ledger.record_nav(now)
        with patch('random.randint', return_value=3000):
            tf.fund_weekly(ledger, DATES, now + 60_000)
            snap = read_ledger(self.path)
            self.assertEqual(snap['account']['equity'], 1_200_000)
            self.assertAlmostEqual(snap['history'][-1]['unit_nav'], .9)
            self.assertEqual(snap['nav_at'], now)
            self.assertAlmostEqual(read_report(self.path)['observed_return'], -.1)
            ledger.record_nav(now + 61_000)
            monday = now + 3 * 86_400_000
            tf.fund_weekly(ledger, DATES + ['20261228'], monday)
        snap = read_ledger(self.path)
        self.assertEqual(snap['funding']['principal_cents'], 1_600_000)
        self.assertAlmostEqual(snap['funding']['unit_nav'], .9)
        self.assertEqual(snap['history'][-1]['equity'], 1_200_000)
        ledger.state['cash'] = 1_350_000
        ledger.record_nav(monday + 60_000)
        snap = read_ledger(self.path, summary_only=True)
        self.assertEqual(snap['initial_cash'], 1_000_000)
        self.assertAlmostEqual(snap['history'][0]['unit_nav'], .9)
        self.assertAlmostEqual(snap['history'][1]['unit_nav'], .81)
        report = read_report(self.path)
        self.assertAlmostEqual(report['observed_return'], -.19)
        self.assertAlmostEqual(report['sampled_daily_drawdown'], .19)

    def test_data_worker_only_sees_completed_dates_and_cannot_build_post_open(self):
        self.assertEqual(tf.completed(DATES, DAY), DATES[:-1])
        self.assertEqual(tf.completed(DATES, '20261226'), DATES)
        with self.assertRaises(ValueError):
            tf.completed(DATES, '20261224')
        for clock in ['09:30:00', '13:00:00']:
            self.assertFalse(tf.prepare_now(self.ledger, DATES, stamp(clock)))
        self.assertTrue(tf.prepare_now(self.ledger, DATES, stamp('09:08:00')))
        self.preview()
        self.assertFalse(tf.prepare_now(self.ledger, DATES, stamp('09:25:00')))

    def test_premarket_error_stops_reporting_retries_after_the_deadline(self):
        times = iter([stamp('09:29:59'), stamp('09:30:00'), stamp('13:31:00')])
        current = stamp('09:29:00')
        def advance(delay):
            nonlocal current
            current = next(times)
        with (patch.object(tf, 'calendar', return_value=DATES),
              patch.object(tf, 'clock_ms', side_effect=lambda: current),
              patch.object(tf.time, 'sleep', side_effect=advance),
              patch.object(tf, 'ThreadPoolExecutor') as pool):
            future = pool.return_value.__enter__.return_value.submit.return_value
            future.done.return_value = True
            future.result.side_effect = ValueError('missing bars')
            with self.assertLogs(level='ERROR'), self.assertRaises(StopIteration):
                tf.run(self.ledger, self.feed, 'test')
        message = self.ledger.state['tick_status']['message']
        self.assertNotIn('每分钟重试', message)
        self.assertIn('盘前准备失败：missing bars', message)

    def test_inference_failure_message_keeps_the_final_validation_reason_only(self):
        self.assertEqual(
            tf.inference_failure('traceback includes unrelated detail\nValueError: 20261225 日线缺失\n'),
            '日线或模型核验失败：ValueError: 20261225 日线缺失')
        self.assertEqual(tf.inference_failure(''), '日线或模型核验失败')

    def preview(self, with_exit=False, picks=(CODE,)):
        ledger = self.ledger
        if with_exit:
            ledger.state['positions'][EXIT] = dict(quantity=100, available=100, cost=100000)
            ledger.state['cash'] -= 100000
            ledger.state['last_signal_day'] = DATES[-21]
        ledger.heartbeat(stamp('09:00:00'), DAY)
        wallet = tf.wallet(ledger, DAY)
        plan = dict(mode=strategy.MODE, manifest='test', signal='20261224', trade_date=DAY,
                    account=wallet, picks=list(picks), review_exits=[EXIT] if with_exit else [],
                    market={s: dict(close=10., turnover20=50000000.) for s in list(picks) + ([EXIT] if with_exit else [])},
                    budget=strategy.budget(wallet['cash'], sum(p['shares'] * 10 for p in wallet['positions'])))
        obj = {'plan': plan, 'digest': strategy.fingerprint(plan)}
        tf.accept_preview(ledger, obj, DATES, stamp('09:29:59'), 'test')
        return obj

    def step(self, at, **changes):
        self.feed.ticks = {s: tick(at, **changes) for s in (CODE, EXIT, tf.PROBE)}
        tf.step(self.ledger, self.feed, DATES, 'test', lambda: at)

    def test_late_launch_probes_only_no_nav_plan_or_orders(self):
        self.step(stamp('13:40:00'))
        snap = read_ledger(self.path)
        self.assertTrue(snap['tick_status']['probe'])
        self.assertTrue(snap['tick_status']['live'])
        self.assertIn(tf.PROBE, self.feed.subscriptions)
        self.assertEqual(snap['tick_status']['latest_tick'], stamp('13:40:00'))
        self.assertIsNone(snap['quote_at'])
        self.assertFalse(snap['orders'] or snap['history'] or snap['plan_day'])
        self.step(stamp('13:40:15'), time=stamp('13:40:00'))
        self.assertFalse(read_ledger(self.path)['tick_status']['live'])

    def test_preview_rejects_late_wrong_signal_and_account_drift(self):
        obj = self.preview()
        with self.assertRaises(ValueError):
            tf.accept_preview(self.ledger, obj, DATES, stamp('09:30:00'), 'test')
        for key, value in [('signal','20261223'), ('account',dict(obj['plan']['account'], cash=5000))]:
            plan = dict(obj['plan'], **{key: value})
            with self.assertRaises(ValueError):
                tf.accept_preview(self.ledger, dict(plan=plan, digest=strategy.fingerprint(plan)),
                                  DATES, stamp('09:25:00'), 'test')

    def test_fresh_tick_review_needs_following_liquidity_to_fill_and_t_plus_one(self):
        self.preview()
        self.step(stamp('09:32:00'))
        self.assertFalse(self.ledger.state['orders'])
        self.step(stamp())
        self.assertEqual(len(self.ledger.open_orders()), 1)
        self.assertFalse(self.ledger.state['positions'])
        self.step(stamp()+3000, volume=10100)
        self.step(stamp()+6000, volume=12000)
        self.assertEqual(self.ledger.state['positions'][CODE]['quantity'], 200)
        self.assertEqual(self.ledger.available_shares(CODE), 0)
        self.assertEqual(len(self.ledger.state['orders']), 1)
        self.assertLess(self.ledger.state['cash'], 800000)
        self.assertEqual(self.ledger.state['last_signal_day'], DAY)

    def test_restart_cancels_pending_and_never_resubmits_or_fills_retroactively(self):
        self.preview()
        self.step(stamp())
        self.ledger.recover(stamp()+2000)
        self.step(stamp()+3000, volume=13000)
        self.assertEqual([o['status'] for o in self.ledger.state['orders']], ['CANCELLED'])
        self.assertFalse(self.ledger.state['positions'])
        self.assertIn('撤', read_ledger(self.path)['tick_status']['message'])

    def test_repeated_and_older_ticks_cannot_bypass_a_spread_rejection(self):
        self.preview()
        at = stamp()
        self.step(at, bidPrice=[9.90], askPrice=[10.10])
        self.assertIsNone(self.ledger.state['plan'])
        self.step(at+1000, time=at, bidPrice=[9.90], askPrice=[10.10])
        self.assertIsNone(self.ledger.state['plan'])
        self.ledger.recover(at+1500)
        self.step(at+2000, time=at-1000)
        self.step(at+2500, time=at)
        self.assertIsNone(self.ledger.state['plan'])
        self.step(at+3000)
        self.assertEqual(len(self.ledger.open_orders()), 1)

    def test_candidate_quotes_do_not_create_history_before_first_plan(self):
        self.preview()
        self.step(stamp(), bidPrice=[9.90], askPrice=[10.10])
        for summary in (False, True):
            snap = read_ledger(self.path, summary_only=summary)
            self.assertFalse(snap['history'])
            self.assertEqual(snap['tick_status']['latest_tick'], stamp())
            self.assertIn('风控', snap['tick_status']['message'])

    def test_failed_second_submission_rolls_back_entire_plan_then_rechecks(self):
        self.preview(picks=(CODE, EXIT))
        db = self.ledger.db
        db.execute("""CREATE TEMP TRIGGER fail_second BEFORE INSERT ON events
                      WHEN NEW.kind='ORDER' AND json_extract(NEW.body,'$.id')=2
                      BEGIN SELECT RAISE(ABORT,'second order failed'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'second order'):
            self.step(stamp())
        self.assertIsNone(self.ledger.state['last_signal_day'])
        self.assertFalse(self.ledger.state['orders'])
        self.assertIsNone(read_ledger(self.path)['plan_day'])
        self.assertEqual(db.execute(
            "SELECT count(*) FROM events WHERE kind IN ('ORDER','PLAN','TF_REVIEW')").fetchone()[0], 0)
        db.execute("DROP TRIGGER fail_second")
        self.ledger.recover(stamp()+1000)
        self.step(stamp()+3000)
        self.assertEqual([o['id'] for o in self.ledger.open_orders()], [1, 2])
        self.assertIn('等待 Tick 撮合', read_ledger(self.path)['tick_status']['message'])

    def test_after_sales_entry_failure_keeps_filled_sale_and_allows_fresh_review(self):
        self.preview(with_exit=True)
        self.step(stamp())
        self.step(stamp()+3000, volume=10100)
        db = self.ledger.db
        db.execute("""CREATE TEMP TRIGGER fail_buy BEFORE INSERT ON events
                      WHEN NEW.kind='ORDER' AND json_extract(NEW.body,'$.side')='BUY'
                      BEGIN SELECT RAISE(ABORT,'buy failed'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'buy failed'):
            self.step(stamp()+6000, volume=12000)
        db.execute("DROP TRIGGER fail_buy")
        self.ledger.recover(stamp()+7000)
        self.step(stamp()+9000, volume=13000)
        orders = self.ledger.state['orders']
        self.assertEqual([(o['side'], o['status']) for o in orders], [('SELL', 'FILLED'), ('BUY', 'OPEN')])

    def test_stale_tick_reference_mismatch_and_corporate_action_block_orders(self):
        self.preview()
        self.step(stamp(), time=stamp()-11000)
        self.assertIsNone(self.ledger.state['last_signal_day'])
        with self.assertRaises(ValueError):
            self.step(stamp(), lastClose=9.5)
        self.feed.action = True
        with self.assertRaises(RuntimeError):
            self.step(stamp())
        self.assertFalse(self.ledger.state['orders'])

    def test_xtdata_client_change_during_quote_read_aborts_before_review(self):
        self.preview()
        self.feed.ticks[CODE] = tick(stamp())
        read = self.feed.get_full_tick
        def reconnect(symbols):
            self.feed.client = object()
            return read(symbols)
        self.feed.get_full_tick = reconnect
        with self.assertRaisesRegex(tf.MarketNotReady, 'QMT'):
            tf.step(self.ledger, self.feed, DATES, 'test', lambda: stamp())
        self.assertFalse(self.ledger.state['orders'])
        self.assertIsNone(self.ledger.state['last_signal_day'])

    def test_cash_limited_entry_reserves_limit_price_and_fee(self):
        # The frozen model's one-lot estimate is 1006 CNY, but the limit
        # reserves 1008 CNY. The runner must not spend more cash than exists.
        self.ledger.state['cash'] = 100700
        self.ledger.state['positions'][EXIT] = dict(quantity=900, available=900, cost=899300)
        self.ledger.state['last_signal_day'] = DATES[-21]
        self.preview(picks=(CODE, EXIT))
        self.step(stamp())
        self.assertEqual(self.ledger.state['last_signal_day'], DAY)
        self.assertFalse(self.ledger.open_orders())
        self.assertEqual(self.ledger.available_cash(), 100700)

    def test_st_cannot_open_positions(self):
        self.preview()
        self.feed.name = '*ST样本'
        self.step(stamp())
        self.assertFalse(self.ledger.state['orders'])

    def test_limit_up_after_submission_cancels_before_matching(self):
        self.preview()
        self.step(stamp())
        self.step(stamp()+3000)
        self.step(stamp()+6000, lastPrice=11., volume=15000)
        self.assertFalse(self.ledger.open_orders())
        self.assertFalse(self.ledger.state['positions'])

    def test_tick_that_crosses_window_is_discarded(self):
        self.preview()
        self.step(stamp('09:44:56'))
        at = stamp('09:44:59')
        self.feed.ticks[CODE] = tick(at)
        times = iter([at, at + 1000])
        tf.step(self.ledger, self.feed, DATES, 'test', lambda: next(times))
        self.assertFalse(self.ledger.open_orders())

    def test_probe_does_not_become_a_candidate_on_lunch_break(self):
        self.step(stamp('11:24:59'))
        self.step(stamp('11:25:01'))
        status = read_ledger(self.path)['tick_status']
        self.assertTrue(status['outside'])
        self.assertTrue(status['probe'])
        self.assertEqual(status['latest_tick'], stamp('11:24:59'))
        self.assertFalse(status['live'])

    def test_no_pending_sell_releases_cash_or_slots_after_restart(self):
        self.preview(with_exit=True)
        self.step(stamp())
        self.ledger.recover(stamp()+2000)
        self.step(stamp()+3000, volume=15000)
        self.assertEqual(self.ledger.state['cash'], 900000)
        self.assertFalse(self.ledger.open_orders())
        self.assertEqual(self.ledger.available_shares(EXIT), 100)

    def test_no_matching_or_reopening_at_0945(self):
        self.preview()
        self.step(stamp('09:44:54'))
        self.step(stamp('09:44:57'))
        self.step(stamp('09:45:00'), volume=15000)
        self.assertEqual(self.ledger.state['orders'][0]['status'], 'CANCELLED')
        self.assertFalse(self.ledger.state['positions'])

    def test_sells_must_fill_before_recomputing_entries(self):
        self.preview(with_exit=True)
        self.step(stamp())
        self.assertEqual([(o['symbol'], o['side']) for o in self.ledger.open_orders()], [(EXIT, 'SELL')])
        self.step(stamp()+3000, volume=10100)
        self.step(stamp()+6000, volume=12000)
        self.assertNotIn(EXIT, self.ledger.state['positions'])
        self.assertEqual([(o['symbol'], o['side']) for o in self.ledger.open_orders()], [(CODE, 'BUY')])
