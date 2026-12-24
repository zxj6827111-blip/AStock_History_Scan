# 底部红柱双回踩指标（全市场日终版）实施说明

规则依据：`底部红柱双回踩策略与执行方案_GPT_试行版_20261223.md` 第一至第三章。
> 2026-12-24 起新增 30 分钟监控（1223-v2）：见 `docs/DOUBLE_PULLBACK_30MIN_20261224.md`；日线规则/归档口径不变。
首版范围：**B 预警 → 观察（d..d+5）→ 首次 RQ → 主组/对照组 → 每日 JSON/Markdown/诊断 → 飞书独立卡片**。
不包含模拟买卖、资金轮转、收益回测与自动下单。

## 1. 模块位置

| 位置 | 作用 |
|---|---|
| `app/double_pullback/config.py` | 规则阈值、路径（`BAZI_DP_DB` / `BAZI_DP_INDICATOR_DIR` 可覆盖） |
| `app/double_pullback/store.py` | 全市场复权日线数据底座（DuckDB）构建/增量/健康检查 |
| `app/double_pullback/rules.py` | 纯规则（B 预警、失效、首次 RQ、密度分组），可单测 |
| `app/double_pullback/engine.py` | 状态机（19 日去重、前高剔除、观察、分组、回放/增量） |
| `app/double_pullback/report.py` | 日报 JSON/Markdown、个股诊断、latest、版本信息 |
| `app/double_pullback/feishu.py` | 双回踩飞书卡片（复用原群机器人与补发机制） |
| `tools/dp_build_store.py` | 数据底座 CLI |
| `tools/run_double_pullback.py` | 日终计算/回放/诊断/卡片预览 CLI |
| `tools/verify_double_pullback.py` | 真实数据验收 + 回放/增量一致性检查 |
| `app/survivor_api.py` | `/api/survivor/*` 多指标只读接口 |
| `app/static/survivor.html` + `double_pullback.js` | 生存者日报页顶部指标切换与双回踩页 |
| `app/daily_live_job.py` | 19:05 日终成功后的独立挂点 `_run_double_pullback_report` |
| `survivor_report_v1/scripts/sr_feishu_push.py` | `--indicator double_pullback` 事件与卡片发送 |
| `scripts/build_update_package.py` + `tools/client_update.py` | 日报/诊断/版本纳入客户机更新包 |

运行产物默认在共享目录：

```
survivor_report_v1/indicators/double_pullback/
  reports/double_pullback_YYYY-MM-DD.json / .md
  reports/diagnosis_YYYY-MM-DD.json          # 含全市场逐股未通过原因（每个交易日一份；更新包只带最近 2 日+当日）
  reports/latest.json / latest.md
  data/state.json                            # 去重/观察/每日新增预警计数
  data/data_health.json
  data/versions.json
```

## 2. 数据底座

内部规则判定与跨日状态（含观察期 L2）统一使用**后复权 hfq**（`原始价 × 当日原始复权因子`），
展示时按**报告日锚点**换算为前复权（`原始价 × 复权因子 ÷ 报告日复权因子`）；成交量用原始手数。
复权因子缺失不再沿用历史值或补 `1.0`，而是置空并由严格健康检查阻断计算。
`dp_source.duckdb` 表：`bars / factors / st_daily / st_coverage / suspension / suspend_coverage /
names / securities / calendar / meta`。

```bash
cd bazi_month_relation_tengod_dev_v1
PY="<含 duckdb/pandas/numpy 的解释器，如 quality-py311>"
PYTHONPATH=/Users/zhangxingjin/.local/share/stock-analyzer/quality-py311/lib/python3.11/site-packages \
  "$PY" tools/dp_build_store.py --rebuild     # 全量重建（约 1 分钟）
PYTHONPATH=... "$PY" tools/dp_build_store.py --update      # 每日增量（约 5 秒）
PYTHONPATH=... "$PY" tools/dp_build_store.py --health      # 数据健康检查
```

数据来源：原始日线包（`source_mirror/正式源/全A日K_合并版/{年}.zip`；当年优先 `source_mirror_live/{年}.zip`，
按目标交易日/年份动态选择，不写死年份）、
复权因子 parquet、ST/证券身份/名称 parquet；缺失的最近交易日通过已授权的 Tushare 接口增量补齐
（`trade_cal / stock_basic / namechange / stock_st / adj_factor`；令牌只从环境变量 `TUSHARE_TOKEN`
或本机令牌文件读取，缓存于 `source_input/dp_tushare_cache/`，不写日志/不进仓库）。

