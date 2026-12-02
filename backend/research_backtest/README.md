# 研究回测区导航

QMT研究入口位于 `qmt\qmt_etf_rotation.py`，实验20与21模拟盘入口位于同级
`paper_trading`；`live_trading` 暂为预留，不要从研究入口直接切换为实盘下单。
本区可选依赖在 `requirements.txt`；实验导出与图表统一放入项目根目录的
`实验数据`，编号运行默认目录为 `实验数据\research_charts\runs`。

这个目录里有几组名称相似、但负责不同步骤的模块。先按你要做的事情找入口，不要只凭文件名判断是否重复。

## QMT 内置环境验证

[qmt_fractional_probe.py](qmt/qmt_fractional_probe.py) 是参照客户端
`PY简单示例.py` 和 `机器学习回测示例.py` 的 `init/handlebar` 接口编写的独立诊断策略。
在 QMT 策略编辑器中选择 Python 3.12，将该文件内容粘贴到新建的临时模型运行。
文件为纯 ASCII，与示例要求的 GBK 编码兼容；不要覆盖券商示例或已有策略。

它仅使用合成数据，在内存中验证分数阶差分、LSTM 单步训练、留出样本推理和逆差分；
不主动读取模型、保存文件、连接网络、查询账户或下单，也不绕过客户端权限检查。
第三方库的导入或运行仍可能被券商拦截；若失败，保留控制台阶段标记和报错，
联系券商确认支持方式。`QMT_FRACTIONAL_LSTM_OK` 只证明运行它的进程通过诊断，
独立 Python 通过不等于 QMT 策略进程通过，也不代表原研究模型已完成迁移或可交易。

默认 `DEVICE = 'cpu'`。当前安装的是 CPU 版 PyTorch，检测到显卡不等于可以使用；
只有券商许可且 CUDA 版 PyTorch 和驱动匹配后，才可改为 `'cuda'` 验证。
诊断固定差分阶数 0.5、单特征和一次训练更新，不是原策略的 ADF 选阶、
多特征训练/验证选型和滚动重训，诊断结果不能用于投资决策。

[etf_rotation_group_backtest.py](qmt/etf_rotation_group_backtest.py) 是可单独复制到
QMT Python 策略编辑器的分组 ETF 动量轮动回测脚本，不依赖本项目其他模块。
它只允许 QMT 内置回测，使用前一根已完成日线产生信号、当日开盘价换算目标份额；
在 `ETF_GROUPS`、`GROUP_BUDGETS` 中调整标的和预算，并在 QMT 图表与回测面板核对
手续费和滑点；策略会跟随 QMT 图表复权口径，并验证信号与执行价格一致。
默认分组和每组 20% 预算仅为研究起点，不代表已确认配置；
当前池为 100 只：81 只股票类、14 只债券类和 5 只黄金 ETF，包含沪深两市，
暂不纳入跨境 ETF；每组仍最多持有 2 只，每组预算上限仍为 20%，其余资金留现金。
历史行情以主图上一交易日为截止，停牌不填充；须有至少 120 个有效收盘价且最后一天
与上一交易日一致才可参与选股，未上市或数据不足的基金不会提前入选。日志中的
`history_ready` 显示当次有足够有效历史的标的数量；请先在 QMT 下载并核对完整历史。

这是按当前可查询标的构建的固定池，并非历史逐日可投资基金池，存在幸存者偏差；
同指数基金可能高度相关，池扩大不等于持仓分散或收益提高。比较扩池前后的回测时，
应保持日期、基准、手续费、滑点和复权设置一致。脚本不处理实盘或模拟盘授权；
回测中的成交量限制、部分成交及缺失开盘价可能使实际持仓偏离目标，不保证等同真实成交。
持仓标的缺少当日开盘价时，本次调仓整体跳过并输出
`ETF_ROTATION_REBALANCE_DEFERRED_MISSING_HELD_OPEN`，不会用旧价冒充可成交价格。

## 按用途找文件

| 文件 | 负责什么 | 什么时候看它 |
| --- | --- | --- |
| [quant_research.py](quant_research.py) | 通用量化实验：差分递归预测、组合基准、SMA 均线回测 | 想改普通策略或组合回测公式 |
| [fractional_forecast.py](fractional_forecast.py) | 分数阶差分核心、特征、时间区间配置、股票池和多空模拟 | 想改分数差分数学处理、预测数据或模拟规则 |
| [fractional_lstm.py](fractional_lstm.py) | 组装 LSTM 序列、训练、验证选型、测试期预测 | 想改模型结构或训练/验证/测试流程 |
| [database_fractional.py](database_fractional.py) | 从 `stocks.db` 读取并筛选分数差分实验所需股票和行情 | 想改数据库样本、股票池或历史数据筛选 |
| [fractional_execution.py](fractional_execution.py) | 对已保存预测做有限交易约束和费用敏感性模拟 | 想检查佣金、整手、现金或执行约束的影响 |
| [fractional_results.py](fractional_results.py) | 将实验结果字段和说明翻译成中文 | 想改结果展示文案，不改模型计算 |
| [analytics.py](analytics.py) | 模拟账户成交订单的 FIFO 配对和账户绩效分析 | 想改账户订单、已实现盈亏或账户统计 |
| [advanced_metrics.py](advanced_metrics.py) | 根据通用交易记录计算回测指标；缺少日收益时会使用简化估算 | 需要兼容这个通用指标输入格式时；不要把估算回撤当成完整净值回撤 |
| [data_quality_validator.py](data_quality_validator.py) | 检查并修复 OHLCV 数据结构问题 | 想改行情数据质量检查规则 |
| [screening.py](screening.py) | 旧版数据库选股和技术指标筛选逻辑 | 只在维护旧筛选流程时使用；新研究 API 不一定走这里 |

## 最容易混淆的几组

- `quant_research.py` 与 `fractional_forecast.py`：前者放通用策略实验；后者服务于分数阶差分实验，还包含该实验的配置、股票池和模拟器。
- `fractional_forecast.py` 与 `fractional_lstm.py`：前者处理差分、特征及预测/回测数据；后者负责把这些数据送入 LSTM 训练和预测。
- `database_fractional.py` 与 `fractional_execution.py`：前者准备实验输入数据；后者对预测结果做交易费用和执行限制模拟。
- `analytics.py` 与 `advanced_metrics.py`：前者分析本项目模拟账户的订单与 FIFO 盈亏；后者是接收通用交易记录的回测指标工具。

## 常用调用链

分数差分 LSTM 主实验从 [../tools/run_fractional_research.py](../tools/run_fractional_research.py) 开始：

`run_fractional_research.py` → `database_fractional.py` → `fractional_forecast.py` / `fractional_lstm.py` → `fractional_results.py`

已保存预测的交易约束复算从 [../tools/replay_fractional_execution.py](../tools/replay_fractional_execution.py) 开始，主要使用 `fractional_execution.py` 和 `fractional_forecast.py`。

通用研究 API 的策略逻辑位于 [../stockmarket/services/research.py](../stockmarket/services/research.py)，它调用 `quant_research.py`。旧选股 API 位于 [../api/screening_views.py](../api/screening_views.py)，调用 `screening.py`。

目前保留原有文件名和导入路径，避免重命名影响 API、工具脚本和测试。新增逻辑时优先放进职责最接近的模块；确认调用方后再考虑合并或删除旧模块。