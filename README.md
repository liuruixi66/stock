# 量化项目目录

| 区域 | 位置 | 用途 |
|---|---|---|
| 研究回测区 | `backend\research_backtest` | 研究模型、预测、训练与回测；QMT研究入口在 `qmt` 子目录 |
| 模拟盘实时交易区 | `backend\paper_trading` | 实验20 `qmt_etf_live20.py` 和实验21 `qmt_etf_paper.py`，当前只用于模拟账户 |
| 实际交易实盘区 | `backend\live_trading` | 预留，当前没有转入真实资金交易的策略 |
| 备份 | `备份` | 历史冻结基线及整理前源码压缩包，不在备份内继续开发 |
| 实验数据 | `实验数据` | QMT导出、实验配置、对比图、训练结果及编号运行记录 |

`backend\tools` 保留共享命令行工具；`backend\strategies` 保留其他通用策略。
API、行情、券商适配、缓存、数据库等仍保留原公共目录，不复制到三个区域。
`backend\trading_system` 为原有交易适配代码，并非本次验证的QMT实盘入口。

## 主要入口

- 研究回测：`backend\research_backtest\qmt\qmt_etf_rotation.py`
- QMT能力探针：`backend\research_backtest\qmt\qmt_fractional_probe.py`
- 模拟盘：[操作说明](backend/paper_trading/QMT模拟盘操作说明.md)
- 实验20模拟盘：`backend\paper_trading\qmt_etf_live20.py`（保留原文件名，不表示已进入实盘阶段）
- 实际交易实盘区：[状态说明](backend/live_trading/README.md)
- 研究模型：[研究说明](backend/research_backtest/README.md)
- VS Code 外部编辑、QMT 原生加载：[接入说明](backend/execution/qmt_bridge/README.md)（先用不下单探针，仍需在QMT启停）

整理只迁移文件并修正引用，不更改策略权重、启停开关或账户配置。
目录名称不代表已经通过实盘验证。QMT已粘贴的旧脚本不会随本地移动自动更新；
以后应从上表对应目录取用源码，切勿在两个实例同时运行同一账户策略。

## 量化实验台

通过本地网页查看模拟账本的权益、持仓、目标和委托，支持切换多个实验。[启动和接入说明](backend/paper_trading/dashboard/README.md)

## 本地命令

在项目根目录执行：

```powershell
Set-Location .\backend
& '..\.venv\Scripts\python.exe' -m unittest research_backtest.qmt.test_qmt_etf_rotation paper_trading.test_qmt_etf_paper paper_trading.test_qmt_etf_live20 -b -q
& '..\.venv\Scripts\python.exe' -m tools.build_qmt_paper_core --check
& '..\.venv\Scripts\python.exe' -m tools.plot_qmt_experiments --config '..\实验数据\qmt_experiments.json'
```

可选研究依赖位于 `backend\research_backtest\requirements.txt`。
新的编号运行默认写入 `实验数据\research_charts\runs`；已有运行记录保留，
记录中的历史路径和命令仅用于追溯，重新运行请使用当前目录。
实验配置当前只登记实验1至4；其他导出文件保留，不自动推断缺失指标。