2026-12-22 对账结论：行情包 5,575 行；就绪记录 5,564 = 5,575 − 11 只新上市/空心股
（`nightly_data_ready.json.index.hollow_symbols`）；在市 A 股名单 5,583 只（其中 8 只停牌无行情）。
全市场密度分母取判定日在市 A 股名单数（含 ST、停牌）。

## 3. 每日运行

```bash
# 日终（调度挂点实际调用：--asof <target> --update-data）
PYTHONPATH=... "$PY" tools/run_double_pullback.py --asof 2026-12-22 --update-data
# 历史回放（重建状态并逐日生成日报）
PYTHONPATH=... "$PY" tools/run_double_pullback.py --asof 2026-12-22 --rebuild --replay-from 2026-01-05
# 单只诊断 / 卡片预览
PYTHONPATH=... "$PY" tools/run_double_pullback.py --diagnose 000001.SZ --date 2026-12-22
PYTHONPATH=... "$PY" tools/run_double_pullback.py --dry-run-card --asof 2026-12-22
```

- 状态原子落盘，重启/跨月/跨年连续；首次回放/重建向前多处理 **19 个交易日预热**（覆盖 19 日去重 +
  5 日观察 + 5 日密度窗口），只补状态、不发布预热日报/诊断；预热期内已解决的未决分组不留存，
  预热起点产生、窗口落在预热前的未决分组按预热产物清理；正式交易日的未决分组保留并在计数恢复后补齐。
- 数据健康（整改）：逐日核对在市名单 vs 行情 vs 停牌凭据（`suspend_d`）、ST 逐日覆盖（`st_coverage`）、
  原始复权因子缺口（逐日回填，缺口不为 0 即判不完整）、重复/额外行情、OHLC、成交量与交易日历；
  不再用 85% 覆盖率或「缺报价即停牌」推定。就绪记录按交易日冻结（`source_input/dp_readiness/ready_<date>.json`）。
- 交易日历缺口保护（第二轮复查）：引擎在推进前预检本次增量/回放区间及历史依赖窗口（约 120 个交易日）
  中所有有行情的日期是否都在 `calendar` 里；发现缺失立即返回 `status=incomplete` 并报明缺失日期，
  不写日报、不推进状态（`data_health` 也做近 120 自然日缺口检查）。状态日不在日历、回放起始日不在日历
  同样暂停；正常休市日无行情不会误报。补齐日历后从原状态重试结果与完整对照一致。
- 年度包按目标交易日/年份动态选择（live 优先、年度包兜底）；跨年或长时间停跑时按缺口年份合并补日。
- 数据不完整（行情数不足、ST 未更新到判定日、复权因子/成交量缺失、非交易日）→ 返回 `status=incomplete`，
  **不推进状态、不写正常日报**；调度侧发红色故障卡，下一次重试自愈。
- 去重（2026-12-23 整改）：持久保存同股「最后一次被采纳的触发日」（新增 B 与前高剔除都占用），
  按已过的市场交易日计数，间隔 1..19 个交易日跳过、第 20 日才可再次触发；只依赖已经过的历史日历，
  不读取未来日历、日历缺失时暂停。跳过的日子不延长窗口，也不会覆盖已有观察记录（预警日/L2/到期日不变）。
- 复权（整改）：内部判定与跨日状态（尤其观察期 L2）统一用后复权 hfq（原始价 × 原因子），
  不随新除权的前复权锚点变化；展示按报告日当天锚点换算为前复权价。内部 L2 保留未取整精度。
- 首次 RQ 当天锁定主组（判定日及此前四个交易日新增 B 数 ÷ 判定日在市 A 股数 ≥ 1%）或对照组，之后不换组；
  缺少五日计数时暂停分组（`first_rq_pending`），补齐后重试。

## 4. 调度与飞书

- `app/daily_live_job.py`：`_run_once()` 在 `_run_survivor_report(..., "PM")` 之后、打包之前调用
  `_run_double_pullback_report(root, log_path, target, "PM")`；`AM/INTRADAY` 不跑。
  独立开关 `BAZI_DOUBLE_PULLBACK=0`；新指标任何失败只记日志/发故障卡，不阻塞原报告、模拟盘与打包。
