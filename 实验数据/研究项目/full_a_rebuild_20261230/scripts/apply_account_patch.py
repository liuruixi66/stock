# -*- coding: utf-8 -*-
from pathlib import Path
p = Path(__file__).with_name('full_a_account_20261230.py')
s = p.read_text(encoding='utf-8')
patches = []
patches.append(('''import backtest_combo_20261125 as _unused''' if False else '''import factor_catalog_20261125 as catalog_module
from backtest_combo_20261125 import validate_ledger''', '''import factor_catalog_20261125 as catalog_module
from backtest_combo_20261125 import validate_ledger
from full_a_panel import prepare_full_a_panel
from scipy.stats import rankdata as _scipy_rankdata'''))
patches.append(('''def rank_average(values: np.ndarray) -> np.ndarray:
    """1-based平均秩，NaN保持NaN。"""
    values = np.asarray(values, dtype=np.float64)
    result = np.full(values.shape, np.nan, dtype=np.float64)
    valid = np.flatnonzero(np.isfinite(values))
    if not len(valid):
        return result
    order = valid[np.argsort(values[valid], kind="stable")]
    sorted_values = values[order]
    start = 0
    while start < len(order):
        stop = start + 1
        while stop < len(order) and sorted_values[stop] == sorted_values[start]:
            stop += 1
        result[order[start:stop]] = (start + 1 + stop) / 2.0
        start = stop
    return result''', '''def rank_average(values: np.ndarray) -> np.ndarray:
    """1-based平均秩，NaN保持NaN（与旧实现逐位等价，scipy加速）。"""
    values = np.asarray(values, dtype=np.float64)
    result = np.full(values.shape, np.nan, dtype=np.float64)
    valid = np.flatnonzero(np.isfinite(values))
    if not len(valid):
        return result
    result[valid] = _scipy_rankdata(values[valid], method="average")
    return result'''))
patches.append(('''@contextmanager
def exclusive_lock(path: Path):
    """同一输出目录只允许一个主进程，异常退出后由系统释放锁。"""
    import fcntl

    with path.open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError(f"该实验目录正在运行：{path.parent}") from error
        yield''', '''@contextmanager
def exclusive_lock(path: Path):
    """同一输出目录只允许一个主进程，异常退出后由操作系统释放锁。"""
    import msvcrt

    with path.open("a+b") as stream:
        stream.seek(0, os.SEEK_END)
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            raise ValueError(f"该实验目录正在运行：{path.parent}") from error
        try:
            yield
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)'''))
patches.append(('''def read_json(path: Path):''', '''def hash_panel(path: Path) -> str:
    path = Path(path)
    if path.is_file():
        return sha256(path)
    require(path.is_dir(), "行情面板路径不存在：" + str(path))
    digest = hashlib.sha256()
    for item in sorted((entry for entry in path.iterdir() if entry.is_file()), key=lambda entry: entry.name):
        digest.update(item.name.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(sha256(item).encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def read_json(path: Path):'''))
patches.append(('''    require(manifest.get("dtype") == "float32" and manifest.get("shape") == [5060, 4900],
            "评分manifest精度或完整轴形状与已验证缓存不符")''', '''    require(manifest.get("dtype") == "float32" and manifest.get("full_prepared_axis") is True,
            "评分manifest精度或full_prepared_axis标记不符")'''))
patches.append(('''    require(len(symbols) == 4900 and len(set(symbols)) == len(symbols), "评分证券轴不符")''', '''    require(len(symbols) > 0 and len(set(symbols)) == len(symbols), "评分证券轴不符")
    require(manifest.get("shape") == [len(dates), len(symbols)], "评分manifest形状与日期/证券轴长度不符")'''))
patches.append(('''    require(report.get("status_source") == "local_prepared_complete_case" and report.get("st_filter_applied") is False,
            "资格报告来源或ST口径发生变化")''', '''    require(report.get("status_source") == "local_rebuilt_full_a_20261230" and report.get("st_filter_applied") is True,
            "资格报告来源或ST口径发生变化")'''))
