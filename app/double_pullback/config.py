"""底部红柱双回踩指标：常量、路径与运行参数（试行版 2026-12-23）。

规则依据：《底部红柱双回踩策略与执行方案》2026-12-23 试行版第一至第三章。
本模块只放配置，不参与计算；路径全部可用环境变量覆盖（沙箱验收用）。
"""
from __future__ import annotations

import os
from pathlib import Path

INDICATOR_ID = "double_pullback"
INDICATOR_NAME = "底部红柱双回踩"
RULES_VERSION = "20261223-trial"
# 报告数据修订标记：用于客户端/接口识别并隐藏旧错误包遗留报告（保留原件备查）
REPORT_REVISION = "20261223-r2"
SCHEMA_REPORT = "double_pullback_daily_report_v1"
SCHEMA_DIAGNOSIS = "double_pullback_diagnosis_v1"
SCHEMA_STATE = "double_pullback_state_v1"
SCHEMA_VERSION_INFO = "double_pullback_version_v1"

# 仓库 / 项目根：app/double_pullback/config.py → parents[2] 是 tengod 仓库根，
# parents[3] 是查询包根（AStock_History_Scan）。
REPO_ROOT = Path(__file__).resolve().parents[2]
OUTER_ROOT = Path(__file__).resolve().parents[3]

# 全市场复权日线数据底座（可由 BAZI_DP_DB 覆盖）
STORE_DB = Path(os.environ.get(
    "BAZI_DP_DB", str(OUTER_ROOT / "source_input" / "dp_source.duckdb")))

# 共享结果目录（发布端写、网页/工作台/客户机更新包只读）
INDICATOR_DIR = Path(os.environ.get(
    "BAZI_DP_INDICATOR_DIR",
    str(OUTER_ROOT / "survivor_report_v1" / "indicators" / INDICATOR_ID)))
REPORTS_DIR = INDICATOR_DIR / "reports"
DATA_DIR = INDICATOR_DIR / "data"
LOGS_DIR = INDICATOR_DIR / "logs"

# 原始数据源（只读）
PROJECT_ROOT = OUTER_ROOT
MIRROR_FORMAL = OUTER_ROOT / "source_mirror" / "正式源"
YEAR_ZIP_DIR = MIRROR_FORMAL / "全A日K_合并版"
LIVE_ZIP_DIR = OUTER_ROOT / "source_mirror_live"
NAS_SOURCE_DB = OUTER_ROOT / "source_input" / "nas_source.duckdb"
IDENTITY_DIR = MIRROR_FORMAL / "A股证券身份_tushare"
ADJ_FACTOR_PARQUET = (MIRROR_FORMAL / "A股复权因子_tushare全量"
                      / "adj_factor_all.parquet")
SESSIONS_CSV = OUTER_ROOT / "slot88_full_market_v1" / "data" / "market_sessions_ext.csv"

# Tushare 授权令牌：只从环境变量或本机令牌文件读取，绝不写进仓库/日志。
TUSHARE_TOKEN_FILE_CANDIDATES = (
    "/Volumes/workSSD/software development/私钥/.tushare_token",
    "/Volumes/workSSD/software development/Analysis-of-A-shares/凭证/.tushare_token",
)

# 规则阈值（与试行版逐条对应）
MIN_VALID_QUOTES = 120          # 至少 120 日有效报价
RECENT_CONTINUOUS_QUOTES = 60   # 最近 60 日连续有报价
BOTTOM_WINDOW = 20              # 近 20 日最低点 L0
BOTTOM_OFFSET_MIN = 14          # L0 须在 d 前第 14 至 19 日
BOTTOM_OFFSET_MAX = 19
BOTTOM_NEAR_RATIO = 1.05        # L0 不高于 60 日最低价的 1.05 倍
BOTTOM_DROP_MIN = 0.15          # 较 60 日见底前最高价下跌至少 15%
RED_BARS_MIN = 10               # MACD 连续正柱 10 至 20 根
RED_BARS_MAX = 20
REBOUND_WINDOW = 15             # 最近 15 日连续红柱区间
SWING_MIN = 0.03                # 峰谷单段涨跌至少 3%
CLOSE_ABOVE_L2_MIN = 0.01       # 预警日收盘至少为 L2 的 1.01 倍
VOL_SHRINK_MAX = 0.80           # 回踩均量 <= 上攻均量 * 80%
DEDUPE_SKIP_DAYS = 19           # 同股信号后跳过 19 个交易日
PRIOR_HIGH_DAYS = 15            # 前高过滤看此前 15 日最高价
OBSERVE_DAYS = 5                # d 到 d+5 共六次收盘
RQ_MA_SHORT = 5
RQ_MA_LONG = 20
RQ_MA20_PREMIUM = 1.02          # 20 日均价 * 1.02 <= 收盘价 <= 5 日均价
RQ_VOL_SHORT = 3
RQ_VOL_LONG = 10
DENSITY_WINDOW_DAYS = 5         # 判定日及此前四个交易日
DENSITY_THRESHOLD = 0.01        # 密度达到 1%

MACD_FAST = 12
MACD_SLOW = 26
MACD_SIGNAL = 9

# 首次启动/重建回放多少交易日以恢复去重/观察/五日密度状态
DEFAULT_REPLAY_TRADING_DAYS = 45
# 预热交易日数：覆盖 19 日去重窗口 + 5 日观察期 + 5 日密度窗口，预热日不发布报告
WARMUP_TRADING_DAYS = max(DENSITY_WINDOW_DAYS - 1, DEDUPE_SKIP_DAYS, OBSERVE_DAYS)
# 报告/诊断保留策略（历史文件按日归档，不主动删除；此值仅用于更新包最近 N 天）
PACKAGE_RECENT_REPORTS = 10


def ensure_dirs() -> None:
    for p in (REPORTS_DIR, DATA_DIR, LOGS_DIR):
        p.mkdir(parents=True, exist_ok=True)


def report_path(date_str: str) -> Path:
    return REPORTS_DIR / f"double_pullback_{date_str}.json"


def markdown_path(date_str: str) -> Path:
    return REPORTS_DIR / f"double_pullback_{date_str}.md"


def diagnosis_path(date_str: str) -> Path:
    return REPORTS_DIR / f"diagnosis_{date_str}.json"


def latest_json_path() -> Path:
    return REPORTS_DIR / "latest.json"


def latest_md_path() -> Path:
    return REPORTS_DIR / "latest.md"


def state_path() -> Path:
    return DATA_DIR / "state.json"


def health_path() -> Path:
    return DATA_DIR / "data_health.json"


def versions_path() -> Path:
    return DATA_DIR / "versions.json"
