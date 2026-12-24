"""全市场复权日线数据底座（DuckDB）。

数据来源（均只读/已有授权）：
  - 历史/当年原始日线包：source_mirror/正式源/全A日K_合并版/<年>.zip；当年优先用
    source_mirror_live/<年>.zip（每晚刷新，含最新交易日）——提供 OHLC、原始成交量。
  - 复权因子：source_mirror/正式源/A股复权因子_tushare全量/adj_factor_all.parquet，
    缺失的最近交易日通过 Tushare adj_factor 增量补齐。
  - 证券身份/名称：stock_basic_all.parquet + Tushare stock_basic/namechange。
  - ST：st_daily.parquet + Tushare stock_st 逐日补齐。
  - 交易日历：market_sessions_ext.csv + Tushare trade_cal。

产物表（dp_source.duckdb）：
  bars(code, date, open, high, low, close, volume, amount, adj_factor)
  factors(code, date, adj_factor)
  st_daily(code, date, name)
  names(code, start_date, end_date, name)
  securities(code, name, list_date, delist_date, market, list_status)
  calendar(date)
  meta(k, v)

用法：
  python tools/dp_build_store.py --rebuild      # 全量重建（约数分钟）
  python tools/dp_build_store.py --update       # 增量刷新到最新交易日
  python tools/dp_build_store.py --health       # 只做数据健康检查
"""
from __future__ import annotations

import json
import shutil
import tempfile
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config as C
from . import tushare_source as TS

try:
    import duckdb
except ImportError:  # pragma: no cover
    duckdb = None

BJT = timezone(timedelta(hours=8))
CACHE_DIR = C.OUTER_ROOT / "source_input" / "dp_tushare_cache"

BAR_COLUMNS = "code, datetime, open, high, low, close, volume, amount"
CSV_HEADER = ("code,datetime,open,high,low,close,pre_close,change,pct_chg,"
              "volume,amount,turnover,turnover_free,volume_ratio,pe,pe_ttm,"
              "pb,ps,ps_ttm,dv_yield,dv_ttm,total_share,float_share,free_share,"
              "total_mv,circ_mv")


def _now() -> str:
    return datetime.now(BJT).strftime("%Y-%m-%dT%H:%M:%S+08:00")


def _norm_date(s) -> str:
    s = str(s or "").strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s[:10]


def _require_duckdb():
    if duckdb is None:
        raise RuntimeError("当前 Python 环境缺少 duckdb（需用 quality-py311 解释器）")


def _read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


write_json = _write_json


def _cached(name: str, fn, force: bool = False, max_age: float | None = None):
    """读 Tushare 缓存；max_age（秒）到期自动刷新（证券主档/名称变更按天刷新）。"""
    path = CACHE_DIR / f"{name}.json"
    if path.is_file() and not force:
        fresh = True
        if max_age is not None:
            try:
                fresh = (time.time() - path.stat().st_mtime) <= max_age
            except OSError:
                fresh = False
        if fresh:
            try:
                return _read_json(path)
            except (OSError, ValueError):
                pass
    data = fn()
    _write_json(path, data)
    return data


def _zip_for_year(year: int) -> Path | None:
    """按目标年份选行情包：优先每晚刷新的 live 包，其次冻结年度包；不写死 2026。"""
    for base in (C.LIVE_ZIP_DIR, C.YEAR_ZIP_DIR):
        p = base / f"{year}.zip"
        if p.is_file():
            return p
    return None


def _available_zip_years() -> list[int]:
    years = set()
    for base in (C.LIVE_ZIP_DIR, C.YEAR_ZIP_DIR):
        if base.is_dir():
            for p in base.glob("*.zip"):
                try:
                    years.add(int(p.stem))
                except ValueError:
                    continue
    return sorted(years)


def _consolidate_years_csv(out_csv: Path, years: list[int]) -> int:
    """把指定年份的 zip 原始日线合并成一个只含所需列的临时 CSV（跳过重复表头）。"""
    zips: list[tuple[Path, str]] = []
    for year in years:
        p = _zip_for_year(year)
        if p is not None:
            zips.append((p, str(year)))
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    n_members = 0
    with out_csv.open("wb") as out:
        out.write((CSV_HEADER + "\n").encode("utf-8"))
        for zp, year in zips:
            try:
                with zipfile.ZipFile(zp) as zf:
                    for name in zf.namelist():
                        if not name.endswith(".csv"):
                            continue
                        with zf.open(name) as f:
                            data = f.read()
                        nl = data.find(b"\n")
                        if nl < 0:
                            continue
                        out.write(data[nl + 1:])
                        n_members += 1
            except (OSError, zipfile.BadZipFile):
                continue
    return n_members


def _extract_consolidated_csv(out_csv: Path) -> int:
    """全量重建：合并 1990 至当前/可用最大年份的全部年度包。"""
    max_year = max([datetime.now(BJT).year] + _available_zip_years())
    return _consolidate_years_csv(out_csv, list(range(1990, max_year + 1)))


def _connect(path: Path, read_only: bool = False):
    _require_duckdb()
    return duckdb.connect(str(path), read_only=read_only)


