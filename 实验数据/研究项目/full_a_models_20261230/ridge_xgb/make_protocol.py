"""Pre-register the full-A tabular Ridge/XGBoost rebuild before any fitting."""
import hashlib, json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FULL_A = ROOT.parent / 'full_a_rebuild_20261230'

def sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()

manifest = json.loads((FULL_A/'scores'/'scores_manifest.json').read_text(encoding='utf-8'))
factor_names = [x['id'] for x in manifest['factors']]
assert len(factor_names) == 50 and len(set(factor_names)) == 50
out = ROOT/'ridge_xgb'
out.mkdir(parents=True, exist_ok=True)
protocol = {
    'experiment_id': 'full_a_tabular_ridge_xgb_20261230',
    'version': 1,
    'purpose': 'Rebuild tabular Ridge and XGBoost stock-selection models on the full-A rebuilt 50-factor score panel; preserve old results.',
    'data': {
        'full_a_rebuild': str(FULL_A),
        'scores_manifest': str(FULL_A/'scores'/'scores_manifest.json'),
        'scores_manifest_sha256': sha(FULL_A/'scores'/'scores_manifest.json'),
        'dates_sha256': sha(FULL_A/'data'/'dates.json'),
        'symbols_sha256': sha(FULL_A/'data'/'symbols.json'),
        'eligible_sha256': sha(FULL_A/'universe'/'eligible.npy'),
        'forward20_file': str(FULL_A/'r3'/'forward20_selected_full_a.npy'),
        'forward20_sha256': sha(FULL_A/'r3'/'forward20_selected_full_a.npy'),
        'factor_names': factor_names,
        'n_dates': 5060,
        'n_symbols': 5880,
        'features': '50 precomputed full-A cross-sectional robust-z factor scores, in scores_manifest factor order; no engineered market features and no stock identities.',
        'min_finite_factors': 40,
        'missing_policy': 'Rows with fewer than 40 finite factor scores are not modelled. Ridge fills remaining missing factor scores with 0.0 (already centered scale). XGBoost keeps NaN as missing.',
    },
    'label': {
        'definition': 'forward20[t] = adj_open[t+21] / adj_open[t+1] - 1, exactly the field stored in forward20_selected_full_a.npy',
        'target': 'Within each training signal date, among eligible rows with finite label and at least 40 finite factor scores: average rank percentile minus 0.5 (range -0.5..+0.5).',
        'maturity_rule': 'A signal t belongs to a segment only if t+21 exists and dates[t+21] <= segment label-maturity end.',
    },
    'split': {
        'train': {'signal_start': '20100104', 'signal_end': '20201231', 'labels_mature_by': '20201231'},
        'validation': {'signal_start': '20210104', 'signal_end': '20231229', 'labels_mature_by': '20231229'},
        'holdout': {'signal_start': '20240102', 'signal_end': '20261104', 'labels_mature_by': '20261104'},
        'note': 'Validation is used for Ridge alpha selection and XGBoost early stopping only. Holdout is never used for fitting, early stopping, or hyperparameter selection.',
    },
    'ridge': {
        'alphas': [1.0, 10.0, 100.0, 1000.0],
        'selection_metric': 'validation weekly mean daily Spearman rank IC',
        'solver': 'lsqr',
        'tol': 1e-6,
        'fit_intercept': True,
    },
    'xgboost': {
        'variants': [
            {'name': 'xgb_depth3', 'max_depth': 3},
            {'name': 'xgb_depth5', 'max_depth': 5},
        ],
        'objective': 'reg:squarederror',
        'eval_metric': 'rmse',
        'tree_method': 'hist',
        'device': 'cuda:0',
        'eta': 0.05,
        'num_boost_round': 1500,
        'early_stopping_rounds': 60,
        'subsample': 0.7,
        'colsample_bytree': 0.8,
        'min_child_weight': 100.0,
        'reg_lambda': 1.0,
        'max_bin': 128,
        'seed': 20261230,
        'selection_metric': 'validation row-level RMSE on the rank target with early stopping',
    },
    'evaluation': {
        'primary': 'holdout weekly signals every 5 trading days (same weekly_metric_positions anchor as the full-A LSTM experiment) with mature labels only',
        'secondary': 'all mature holdout signal dates; overlapping 20-day labels mean daily IC is diagnostic and not an independent significance sample',
        'top_n_for_diagnostics': 20,
        'no_fullA_backtest_claim_in_protocol': True,
    },
}
(out/'protocol.json').write_text(json.dumps(protocol, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
print('WROTE', out/'protocol.json', 'sha', sha(out/'protocol.json'), 'factors', len(factor_names))
print('forward20 sha', protocol['data']['forward20_sha256'])
