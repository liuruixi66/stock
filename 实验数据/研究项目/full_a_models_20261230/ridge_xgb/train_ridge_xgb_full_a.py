"""Train full-A Ridge and XGBoost on precomputed 50-factor scores, with strict time isolation."""
import argparse, bisect, gc, hashlib, json, math, os, time
from pathlib import Path
import numpy as np
import pandas as pd
from scipy.stats import rankdata
from sklearn.linear_model import Ridge
import xgboost as xgb

ROOT = Path(__file__).resolve().parents[1]
FULL_A = ROOT.parent / 'full_a_rebuild_20261230'
OUT = ROOT / 'ridge_xgb'
MODELS = OUT / 'models'
PROTOCOL_PATH = OUT / 'protocol.json'
MIN_FINITE = 40

def require(ok, msg):
    if not ok:
        raise ValueError(msg)

def sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()

def load_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))

def dump_json(path, obj):
    path = Path(path)
    tmp = path.with_name(path.name + '.writing')
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')
    os.replace(tmp, path)

def weekly_metric_positions(dates, start, end, L=20, stride=5):
    first = bisect.bisect_left(dates, start)
    out = []
    for t in range(max(first, L - 1), len(dates) - 21):
        if dates[t] > end:
            break
        if dates[t + 21] <= end:
            out.append(t)
    return out[::stride]

def trading_positions(dates, start, end, cadence=5):
    first = bisect.bisect_left(dates, start)
    require(first > 0, 'bad trading start')
    out = []
    p = first - 1
    while p + 1 < len(dates) and dates[p + 1] <= end:
        out.append(p)
        p += cadence
    return out