- 飞书复用 `survivor_report_v1/scripts/sr_feishu_push.py`：
  - 报告事件 `report:double_pullback:<交易日>`，故障事件 `failure:double_pullback:<交易日>`；
  - 按指标 ID + 交易日去重：重启、重复生成、历史回放不会重复发送；每日零命中仍发蓝色卡；
  - 卡片标题以「生存者报告」开头（命中现有群机器人关键词），紧跟指标标签
    `【底部红柱双回踩】`（如 `生存者报告｜【底部红柱双回踩】日终 12-23`；
    故障卡为 `…【底部红柱双回踩】生成失败 12-23`）；原 MACD & MTM 卡片标题统一加
    `【MACD & MTM】` 前缀，30 分钟监控卡片加 `【底部红柱双回踩·30分钟监控】`；
    按钮进入 `/survivor?indicator=double_pullback&date=YYYY-MM-DD`；
  - 手工预览：`python3 sr_feishu_push.py --dry-run --indicator double_pullback --report <json>`；
  - 全局禁用飞书仍用 `BAZI_SURVIVOR_FEISHU=0`。
  - 通知可靠性（第二轮复查 + 第三轮加固）：`daily_live_job` 分开持久化 `dp_done`（计算完成）、
    `dp_enqueued`（收件箱入队回执确认）、`dp_sent`/`dp_send_status`（发送结果回写）、
    `dp_feishu_disabled`（主动禁用单列）。计算成功但入队子进程非零/超时/返回非 JSON/
    `ok=false`/`skipped` 时 `dp_enqueued=false` 且记录 `dp_last_error`，后续档位仅补入队
    同一报告（不重算、不重打包、不重复发卡）；**入队回执必须带非空且精确等于目标事件键的
    `event_id`（`report:double_pullback:<目标交易日>`；故障卡为 `failure:...`），缺号/空串/
    错号/前后带空格一律判失败并保留重试，不再自动填入预期值**。生成器必须同时返回完整合法的
    `built_at`、`asof_date`、`status`（`ok`/`skipped`），与报告 JSON `asof_date`（完整 10 位日期，
    不接受截断或后缀）三者精确一致且报告 `status=ok`；缺字段/错日报告在入队前直接拒绝并按目标日
    重试（避免把昨日报告补入当日）；仅入队失败时补发前同样校验待补报告日期。正常报告入队只写
    `dp_event_id`，故障事件编号仅在故障卡实际入队时写入 `dp_failure_event_id`。
    新增独立开关 `BAZI_DP_FEISHU=0`：仅停用双回踩通知（计算/日报照常，状态记 `dp_feishu_disabled`），
    不影响原 MACD&MTM 的日常推送；**消费端也跳过既有双回踩待发事件并保留 pending（不发送、不标错），
    生产端手动入队同样返回 disabled**；试运行可用它隔离新指标通知。重试档位固定为 4 档
    （19:05/19:40/20:20/21:00），21:40 只是查询时刻、不配置第五档。
    计算+入队完成后重启幂等等待，发送由飞书持久队列重试。
  - 报告绑定校验（第五轮加固）：`engine.run` 幂等复用已有日报时必须核验
    `report_revision`/`indicator_id`/`asof_date`/`status`，旧版或不合格报告返回
    `status=invalid_report`（不返回其名单/计数，保留原件要求 `--rebuild` 修复）；
    `daily_live_job` 的生成校验与补发校验同样要求当前修订标记与指标身份；
    `sr_feishu_push.py` 在手动入队前和实际构卡发送前都核验事件编号、`indicator_date`、
    `built_at` 与报告修订/指标/日期/状态完全绑定——旧版、错日、缺文件或待发期间内容
    被替换时禁止发送正常卡，事件写入 `error` 并保留原因，修复后重新入队同一事件键会
    重置为 `pending` 并可正常发送一次；正常事件仍按事件键去重。

## 5. 只读 API（`/api/survivor/`）

省略 `indicator` 或 `indicator=macd_mtm` 保持旧行为；新指标 `indicator=double_pullback`：

