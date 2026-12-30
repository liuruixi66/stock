"""Freeze v2 tuning protocol and create final protocol after validation-only selection."""
from __future__ import annotations
import argparse, json, hashlib
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
V2 = Path(__file__).resolve().parent
V1 = ROOT / 'transformer'
def sha256(p):
    h=hashlib.sha256()
    with open(p,'rb') as f:
        for c in iter(lambda:f.read(16*1024*1024),b''): h.update(c)
    return h.hexdigest()
def load(p): return json.loads(Path(p).read_text(encoding='utf-8'))
def save(p,obj): Path(p).write_text(json.dumps(obj,ensure_ascii=False,indent=2),encoding='utf-8')
FIXED = {
  'objective':'MSE on all 20 raw cumulative return targets, mean over batch and 20 horizons',
  'optimizer':'AdamW', 'batch_size':256, 'max_epochs':30, 'grad_clip':1.0,
  'amp':'bfloat16 autocast forward/backward, fp32 weights and optimizer',
  'scheduler':'ReduceLROnPlateau mode=max factor=0.5 patience=2 min_lr=1e-5 on validation mean daily Spearman IC',
  'early_stopping':{'monitor':'mean daily Spearman rank IC across all validation weekly signals, output column 19 only','min_delta':0.0005,'patience':6,'restore_best_validation_checkpoint':True},
  'shuffle_seed_formula':'seed*1000003+epoch','epoch_definition':'one shuffled pass over all training weekly sample-date pairs; drop_last false',
  'validation_eval':'after each epoch on all validation weekly samples',
  'initialization':'Xavier uniform from frozen backend model.py; new random initialization per config/seed',
}
CANDIDATES = {
 'lr_low': {'d_model':512,'nhead':8,'num_encoder_layers':6,'dim_feedforward':2048,'dropout':0.10,'lr':3e-5,'weight_decay':0.01},
 'regularized': {'d_model':512,'nhead':8,'num_encoder_layers':6,'dim_feedforward':2048,'dropout':0.20,'lr':5e-5,'weight_decay':0.05},
 'compact': {'d_model':256,'nhead':4,'num_encoder_layers':4,'dim_feedforward':1024,'dropout':0.10,'lr':1e-4,'weight_decay':0.01},
 'compact_reg': {'d_model':256,'nhead':4,'num_encoder_layers':4,'dim_feedforward':1024,'dropout':0.25,'lr':5e-5,'weight_decay':0.05},
 'mid_reg': {'d_model':384,'nhead':6,'num_encoder_layers':4,'dim_feedforward':1536,'dropout':0.20,'lr':5e-5,'weight_decay':0.03},
}
def baseline_config(v1):
    m=v1['model']; t=v1['training']
    return {'d_model':m['d_model'],'nhead':m['nhead'],'num_encoder_layers':m['num_encoder_layers'],'dim_feedforward':m['dim_feedforward'],'dropout':m['dropout'],'lr':t['lr'],'weight_decay':t['weight_decay']}