def _create_schema(con) -> None:
    con.execute("""
        CREATE TABLE IF NOT EXISTS bars(
            code VARCHAR, date VARCHAR, open DOUBLE, high DOUBLE, low DOUBLE,
            close DOUBLE, volume DOUBLE, amount DOUBLE, adj_factor DOUBLE)""")
    con.execute("CREATE TABLE IF NOT EXISTS factors(code VARCHAR, date VARCHAR, adj_factor DOUBLE)")
    con.execute("CREATE TABLE IF NOT EXISTS st_daily(code VARCHAR, date VARCHAR, name VARCHAR)")
    con.execute("CREATE TABLE IF NOT EXISTS st_coverage(date VARCHAR)")
    con.execute("CREATE TABLE IF NOT EXISTS suspension(code VARCHAR, date VARCHAR, type VARCHAR)")
    con.execute("CREATE TABLE IF NOT EXISTS suspend_coverage(date VARCHAR)")
    con.execute("CREATE TABLE IF NOT EXISTS names(code VARCHAR, start_date VARCHAR, "
                "end_date VARCHAR, name VARCHAR)")
    con.execute("CREATE TABLE IF NOT EXISTS securities(code VARCHAR, name VARCHAR, "
                "list_date VARCHAR, delist_date VARCHAR, market VARCHAR, list_status VARCHAR)")
    con.execute("CREATE TABLE IF NOT EXISTS calendar(date VARCHAR)")
    con.execute("CREATE TABLE IF NOT EXISTS meta(k VARCHAR, v VARCHAR)")


def _load_old_static(con) -> None:
    """从既有冻结源装载因子/ST/名称/证券/日历（不联网）。"""
    # 复权因子
    if C.ADJ_FACTOR_PARQUET.is_file():
        con.execute("""
            INSERT INTO factors
            SELECT ts_code, replace(trade_date, '-', '')::VARCHAR,
                   CAST(adj_factor AS DOUBLE)
            FROM read_parquet(?)
        """, [str(C.ADJ_FACTOR_PARQUET)])
        # 上面的日期规范成 YYYY-MM-DD
        con.execute("""
            UPDATE factors SET date = substr(date,1,4)||'-'||substr(date,5,2)||'-'||substr(date,7,2)
            WHERE length(date)=8 AND date NOT LIKE '%-%'
        """)
    # ST 日表
    st_path = C.IDENTITY_DIR / "st_daily.parquet"
    if st_path.is_file():
        con.execute("""
            INSERT INTO st_daily
            SELECT ts_code, replace(trade_date, '-', ''), security_name
            FROM read_parquet(?) WHERE is_st = 1
        """, [str(st_path)])
        con.execute("""
            UPDATE st_daily SET date = substr(date,1,4)||'-'||substr(date,5,2)||'-'||substr(date,7,2)
            WHERE length(date)=8 AND date NOT LIKE '%-%'
        """)
    # ST 覆盖日期：st_daily 每个交易日都有 ST 行；缺覆盖日的交易日健康检查会拒绝
    con.execute("INSERT INTO st_coverage SELECT DISTINCT date FROM st_daily WHERE date IS NOT NULL")
    # 停牌日表（历史冻结到 2026-10-14；之后的由 Tushare suspend_d 逐日补齐）
    _load_suspension_parquet(con)
    # 名称区间
    ns_path = C.IDENTITY_DIR / "name_spans.parquet"
    if ns_path.is_file():
        con.execute("""
            INSERT INTO names
            SELECT ts_code, start_date, end_date_effective, name FROM read_parquet(?)
        """, [str(ns_path)])
        con.execute("""
            UPDATE names SET end_date = '9999-12-31' WHERE end_date IS NULL OR end_date = ''
        """)
        con.execute("""
            UPDATE names SET end_date = substr(end_date,1,4)||'-'||substr(end_date,5,2)||'-'||substr(end_date,7,2)
            WHERE length(end_date)=8 AND end_date NOT LIKE '%-%'
        """)
        con.execute("""
            UPDATE names SET start_date = substr(start_date,1,4)||'-'||substr(start_date,5,2)||'-'||substr(start_date,7,2)
            WHERE length(start_date)=8 AND start_date NOT LIKE '%-%'
        """)
    # 证券主档（旧快照）
    sb_path = C.IDENTITY_DIR / "stock_basic_all.parquet"
    if sb_path.is_file():
        con.execute("""
            INSERT INTO securities
            SELECT ts_code, name, list_date, delist_date, market, list_status
            FROM read_parquet(?)
        """, [str(sb_path)])
        _normalize_security_dates(con)
    # 交易日历（现有扩展日历）
    if C.SESSIONS_CSV.is_file():
        con.execute("""
            INSERT INTO calendar
            SELECT DISTINCT date FROM read_csv(?, header=true, columns={'date':'VARCHAR',
                'month_id':'VARCHAR','mn':'VARCHAR','mkt':'VARCHAR'})
        """, [str(C.SESSIONS_CSV)])


def _load_suspension_parquet(con) -> None:
    sus_path = C.MIRROR_FORMAL / "A股停复牌_tushare" / "suspend_d.parquet"
    if not sus_path.is_file():
        return
    con.execute("""
        INSERT INTO suspension
        SELECT ts_code, replace(trade_date, '-', ''), coalesce(suspend_type, 'S')
        FROM read_parquet(?)
    """, [str(sus_path)])
    con.execute("""
        UPDATE suspension SET date = substr(date,1,4)||'-'||substr(date,5,2)||'-'||substr(date,7,2)
        WHERE length(date)=8 AND date NOT LIKE '%-%'
    """)
    con.execute("INSERT INTO suspend_coverage SELECT DISTINCT date FROM suspension WHERE date IS NOT NULL")


