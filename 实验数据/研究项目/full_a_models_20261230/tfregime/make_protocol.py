"""Preregister the new full-A TFRegime ensemble protocol before training."""
from __future__ import annotations
import json, hashlib
from pathlib import Path
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
TR = ROOT/'tfregime'
CACHE = TR/'cache'
FULL_A = ROOT.parent/'full_a_rebuild_20261230'
def sha256(path):
    h=hashlib.sha256()
    with open(path,'rb') as f:
        for c in iter(lambda:f.read(16*1024*1024),b''): h.update(c)
    return h.hexdigest()

def main():
    meta = json.loads((CACHE/'meta.json').read_text(encoding='utf-8'))
    router_meta = json.loads((CACHE/'router_features.json').read_text(encoding='utf-8'))
    dates = [str(x) for x in json.loads((FULL_A/'data'/'dates.json').read_text(encoding='utf-8'))]
    symbols = [str(x) for x in json.loads((FULL_A/'data'/'symbols.json').read_text(encoding='utf-8'))]
    protocol = {
      'experiment_id':'full_a_tfregime_rebuild_20261230',
      'construction_status':'new_full_A_training_protocol_not_original_training_recipe',
      'objective':'Train an 8-member ticket-conditioned TFRegime-style Transformer ensemble from scratch on the full-A feature panel, with a newly fitted market-weight router, and evaluate historical 2024-2026 trading performance against an ideal equal-weight universe benchmark.',
      'source':{
        'full_a_rebuild_root':str(FULL_A),
        'feature_meta_file':str(CACHE/'meta.json'),'feature_meta_sha256':sha256(CACHE/'meta.json'),
        'features_file':meta['features_file'],'features_sha256':meta['features_sha256'],
        'dates_count':len(dates),'symbols_count':len(symbols),
        'dates_sha256':sha256(FULL_A/'data'/'dates.json'),'symbols_sha256':sha256(FULL_A/'data'/'symbols.json'),
        'router_features_sha256':router_meta['file_sha256'],
        'forward_file':meta['source_forward_file'],'forward_sha256':meta['source_forward_sha256'],
        'old_model_weights_used':False,
      },
      'architecture':{
        'source_reference':'backend/tfregime25a/model.py for Encoder, Experts, Member head and cond6 equations; newly instantiated weights, strict state-dict shape compatibility is tested but old weights are never loaded into training.',
        'members':8,'members_seeds':[20261230,20261231,20270101,20270102,20270103,20270104,20270105,20270106],
        'input_shape':'[B,120,24 patches,14 channels]','channel_names':meta['feature_names'],
        'encoder':'Linear14->256 LayerNorm/GELU/Dropout.22; 24 non-overlapping 5-day patches concatenated 1280->256; learnable position [1,24,256]; 6 TransformerEncoder layers d256 nhead8 FFN1024 dropout.22 norm_first gelu batch_first, last two layers MoE shared+4 experts router top1; final LayerNorm',
        'tickets_bins_cny':[1500,2000,2500,3500,6000,12000,24000,45000],
        'head':'8 ticket copies of last token [256] concatenated with cond6=[log(ticket/2500)/3, clamp(lot/ticket,0,2), gross/ticket, clamp(10/max(gross,500),min=.0003)*50, breadth, trend]; MLP262->48 GELU dropout.12 ->1; lot=price*100; gross=clamp(floor((ticket-5)/(lot*1.015))*lot,min0); score=head + 0.35*base_raw_rank.',
        'unused_aux_heads':'aware (Linear14->32->3) and ticket (Linear3->32->3) parameters exist for checkpoint compatibility but have no defined supervision in available legacy code and are not used in our objective or inference. Disclosed limitation: auxiliary representation learning is absent.',
      },
      'data_definition':{
        'valid':'full-A positive bars with >=250 prior good bars, raw close>=3 CNY, 20d mean amount>=30 million CNY, 20d std adjusted return<0.055, positive finite pb, 100 consecutive good bars; amount in yuan. See feature builder.',
        'target':'cross-sectional percentile rank minus 0.5 of full-A forward20=adj_open[t+21]/adj_open[t+1]-1 among valid stocks with finite forward return; label matures at t+21.',
        'history':'120 trailing calendar signal days including t; features are per-day centered rank percentiles in [-0.5,0.5], NaN->0 plus validity flag. Panel starts 20060104, first valid 20070117.',
      },
      'split':{
        'train_signal_start':'20100104','train_label_end':'20201231',
        'validation_signal_start':'20210104','validation_label_end':'20231229',
        'holdout_signal_start':'20231229 (first weekly signal, executed at 20240102 open)','holdout_label_end':'20261104',
        'rule':'strictly by label maturity: signal t included in train only if date[t]>=start and date[t+21]<=train_label_end; same for validation; holdout never used for fitting, early stopping or router training. Validation used only epoch selection/RankIC early stopping and router diagnostics.',
        'weekly_signal_stride':5,
      },
      'training':{
        'loss':'mean squared error between each of 8 ticket score outputs and same realized forward20 cross-sectional rank target, averaged over stocks and tickets. Base 0.35*base_rank is fixed (not trainable).',
        'optimizer':'AdamW lr=0.0003 weight_decay=0.01 default betas','batch_size_samples':512,'max_epochs':40,
        'epoch_sampling':'each epoch, per training signal date uniformly sample up to 256 candidate stocks without replacement; shuffle all sampled stock-date tuples; dropout active. All 8 tickets scored for each sampled stock.',
        'precision':'bfloat16 autocast, float32 loss','grad_clip_norm':1.0,
        'scheduler':'ReduceLROnPlateau mode=max factor=0.5 patience=2 min_lr=1e-5 on validation mean ticket RankIC',
        'early_stopping':'best checkpoint maximizing validation mean across 8 tickets of daily cross-sectional Spearman IC computed only on mature candidate stocks; min_delta=0.0003, patience=8 epochs; restore best validation checkpoint; max 40 epochs',
        'seed_usage':'one independent member per seed; member process order does not alter data/validation; seeds differ in initialization, dropout and per-epoch sampling RNG.',
      },
      'router':{
        'market_features':router_meta['features'],'z_scoring':'fit mean and population std on training-period router dates only; z=clip((x-mean)/scale,-3,3); center=zeros',
        'grid_w':[0.0,0.175,0.35,0.525,0.70],
        'label_construction':'for each mature training weekly signal date, average rank across 8 members for each ticket; for each grid w combine (1-w)*base_raw_rank+w*member_rank and rank among valid stocks; average realized forward20 equal-weight top20 return across 8 tickets; best grid w is the label (ties choose lowest w). Top20 selection is on mature candidate stocks; no trading costs used for router label.',
        'fit':'multinomial logistic regression of best w class on 6 standardized market descriptors, sklearn LogisticRegression(C=1.0, solver=lbfgs, max_iter=5000, random_state=20261230, no class weighting); only 2010-2020 training-period dates; class probabilities inferred with temperature0.01; w=sum(prob*GRID).',
        'why_new':'legacy router training labels and original recipe are absent; this is a newly declared full-A router, not an inherited legacy calibration.',
        'no_holdout_router_fit':True,
      },
      'ensemble_and_inference':{
        'members':'each ticket separately: member scores converted to within-valid-stock percentile ranks (average rank/n -0.5), then averaged across 8 members.',
        'combine':'final ticket score = percentile rank among valid stocks of (1-w)*base_raw_rank + w*member_rank, minus0.5; non-valid stocks NaN. Router w per signal day shared across tickets.',
        'trade_signal_schedule':'weekly stride5 beginning 20231229 (executed 20240102 open) through 20261103 (executed 20261104 open), total138 signals; signal uses data up to t close, engine buys t+1 open.',
        'ticket_for_backtest':'nearest BINS value to total account capital, clipped to max45000: 10k->12000, 100k->45000, 200k->45000. This is a declared approximation for accounts above the largest trained ticket; ticket-conditioned scores are model constructs not live account guarantees.',
      },
      'backtest':{
        'primary':{'name':'tfregime_ensemble_primary_100k_top12','capital_cny':100000,'top_n':12,'max_weight':0.20,'ticket':45000},
        'stress':{'name':'tfregime_ensemble_stress_3x_slippage_primary','capital_cny':100000,'top_n':12,'max_weight':0.20,'slippage':0.003,'ticket':45000},
        'sensitivity':[{'name':'tfregime_ensemble_sensitivity_10k_top5','capital_cny':10000,'top_n':5,'max_weight':0.20,'ticket':12000},{'name':'tfregime_ensemble_sensitivity_200k_top20','capital_cny':200000,'top_n':20,'max_weight':0.20,'ticket':45000}],
        'benchmark':'full-A eligible equal-weight universe buy-and-hold daily-rebalanced ideal benchmark with zero costs and no capacity limit, as implemented by the shared backtest harness; gross ideal benchmark, not an investable guarantee.',
        'costs':'commission rate0.00015 minimum5 CNY, slippage0.001 (stress0.003), sell tax0.001, participation cap1%, lot100 shares; full-A engine composite_event T-1 signal T open, eligibility/limit/suspension from full-A engine data; no claim of tick-level execution.',
      },
      'evaluation_metrics':['daily cross-sectional Spearman RankIC per ticket and mean across tickets on mature candidate stocks','top20 mean forward20 return, universe mean forward20 return, top20 excess, positive IC fraction','engine total return, annual return, max drawdown, Sharpe zero risk-free, final NAV, win rate; independently validated ledger and stress/sensitivity results'],
      'limitations':[
        'This is a newly designed full-A TFRegime rebuild, not a reproduction of the legacy training objective; original training/auxiliary loss, router labels and weights unavailable. Old frozen 3447-stock model untouched.',
        'ST is identifiable only by an approximate 5% price-limit proxy for main-board risk warnings; 20%/30% boards and 2006-2007 have weaker/no ST identification. Suspensions and limits passed to execution engine from local Tushare fields; historical survivorship/delisting handled only to extent of local DB.',
        'Industry is not used by TFRegime features; full-A base rank and market descriptors computed from provided matrices. Amount conversion and prior=0 choices documented in feature builder. Panel starts 2006 so first valid 2007; sequence length 120.',
        'Auxiliary heads aware/ticket remain unsupervised/unused; MoE hard routing discrete. Single GPU per process, two GPU processes train disjoint member subsets; no data leakage between members.',
        'Label windows overlap across weekly signals; ICs are not independent significance tests. Historical 2024-2026 has been repeatedly examined; results are in-sample historical replay, not fresh out-of-sample evidence.',
        'Ideal equal-weight gross benchmark ignores transaction costs/size/impact; strategy results only research prototype. No live or paper-trading integration.'
      ],
      'protocol_written_utc':'2026-12-30'
    }
    out = TR/'protocol.json'
    out.write_text(json.dumps(protocol,ensure_ascii=False,indent=2),encoding='utf-8')
    print('TFREGIME_PROTOCOL', sha256(out), len(out.read_bytes()))
if __name__ == '__main__':
    main()