def write_tuning():
    vp=V1/'protocol.json'; v1=load(vp)
    proto={
      'experiment_id':'full_a_transformer_v2_validation_tuning_20261230',
      'created_local_date':'2026-12-30','status':'pre_registered_before_v2_optimization',
      'purpose':'Tune learning rate, model capacity and regularization for the frozen full-A 50-factor Transformer using validation only.',
      'parent_experiment_id':v1['experiment_id'],'parent_protocol_file':str(vp),'parent_protocol_sha256':sha256(vp),
      'data':dict(v1['data']),'split':v1['split'],
      'tuning_seed':20261230,
      'candidate_model_training_configs':CANDIDATES,
      'reference_baseline':{'description':'Existing v1 seed 20261230 trained with identical data/split/early stopping; reused only as validation reference, not retrained.','config':baseline_config(v1),'metrics_file':str(V1/'runs'/'seed_20261230'/'metrics.json')},
      'fixed_training':FIXED,
      'selection_rule':'After every candidate completes non-smoke tuning, rank candidates and the existing v1 baseline by validation_summary.rank_ic_mean (higher is better). Tie-break: lower val_mse_all20 at the best epoch is better. The model with the highest primary validation rank IC is selected. No holdout data or holdout metrics are read by the tuning/selection process.',
      'selection_metric':'validation_summary.rank_ic_mean on the predeclared 2021-2023 weekly validation sample',
      'candidate_count':len(CANDIDATES),'reference_baseline_is_frozen_control':True,
      'tuning_evaluation':'Only validation. Tune runs must not load holdout inputs, compute holdout predictions or report holdout metrics.',
      'final_training_plan':{'seeds':[20261231,20270101,20270102],'fresh_initialization_per_seed':True,'note':'After selection, protocol_final.json binds this tuning protocol and validation-only selection. All final seeds use the selected config from scratch.'},
      'primary_evaluation':'Mean daily Spearman rank IC of 20-day cumulative return prediction (last head output) on weekly validation/holdout signals; Top-20 diagnostics and independent ledger backtest.',
      'disclosure':['Five predefined candidates were tested on one tuning seed; selecting the best validation result introduces model-selection optimism and validation multiple-comparison risk.','Validation 2021-2023 and holdout 2024-2026 were already observed in earlier deliverables. Final holdout is a re-used historical period, not pristine future evidence.','Only LR, weight decay, dropout and width/depth/feedforward size vary; target, features, split, batch size, scheduler, early-stop rule and architecture family stay fixed.'],
      'limitations':list(v1['limitations'])+['v2 selects among five candidates on one validation seed; multi-seed holdout evidence is required before claiming stable generalization.'],
      'outputs_dir':str(V2)
    }
    out=V2/'protocol_tuning.json'; save(out,proto); print('WROTE',out,'sha',sha256(out))
def write_final(selected):
    tp=V2/'protocol_tuning.json'; t=load(tp); v1=load(V1/'protocol.json'); selp=V2/'selection.json'; sel=load(selp)
    assert sel['selected_name']==selected, 'selection.json does not match --selected'
    assert sel['tuning_protocol_sha256']==sha256(tp), 'selection was made against another tuning protocol'
    if selected=='baseline_reference':
        cfg=baseline_config(v1)
    else:
        assert selected in CANDIDATES; cfg=dict(CANDIDATES[selected])
    proto={
      'experiment_id':'full_a_transformer_v2_final_20261230',
      'created_local_date':'2026-12-30','status':'pre_registered_before_v2_final_training',
      'purpose':'Multi-seed formal retraining of the validation-selected v2 full-A Transformer config.',
      'parent_experiment_id':v1['experiment_id'],'parent_protocol_sha256':sha256(V1/'protocol.json'),
      'protocol_tuning_sha256':sha256(tp),'selection_file':str(selp),'selection_sha256':sha256(selp),
      'selected_name':selected,'selected_config':cfg,'config':cfg,
      'seeds':list(t['final_training_plan']['seeds']),
      'data':dict(v1['data']),'split':v1['split'],'training_fixed':FIXED,
      'training':dict(FIXED,lr=cfg['lr'],weight_decay=cfg['weight_decay']),
      'evaluation':v1['evaluation'],'backtest_plan':v1['backtest_plan'],'limitations':v1['limitations'],
      'v2_disclosure':['Config selected using validation 2021-2023 among five predefined candidates plus frozen v1 baseline; selection optimism remains.','Three fresh seeds are trained from scratch with identical config; seed ensemble averages per-date cross-sectional z-scores of the three scores.','Holdout 2024-2026 was already inspected for earlier experiments and is not a pristine future sample.'],
      'artifacts_dir':str(V2)
    }
    out=V2/'protocol_final.json'; save(out,proto); print('WROTE',out,'sha',sha256(out),'selected',selected)
if __name__=='__main__':
    ap=argparse.ArgumentParser(); ap.add_argument('--final-select',default=''); a=ap.parse_args()
    if a.final_select: write_final(a.final_select)
    else: write_tuning()