def evaluate_matrix(scores, positions, dates, elig, forward, top_n=20):
    rows = []
    for row, t in enumerate(positions):
        mask = np.asarray(elig[t], dtype=bool) & np.isfinite(scores[row]) & np.isfinite(forward[t])
        n = int(mask.sum())
        if n < 100:
            continue
        s = scores[row, mask].astype(np.float64)
        r = np.asarray(forward[t, mask], dtype=np.float64)
        ic = float(np.corrcoef(rankdata(s, method='average'), rankdata(r, method='average'))[0, 1])
        order = np.argsort(-s, kind='stable')[:top_n]
        top = float(r[order].mean())
        avg = float(r.mean())
        rows.append({'signal_date': dates[t], 'label_date': dates[t + 21], 'n': n, 'rank_ic': ic,
                     'top20_mean_20d': top, 'universe_mean_20d': avg, 'top20_excess_20d': top - avg})
    df = pd.DataFrame(rows)
    if df.empty:
        return df, {}
    ic = df['rank_ic'].to_numpy(dtype=float)
    mean = float(ic.mean())
    sd = float(ic.std(ddof=1)) if len(ic) > 1 else float('nan')
    summary = {
        'n_dates': int(len(df)), 'ic_mean': mean, 'ic_std': sd,
        'ic_positive_rate': float((ic > 0).mean()), 'ic_min': float(ic.min()), 'ic_max': float(ic.max()),
        'icir_per_signal': float(mean / sd) if sd and np.isfinite(sd) and sd > 0 else None,
        'top20_mean_20d': float(df['top20_mean_20d'].mean()),
        'universe_mean_20d': float(df['universe_mean_20d'].mean()),
        'top20_excess_20d': float(df['top20_excess_20d'].mean()),
        'top20_beats_universe_rate': float((df['top20_excess_20d'] > 0).mean()),
        'first_signal': str(df['signal_date'].iloc[0]), 'last_signal': str(df['signal_date'].iloc[-1]),
    }
    return df, summary

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--device', default='cuda:0')
    ap.add_argument('--what', choices=['all', 'ridge', 'xgb'], default='all')
    args = ap.parse_args()
    protocol = load_json(PROTOCOL_PATH)
    psha = sha(PROTOCOL_PATH)
    d = protocol['data']
    require(sha(d['scores_manifest']) == d['scores_manifest_sha256'], 'scores manifest SHA mismatch')
    require(sha(FULL_A/'data'/'dates.json') == d['dates_sha256'], 'dates SHA mismatch')
    require(sha(FULL_A/'data'/'symbols.json') == d['symbols_sha256'], 'symbols SHA mismatch')
    require(sha(FULL_A/'universe'/'eligible.npy') == d['eligible_sha256'], 'eligible SHA mismatch')
    require(sha(d['forward20_file']) == d['forward20_sha256'], 'forward20 SHA mismatch')
    manifest = load_json(d['scores_manifest'])
    names = [x['id'] for x in manifest['factors']]
    require(names == d['factor_names'], 'factor ordering mismatch')
    dates = [str(x) for x in load_json(FULL_A/'data'/'dates.json')]
    symbols = [str(x) for x in load_json(FULL_A/'data'/'symbols.json')]
    T, N = len(dates), len(symbols)
    require((T, N) == (5060, 5880), 'axis mismatch')
    elig = np.load(FULL_A/'universe'/'eligible.npy', mmap_mode='r')
    forward = np.load(d['forward20_file'], mmap_mode='r')
    require(elig.shape == (T, N) and forward.shape == (T, N), 'matrix shape mismatch')
    score_files = [FULL_A/'scores'/x['score_file'] for x in manifest['factors']]
    scores_mm = [np.load(p, mmap_mode='r') for p in score_files]
    for arr in scores_mm:
        require(arr.shape == (T, N), 'score shape mismatch')
    MODELS.mkdir(parents=True, exist_ok=True)

    def extract(t, idx):
        x = np.empty((len(idx), len(names)), dtype=np.float32)
        for j, arr in enumerate(scores_mm):
            x[:, j] = arr[t, idx]
        return x

    def valid_indices(t):
        idx = np.flatnonzero(np.asarray(elig[t], dtype=bool))
        if not len(idx):
            return idx
        x = extract(t, idx)
        return idx[np.isfinite(x).sum(axis=1) >= MIN_FINITE]

    def collect(start, end, maturity_end):
        xs, ys, ds = [], [], []
        used_dates = 0
        for t in range(T):
            if dates[t] < start:
                continue
            if dates[t] > end:
                break
            if t + 21 >= T or dates[t + 21] > maturity_end:
                continue
            f = forward[t]
            idx = np.flatnonzero(np.asarray(elig[t], dtype=bool) & np.isfinite(f))
            if not len(idx):
                continue
            x = extract(t, idx)
            keep = np.isfinite(x).sum(axis=1) >= MIN_FINITE
            idx = idx[keep]
            x = x[keep]
            if not len(idx):
                continue
            fv = np.asarray(f[idx], dtype=np.float64)
            n = len(idx)
            y = (rankdata(fv, method='average') / float(n) - 0.5).astype(np.float32)
            xs.append(x); ys.append(y); ds.append(np.full(n, t, dtype=np.int16))
            used_dates += 1
        require(len(xs) > 0, f'no rows for {start}..{end}')
        return np.concatenate(xs), np.concatenate(ys), np.concatenate(ds), used_dates

    def predict_positions(predict_fn, positions):
        out = np.full((len(positions), N), np.nan, dtype=np.float32)
        for row, t in enumerate(positions):
            idx = valid_indices(t)
            if not len(idx):
                continue
            x = extract(t, idx)
            pred = np.asarray(predict_fn(x), dtype=np.float32)
            require(len(pred) == len(idx) and np.isfinite(pred).all(), 'non-finite prediction')
            out[row, idx] = pred
        return out

    sp = protocol['split']
    tr = sp['train']; va = sp['validation']; ho = sp['holdout']
    print('collect train rows...', flush=True); t0 = time.time()
    x_train, y_train, train_t, train_days = collect(tr['signal_start'], tr['signal_end'], tr['labels_mature_by'])
    print('train', x_train.shape, 'days', train_days, 'seconds', round(time.time()-t0,1), 'nan_frac', float(np.isnan(x_train).mean()), flush=True)
    x_val, y_val, val_t, val_days = collect(va['signal_start'], va['signal_end'], va['labels_mature_by'])
    print('val', x_val.shape, 'days', val_days, 'nan_frac', float(np.isnan(x_val).mean()), flush=True)
    train_pos = weekly_metric_positions(dates, tr['signal_start'], tr['labels_mature_by'])
    val_pos = weekly_metric_positions(dates, va['signal_start'], va['labels_mature_by'])
    test_daily_pos = [t for t in range(T-21) if dates[t] >= ho['signal_start'] and dates[t] <= ho['labels_mature_by'] and dates[t+21] <= ho['labels_mature_by']]
    test_weekly_pos = weekly_metric_positions(dates, ho['signal_start'], ho['labels_mature_by'])
    trade_pos = trading_positions(dates, '20240101', '20261104', 5)
    print('positions train/weekly', len(train_pos), 'val', len(val_pos), 'test_daily', len(test_daily_pos), 'test_weekly', len(test_weekly_pos), 'trade', len(trade_pos), flush=True)
    require(len(test_daily_pos) >= 600 and len(test_weekly_pos) >= 100 and len(trade_pos) >= 130, 'unexpected position counts')
    common = {'protocol_sha256': psha, 'n_features': len(names), 'min_finite_factors': MIN_FINITE,
              'train_rows': int(len(y_train)), 'train_days': int(train_days), 'validation_rows': int(len(y_val)), 'validation_days': int(val_days),
              'train_signal_range': [dates[int(train_t[0])], dates[int(train_t[-1])]],
              'validation_weekly_dates': len(val_pos), 'test_daily_dates': len(test_daily_pos), 'test_weekly_dates': len(test_weekly_pos), 'trade_weekly_dates': len(trade_pos),
              'trade_signal_range': [dates[trade_pos[0]], dates[trade_pos[-1]]]}
    summary_all = {'experiment_id': protocol['experiment_id'], 'protocol_sha256': psha, 'common': common, 'models': {}}
    summary_path = OUT/'summary.json'
    if summary_path.exists():
        summary_all = load_json(summary_path)
        summary_all['common'] = common
        summary_all['protocol_sha256'] = psha

    if args.what in ('all', 'ridge'):
        print('RIDGE: fit alphas...', flush=True)
        xr = np.nan_to_num(x_train, copy=True, nan=0.0)
        alpha_rows = []
        best = None
        for alpha in protocol['ridge']['alphas']:
            st = time.time()
            model = Ridge(alpha=float(alpha), solver=protocol['ridge']['solver'], tol=float(protocol['ridge']['tol']), fit_intercept=True)
            model.fit(xr, y_train)
            _, vs = evaluate_matrix(predict_positions(lambda z: model.predict(np.nan_to_num(z, nan=0.0)), val_pos), val_pos, dates, elig, forward, 20)
            row = {'alpha': float(alpha), 'validation_weekly_ic_mean': float(vs['ic_mean']), 'seconds': float(time.time()-st)}
            alpha_rows.append(row)
            print('alpha', alpha, row, flush=True)
            if best is None or row['validation_weekly_ic_mean'] > best[0]:
                best = (row['validation_weekly_ic_mean'], float(alpha), model)
        del xr; gc.collect()
        alpha = best[1]; model = best[2]
        mdir = MODELS/'ridge'; mdir.mkdir(exist_ok=True)
        (mdir/'model.json').write_text(json.dumps({'feature_names': names, 'coefficients': [float(x) for x in model.coef_], 'intercept': float(model.intercept_), 'alpha': alpha, 'solver': protocol['ridge']['solver']}, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        fn = lambda z: model.predict(np.nan_to_num(z, nan=0.0))
        pred_train = predict_positions(fn, train_pos)
        tr_df, tr_s = evaluate_matrix(pred_train, train_pos, dates, elig, forward, 20)
        pred_val = predict_positions(fn, val_pos)
        va_df, va_s = evaluate_matrix(pred_val, val_pos, dates, elig, forward, 20)
        pred_test = predict_positions(fn, test_daily_pos)
        te_df, te_s = evaluate_matrix(pred_test, test_daily_pos, dates, elig, forward, 20)
        pred_week = predict_positions(fn, test_weekly_pos)
        we_df, we_s = evaluate_matrix(pred_week, test_weekly_pos, dates, elig, forward, 20)
        pred_trade = predict_positions(fn, trade_pos)
        for name, frame in [('train_weekly', tr_df), ('validation_weekly', va_df), ('test_daily', te_df), ('test_weekly', we_df)]:
            frame.to_csv(mdir/(name + '.csv'), index=False)
        np.savez_compressed(mdir/'predictions_test_daily.npz', positions=np.asarray(test_daily_pos, dtype=np.int32), dates=np.asarray([dates[t] for t in test_daily_pos]), scores=pred_test)
        np.savez_compressed(mdir/'predictions_weekly_trade.npz', positions=np.asarray(trade_pos, dtype=np.int32), dates=np.asarray([dates[t] for t in trade_pos]), scores=pred_trade)
        metrics = dict(common, name='ridge', model='Ridge', alpha_selected=alpha, alpha_selection=alpha_rows,
                       training_weekly=tr_s, validation_weekly=va_s, test_daily=te_s, test_weekly=we_s,
                       model_file=str((mdir/'model.json').resolve()), model_file_sha256=sha(mdir/'model.json'),
                       test_daily_predictions_sha256=sha(mdir/'predictions_test_daily.npz'),
                       weekly_trade_predictions_sha256=sha(mdir/'predictions_weekly_trade.npz'),
                       predictions_finite_fraction=float(np.isfinite(pred_test).sum()/max(1, int(np.isfinite(pred_test).size))))
        dump_json(mdir/'metrics.json', metrics)
        summary_all['models']['ridge'] = metrics
        dump_json(summary_path, summary_all)
        print('RIDGE DONE alpha', alpha, 'val_ic', va_s['ic_mean'], 'test_weekly_ic', we_s['ic_mean'], 'test_daily_ic', te_s['ic_mean'], flush=True)
        del pred_train, pred_val, pred_test, pred_week, pred_trade, model; gc.collect()

    if args.what in ('all', 'xgb'):
        for variant in protocol['xgboost']['variants']:
            name = variant['name']; depth = int(variant['max_depth'])
            print('XGB start', name, 'depth', depth, flush=True)
            st = time.time()
            mdir = MODELS/name; mdir.mkdir(exist_ok=True)
            params = {
                'objective': protocol['xgboost']['objective'], 'eval_metric': protocol['xgboost']['eval_metric'],
                'tree_method': protocol['xgboost']['tree_method'], 'device': args.device, 'max_depth': depth,
                'eta': protocol['xgboost']['eta'], 'subsample': protocol['xgboost']['subsample'],
                'colsample_bytree': protocol['xgboost']['colsample_bytree'], 'min_child_weight': protocol['xgboost']['min_child_weight'],
                'reg_lambda': protocol['xgboost']['reg_lambda'], 'max_bin': protocol['xgboost']['max_bin'],
                'seed': protocol['xgboost']['seed'], 'nthread': 8,
            }
            model_path = mdir/'model.json'
            hist_path = mdir/'training_history.json'
            if model_path.exists() and hist_path.exists():
                print('reuse existing trained artifact', name, flush=True)
                history = load_json(hist_path)
                bst = xgb.Booster()
                bst.load_model(str(model_path))
                best_iter = int(history['best_iteration'])
                fit_seconds = float(history['fit_seconds'])
            else:
                dtrain = xgb.DMatrix(x_train, label=y_train, missing=np.nan, nthread=8)
                dval = xgb.DMatrix(x_val, label=y_val, missing=np.nan, nthread=8)
                evals_result = {}
                bst = xgb.train(params, dtrain, num_boost_round=int(protocol['xgboost']['num_boost_round']), evals=[(dval, 'validation')], early_stopping_rounds=int(protocol['xgboost']['early_stopping_rounds']), evals_result=evals_result, verbose_eval=25)
                fit_seconds = float(time.time()-st)
                del dtrain, dval; gc.collect()
                best_iter = int(bst.best_iteration)
                bst.save_model(str(model_path))
                val_rmse = evals_result['validation']['rmse']
                history = {'validation_rmse': val_rmse, 'best_iteration': best_iter, 'best_validation_rmse': float(val_rmse[best_iter]), 'num_boosted_rounds': int(bst.num_boosted_rounds()), 'fit_seconds': fit_seconds, 'params': params}
                dump_json(hist_path, history)
            fn = lambda z: bst.predict(xgb.DMatrix(z, missing=np.nan, nthread=8), iteration_range=(0, best_iter + 1))
            pred_train = predict_positions(fn, train_pos)
            tr_df, tr_s = evaluate_matrix(pred_train, train_pos, dates, elig, forward, 20)
            pred_val = predict_positions(fn, val_pos)
            va_df, va_s = evaluate_matrix(pred_val, val_pos, dates, elig, forward, 20)
            pred_test = predict_positions(fn, test_daily_pos)
            te_df, te_s = evaluate_matrix(pred_test, test_daily_pos, dates, elig, forward, 20)
            pred_week = predict_positions(fn, test_weekly_pos)
            we_df, we_s = evaluate_matrix(pred_week, test_weekly_pos, dates, elig, forward, 20)
            pred_trade = predict_positions(fn, trade_pos)
            for fname, frame in [('train_weekly', tr_df), ('validation_weekly', va_df), ('test_daily', te_df), ('test_weekly', we_df)]:
                frame.to_csv(mdir/(fname + '.csv'), index=False)
            np.savez_compressed(mdir/'predictions_test_daily.npz', positions=np.asarray(test_daily_pos, dtype=np.int32), dates=np.asarray([dates[t] for t in test_daily_pos]), scores=pred_test)
            np.savez_compressed(mdir/'predictions_weekly_trade.npz', positions=np.asarray(trade_pos, dtype=np.int32), dates=np.asarray([dates[t] for t in trade_pos]), scores=pred_trade)
            metrics = dict(common, name=name, model='XGBoost', max_depth=depth, best_iteration=best_iter,
                           best_validation_rmse=history['best_validation_rmse'], num_boosted_rounds=history['num_boosted_rounds'], fit_seconds=fit_seconds,
                           training_weekly=tr_s, validation_weekly=va_s, test_daily=te_s, test_weekly=we_s,
                           hyperparameters=params,
                           model_file=str(model_path.resolve()), model_file_sha256=sha(model_path),
                           test_daily_predictions_sha256=sha(mdir/'predictions_test_daily.npz'),
                           weekly_trade_predictions_sha256=sha(mdir/'predictions_weekly_trade.npz'))
            dump_json(mdir/'metrics.json', metrics)
            summary_all['models'][name] = metrics
            dump_json(summary_path, summary_all)
            print('XGB DONE', name, 'best_iter', best_iter, 'val_rmse', history['best_validation_rmse'], 'val_ic', va_s['ic_mean'], 'test_weekly_ic', we_s['ic_mean'], 'test_daily_ic', te_s['ic_mean'], 'sec', fit_seconds, flush=True)
            del bst, pred_train, pred_val, pred_test, pred_week, pred_trade; gc.collect()

    print('ALL_REQUESTED_DONE', args.what, 'summary', str(summary_path), flush=True)

if __name__ == '__main__':
    main()