patches.append(('''    require(len(selected_symbols) == 154, "固定完整行情池证券数与已核验资格报告不符")

    required_columns = ["ts_code", "trade_date", "open", "high", "low", "close", "pre_close",
                        "amount", "adj_factor", "adj_close", "pb"]
    panel = pd.read_parquet(args.panel, columns=required_columns,
                            filters=[("ts_code", "in", selected_symbols)])
    panel["ts_code"] = panel["ts_code"].astype(str)
    require(len(panel) > 0 and set(panel["ts_code"].unique()) == set(selected_symbols),
            "行情Parquet筛选后证券不完整")
    data = engine.prepare_panel(panel, start=EXECUTION_START, end=EXECUTION_END,
                                exclude_special_lots=False)
    del panel
    require(list(map(str, data["dates"])) == dates, "行情面板日期轴与评分缓存不一致")
    require(list(map(str, data["symbols"])) == selected_symbols, "行情证券轴与资格keep顺序不一致")
    data["pool"] = pd.DataFrame(np.load(universe_dir / "eligible.npy", mmap_mode="r", allow_pickle=False)[:, selected_columns],
                                index=data["dates"], columns=data["symbols"])
    data["raw_eligible_pool"] = data["pool"].copy()
    data["risk_excluded"] = pd.DataFrame(np.load(universe_dir / "risk_excluded.npy", mmap_mode="r", allow_pickle=False)[:, selected_columns],
                                         index=data["dates"], columns=data["symbols"])
    data["name_known"] = pd.DataFrame(np.load(universe_dir / "name_known.npy", mmap_mode="r", allow_pickle=False)[:, selected_columns],
                                      index=data["dates"], columns=data["symbols"])
    data["status_known"] = data["name_known"]
    if data.get("suspended") is None:
        data["suspended"] = pd.DataFrame(False, index=data["dates"], columns=data["symbols"])''', '''    require(len(selected_symbols) == len(symbols),
            "全A重建的keep应包含全部证券，以供从共享宽矩阵加载")
    data = prepare_full_a_panel(args.panel, dates, symbols, universe_dir / "eligible.npy",
                                universe_dir / "risk_excluded.npy", universe_dir / "name_known.npy",
                                start=EXECUTION_START)
    require(list(map(str, data["dates"])) == dates, "行情面板日期轴与评分缓存不一致")
    require(list(map(str, data["symbols"])) == selected_symbols, "行情证券轴与资格keep顺序不一致")'''))
patches.append(('''    score_cube_path = args.output_dir / "scores_selected_154.npy"''', '''    score_cube_path = args.output_dir / "scores_selected_full_a.npy"'''))
patches.append(('''    forward_path = args.output_dir / "forward20_selected_154.npy"''', '''    forward_path = args.output_dir / "forward20_selected_full_a.npy"'''))
patches.append(('''    eligibility_path = args.output_dir / "eligible_selected_154.npy"''', '''    eligibility_path = args.output_dir / "eligible_selected_full_a.npy"'''))
patches.append(('''来源：服务器本地A股日线Parquet、现存50因子float32评分矩阵及资格缓存；行情和资格按154只完整性固定候选证券对齐。评分日期轴：2006-01-04—2026-11-04；执行区间：{summary['execution_period']}。''', '''来源：本地股票数据库只读导出的全A股日线矩阵（Tushare ts_daily/ts_adj_factor/ts_daily_basic/ts_stk_limit/ts_suspend_d），50因子float32全市场评分矩阵及全A资格缓存；不再使用154只完整性筛选。评分日期轴：2006-01-04—2026-11-04；执行区间：{summary['execution_period']}。'''))
patches.append(('''    require(os.name == "posix", "正式多进程运行要求Linux服务器；Windows仅支持--self-test")
''', ''''''))
patches.append(('''    panel_hash = sha256(args.panel)
    identity = {''', '''    panel_hash = hash_panel(args.panel)
    identity = {'''))
patches.append(('''    panel_hash = sha256(args.panel)
    summary = {''', '''    panel_hash = hash_panel(args.panel)
    summary = {'''))
patches.append(('''    context = mp.get_context("fork")''', '''    context = mp.get_context("spawn")'''))
patches.append(('''    with ProcessPoolExecutor(max_workers=args.workers, mp_context=context,
                             initializer=_backtest_init, initargs=(backtest_state,)) as executor:
        futures = {executor.submit(_run_backtest_case, task): task for task in pending_cases}
        for future in as_completed(futures):
            task = futures[future]
            result = future.result()
            _save_case_result(result, args.output_dir)
            ledger_results.append(result)
            finished_ids.add(result["case_id"])
            atomic_json(args.output_dir / "progress.json", {"status": "running", "finished_cases": len(ledger_results),
                        "expected_cases": len(cases_to_run), "last_case": task["case_id"],
                        "screened_candidates": len(candidates), "screen_checkpoints_reused": reused_candidates})''', '''    _backtest_init(backtest_state)
    for task in pending_cases:
        result = _run_backtest_case(task)
        _save_case_result(result, args.output_dir)
        ledger_results.append(result)
        finished_ids.add(result["case_id"])
        atomic_json(args.output_dir / "progress.json", {"status": "running", "finished_cases": len(ledger_results),
                    "expected_cases": len(cases_to_run), "last_case": task["case_id"],
                    "screened_candidates": len(candidates), "screen_checkpoints_reused": reused_candidates})'''))
