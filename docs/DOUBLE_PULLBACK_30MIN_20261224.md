# 底部红柱双回踩 · 30分钟监控（1223-v2 试行版）实施说明

规则依据：《底部红柱双回踩策略与30分钟监控规则_GPT_1223-v2.md》。
日线依据仍为《底部红柱双回踩策略与执行方案_GPT_试行版_20261223.md》及已通过五轮验收的全市场实现。

## 0. 与 20261223 试行版文档的差异

| 项目 | 20261223 试行版 | 1223-v2 | 本系统处理 |
| --- | --- | --- | --- |
| 日线 B 预警 / 首次 RQ / 低点抬高 / 回撤变浅 / 两次缩量 / 红柱谷底 / 19 日去重 / 前高剔除 | 定义 | 第5节“沿用 20261223 试行版”，文字无实质变化 | **保持不变**，不重算全市场历史信号 |
| 每日八次 30 分钟检查（10:00/10:30/11:00/11:30/13:30/14:00/14:30/15:00） | 无 | 新增第1节 | **新增** |
| 盘中等级 E/D/A/B/C（按优先级取首个）与“待核” | 无 | 新增第2节 | **新增**；E>D>A>B>C，数据缺失标待核 |
| 盘前价格区间（L2、1.02×S19÷18.98 向上取档；S4÷4 与此前 15 日最高价向下取档；与涨跌停范围取交集） | 无 | 新增第3节 | **新增**；`intraday.compute_premarket_values` |
| 全天量上限（t−12..t−3 日均量×3 − t−2 − t−1）与剩余可成交量 | 无 | 新增第3节 | **新增**；手，保留完整精度 |
| 全天量估计（前 5 个完整交易日同时点累计量占比中位数） | 无 | 新增第4节 | **新增**；样本不足/分母无效标待估，暂不评 A |
| 转强三项（价格结构、30 分钟 MACD 柱值改善、分时均价） | 无 | 新增第4节 | **新增**；相对强度、板块共振只作备注 |
| 数据口径/缺失处理、行情源漏报先待核 | 简略 | 第5节明确 | 日线引擎原有健康检查/日历缺口保护保留；30 分钟缺失标待核 |
| 2020 年末固定 3,013 只沪深主板名单、31/30 分组门槛 | 固定名单 | 第5-6节仍沿用固定名单表述 | **按用户确认保持当前全市场沪深北动态分母与 1% 未取整门槛**，不切回 3,013 |
| 次日开盘模拟、五份资金轮转、启动/站稳复盘 | 第4-5节 | 第6节浓缩沿用 | **首版不做模拟交易/资金轮转/回测/自动下单**（按用户确认） |
| 回测统计/月度评估/版本管理等 | 第6-7节 | 删减为验证范围 | 不实现回测统计；保留版本/修订标记 |
| 盘前示例 12/22→12/23（61 只观察、7 只可监控） | 无 | 新增第7节 | 公式已按示例值验证；名单为示例口径，当前全市场 12-22 观察 102 只、盘前可监控 21 只 |

## 1. 模块与产物

| 位置 | 作用 |
| --- | --- |
| `app/double_pullback/intraday.py` | 纯规则：盘前区间/量上限、涨跌停交集、量能估计、30 分钟/暂算日线 MACD、VWAP、E/D/A/B/C/待核评级与 Markdown 渲染 |
| `app/double_pullback/intraday_engine.py` | 数据装载（dp_source.duckdb + live_30m.parquet + Tushare 行业冻结）、盘前报告、盘中快照、grade change、industry breadth、latest/versions |
| `app/double_pullback/intraday_feishu.py` | 盘前/盘中飞书卡片（标题以「生存者报告」开头并带 `【底部红柱双回踩·30分钟监控】` 指标标签，如 `…盘前 12-24`、`…15:00 12-23`，深链到生存者页 30 分钟监控） |
| `tools/run_double_pullback_intraday.py` | CLI：`--premarket` / `--snapshot HH:MM` / `--backfill` / `--dry-run-card` |
| `app/survivor_api.py` | `/api/survivor/*?indicator=double_pullback_intraday`（latest/dates/slots/slot/export/stock） |
| `app/static/survivor.html` + `dp_intraday_monitor.js` | 生存者页顶部第三个指标标签「30分钟监控」 |
| 工作台 `service/intraday_monitor_reports.py` + `api_routes/daily_indicators.py` + `web/static/wb_intraday_monitor.js` | `/api/v1/daily-indicators/intraday/*` 只读接口与「跟踪→30分钟监控」子页签 |
| `app/daily_live_job.py` | 调度钩子 `_maybe_run_dp_intraday`：盘前生成 + 按 `live_30m_meta` 补齐缺失时点；独立于原报告/模拟盘/打包 |
| `survivor_report_v1/scripts/sr_feishu_push.py` | 支持 `--indicator double_pullback_intraday --slot PRE|HHMM`，事件绑定校验与独立开关 |

