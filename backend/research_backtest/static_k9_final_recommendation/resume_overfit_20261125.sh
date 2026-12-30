#!/bin/bash
# 服务器恢复后一键续跑「过拟合稳健性检验」
# 用法: bash D:/数据训练/resume_overfit_20261125.sh
# 说明: 全部计算在服务器 node2 容器 python-ai 内完成，本地只下载最终 HTML 展示
set -e
KEY=~/.ssh/id_ed25519_node2
HOST=root@10.116.70.3
DIR=/workspace/factor_combo_20261125_r3k9fix
PY=/workspace/etf-research-env/bin/python

echo "[1/5] 检查服务器连通性 ..."
ssh -o ConnectTimeout=15 -i "$KEY" "$HOST" "echo CONNECTED; hostname; nvidia-smi --query-gpu=index,memory.used,utilization.gpu --format=csv,noheader" \
  || { echo "服务器仍不可达，请稍后重试本脚本"; exit 1; }

echo "[2/5] 上传最新版检验脚本 ..."
scp -i "$KEY" "D:/数据训练/overfit_check_20261125.py" "$HOST:/tmp/overfit_check.py"
ssh -i "$KEY" "$HOST" "docker cp /tmp/overfit_check.py python-ai:$DIR/overfit_check.py"
ssh -i "$KEY" "$HOST" "docker exec python-ai $PY -m py_compile $DIR/overfit_check.py"
echo "      语法校验通过"

echo "[3/5] 检查上次中断的进度（脚本支持断点续跑）..."
ssh -i "$KEY" "$HOST" "docker exec python-ai bash -c 'if [ -f $DIR/overfit_check/overfit_result.json ]; then $PY -c \"import json;d=json.load(open(\\\"$DIR/overfit_check/overfit_result.json\\\"));print(\\\"已有试验数:\\\",len(d[\\\"trials\\\"]))\"; else echo 无历史结果,从头开始; fi'"

echo "[4/5] 后台启动完整检验：24 次蒙特卡洛 × (随机行情 + 信号置换) + 16 进程并行 ..."
ssh -i "$KEY" "$HOST" "docker exec python-ai mkdir -p $DIR/overfit_check"
ssh -i "$KEY" "$HOST" "docker exec -d python-ai bash -c '$PY -u $DIR/overfit_check.py --phase all --trials 24 --workers 16 > $DIR/overfit_check/full.log 2>&1'"
echo "      已启动"

echo "[5/5] 查看进度命令："
echo "ssh -i $KEY $HOST \"docker exec python-ai tail -25 $DIR/overfit_check/full.log\""
echo "完成后下载报告："
echo "ssh -i $KEY $HOST \"docker exec python-ai cat $DIR/overfit_check/overfit_check_20261125.html\" > D:/数据训练/a_share_results/overfit_check_20261125.html"