patches.append(('''        "limitations": [
            "讯投看板未取得可读导出；本轮只用服务器现存50因子缓存，不声称已映射看板条目。",
            "历史上2014—2026已被多次研究；本次2024—2026账本只是时间顺序延后评估，不是未触碰的独立样本外，也不证明可持续收益。",
            "历史资格池按2014—2026全区间行情完整性固定筛选，仅154只证券；存在事后证券选择/存续偏差，且资格报告明确未过滤ST。",
            "旧prepared.pkl在服务器清理时已移除；本轮使用现存面板与资格/评分缓存做轴校验，不能重建并验证旧prepared哈希身份。",
            "服务器Parquet不含逐日涨跌停和停牌字段；引擎对一字日保守禁成交，但非一字日涨跌停、开盘排队、分时容量和真实冲击无法完整复现。",
            "PB披露可得时点、历史行业时点、退市清算、复权版本和公司行动仍未完成点时审计；原始证券池/权重规则可能产生选择偏差。",
            "费率沿用项目假设：万1.5、每笔最低¥5、双边各10bp滑点、卖出税费固定10bp、成交参与率1%；不是用户券商确认值或历史税制重建。",
            "每个资金档分别使用5/8/10/12/20只目标持仓及20%新增持仓单票上限；这是可执行性实验参数，不代表适合用户的实盘仓位。",
            "组合搜索为固定随机种子的非穷举1—3因子跨族候选；多重检验会造成赢家诅咒，未把最高历史收益宣称为最佳策略。",
        ],''', '''        "limitations": [
            "本轮从本地数据库只读导出全A宽矩阵（2006—2026，5880只曾出现证券）重算50因子并重跑，不再限定原154只；旧154只结果保留作对照。",
            "历史2014—2026已被反复研究；本轮2024—2026账本仍为时间顺序延后评估，不是未触碰的独立样本外，也不证明未来可持续收益。",
            "ST过滤使用日涨跌停价相对昨收约5%的代理，只能识别实行5%涨跌幅的主板风险警示股；创业板/科创板注册制后20%及北交所30%的ST无法由价限识别（退市整理期除外），且2006-01-04至2007-01-03无涨跌停数据完全未识别。",
            "ts_namechange下载接口403、无历史名称；未获取点时ST状态与退市整理标记，退市前证券保留至无行情。涨跌停与停牌来自本地ts_stk_limit/ts_suspend_d，较旧版更真实但仍非逐笔排队/成交队列。",
            "行业标签来自cn_info静态sector快照与旧industry_static静态CSV（北交所及缺失映射记Unknown），仅用于因子打分时行业内标准化，不是时点行业；引擎行业中性路径未启用。",
            "全A含科创板、创业板与北交所；回测统一按100股整手近似，未单独建模科创板200股起、北交所申报数量规则、不同涨跌幅制度下的流动性差异及退市清算。",
            "PB披露可得时点、复权版本、公司行动与退市整理期仍未完成点时审计；静态行业与无历史名称可能带来分类和可交易性偏差。",
            "费率沿用项目假设：万1.5、每笔最低¥5、双边各10bp滑点、卖出税费固定10bp、成交参与率1%；不是用户券商确认值或历史税制重建。",
            "每个资金档分别使用5/8/10/12/20只目标持仓及20%新增持仓单票上限；这是可执行性实验参数，不代表适合用户的实盘仓位。",
            "组合搜索为固定随机种子的非穷举1—3因子跨族候选；多重检验会造成赢家诅咒，未把最高历史收益宣称为最佳策略。",
        ],'''))
patches.append(('''    assert rank_ic(np.array([1., 2., 3., 4., 5.]), np.array([5., 4., 3., 2., 1.]), np.ones(5, bool)) == -1.0''', '''    assert rank_ic(np.array([1., 2., 3., 4., 5.]), np.array([5., 4., 3., 2., 1.]), np.ones(5, bool)) == -1.0
    old_ranks = np.array([3.5, 1.0, 3.5, np.nan])
    assert np.array_equal(rank_average(np.array([3., 1., 3., np.nan])), old_ranks, equal_nan=True)'''))
for old, new in patches:
    count = s.count(old)
    if count != 1:
        raise SystemExit('PATCH MATCH ERROR count=%d for: %s' % (count, old[:100]))
    s = s.replace(old, new, 1)
p.write_text(s, encoding='utf-8')
print('patched', len(patches), 'blocks')