共享产物（默认在 `survivor_report_v1/indicators/double_pullback/intraday/`，可由 `BAZI_DP_INTRADAY_DIR` 覆盖）：

```
reports/premarket_YYYY-MM-DD.json / .md
reports/snapshot_YYYY-MM-DD_HHMM.json / .md    # 1000/1030/1100/1130/1330/1400/1430/1500
reports/latest.json / latest.md
data/versions.json
data/industry_YYYY-MM-DD.json                  # 盘前冻结的 Tushare stock_basic 行业映射
data/notify_state.json                         # 飞书入队补发状态
```

报告修订标记 `report_revision = "20261223-v2-r1"`，接口/工作台/推送均逐文件校验修订、指标身份、日期、时点与状态；Markdown 始终按合格 JSON 渲染。

## 2. 规则口径要点

- **监控对象**：上一交易日日线报告 `groups.observing`（状态 observing、未首次触发、剩余日数 ≥1）；若日报缺失且引擎状态恰为上一交易日，退回 state.observations（只取 observing）。今日新 B 预警仍只在收盘日线扫描。
- **价格口径**：历史收盘/最高与固定 L2 用复权因子折算到目标日价格口径（目标日因子可用优先，否则上一交易日因子）；涨跌停范围按板块（主板 10%、创业板/科创板 20%、北交所 30%、ST 主板 5%）近似并以分为单位四舍五入；区间向下/向上取档后取交集，上下限相等仍可观察。
- **量上限**：`mean(t−12..t−3) * 3 − vol(t−2) − vol(t−1)`，单位手；`≤0` 当日排除；累计量超过上限才 E（刚好用完仍符合）。
- **30 分钟累计量**：live_30m.parquet 的 volume 为股，换算 `/100` 为手；开盘集合竞价量计入首根、累计不重置。
- **预计全天量**：前 5 个完整交易日（各有 8 根 30m 柱）同一 h 时点 `累计量/全日量` 的中位数；今日累计股数 ÷ 中位数 → 股 → `/100` 手；不足 5 日或中位数无效 → `pending_estimate`，B 的缺项列“预计全天量待估”，不评 A；预计超量只阻止 A，不单独判 E。
- **D 风险**：本根 low < L2（记录是否收回）；放量下跌（本根 close < 上一根 close 或首根 close < open，且本根量 > 前 5 日同一根量中位数）；暂算日线红柱消失（昨日日线 MACD 状态代入一次最新价后 `2×(DIF−DEA) ≤ 0`）。
- **A 重点跟踪**：h≥2（首根不评 A）、收盘在区间内、预计量口径 ok 且预计全天量 ≤ 上限、价格结构（本根 low 与 close 均高于上一根；午后首根对比上午末根）、30 分钟 MACD 柱值严格高于上一根、收盘 ≥ 当日 VWAP。相对强度与行业上涨占比仅记录备注。
- **待核**：当前 30m 线缺失、前序 30m 缺失、MACD 历史不足、盘前关键日线缺失等；先补数据。
- **收盘复核**：盘中等级不改变日线失效/首次 RQ；日线引擎仍按收盘价独立判定，E 级若未失效未到期次日重新计算。

## 3. 数据口径与已知限制