def _ensure_reference_tables(con) -> None:
    """已有库增量升级：补齐 st_coverage / suspension / suspend_coverage。"""
    n = con.execute("SELECT count(*) FROM st_coverage").fetchone()[0]
    if not n:
        con.execute("INSERT INTO st_coverage SELECT DISTINCT date FROM st_daily WHERE date IS NOT NULL")
    n = con.execute("SELECT count(*) FROM suspension").fetchone()[0]
    if not n:
        _load_suspension_parquet(con)
    else:
        n_cov = con.execute("SELECT count(*) FROM suspend_coverage").fetchone()[0]
        if not n_cov:
            con.execute("INSERT INTO suspend_coverage SELECT DISTINCT date FROM suspension WHERE date IS NOT NULL")


def _normalize_security_dates(con) -> None:
    for col in ("list_date", "delist_date"):
        con.execute(f"""
            UPDATE securities SET {col} =
                CASE WHEN {col} IS NULL OR {col} = '' OR {col} = 'None' THEN NULL
                     WHEN length({col}) = 8 AND {col} NOT LIKE '%-%'
                          THEN substr({col},1,4)||'-'||substr({col},5,2)||'-'||substr({col},7,2)
                     ELSE {col} END
        """)


def _refresh_tushare(con, latest_date: str, force: bool = False) -> dict:
    """增量刷新交易日历、证券主档、名称、ST、复权因子。返回统计。"""
    stats: dict = {"tushare": True}
    # 1) 交易日历（覆盖到目标年下一年，不写死具体年份）
    try:
        ref_year = max(datetime.now(BJT).year,
                       int(str(latest_date)[:4]) if str(latest_date)[:4].isdigit() else 0)
        cal_end = f"{ref_year + 1}1231"
        cal = _cached(f"trade_cal_1990_{ref_year + 1}",
                      lambda: TS.fetch_trade_cal("19900101", cal_end),
                      force=force, max_age=7 * 86400)
        open_dates = [_norm_date(r["cal_date"]) for r in cal if int(r.get("is_open") or 0) == 1]
        if open_dates:
            con.execute("DELETE FROM calendar")
            con.executemany("INSERT INTO calendar VALUES (?)", [(d,) for d in open_dates])
        stats["calendar_dates"] = len(open_dates)
    except Exception as exc:  # noqa: BLE001
        stats["calendar_error"] = f"{type(exc).__name__}: {str(exc)[:120]}"

    # 2) 证券主档
    try:
        sb = _cached("stock_basic_all", TS.fetch_stock_basic,
                     force=force, max_age=12 * 3600)
        rows = []
        for r in sb:
            code = str(r.get("ts_code") or "")
            if not code:
                continue
            rows.append((code, r.get("name") or "", _norm_date(r.get("list_date")),
                         _norm_date(r.get("delist_date")) if r.get("delist_date") else None,
                         r.get("market") or "", r.get("list_status") or ""))
        if rows:
            con.execute("DELETE FROM securities")
            con.executemany("INSERT INTO securities VALUES (?,?,?,?,?,?)", rows)
            _normalize_security_dates(con)
        stats["securities"] = len(rows)
    except Exception as exc:  # noqa: BLE001
        stats["securities_error"] = f"{type(exc).__name__}: {str(exc)[:120]}"

    # 3) 名称（最近变更；按目标年份动态覆盖，避免跨年漏变更）
    try:
        ref_year = max(datetime.now(BJT).year,
                       int(str(latest_date)[:4]) if str(latest_date)[:4].isdigit() else 0)
        nc_start = f"{ref_year - 1}0101"
        nc_end = f"{ref_year + 1}1231"
        nc = _cached(f"namechange_recent_{ref_year}",
                     lambda: TS.fetch_namechange(nc_start, nc_end),
                     force=force, max_age=12 * 3600)
        rows = []
        for r in nc:
            code = str(r.get("ts_code") or "")
            if not code:
                continue
            rows.append((code, _norm_date(r.get("start_date")), _norm_date(r.get("end_date")) or "9999-12-31",
                         r.get("name") or ""))
        if rows:
            con.execute("CREATE OR REPLACE TEMP TABLE _nc(code VARCHAR,start_date VARCHAR,"
                        "end_date VARCHAR,name VARCHAR)")
            con.executemany("INSERT INTO _nc VALUES (?,?,?,?)", rows)
            con.execute("DELETE FROM names WHERE (code, start_date) IN "
                        "(SELECT code, start_date FROM _nc)")
            con.execute("INSERT INTO names SELECT code,start_date,end_date,name FROM _nc")
        stats["namechange"] = len(rows)
    except Exception as exc:  # noqa: BLE001
        stats["namechange_error"] = f"{type(exc).__name__}: {str(exc)[:120]}"

    # 4) ST 逐日补齐：按 st_coverage 覆盖日（不是只按全表最大日期）逐日拉 stock_st
    try:
        max_cov = con.execute("SELECT max(date) FROM st_coverage").fetchone()[0] or ""
        dates = [d for d, in con.execute(
            "SELECT DISTINCT date FROM calendar WHERE date > ? AND date <= ? ORDER BY date",
            [max_cov, latest_date]).fetchall()]
        added = 0
        for d in dates:
            rows = _cached(f"stock_st_{d}", lambda d=d: TS.fetch_stock_st(d.replace("-", "")))
            con.execute("DELETE FROM st_daily WHERE date = ?", [d])
            data = []
            for r in rows:
                code = str(r.get("ts_code") or "")
                if code:
                    data.append((code, d, r.get("name") or ""))
            if data:
                con.executemany("INSERT INTO st_daily VALUES (?,?,?)", data)
                added += len(data)
            con.execute("DELETE FROM st_coverage WHERE date = ?", [d])
            con.execute("INSERT INTO st_coverage VALUES (?)", [d])
        stats["st_dates"] = len(dates)
        stats["st_rows_added"] = added
    except Exception as exc:  # noqa: BLE001
        stats["st_error"] = f"{type(exc).__name__}: {str(exc)[:120]}"

    # 4.5) 停牌名单逐日补齐（缺报价必须有停牌凭据，不能默认推定停牌）
    try:
        max_sc = con.execute("SELECT max(date) FROM suspend_coverage").fetchone()[0] or ""
        dates = [d for d, in con.execute(
            "SELECT DISTINCT date FROM calendar WHERE date > ? AND date <= ? ORDER BY date",
            [max_sc, latest_date]).fetchall()]
        added = 0
        for d in dates:
            rows = _cached(f"suspend_d_{d}", lambda d=d: TS.fetch_suspend_d(d.replace("-", "")))
            con.execute("DELETE FROM suspension WHERE date = ?", [d])
            data = [(str(r.get("ts_code") or ""), d, str(r.get("suspend_type") or "S"))
                    for r in rows if r.get("ts_code")]
            if data:
                con.executemany("INSERT INTO suspension VALUES (?,?,?)", data)
                added += len(data)
            con.execute("DELETE FROM suspend_coverage WHERE date = ?", [d])
            con.execute("INSERT INTO suspend_coverage VALUES (?)", [d])
        stats["suspend_dates"] = len(dates)
        stats["suspend_rows_added"] = added
    except Exception as exc:  # noqa: BLE001
        stats["suspend_error"] = f"{type(exc).__name__}: {str(exc)[:120]}"

    # 5) 复权因子逐日补齐到 latest_date
    try:
        max_f = con.execute("SELECT max(date) FROM factors").fetchone()[0] or ""
        dates = [d for d, in con.execute(
            "SELECT DISTINCT date FROM calendar WHERE date > ? AND date <= ? ORDER BY date",
            [max_f, latest_date]).fetchall()]
        added = 0
        for d in dates:
            rows = _cached(f"adj_factor_{d}", lambda d=d: TS.fetch_adj_factor(d.replace("-", "")))
            con.execute("DELETE FROM factors WHERE date = ?", [d])
            data = [(str(r.get("ts_code") or ""), d, float(r.get("adj_factor") or 0))
                    for r in rows if r.get("ts_code")]
            if data:
                con.executemany("INSERT INTO factors VALUES (?,?,?)", data)
                added += len(data)
        stats["adj_dates"] = len(dates)
        stats["adj_rows_added"] = added
    except Exception as exc:  # noqa: BLE001
        stats["adj_error"] = f"{type(exc).__name__}: {str(exc)[:120]}"

    # 6) 历史逐股逐日复权因子缺口回填（例如北交所 69 只 × 38 个交易日）
    try:
        stats.update(_fill_factor_gaps(con))
    except Exception as exc:  # noqa: BLE001
        stats["factor_gap_error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    return stats


def _fill_factor_gaps(con) -> dict:
    """发现 bars 有行情但 factors 缺失的 (代码,日期)，按交易日拉 Tushare 回填并更新 bars。

    找不到原始因子的缺口不猜测：保留为缺口，由健康检查判为数据不完整并阻止计算。
    """
    missing_dates = [r[0] for r in con.execute("""
        SELECT DISTINCT b.date FROM bars b
        LEFT JOIN factors f ON f.code = b.code AND f.date = b.date
        WHERE f.adj_factor IS NULL ORDER BY b.date
    """).fetchall()]
    fetched = filled = 0
    remaining = 0
    for d in missing_dates:
        rows = _cached(f"adj_factor_{d}", lambda d=d: TS.fetch_adj_factor(d.replace("-", "")))
        data = [(str(r.get("ts_code") or ""), d, float(r.get("adj_factor") or 0))
                for r in rows if r.get("ts_code") and r.get("adj_factor") is not None]
        fetched += len(data)
        if not data:
            continue
        con.execute("CREATE OR REPLACE TEMP TABLE _fg(code VARCHAR, date VARCHAR, adj_factor DOUBLE)")
        con.executemany("INSERT INTO _fg VALUES (?,?,?)", data)
        before = con.execute("SELECT count(*) FROM factors").fetchone()[0]
        con.execute("""
            INSERT INTO factors
            SELECT g.code, g.date, g.adj_factor FROM _fg g
            WHERE NOT EXISTS (SELECT 1 FROM factors f WHERE f.code=g.code AND f.date=g.date)
        """)
        filled += int(con.execute("SELECT count(*) FROM factors").fetchone()[0] - before)
        con.execute("""
            UPDATE bars SET adj_factor = g.adj_factor
            FROM _fg g WHERE bars.code = g.code AND bars.date = g.date
        """)
    remaining = int(con.execute("""
        SELECT count(*) FROM bars b
        LEFT JOIN factors f ON f.code=b.code AND f.date=b.date
        WHERE f.adj_factor IS NULL
    """).fetchone()[0])
    return {"factor_gap_dates": len(missing_dates),
            "factor_gap_rows_fetched": fetched,
            "factor_gap_rows_filled": filled,
            "factor_gap_rows_remaining": remaining}


def _build_bars_from_csv(con, csv_path: Path, since_date: str | None = None) -> int:
    """把合并后的原始 CSV 装入 bars（价格原始值 + 复权因子连接）。"""
    con.execute("CREATE OR REPLACE TEMP TABLE _raw AS "
                "SELECT code, CAST(datetime AS VARCHAR) AS date, "
                "CAST(open AS DOUBLE) AS \"open\", CAST(high AS DOUBLE) AS \"high\", "
                "CAST(low AS DOUBLE) AS \"low\", CAST(close AS DOUBLE) AS \"close\", "
                "CAST(volume AS DOUBLE) AS \"volume\", CAST(amount AS DOUBLE) AS \"amount\" "
                "FROM read_csv(?, header=true, columns={'code':'VARCHAR',"
                "'datetime':'VARCHAR','open':'DOUBLE','high':'DOUBLE','low':'DOUBLE',"
                "'close':'DOUBLE','pre_close':'DOUBLE','change':'DOUBLE','pct_chg':'DOUBLE',"
                "'volume':'DOUBLE','amount':'DOUBLE',"
                "'turnover':'DOUBLE','turnover_free':'DOUBLE','volume_ratio':'DOUBLE',"
                "'pe':'DOUBLE','pe_ttm':'DOUBLE','pb':'DOUBLE','ps':'DOUBLE',"
                "'ps_ttm':'DOUBLE','dv_yield':'DOUBLE','dv_ttm':'DOUBLE',"
                "'total_share':'DOUBLE','float_share':'DOUBLE','free_share':'DOUBLE',"
                "'total_mv':'DOUBLE','circ_mv':'DOUBLE'})",
                [str(csv_path)])
    valid_codes = "SELECT code FROM securities WHERE regexp_matches(code, '^[0-9]{6}\\.(SH|SZ|BJ)$')"
    where = ("regexp_matches(r.code, '^[0-9]{6}\\.(SH|SZ|BJ)$') "
             "AND r.code IN (" + valid_codes + ")")
    if since_date:
        where += f" AND r.date >= '{since_date}'"
    # 复权因子必须是当日原始因子：缺因子就保留 NULL，由 data_health 判定数据不完整并阻止
    # 计算（不能悄悄沿用历史值或补 1.0 当作完整数据；缺口由 _fill_factor_gaps 补齐后重算）。
    sql = f"""
        CREATE OR REPLACE TEMP TABLE _bars_new AS
        SELECT r.code, r.date, r.open, r.high, r.low, r.close, r.volume, r.amount,
               f.adj_factor AS adj_factor
        FROM _raw r
        LEFT JOIN factors f ON f.code = r.code AND f.date = r.date
        WHERE {where}
    """
    con.execute(sql)
    # 只替换本次新数据实际覆盖的日期：跨年（live 只有当年 zip）或源包暂时滞后时，
    # 不会误删已有但不在新包里的后续/前期日期。
    con.execute("DELETE FROM bars WHERE date IN (SELECT DISTINCT date FROM _bars_new)")
    con.execute("INSERT INTO bars SELECT * FROM _bars_new")
    return int(con.execute("SELECT count(*) FROM _bars_new").fetchone()[0])


def _meta_set(con, **kv) -> None:
    for k, v in kv.items():
        con.execute("DELETE FROM meta WHERE k = ?", [k])
        con.execute("INSERT INTO meta VALUES (?, ?)", [k, str(v)])


def _latest_date_in_db(con) -> str:
    row = con.execute("SELECT max(date) FROM bars").fetchone()
    return str(row[0] or "") if row else ""


READINESS_DIR = C.OUTER_ROOT / "source_input" / "dp_readiness"


def freeze_readiness(date: str) -> str:
    """把当前 nightly_data_ready.json 按目标交易日冻结一份（只在该文件目标日匹配时）。

    就绪记录会被每晚覆盖，历史验收必须读取与交易日绑定的冻结快照。
    """
    src = C.LIVE_ZIP_DIR / "nightly_data_ready.json"
    if not src.is_file() or not date:
        return ""
    try:
        obj = json.loads(src.read_text(encoding="utf-8"))
        tgt = str((obj.get("daily") or {}).get("latest_trade_date") or "")
        if tgt != date:
            return ""
        READINESS_DIR.mkdir(parents=True, exist_ok=True)
        dst = READINESS_DIR / f"ready_{date}.json"
        tmp = dst.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(dst)
        return str(dst)
    except (OSError, ValueError):
        return ""


def load_readiness(date: str) -> dict:
    path = READINESS_DIR / f"ready_{date}.json"
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def build_full(use_network: bool = True) -> dict:
    """全量重建 dp_source.duckdb（先写临时库，成功再替换）。"""
    _require_duckdb()
    started = time.time()
    C.STORE_DB.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = C.STORE_DB.with_suffix(".duckdb.tmp")
    if tmp_db.exists():
        tmp_db.unlink()
    con = _connect(tmp_db)
    try:
        _create_schema(con)
        _load_old_static(con)
        tmp_dir = Path(tempfile.mkdtemp(prefix="dp_store_", dir=str(C.STORE_DB.parent)))
        try:
            csv_path = tmp_dir / "all_bars.csv"
            n_members = _extract_consolidated_csv(csv_path)
            # 先装原始 bars（此时因子可能不全），拿到最新交易日后刷新 Tushare 再重算因子
            _build_bars_from_csv(con, csv_path)
            latest = _latest_date_in_db(con)
            stats = {}
            if use_network:
                stats = _refresh_tushare(con, latest)
            else:
                # 至少用本地日历补齐
                pass
            # 因子/证券更新后重算 bars 的 adj_factor
            con.execute("DELETE FROM bars")
            _build_bars_from_csv(con, csv_path)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        try:
            freeze_readiness(_latest_date_in_db(con))
        except Exception:  # noqa: BLE001
            pass
        _meta_set(con, schema="dp_source_v1", built_at=_now(),
                  source="year_zips+live_zip+nas_parquet+tushare",
                  latest_bar_date=_latest_date_in_db(con),
                  raw_members=n_members, refresh=json.dumps(stats, ensure_ascii=False))
        counts = {
            "bars": con.execute("SELECT count(*) FROM bars").fetchone()[0],
            "codes": con.execute("SELECT count(DISTINCT code) FROM bars").fetchone()[0],
            "dates": con.execute("SELECT count(DISTINCT date) FROM bars").fetchone()[0],
            "factors": con.execute("SELECT count(*) FROM factors").fetchone()[0],
            "st_rows": con.execute("SELECT count(*) FROM st_daily").fetchone()[0],
            "calendar": con.execute("SELECT count(*) FROM calendar").fetchone()[0],
            "securities": con.execute("SELECT count(*) FROM securities").fetchone()[0],
            "latest": _latest_date_in_db(con),
            "seconds": round(time.time() - started, 1),
            "refresh": stats,
        }
    finally:
        con.close()
    tmp_db.replace(C.STORE_DB)
    for suffix in ("-wal",):
        p = Path(str(C.STORE_DB) + suffix)
        if p.is_file():
            p.unlink()
    return counts


def update_incremental(use_network: bool = True, year: int | None = None,
                       asof: str | None = None) -> dict:
    """增量刷新：按目标年份选择 live/年度行情包，补齐 Tushare 缺口与跨年数据。

    year/asof 用于显式指定目标年份（如补跑 2027 年数据）；默认取当前北京时间年份。
    """
    _require_duckdb()
    if not C.STORE_DB.is_file():
        return build_full(use_network=use_network)
    started = time.time()
    con = _connect(C.STORE_DB)
    try:
        _create_schema(con)
        _ensure_reference_tables(con)
        old_max = _latest_date_in_db(con)
        target_year = int(year) if year else (
            int(str(asof)[:4]) if asof else datetime.now(BJT).year)
        # 需要读取的年份：从库内最新日所在年到目标年（跨年/长时间停跑时补齐所有缺日）
        start_year = int(old_max[:4]) if old_max else target_year
        years = [y for y in range(max(1990, start_year), target_year + 1)
                 if _zip_for_year(y) is not None]
        if not years:
            avail = _available_zip_years()
            years = [avail[-1]] if avail else []
        if not years:
            return {"ok": False, "error": "没有任何年度行情包可用", "old_max": old_max}
        stats: dict = {}
        if use_network:
            stats = _refresh_tushare(con, str(old_max or ""))  # 预刷新证券/日历/ST 覆盖
        # 读 live zip 中已有数据的最新日期（用于确定 Tushare 补齐到哪天）
        tmp_dir = Path(tempfile.mkdtemp(prefix="dp_upd_", dir=str(C.STORE_DB.parent)))
        csv_path = tmp_dir / "recent.csv"
        try:
            _consolidate_years_csv(csv_path, years)
            # 取新包最新交易日
            zip_latest = con.execute(
                "SELECT max(CAST(datetime AS VARCHAR)) FROM read_csv(?, header=true, "
                "columns={'code':'VARCHAR','datetime':'VARCHAR','open':'DOUBLE',"
                "'high':'DOUBLE','low':'DOUBLE','close':'DOUBLE','pre_close':'DOUBLE',"
                "'change':'DOUBLE','pct_chg':'DOUBLE','volume':'DOUBLE','amount':'DOUBLE',"
                "'turnover':'DOUBLE','turnover_free':'DOUBLE','volume_ratio':'DOUBLE',"
                "'pe':'DOUBLE','pe_ttm':'DOUBLE','pb':'DOUBLE','ps':'DOUBLE','ps_ttm':'DOUBLE',"
                "'dv_yield':'DOUBLE','dv_ttm':'DOUBLE','total_share':'DOUBLE',"
                "'float_share':'DOUBLE','free_share':'DOUBLE','total_mv':'DOUBLE','circ_mv':'DOUBLE'})",
                [str(csv_path)]).fetchone()[0]
            latest_for_refresh = max(str(zip_latest or ""), str(old_max or ""))
            if use_network:
                # 先做一次 Tushare 刷新（证券/日历/ST/停牌/复权），目标至少覆盖新包最新日
                stats.update(_refresh_tushare(con, latest_for_refresh))
            # 重算最近 15 天（含可能修订）
            from datetime import timedelta
            since = (datetime.strptime(old_max, "%Y-%m-%d").date()
                     - timedelta(days=20)).isoformat() if old_max else None
            n = _build_bars_from_csv(con, csv_path, since_date=since)
            # 新包若引入更晚日期而首次刷新时尚未覆盖，再补一次（幂等、只查缺口日期）
            new_latest = _latest_date_in_db(con)
            if use_network and new_latest and new_latest > latest_for_refresh:
                stats.update(_refresh_tushare(con, new_latest))
                n = _build_bars_from_csv(con, csv_path, since_date=since)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        new_max = _latest_date_in_db(con)
        try:
            freeze_readiness(new_max)
        except Exception:  # noqa: BLE001
            pass
        _meta_set(con, updated_at=_now(), latest_bar_date=new_max,
                  last_refresh=json.dumps(stats, ensure_ascii=False))
        return {"old_max": old_max, "new_max": new_max, "bars_since": n,
                "years": years,
                "refresh": stats, "seconds": round(time.time() - started, 1)}
    finally:
        con.close()


# ---------------------------------------------------------------- 查询层

def connect(read_only: bool = True):
    return _connect(C.STORE_DB, read_only=read_only)


def latest_trade_date(con=None) -> str:
    own = con is None
    con = con or connect(True)
    try:
        return _latest_date_in_db(con)
    finally:
        if own:
            con.close()


def calendar_dates(con, end_date: str) -> list[str]:
    return [d for d, in con.execute(
        "SELECT DISTINCT date FROM calendar WHERE date <= ? ORDER BY date", [end_date]).fetchall()]


def calendar_gap_dates(con, start_date: str, end_date: str) -> list[str]:
    """有行情的日期中不在交易日历里的日期（交易日历中间缺失检测）。

    只对实际有行情的日期报错：正常休市日（周末/节假日）bars 无数据，不会误报。
    """
    if not start_date or not end_date or start_date > end_date:
        return []
    rows = con.execute("""
        SELECT DISTINCT b.date FROM bars b
        LEFT JOIN calendar c ON c.date = b.date
        WHERE b.date >= ? AND b.date <= ? AND c.date IS NULL
        ORDER BY b.date
    """, [start_date, end_date]).fetchall()
    return [str(r[0]) for r in rows]


def load_bars_df(con, start_date: str, end_date: str):
    """返回指定区间全部股票的原始 OHLC + 复权因子（pandas DataFrame）。"""
    import pandas as pd
    df = con.execute("""
        SELECT code, date, open, high, low, close, volume, amount, adj_factor
        FROM bars WHERE date >= ? AND date <= ? ORDER BY code, date
    """, [start_date, end_date]).df()
    return df


def load_st_map(con, start_date: str, end_date: str) -> dict[str, dict[str, str]]:
    rows = con.execute("""
        SELECT code, date, name FROM st_daily WHERE date >= ? AND date <= ?
    """, [start_date, end_date]).fetchall()
    out: dict[str, dict[str, str]] = {}
    for code, date, name in rows:
        out.setdefault(date, {})[code] = name or ""
    return out


def load_names(con) -> list[tuple]:
    return con.execute("SELECT code, start_date, end_date, name FROM names").fetchall()


def load_securities(con):
    return con.execute("""
        SELECT code, name, list_date, delist_date, market, list_status FROM securities
    """).df()


def name_of(name_spans: dict[str, list[tuple]], code: str, date: str, fallback: str = "") -> str:
    for start, end, name in name_spans.get(code, []):
        if start <= date <= end:
            return name
    return fallback


def universe_count_on(con, date: str) -> int:
    row = con.execute("""
        SELECT count(*) FROM securities
        WHERE regexp_matches(code, '^[0-9]{6}\\.(SH|SZ|BJ)$')
          AND list_date IS NOT NULL AND list_date <= ?
          AND (delist_date IS NULL OR delist_date = '' OR delist_date > ?)
    """, [date, date]).fetchone()
    return int(row[0] or 0)


def listed_codes_on(con, date: str) -> set[str]:
    rows = con.execute("""
        SELECT code FROM securities
        WHERE regexp_matches(code, '^[0-9]{6}\\.(SH|SZ|BJ)$')
          AND list_date IS NOT NULL AND list_date <= ?
          AND (delist_date IS NULL OR delist_date = '' OR delist_date > ?)
    """, [date, date]).fetchall()
    return {r[0] for r in rows}


def data_health(con, asof: str) -> dict:
    """判定日数据完整性：逐日核对在市/行情/停牌/ST/复权因子/成交量/日历。"""
    listed_set = listed_codes_on(con, asof)
    listed = len(listed_set)
    bar_rows = con.execute("SELECT code FROM bars WHERE date = ?", [asof]).fetchall()
    bars_set = {str(r[0]) for r in bar_rows}
    bars_n = len(bars_set)
    duplicate_bar_rows = len(bar_rows) - bars_n
    extra_codes = sorted(bars_set - listed_set)
    cal_ok = bool(con.execute("SELECT count(*) FROM calendar WHERE date = ?", [asof]).fetchone()[0])
    # 交易日历缺口：近 120 个自然日内有行情却没有日历记录的日期（引擎另有全区间预检）
    try:
        gap_start = (datetime.strptime(asof, "%Y-%m-%d").date()
                     - timedelta(days=120)).isoformat()
    except (TypeError, ValueError):
        gap_start = ""
    cal_gap_dates = calendar_gap_dates(con, gap_start, asof) if gap_start else []
    missing_codes = sorted(listed_set - bars_set)
    sus_codes = {str(c) for c, in con.execute(
        "SELECT code FROM suspension WHERE date = ? AND type = 'S'", [asof]).fetchall()}
    suspended_confirmed = sorted(set(missing_codes) & sus_codes)
    unexplained = sorted(set(missing_codes) - sus_codes)

    st_covered_raw = bool(con.execute(
        "SELECT count(*) FROM st_coverage WHERE date = ?", [asof]).fetchone()[0])
    st_covered = st_covered_raw or asof < "1998-04-28"
    sus_covered_raw = bool(con.execute(
        "SELECT count(*) FROM suspend_coverage WHERE date = ?", [asof]).fetchone()[0])
    sus_covered = sus_covered_raw or asof < "1999-01-01"
    st_through = str(con.execute("SELECT max(date) FROM st_coverage").fetchone()[0] or "")
    sus_through = str(con.execute("SELECT max(date) FROM suspend_coverage").fetchone()[0] or "")

    fac_ok_row = int(con.execute("""
        SELECT count(*) FROM bars
        WHERE date = ? AND adj_factor IS NOT NULL AND adj_factor > 0
    """, [asof]).fetchone()[0])
    fac_max = str(con.execute("SELECT max(date) FROM factors").fetchone()[0] or "")
    fac_raw_gaps = int(con.execute("""
        SELECT count(*) FROM bars b
        LEFT JOIN factors f ON f.code = b.code AND f.date = b.date
        WHERE b.date = ? AND f.adj_factor IS NULL
    """, [asof]).fetchone()[0])
    vol_missing = int(con.execute("""
        SELECT count(*) FROM bars WHERE date = ? AND (volume IS NULL OR volume <= 0)
    """, [asof]).fetchone()[0])
    ohlc_invalid = int(con.execute("""
        SELECT count(*) FROM bars WHERE date = ?
          AND (open IS NULL OR high IS NULL OR low IS NULL OR close IS NULL
               OR open <= 0 OR high <= 0 OR low <= 0 OR close <= 0 OR high < low)
    """, [asof]).fetchone()[0])
    ratio = (bars_n / listed) if listed else 0.0
    problems = []
    if not cal_ok:
        problems.append("交易日历不含判定日")
    if cal_gap_dates:
        problems.append(f"有行情但交易日历缺失（疑似交易日历缺口）：{','.join(cal_gap_dates[:12])}")
    if listed <= 0:
        problems.append("在市名单为空")
    if bars_n <= 0:
        problems.append("判定日无行情")
    if duplicate_bar_rows > 0:
        problems.append(f"判定日存在 {duplicate_bar_rows} 条重复行情记录")
    if extra_codes:
        problems.append(f"判定日有 {len(extra_codes)} 只不在市名单的行情记录："
                        f"{','.join(extra_codes[:8])}")
    if not st_covered:
        problems.append(f"ST 状态未覆盖判定日（覆盖截至 {st_through or '—'}）")
    if missing_codes and not sus_covered:
        problems.append(f"未获取判定日停牌名单（{len(missing_codes)} 只缺报价无凭据）")
    if unexplained:
        problems.append(f"有 {len(unexplained)} 只在市股票无行情且无停牌凭据："
                        f"{','.join(unexplained[:8])}")
    if fac_max < asof:
        problems.append(f"复权因子未更新到判定日（截至 {fac_max or '—'}）")
    if fac_raw_gaps > 0:
        problems.append(f"原始复权因子缺口 {fac_raw_gaps} 条待核")
    if fac_ok_row < bars_n:
        problems.append(f"复权因子缺失（{bars_n - fac_ok_row} 只有行情但无有效因子）")
    if vol_missing > 0:
        problems.append(f"成交量缺失（{vol_missing} 只）")
    if ohlc_invalid > 0:
        problems.append(f"OHLC 无效（{ohlc_invalid} 只）")
    return {
        "asof_date": asof,
        "ok": not problems,
        "problems": problems,
        "bars_count": bars_n,
        "listed_count": listed,
        "extra_codes": extra_codes[:30],
        "extra_codes_count": len(extra_codes),
        "duplicate_bar_rows": duplicate_bar_rows,
        "ohlc_invalid": ohlc_invalid,
        "bars_ratio": round(ratio, 4),
        "calendar_ok": bool(cal_ok and not cal_gap_dates),
        "calendar_has_asof": cal_ok,
        "calendar_missing_dates": cal_gap_dates,
        "st_covered": st_covered,
        "st_through": st_through,
        "suspend_covered": sus_covered,
        "suspend_through": sus_through,
        "missing_quotes": len(missing_codes),
        "suspended_confirmed": len(suspended_confirmed),
        "missing_without_suspension": len(unexplained),
        "missing_without_suspension_codes": unexplained[:30],
        "factor_missing": int(bars_n - fac_ok_row),
        "factor_raw_gaps": fac_raw_gaps,
        "factor_through": fac_max,
        "volume_missing": vol_missing,
        "health_version": "dp_health_v2_strict",
    }
