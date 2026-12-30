"""Pre-register full-A Transformer retraining protocol and bind data hashes."""
import json, hashlib, os, time
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
TR=ROOT/'transformer'
CACHE=TR/'cache'
def sha(p):
 h=hashlib.sha256()
 with Path(p).open('rb') as f:
  for c in iter(lambda:f.read(16*1024*1024),b''): h.update(c)
 return h.hexdigest()
def load(p): return json.loads(Path(p).read_text(encoding='utf-8'))
def save(p,o):
 p=Path(p); tmp=p.with_name(p.name+'.writing'); tmp.write_text(json.dumps(o,ensure_ascii=False,indent=2)+'\n',encoding='utf-8'); os.replace(tmp,p)
meta=load(CACHE/'cache_meta.json')
protocol={
 'experiment_id':'full_a_transformer_retrain_20261230',
 'created_local_date':'2026-12-30','status':'pre_registered_before_training',
 'seed':20261230,'seeds':[20261230],
 'model':{'class':'QuantFactorTransformer','source':'backend\\Ashare_Transformer_Step2000\\model.py','n_factors':50,'d_model':512,'nhead':8,'num_encoder_layers':6,'dim_feedforward':2048,'dropout':0.1,'seq_len':60,'pred_horizon':20,'n_stocks':5880,
          'position_encoding':'sinusoidal max_len=seq_len*2','norm_first':True,'activation':'gelu','total_parameters':22118420,'trainable_parameters':22117908,'stock_identity_embedding_used':False,'market_embedding_used_in_forward':False,
          'old_frozen_weights_reused':False,'reason':'same architecture but different data/axis/standardization and random initialization; old frozen weights not applicable to new full-A retrain'},
 'data':{'source':'FULL_A=实验数据\\研究项目\\full_a_rebuild_20261230','cache_meta_file':str((CACHE/'cache_meta.json').resolve()),'cache_meta_sha256':sha(CACHE/'cache_meta.json'),
         'scores_manifest_sha256':meta['source_scores_manifest_sha256'],'cache_file':meta['cache_file'],'cache_sha256':meta['cache_sha256'],'cache_dtype':'float16','cache_shape':[5880,5060,50],
         'adj_open_file':meta['adj_open_file'],'adj_open_sha256':meta['adj_open_sha256'],'history_ok_sha256':meta['history_ok_sha256'],'sample_index_file':meta['sample_index_file'],'sample_index_sha256':meta['sample_index_sha256'],
         'factors':'50 precomputed full-A cross-sectional robust-z factor scores; stock-major float16 copy, NaN preserved; no re-standardization','n_factors':50,'min_finite_factors_per_day':40,
         'window_validity':'for each sample (t,s): on every one of the 60 sessions t-59..t, stock s must be in full-A eligible pool and have at least 40 finite factor values; missing values are replaced by 0 ONLY after this mask passes',
         'target':'20 cumulative raw simple returns: adj_open[t+1+k]/adj_open[t+1]-1 for k=1..20; last column equals forward20[t]=adj_open[t+21]/adj_open[t+1]-1',
         'target_validity':'adj_open[t+1..t+21] all finite and >0',
         'raw_adjusted_open_definition':'full_a_rebuild open.npy * adj_factor.npy; float32 cache; independent from LSTM soft-rank target and independent from tabular forward20 file'},
 'split':{'policy':'strictly chronological; group by signal day; 5-trading-session stride; label must mature inside its split; holdout never used for training, learning-rate schedule, or model selection',
          'train':{'signal_start':'20100104','signal_end':'20201231','labels_mature_by':'20201231','signal_dates':531,'samples':meta['split_sizes']['train'],'first_signal':'20100104','last_signal':'20201130'},
          'validation':{'signal_start':'20210104','signal_end':'20231229','labels_mature_by':'20231229','signal_dates':142,'samples':meta['split_sizes']['validation'],'first_signal':'20210104','last_signal':'20231130'},
          'holdout':{'signal_start':'20240102','signal_end':'20261104','labels_mature_by':'20261104','signal_dates':133,'samples':meta['split_sizes']['holdout'],'first_signal':'20240102','last_signal':'20260922'}},
 'training':{'objective':'MSE on all 20 raw cumulative return targets','loss':'mean over batch and 20 horizons','optimizer':'AdamW','lr':0.0001,'weight_decay':0.01,'batch_size':256,'max_epochs':30,'grad_clip':1.0,'amp':'bfloat16 autocast for forward/backward, fp32 weights and optimizer','scheduler':'ReduceLROnPlateau mode=max factor=0.5 patience=2 min_lr=1e-5 on validation mean daily Spearman IC',
             'early_stopping':{'monitor':'mean daily Spearman rank IC across all validation weekly signal dates, output column 19 only','min_delta':0.0005,'patience':6,'restore_best_validation_checkpoint':True},
             'epoch_definition':'one shuffled full pass over all training weekly samples; drop_last false; deterministic seed','sampling':'all validity-filtered train sample-date pairs; shuffle samples each epoch','validation_eval':'after each epoch on all validation weekly samples'},
 'evaluation':{'primary_metric':'holdout mean daily Spearman rank IC of predicted 20-day cumulative return col20 within each day model-eligible candidate set; weekly signal dates (stride5)','diagnostics':['IC std','IC positive rate','mean top20 forward20 return','mean universe forward20 return','top20 excess'], 'test_only_last_mature_signal':'20260929', 'trade_prediction_signals':{'start':'20231229','end':'20261103','stride':5,'inference_history_validity_only':True}},
 'backtest_plan':{'inherit_lstm_engine':True,'primary':'100000 CNY, top12, max_weight0.20, rebalance every 5 sessions','sensitivity':['10000/top5','200000/top20','3x slippage'],'signal_t_to_execution_t_plus_1_open':True,'commission':0.00015,'minimum_commission':5,'sell_tax':0.001,'slippage':0.001,'participation':0.01,'lot_size':100},
 'limitations':['ST filtering only approximate price-limit proxy; 20%/30% boards and 2006-2007 cannot be fully identified','industry classification static snapshot, not point-in-time','uniform 100-share lot approximation; STAR/BSE special rules not modeled','2024-2026 historical holdout was examined in prior studies, not a pristine future sample','weekly 20-day overlapping labels; IC not independent significance','no volume-independent micro/macro features beyond 50 precomputed factors; no stock identity','raw-return MSE is sensitive to extreme forward returns, as in original architecture'],
 'artifacts_dir':str(TR.resolve()),
 'protocol_note':'All fields fixed before first optimization step. No changes to holdout after seeing test metrics; any later method change is a new experiment.'
}
save(TR/'protocol.json',protocol)
print('WROTE protocol',sha(TR/'protocol.json'))