- **30 分钟数据**：`slot88_full_market_v1/data/live_30m.parquet`（当前 2026-11-23 起 23 个交易日、4544 只）；MACD 需 ≥35 根，不足标待核。
- **VWAP**：数据源当前无 amount 字段时按典型价 `(H+L+C)/3 × volume` 估算；未来若 parquet 提供 amount 可直接切换（`compute_vwap(amount_available=True)`）。
- **相对强度**：本地暂无沪深300盘中基准数据，`benchmark_ret_pct`/`relative_strength_diff_pp` 为空，仅记录个股自昨收涨跌幅并注明原因；补齐基准源后可计算差值（仅备注，不影响评级）。
- **板块共振**：Tushare `stock_basic_all.json` 行业分组在盘前冻结到 `data/industry_YYYY-MM-DD.json`；用有效同业（有前收与当前 30m 收盘）上涨家数占比及与上一时点的变化。

## 4. 调度、飞书与开关

- 开关：
  - `BAZI_DOUBLE_PULLBACK=0`：停用全部双回踩（日线+30分钟）。
  - `BAZI_DP_INTRADAY=0`：只停 30 分钟监控。
  - `BAZI_DP_INTRADAY_FEISHU=1`：开启 30 分钟监控飞书（**默认 0 关闭**；同时要求 `BAZI_SURVIVOR_FEISHU!=0`、`BAZI_DP_FEISHU!=0`）。
  - `BAZI_DP_PACKAGE=0`（默认）/`BAZI_DP_INTRADAY_PACKAGE=0`（默认）：控制客户机更新包，保持既有 25 个日线双回踩文件口径不变。
- `daily_live_job` 循环：工作日 09:00–15:25 调用 `_maybe_run_dp_intraday`：
  - 当日盘前报告不存在时生成盘前（失败每 60 秒重试，不阻塞主链）；
  - 读取 `live_30m_meta.json`，当 `asof` 为当日且 `asof_time` 推进到检查时点后，按 10:00→15:00 顺序补齐缺失快照；
  - `_run_am_once` 增加 `sync_live_30m`，确保 11:30 收盘柱在午盘档可用；
  - 已有报告按修订/日期/时点校验幂等跳过；飞书入队成功/失败记入 `data/notify_state.json`，失败后续循环补发同一报告。
- 飞书事件：盘前 `report:double_pullback_intraday:<date>:PRE`；盘中 `report:double_pullback_intraday:<date>:<HHMM>`；发送前校验事件编号、日期、slot 与报告修订/类型/时点一致；暂停开关下消费端保留 pending 不发送。

## 5. 页面与只读 API

主仓 `indicator=double_pullback_intraday`：
`latest` / `dates` / `slots?date=` / `slot?date=&slot=PRE|1000...` / `stock?date=&slot=&code=` / `export?name=premarket_DATE.md|snapshot_DATE_HHMM.md|latest.md`。

工作台：
`GET /api/v1/daily-indicators/intraday` / `/dates` / `/slots?date=` / `/report?date=&slot=` / `/stock?date=&slot=&code=` / `/markdown?date=&slot=`。

两端页面均提供：日期/时点选择、A/D/B/C/待核/E 统计、等级变化、盘前区间与量上限、盘中明细、股票搜索（展开全部字段）、Markdown 下载。

## 6. 已生成数据与测试

- 2026-12-23 全量回放：盘前（全市场观察 102 只，可监控 21 只）+ 8 个时点快照（15:00：A 0 / D 8 / B 0 / C 3 / 待核 2 / E 89）；2026-12-24 盘前（观察 26 只，可监控 5 只）已生成在共享目录。
- 示例公式核对：12-22 收盘推算的 603089 正裕工业区间 8.51–8.65、量上限 31543.689 手、L2 8.30；002149 西部材料 31.24–31.36、量上限 287926.008 手、L2 30.00（与文档示例一致，量上限按本机原始数据全精度）。
- 测试：主仓 131 项（含 `test_double_pullback_intraday.py` 10 项及 API/调度/飞书/打包回归）、飞书离线 50 项、工作台 12 项，共 193 项通过。
- 日线归档 236 日 / 1,305,231 条诊断保持 0 异常；`verify_double_pullback.py --date latest` 通过；生产日更包仍 123 文件、`dp_status=disabled`。