| 接口 | 说明 |
|---|---|
| `GET /api/survivor/indicators` | 指标列表（id/name/frequency/default） |
| `GET /api/survivor/latest?indicator=double_pullback` | 最新日终日报 |
| `GET /api/survivor/dates?indicator=double_pullback` | 有报告的交易日（降序） |
| `GET /api/survivor/slots?indicator=double_pullback&date=` | 当日档位（每日一份 PM） |
| `GET /api/survivor/slot?indicator=double_pullback&date=` | 指定日期日报 |
| `GET /api/survivor/export?indicator=double_pullback&name=latest.md` | 下载 Markdown（也支持 `double_pullback_YYYY-MM-DD.md`） |
| `GET /api/survivor/stock?indicator=double_pullback&date=&code=` | 个股命中/未命中诊断（代码精确/前缀或名称子串） |

## 6. 页面

- 生存者日报（`/survivor`）：顶部新增 `[ MACD & MTM ] [ 底部红柱双回踩 ]` 标签，默认原指标；
  `?indicator=double_pullback&date=` 直达双回踩日期页。双回踩页含核心指标、五日密度、
  首次 RQ 主组/对照组、今日新增预警、持续观察、今日失效及过期、个股搜索诊断。
- A 股研究工作台：`跟踪` 栏目新增 `日线指标报告` 子页签；后端只读共享目录，不重复计算/推送，
  接口为 `/api/v1/daily-indicators/*`。
- 失败恢复与已终止显示（第二轮 + 第三轮复查）：两端日期加载失败时把选择框回退到上一个有效日期
  （保留原报告/查询/地址一致），并在途响应按序号丢弃；**日期列表接口刷新失败时保留上次有效
  列表与当前已加载日报日期（无缓存时至少保留当前日报日），不清空选择框、不显示“暂无报告”，
  在日期框旁提示“日期列表刷新失败（已保留上次列表）”并提供“重试”按钮**。
  已失效、过期、首次 RQ 以及**同日新增 B 并立即首次 RQ**等实际终态记录 `remaining_days=null`
  （按记录真实 `status`/终态判定，不再只看分组分类），两端摘要/展开详情显示“判定日期”或
  “已结束”，诊断保持 `remaining_days=null`；2026-12-23 已对 30 个交易日共 56 条此类归档记录
  定向修复（只清空剩余天数，不改新增 594 / 首次 RQ 166 等任何名单和计数）。
  旧版无修订标记报告在生存者 API 与工作台服务层逐件拒绝展示。JS 缓存版本升到
  `survivor.js 2.9.2` / `double_pullback.js 1.0.2` / `daily_indicator.js 1.0.2`。

## 7. 客户机更新包

`scripts/build_update_package.py`：仅当目标交易日（包日期）双回踩报告 JSON 的 `asof_date`/`status=ok`
与目标日一致、且 `latest.json` 也指向该日时，才纳入最近 10 个交易日日报（JSON/MD）、最近 2 日诊断、
`latest.*` 与 `data/versions.json`；过期或不一致报告被剔除并在 manifest `dp_status` 标注 `stale`，
绝不冒充当日结果，原 MACD&MTM 照常独立打包。
**整改/试运行期默认 `BAZI_DP_PACKAGE=0`（不带任何双回踩文件）**，连续 5 个真实交易日试运行通过后
显式设置 `BAZI_DP_PACKAGE=1` 才随客户机发布。`tools/client_update.py` 允许前缀
`survivor_report_v1/indicators/`。

外层两个不在 git 的脚本已保留可回退副本（均为接入双回踩前的版本）：
`survivor_report_v1/scripts/sr_feishu_push.py.bak_pre_dp_20261223`（回退副本
`0f6ccea0…6bc64f90`）与 `scripts/build_update_package.py.bak_pre_dp_20261223`；同目录
`*.bak_20261223_after_dp_initial` 为接入后中间版本，不能当作回退副本。回退时用 `cp` 覆盖回原文件名
即可，旧 MACD&MTM 行为不受影响。

