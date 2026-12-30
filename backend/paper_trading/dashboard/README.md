# 量化实验台

在 `stock\backend` 目录用 Python 3.11 或更高版本运行，无需安装额外依赖。

```powershell
python -m paper_trading.dashboard.server
```

在本机浏览器打开 [127.0.0.1:8766](http://127.0.0.1:8766/)。默认接入 K9 因子诊断模拟账本。看板每 3 秒读取一次，运行中的模拟程序负责写入新行情和成交。右上角可手动刷新，页面同时显示最近行情和估值快照时间。历史权益采用每日最近一次快照，当天的数据点随最新账本估值更新。

在 [experiments.toml](experiments.toml) 增加一段配置并重启看板，即可在「当前实验」选择另一个采用 `local_paper.py` 格式的 SQLite 账本。`id` 必须唯一，`ledger` 相对于配置文件所在目录，也可以使用绝对路径。

```toml
[[experiments]]
id = "etf-test"
name = "ETF 模拟实验"
ledger = "../local_paper_data/etf_group_guard.sqlite3"
```

可通过 `--config 路径` 使用独立的实验清单，或用 `--port 8767` 修改端口。账本使用 SQLite 只读模式打开。其他格式可在 `server.py` 中增加读取器，返回与 `read_ledger()` 相同的快照结构，页面可直接复用。