**旧错误/混存文件退出默认展示（第二轮 + 第三轮复查）**：新生成报告/诊断/版本信息带
`report_revision = "20261223-r2"`。`tools/client_update.py` 应用更新包后逐文件检查活动目录：
若没有任何合格 r2 日报则整目录移入 `survivor_report_v1/indicators/_quarantine_bad_dp/<日期>/`；
若存在合格日报但混有旧文件，则只移走无标记/日期错配/内容不一致的日报及其配对 Markdown、
诊断和 `latest.json`/`latest.md`，**合格 r2 文件保留，原件保留不删除**。
生存者 API / 工作台服务改为**逐文件校验**（修订标记、`status=ok`、`asof_date` 与文件名/请求日
一致）；诊断必须带 `count`、`universe_count`、`stocks`，三者一致且与对应日报在市数一致。
**Markdown 一律以合格 JSON 为准重新渲染**（主仓 API 调用 `report.render_markdown`，工作台服务内置
同一渲染器逐字节校验），旧版/被替换的 `.md` 即使留在磁盘也不会进入下载；`latest` 始终取最新合格
日报，`latest.md` 同样由该日报渲染。`tools/client_update.py` 发现 Markdown 与合格 JSON 渲染不一致
或缺失时，先把旧 `.md` 移入隔离区保留原件，再按 JSON 自动重写正确 Markdown。
外层 `scripts/build_update_package.py` 同样逐文件校验并拒绝混存源：Markdown 与合格 JSON 不一致/缺失
时按 JSON 自动纠正后再打包；**应有交易日窗口由现存日报自带的 `density.window` 交易日链与可核实
归档起点（最早现存日报日）推导，逐日核验最近 10 个应有交易日日报及最后两个应有交易日诊断**，
不得用更早日期补足数量；目标日/`latest`/任一应有日报缺失/末两日诊断缺失或字段不全
（含 `count`/`universe_count`/`stocks`/在市数不符）/versions 不合格时 `dp_status=invalid`、
当日不纳入任何双回踩文件并在 `invalid_files` 列出缺件日期。个股诊断接口（主仓与工作台）必须以
同日合格日报及有效在市数为前提，孤立诊断或缺少在市数的日期均返回不可用；客户端更新器对合格
Markdown 缺失（含完全缺失的 `latest.md`）会按最新合格日报自动补建，旧文件先隔离保留原件。
验收脚本 `verify_double_pullback.py` 的归档回放窗口逐日要求归档日报与诊断都存在，缺日明确列出日期。
复验：正常样本 25 个双回踩文件、整日缺 22 日报告/诊断或仅缺 18 日整套文件均 `invalid`/0 文件；
仅缺 22 日日报时 `archive_matches_replay` 自身失败并列出 22 日；孤立诊断/缺 paired 日报查询不可用；
`latest.md` 缺失自动补建；旧 Markdown 混入仍正确恢复为 11 只。

## 8. 测试与验收

```bash
# 规则/引擎/数据底座/API/飞书/挂点/打包/旧回归（共 118 项；另飞书 49、工作台 9）
PYTHONPATH=<quality-py311 site-packages> "$PY" -m unittest \
  tests.test_double_pullback_rules tests.test_double_pullback_engine \
  tests.test_double_pullback_store tests.test_double_pullback_api \
  tests.test_double_pullback_feishu tests.test_double_pullback_job \
  tests.test_double_pullback_package tests.test_survivor_api \
  tests.test_survivor_job tests.test_client_update_skip tests.test_paper_package

# 真实数据验收（整改增强）：
#   严格数据健康 + 交易日绑定就绪对账 + 独立预期逐日对照（16 日）
#   + 375 条去重反例 + 41 条首次 RQ 差异 + 复核点名反例
#   + 实际归档完整性（计数/明细/密度/诊断/latest 指针/字节一致/终态不得残留剩余天数）
#   + 诊断逐行核对：声明数=明细数=在市名单、代码集合一致、观察/失效/过期/首次 RQ 名单及
#     状态/分组/失效依据与日报交叉一致（删行、等量换错代码、状态错配均报日期+对象并非零）
#   + 连续 5 日逐日增量 vs 全量回放 + 实际归档 vs 新回放逐日比对（日报核心字段 + 诊断逐只；
#     窗口内每一天都必须有诊断文件，缺日列出日期并判定不完整，不再只统计存在文件数）
#     + 产物存在性
PYTHONPATH=<quality-py311 site-packages>:. "$PY" tools/verify_double_pullback.py --date 2026-12-22
# 独立预期/反例夹具：tests/fixtures/dp_expected_daily_2026-12.csv
#     tests/fixtures/dp_dedupe_counterexamples.csv、tests/fixtures/dp_first_rq_diff.csv
```

已覆盖边界：成交量比例 80% 通过 / 81% 失败、两次回撤相等失败、红柱谷底相等失败、
19 日去重（含跨年）、第 5 日首次触发、暂停分组、停牌/缺报价失效、转 ST 失效、
除权复权连续性、1% 密度分组边界（55/5575 对照、56/5575 主组、55/5500 主组、30/3013 对照、31/3013 主组）。
