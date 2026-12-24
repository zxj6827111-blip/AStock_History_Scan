"""30 分钟监控数据装载、盘前报告与盘中快照引擎。

依赖日线底座（dp_source.duckdb）与实时 30 分钟线（live_30m.parquet）。
不修改日线引擎状态/日报；产物在 <INDICATOR_DIR>/intraday/{reports,data}。
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path

import numpy as np

from . import config as C
from . import intraday as I
from . import store as S

try:
    import duckdb
except ImportError:  # pragma: no cover
    duckdb = None

DEFAULT_30M_PARQUET = (C.OUTER_ROOT / "slot88_full_market_v1" / "data"
                       / "live_30m.parquet")
DEFAULT_30M_META = (C.OUTER_ROOT / "slot88_full_market_v1" / "data"
                    / "live_30m_meta.json")
INDUSTRY_CACHE = C.OUTER_ROOT / "source_input" / "dp_tushare_cache" / "stock_basic_all.json"


def parquet_path() -> Path:
    return Path(os.environ.get("BAZI_DP_30M_PARQUET", str(DEFAULT_30M_PARQUET)))


def meta_path() -> Path:
    return Path(os.environ.get("BAZI_DP_30M_META", str(DEFAULT_30M_META)))


def base_dir() -> Path:
    env = os.environ.get("BAZI_DP_INTRADAY_DIR")
    return Path(env) if env else (Path(C.INDICATOR_DIR) / "intraday")


def reports_dir() -> Path:
    return base_dir() / "reports"


def data_dir() -> Path:
    return base_dir() / "data"


def logs_dir() -> Path:
    return base_dir() / "logs"


def ensure_dirs() -> None:
    for d in (reports_dir(), data_dir(), logs_dir()):
        d.mkdir(parents=True, exist_ok=True)


def premarket_path(date: str) -> Path:
    return reports_dir() / f"premarket_{date}.json"


def premarket_md_path(date: str) -> Path:
    return reports_dir() / f"premarket_{date}.md"


def snapshot_path(date: str, time_str: str) -> Path:
    return reports_dir() / f"snapshot_{date}_{I.slot_code(time_str)}.json"


def snapshot_md_path(date: str, time_str: str) -> Path:
    return reports_dir() / f"snapshot_{date}_{I.slot_code(time_str)}.md"


def latest_json_path() -> Path:
    return reports_dir() / "latest.json"


def latest_md_path() -> Path:
    return reports_dir() / "latest.md"


def versions_path() -> Path:
    return data_dir() / "versions.json"


def industry_freeze_path(date: str) -> Path:
    return data_dir() / f"industry_{date}.json"


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def write_json(path: Path, obj: dict) -> None:
    _atomic_write(path, (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def write_text(path: Path, text: str) -> None:
    _atomic_write(path, text.encode("utf-8"))


def _read_json(path: Path):
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None


def report_is_current(rep, *, date: str, time_str: str | None = None) -> bool:
    if not isinstance(rep, dict):
        return False
    if rep.get("report_revision") != I.REPORT_REVISION:
        return False
    if rep.get("indicator_id") != I.INDICATOR_ID:
        return False
    if rep.get("asof_date") != date or rep.get("status") != "ok":
        return False
    if time_str is not None:
        if time_str == I.PRE_SLOT:
            if rep.get("schema") != I.SCHEMA_PREMARKET:
                return False
        else:
            if rep.get("schema") != I.SCHEMA_SNAPSHOT:
                return False
            if rep.get("asof_time") != I.slot_time(time_str):
                return False
    return True


def load_industry_map() -> dict[str, str]:
    """Tushare stock_basic 缓存里的行业分组（盘前冻结用）。"""
    try:
        cache = json.loads(INDUSTRY_CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = None
    out: dict[str, str] = {}
    if isinstance(cache, list):
        for row in cache:
            if not isinstance(row, dict):
                continue
            code = str(row.get("ts_code") or "")
            ind = str(row.get("industry") or "").strip()
            if code and ind:
                out[code] = ind
    return out


def freeze_industry_map(date: str) -> dict[str, str]:
    p = industry_freeze_path(date)
    obj = _read_json(p)
    if isinstance(obj, dict) and isinstance(obj.get("industries"), dict):
        return {str(k): str(v) for k, v in obj["industries"].items()}
    mapping = load_industry_map()
    write_json(p, {"asof_date": date, "generated_at_bjt": I.iso_now(),
                   "source": str(INDUSTRY_CACHE), "industries": mapping})
    return mapping


def _load_state() -> dict:
    st = _read_json(C.state_path())
    return st if isinstance(st, dict) else {}


def _calendar(con, target_date: str) -> list[str]:
    return S.calendar_dates(con, target_date)


def _valid_daily_report(rep, prev_date: str) -> bool:
    return (isinstance(rep, dict)
            and rep.get("report_revision") == C.REPORT_REVISION
            and rep.get("indicator_id") == C.INDICATOR_ID
            and rep.get("asof_date") == prev_date
            and rep.get("status") == "ok")


def load_prev_observations(con, target_date: str) -> dict:
    """读取上一交易日收盘后仍有效、未首次触发的日线 B 观察记录。"""
    cal = _calendar(con, target_date)
    if target_date not in cal:
        return {"ok": False, "error": f"{target_date} 不是交易日"}
    idx = cal.index(target_date)
    if idx <= 0:
        return {"ok": False, "error": "缺少上一交易日"}
    prev = cal[idx - 1]
    report = _read_json(C.report_path(prev))
    state = _load_state()
    state_obs = {}
    if (state.get("last_processed_date") == prev
            and isinstance(state.get("observations"), dict)):
        for code, o in state["observations"].items():
            if not isinstance(o, dict):
                continue
            if o.get("status") != "observing":
                continue
            try:
                rem = int(o.get("remaining_days"))
            except (TypeError, ValueError):
                continue
            if rem < 1:
                continue
            state_obs[code] = o
    use_report = _valid_daily_report(report, prev)
    if use_report:
        rows = {}
        groups = report.get("groups") or {}
        for r in groups.get("observing") or []:
            if not isinstance(r, dict) or not r.get("code"):
                continue
            if str(r.get("status") or "observing") != "observing":
                continue
            try:
                rem = int(r.get("remaining_days"))
            except (TypeError, ValueError):
                continue
            if rem < 1:
                continue
            code = str(r["code"])
            so = state_obs.get(code) or {}
            l2_hfq = None
            if so.get("l2_exact") is not None:
                l2_hfq = float(so["l2_exact"])
            elif so.get("metrics", {}).get("l2") is not None:
                l2_hfq = float(so["metrics"]["l2"])
            rows[code] = {
                "code": code, "name": str(r.get("name") or so.get("name") or ""),
                "warning_date": str(r.get("warning_date") or ""),
                "remaining_days": rem,
                "l2_display": r.get("l2"),
                "l2_hfq": l2_hfq,
                "name_state": str(so.get("name") or ""),
            }
        return {"ok": True, "source": "daily_report", "prev_date": prev,
                "rows": rows, "calendar": cal, "idx": idx}
    if state.get("last_processed_date") == prev and state_obs:
        rows = {}
        for code, o in state_obs.items():
            l2_hfq = o.get("l2_exact")
            if l2_hfq is None:
                l2_hfq = (o.get("metrics") or {}).get("l2")
            rows[code] = {
                "code": code, "name": str(o.get("name") or ""),
                "warning_date": str(o.get("warning_date") or ""),
                "remaining_days": int(o.get("remaining_days") or 0),
                "l2_display": None,
                "l2_hfq": float(l2_hfq) if l2_hfq is not None else None,
            }
        return {"ok": True, "source": "engine_state", "prev_date": prev,
                "rows": rows, "calendar": cal, "idx": idx}
    if report is not None and not _valid_daily_report(report, prev):
        return {"ok": False,
                "error": f"{prev} 日线报告修订/指标/日期/状态不合格且引擎状态不匹配，暂停盘前计算"}
    return {"ok": False, "error": f"缺少 {prev} 日线观察记录（日报或引擎状态）"}


def _load_factor_map(con, codes: list[str], start: str, end: str) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    if not codes:
        return out
    ph = ",".join("?" * len(codes))
    rows = con.execute(
        f"SELECT code, date, adj_factor FROM factors WHERE date >= ? AND date <= ? "
        f"AND code IN ({ph}) ORDER BY code, date",
        [start, end, *codes]).fetchall()
    for code, d, f in rows:
        try:
            fv = float(f)
        except (TypeError, ValueError):
            continue
        if fv > 0:
            out.setdefault(str(code), {})[str(d)] = fv
    return out


def _load_daily_bars(con, codes: list[str], start: str, end: str) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    if not codes:
        return out
    ph = ",".join("?" * len(codes))
    df = con.execute(
        f'SELECT code, date, "open", high, low, close, volume, amount, adj_factor '
        f"FROM bars WHERE date >= ? AND date <= ? AND code IN ({ph}) "
        f"ORDER BY code, date",
        [start, end, *codes]).df()
    for rec in df.to_dict("records"):
        out.setdefault(str(rec["code"]), []).append({k: rec[k] for k in rec})
    return out


def _factor_on(fmap: dict[str, float], date: str) -> float | None:
    if date in fmap:
        return fmap[date]
    vals = [d for d in fmap if d <= date]
    return fmap[max(vals)] if vals else None


def build_premarket(target_date: str, *, force: bool = False, write: bool = True) -> dict:
    """生成目标交易日的盘前观察名单、价格区间与量上限。"""
    ensure_dirs()
    existing = _read_json(premarket_path(target_date))
    if (not force and report_is_current(existing, date=target_date, time_str=I.PRE_SLOT)):
        return {"ok": True, "status": "skipped", "asof_date": target_date,
                "report_json": str(premarket_path(target_date)),
                "report_md": str(premarket_md_path(target_date)),
                "counts": existing.get("counts") or {}}
    con = S.connect(True)
    try:
        obs = load_prev_observations(con, target_date)
        if not obs.get("ok"):
            return {"ok": False, "status": "incomplete", "asof_date": target_date,
                    "error": obs.get("error")}
        prev = obs["prev_date"]
        cal = obs["calendar"]
        idx = obs["idx"]
        start = cal[max(0, idx - 70)]
        codes = sorted(obs["rows"].keys())
        fmap = _load_factor_map(con, codes, start, target_date)
        bars = _load_daily_bars(con, codes, start, prev)
        st_today = {}
        try:
            st_today = S.load_st_map(con, prev, prev).get(prev, {})
        except Exception:  # noqa: BLE001
            st_today = {}
    finally:
        con.close()
    industry_map = freeze_industry_map(target_date)
    rows = []
    for code in codes:
        o = obs["rows"][code]
        fdict = fmap.get(code) or {}
        f_prev = _factor_on(fdict, prev)
        f_basis = _factor_on(fdict, target_date) or f_prev
        l2_hfq = o.get("l2_hfq")
        if l2_hfq is None and o.get("l2_display") is not None and f_prev:
            l2_hfq = float(o["l2_display"]) * float(f_prev)
        l2_basis = (float(l2_hfq) / f_basis) if (l2_hfq is not None and f_basis) else None
        b = bars.get(code) or []
        data_missing = []
        if not b:
            data_missing.append("日线行情缺失")
        if not f_prev or not f_basis:
            data_missing.append("复权因子缺失")
        if l2_basis is None:
            data_missing.append("L2缺失")
        closes19, highs15, vols12 = [], [], []
        prev_close = None
        if b and f_prev and f_basis:
            for x in b:
                af = x.get("adj_factor")
                if af is None or float(af) <= 0:
                    data_missing.append("复权因子缺失")
                    break
                scale = float(af) / float(f_basis)
                try:
                    o_ = x.get("open"); hi_ = x.get("high"); lo_ = x.get("low")
                    cl_ = x.get("close"); vol_ = x.get("volume")
                    closes19.append(float(cl_) * scale)
                    highs15.append(float(hi_) * scale)
                    if vol_ is not None:
                        vols12.append(float(vol_))
                except (TypeError, ValueError):
                    data_missing.append("日线数值非法")
                    break
            if b:
                try:
                    prev_close = float(b[-1]["close"]) * float(b[-1]["adj_factor"]) / float(f_basis)
                except (TypeError, ValueError):
                    prev_close = None
        row = {
            "code": code, "name": o.get("name") or "", "industry": industry_map.get(code) or "",
            "warning_date": o.get("warning_date") or "",
            "remaining_days": int(o.get("remaining_days") or 0),
            "l2": round(l2_basis, 4) if l2_basis is not None else None,
            "prev_close": round(prev_close, 4) if prev_close is not None else None,
            "price_basis_factor": round(float(f_basis), 8) if f_basis else None,
            "is_st": code in st_today,
            "data_ok": not data_missing,
            "data_missing": data_missing,
        }
        if data_missing:
            row.update({
                "price_feasible": False, "volume_cap_valid": False,
                "monitorable": False, "price_lower": None, "price_upper": None,
                "volume_cap_hands": None, "exclude_reason": "；".join(data_missing),
                "price_reason": "数据缺失",
            })
        else:
            vals = I.compute_premarket_values(
                code=code, l2=l2_basis, closes19=closes19[-19:],
                highs15=highs15[-15:], volumes12=vols12[-12:],
                prev_close=prev_close, is_st=code in st_today)
            row.update({k: v for k, v in vals.items()
                        if k in ("price_feasible", "volume_cap_valid", "monitorable",
                                 "price_lower", "price_upper", "price_lower_raw",
                                 "price_upper_raw", "price_reason", "exclude_reason",
                                 "s19", "s4", "prior15_high", "volume_cap_hands",
                                 "limit_down", "limit_up")})
            if not vals.get("ok"):
                row["data_ok"] = False
                row["data_missing"] = [vals.get("error") or "盘前计算失败"]
                row["monitorable"] = False
                row["exclude_reason"] = vals.get("error") or "盘前计算失败"
        rows.append(row)
    rows.sort(key=lambda r: (not r.get("monitorable"), -(r.get("remaining_days") or 0),
                             r.get("code") or ""))
    counts = {
        "candidates": len(rows),
        "monitorable": sum(1 for r in rows if r.get("monitorable")),
        "no_feasible_price": sum(1 for r in rows if r.get("data_ok") and not r.get("price_feasible")),
        "no_volume_cap": sum(1 for r in rows if r.get("data_ok") and not r.get("volume_cap_valid")),
        "data_pending": sum(1 for r in rows if not r.get("data_ok")),
    }
    rep = {
        "schema": I.SCHEMA_PREMARKET,
        "indicator_id": I.INDICATOR_ID,
        "indicator_name": I.INDICATOR_NAME,
        "rules_version": I.RULES_VERSION,
        "rules_doc": "底部红柱双回踩策略与 30 分钟监控规则 1223-v2 试行版",
        "report_revision": I.REPORT_REVISION,
        "asof_date": target_date,
        "session": "PREMARKET",
        "source_daily_date": prev,
        "source_daily_report": str(C.report_path(prev)),
        "source": obs["source"],
        "generated_at_bjt": I.iso_now(),
        "status": "ok",
        "scope": "全市场沪深北（沿用已验收日线观察名单与固定 L2；不重算日线信号）",
        "counts": counts,
        "rows": rows,
        "notes": [
            "盘前从上一交易日收盘后仍有效、未首次触发、今日尚未超过 d+5 的日线 B 预警筛选。",
            "价格下限=max(L2, 1.02*S19/18.98)向上取至0.01元；上限=min(S4/4,此前15日最高价)向下取至0.01元；"
            "并与当日涨跌停可成交范围取交集。",
            "全天量上限= mean(t-12..t-3)*3 - volume(t-2) - volume(t-1)，单位手，保留完整精度。",
            "历史价格与 L2 均按目标日复权因子折算至今日价格口径。",
            "30分钟监控仅调整观察顺序，不提前成交、不改变持仓；收盘仍按日线规则确认失效和首次 RQ。",
        ],
    }
    if write:
        write_json(premarket_path(target_date), rep)
        write_text(premarket_md_path(target_date), I.render_premarket_markdown(rep))
        write_versions({"last_premarket_date": target_date})
        refresh_latest()
    return {"ok": True, "status": "ok", "asof_date": target_date,
            "report_json": str(premarket_path(target_date)),
            "report_md": str(premarket_md_path(target_date)),
            "counts": counts}


def _load_30m_target(con, target_date: str, codes: list[str] | None = None) -> dict[str, dict[int, dict]]:
    """读取目标日 30 分钟线。返回 {code: {h: bar}}。"""
    p = parquet_path()
    out: dict[str, dict[int, dict]] = {}
    if not p.is_file():
        return out
    if codes is not None and not codes:
        return out
    sql = ("SELECT code, h, open, close, high, low, volume FROM read_parquet(?) "
           "WHERE CAST(date AS VARCHAR) = ?")
    params = [str(p), target_date]
    if codes is not None:
        ph = ",".join("?" * len(codes))
        sql += f" AND code IN ({ph})"
        params.extend(codes)
    rows = con.execute(sql, params).fetchall()
    for code, h, o, c, hi, lo, vol in rows:
        try:
            out.setdefault(str(code), {})[int(h)] = {
                "open": float(o), "close": float(c), "high": float(hi),
                "low": float(lo), "volume": float(vol or 0.0),
            }
        except (TypeError, ValueError):
            continue
    return out


def _load_30m_history(con, target_date: str, codes: list[str]) -> dict[str, list[dict]]:
    p = parquet_path()
    out: dict[str, list[dict]] = {}
    if not p.is_file() or not codes:
        return out
    ph = ",".join("?" * len(codes))
    rows = con.execute(
        f"SELECT code, CAST(date AS VARCHAR) AS d, h, open, close, high, low, volume "
        f"FROM read_parquet(?) WHERE CAST(date AS VARCHAR) <= ? AND code IN ({ph}) "
        f"ORDER BY code, d, h",
        [str(p), target_date, *codes]).fetchall()
    for code, d, h, o, c, hi, lo, vol in rows:
        out.setdefault(str(code), []).append({
            "date": str(d), "h": int(h), "open": float(o), "close": float(c),
            "high": float(hi), "low": float(lo), "volume": float(vol or 0.0)})
    return out


def _load_prev_closes(con, prev_date: str) -> dict[str, float]:
    rows = con.execute("SELECT code, close FROM bars WHERE date = ?", [prev_date]).fetchall()
    out = {}
    for c, cl in rows:
        try:
            v = float(cl)
            if v > 0:
                out[str(c)] = v
        except (TypeError, ValueError):
            continue
    return out


def _previous_snapshot(date: str, time_str: str) -> dict | None:
    h = I.TIME_TO_H.get(time_str)
    if not h or h <= 1:
        return None
    prev_time = I.H_TO_TIME.get(h - 1)
    if not prev_time:
        return None
    p = snapshot_path(date, prev_time)
    rep = _read_json(p)
    if report_is_current(rep, date=date, time_str=prev_time):
        return rep
    return None


def build_snapshot(target_date: str, time_str: str, *, force: bool = False,
                   write: bool = True) -> dict:
    """生成指定时点的 30 分钟盘中意见快照。"""
    ensure_dirs()
    tm = I.slot_time(time_str)
    h = I.TIME_TO_H.get(tm)
    if h is None:
        return {"ok": False, "status": "invalid", "error": f"非法检查时点：{time_str}"}
    existing = _read_json(snapshot_path(target_date, tm))
    if not force and report_is_current(existing, date=target_date, time_str=tm):
        return {"ok": True, "status": "skipped", "asof_date": target_date,
                "asof_time": tm, "report_json": str(snapshot_path(target_date, tm)),
                "counts": existing.get("counts") or {}}
    pre_rep = _read_json(premarket_path(target_date))
    if not report_is_current(pre_rep, date=target_date, time_str=I.PRE_SLOT):
        r = build_premarket(target_date, force=False, write=write)
        if not r.get("ok"):
            return r
        pre_rep = _read_json(premarket_path(target_date))
        if not report_is_current(pre_rep, date=target_date, time_str=I.PRE_SLOT):
            return {"ok": False, "status": "incomplete", "asof_date": target_date,
                    "error": "盘前报告不可用"}
    pre_rows = pre_rep.get("rows") or []
    codes_full = [str(r["code"]) for r in pre_rows if r.get("code")]
    codes = [c.split(".")[0] for c in codes_full]
    prev_date = pre_rep.get("source_daily_date") or ""
    con = S.connect(True)
    try:
        obs_res = load_prev_observations(con, target_date)
        cal = obs_res.get("calendar") or _calendar(con, target_date)
        if target_date in cal:
            ci = cal.index(target_date)
            prev_dates5 = cal[max(0, ci - 5):ci]
            start = cal[max(0, ci - 70)]
        else:
            prev_dates5 = []
            start = prev_date
        day30 = _load_30m_target(con, target_date, codes)
        hist30 = _load_30m_history(con, target_date, codes)
        # 行业广度需要全市场目标日同时点行情
        all_day30 = _load_30m_target(con, target_date, None)
        prev_closes_all = _load_prev_closes(con, prev_date) if prev_date else {}
        # 日线收盘（用于暂算日线 MACD）
        daily_bars = _load_daily_bars(con, codes_full, start, prev_date) if prev_date else {}
    finally:
        con.close()

    prev_snap = _previous_snapshot(target_date, tm)
    prev_grade = {}
    prev_ind = {}
    if prev_snap:
        for r in prev_snap.get("rows") or []:
            if r.get("code"):
                prev_grade[str(r["code"])] = r.get("grade")
        prev_ind = prev_snap.get("industry_breadth") or {}
    # 行业广度：按盘前冻结的行业分组统计有效同业上涨占比
    industries = sorted({str(r.get("industry") or "") for r in pre_rows if r.get("industry")})
    frozen = _read_json(industry_freeze_path(target_date)) or {}
    imap = frozen.get("industries") if isinstance(frozen.get("industries"), dict) \
        else load_industry_map()
    ind_codes: dict[str, list[str]] = {}
    for full_code, ind in imap.items():
        if ind in industries:
            ind_codes.setdefault(str(ind), []).append(str(full_code))
    breadth: dict[str, dict] = {}
    for ind in industries:
        peers = ind_codes.get(ind) or []
        up = 0
        n = 0
        for full_code in peers:
            c6 = full_code.split(".")[0]
            bars_c = all_day30.get(c6) or {}
            if not bars_c:
                continue
            hs = [x for x in bars_c if x <= h]
            if not hs:
                continue
            last = bars_c[max(hs)]
            pc = prev_closes_all.get(full_code) or prev_closes_all.get(c6)
            if not pc or pc <= 0 or last.get("close") is None:
                continue
            n += 1
            if float(last["close"]) > float(pc) + I.EPS:
                up += 1
        ratio = (up / n) if n else None
        prev_ratio = (prev_ind.get(ind) or {}).get("up_ratio")
        change = None
        if ratio is not None and prev_ratio is not None:
            change = round(ratio - float(prev_ratio), 6)
        breadth[ind] = {"peers": n, "up": up, "up_ratio": round(ratio, 6) if ratio is not None else None,
                        "up_ratio_change": change}
    rows = []
    for pre in pre_rows:
        code = str(pre.get("code") or "")
        base = {
            "code": code, "name": pre.get("name") or "",
            "industry": pre.get("industry") or "",
            "warning_date": pre.get("warning_date") or "",
            "remaining_days": pre.get("remaining_days"),
            "l2": pre.get("l2"), "prev_close": pre.get("prev_close"),
            "price_lower": pre.get("price_lower"), "price_upper": pre.get("price_upper"),
            "volume_cap_hands": pre.get("volume_cap_hands"),
            "monitorable": bool(pre.get("monitorable")),
            "premarket_exclude_reason": pre.get("exclude_reason") or "",
            "data_ok": bool(pre.get("data_ok", True)),
        }
        if not base["data_ok"]:
            res = I.classify(h=h, pre_feasible=False,
                             pre_exclude_reason="盘前数据缺失：" + "；".join(pre.get("data_missing") or []),
                             volume_cap=None, current_ok=False, data_pending=[],
                             cum_volume_hands=None, close=None, low=None,
                             price_lower=None, price_upper=None, l2=pre.get("l2"),
                             prev_ref_close=None, bar_volume=None,
                             median_same_bar_volume=None, price_structure=None,
                             macd_hist_up=None, vwap=None, est_status="pending_estimate",
                             est_full_day_hands=None, provisional_daily_hist=None)
            # 盘前数据缺失应标待核而非 E
            res.update({"grade": "待核", "grade_label": "待核 数据待核",
                        "advice": "盘前数据缺失，先补数据"})
            base.update(res)
            base.update({"grade_change": "首次" if prev_snap is None else "—",
                         "grade_changed": False, "next_check": "先补数据"})
            rows.append(base)
            continue
        code6 = code.split(".")[0]
        bars_day = day30.get(code6) or {}
        hs = sorted(x for x in bars_day if 1 <= x <= h)
        current = bars_day.get(h)
        prev_bar = bars_day.get(h - 1) if h > 1 else None
        data_pending = []
        if h > 1 and prev_bar is None:
            data_pending.append("上一根30分钟线缺失")
        current_ok = bool(current and all(
            current.get(k) is not None for k in ("open", "close", "high", "low", "volume"))
            and current.get("close") is not None and float(current.get("close") or 0) > 0)
        # 当日前序 30m 累计量完整性
        if current_ok and h > 1:
            for k in range(1, h):
                if k not in bars_day:
                    data_pending.append(f"当日{k}号30分钟线缺失")
                    break
        day_bars_upto = [bars_day[k] for k in range(1, h + 1) if k in bars_day]
        cum_shares = sum(float(b.get("volume") or 0.0) for b in day_bars_upto)
        cum_hands = cum_shares / 100.0 if current_ok else None
        # 前 5 个完整交易日 30m 数据
        hist_by_date: dict[str, dict[int, dict]] = {}
        for b in hist30.get(code6) or []:
            if b["date"] < target_date:
                hist_by_date.setdefault(b["date"], {})[b["h"]] = b
        prev_days = []
        for d in prev_dates5:
            barsd = hist_by_date.get(d) or {}
            prev_days.append(barsd if len(barsd) == 8 else {})
        est = (I.estimate_full_day_volume(cum_shares, prev_days, h)
               if current_ok else {"status": "pending_estimate", "samples": 0,
                                   "median_ratio": None,
                                   "estimated_full_day_hands": None,
                                   "reason": "当前30分钟线缺失"})
        same_vols = []
        for d in prev_dates5:
            b = (hist_by_date.get(d) or {}).get(h)
            if b is not None and b.get("volume") is not None:
                same_vols.append(float(b["volume"]))
        median_same_vol = (round(float(np.median(same_vols[-5:])) / 100.0, 4)
                           if len(same_vols) >= 5 else None)
        # 30 分钟 MACD（跨日连续）
        macd_bars = []
        for b in hist30.get(code6) or []:
            if b["date"] < target_date or (b["date"] == target_date and b["h"] <= h):
                macd_bars.append(b)
        macd30 = I.macd30_series([b["close"] for b in macd_bars])
        if macd30["bars"] < 35:
            data_pending.append("30分钟MACD历史不足")
        # 日线 MACD 暂算
        dbars = daily_bars.get(code) or []
        f_basis = float(pre.get("price_basis_factor") or 1.0)
        dcloses = []
        for x in dbars:
            try:
                af = float(x.get("adj_factor"))
                clv = float(x["close"])
                if af > 0 and f_basis > 0:
                    dcloses.append(clv * af / f_basis)
            except (TypeError, ValueError):
                continue
        close = float(current["close"]) if current_ok else None
        low = float(current["low"]) if current_ok else None
        high = float(current["high"]) if current_ok else None
        bar_vol_hands = (float(current.get("volume") or 0.0) / 100.0) if current_ok else None
        prov = (I.provisional_daily_hist(dcloses, close) if current_ok else
                {"ok": False, "hist": None, "gone": False, "reason": "当前30分钟线缺失"})
        if current_ok and not prov.get("ok"):
            data_pending.append("日线MACD历史不足")
        prev_ref = None
        if current_ok:
            if h == 1:
                prev_ref = float(current.get("open")) if current.get("open") is not None else None
            elif prev_bar is not None:
                prev_ref = float(prev_bar.get("close"))
        structure = None
        if h >= 2 and current_ok and prev_bar is not None:
            structure = bool(low > float(prev_bar["low"]) + I.EPS
                             and close > float(prev_bar["close"]) + I.EPS)
        vwap = I.compute_vwap(day_bars_upto) if current_ok else None
        ind = base["industry"]
        ind_stat = breadth.get(ind) or {}
        pc = base["prev_close"]
        rs_pct = (close / pc - 1.0) if (current_ok and close is not None and pc and pc > 0) else None
        res = I.classify(
            h=h, pre_feasible=bool(pre.get("price_feasible")),
            pre_exclude_reason=pre.get("exclude_reason") or "当日排除",
            volume_cap=pre.get("volume_cap_hands"),
            current_ok=current_ok, data_pending=data_pending,
            cum_volume_hands=cum_hands, close=close, low=low,
            price_lower=pre.get("price_lower"), price_upper=pre.get("price_upper"),
            l2=pre.get("l2"), prev_ref_close=prev_ref, bar_volume=bar_vol_hands,
            median_same_bar_volume=median_same_vol,
            price_structure=structure, macd_hist_up=macd30.get("hist_up"),
            vwap=vwap, est_status=est.get("status"),
            est_full_day_hands=est.get("estimated_full_day_hands"),
            provisional_daily_hist=prov.get("hist"), daily_gone=bool(prov.get("gone")))
        grade = res["grade"]
        pg = prev_grade.get(code)
        if prev_snap is None:
            gchange = "首次"
            changed = False
        elif pg and pg != grade:
            gchange = f"{pg}→{grade}"
            changed = True
        else:
            gchange = "—"
            changed = False
        if grade == "待核":
            next_check = "先补数据"
        elif grade == "E":
            next_check = "停止等候；收盘仍查失效和到期，次日重新计算"
        elif grade == "D":
            next_check = "注明是否收回；下一根复查"
        elif grade == "A":
            next_check = "记录依据，等收盘确认"
        elif grade == "B":
            next_check = "列出缺项，下一根复查"
        elif grade == "C":
            if res.get("distance_to_upper") is not None:
                next_check = f"距上限 {res['distance_to_upper']:.2f} 元"
            elif res.get("distance_to_lower") is not None:
                next_check = f"距下限 {res['distance_to_lower']:.2f} 元"
            else:
                next_check = "下一根复查"
        else:
            next_check = ""
        base.update(res)
        base.update({
            "grade_change": gchange, "grade_changed": changed,
            "next_check": next_check,
            "close": round(close, 4) if close is not None else None,
            "low": round(low, 4) if low is not None else None,
            "high": round(high, 4) if high is not None else None,
            "bar_open": round(float(current["open"]), 4) if current_ok else None,
            "bar_volume_hands": round(bar_vol_hands, 4) if bar_vol_hands is not None else None,
            "cum_volume_hands": round(cum_hands, 4) if cum_hands is not None else None,
            "remaining_volume_hands": (round(float(pre.get("volume_cap_hands")) - cum_hands, 4)
                                       if (cum_hands is not None and pre.get("volume_cap_hands") is not None)
                                       else None),
            "estimate_status": est.get("status"),
            "estimate_samples": est.get("samples"),
            "estimate_median_ratio": est.get("median_ratio"),
            "estimate_reason": est.get("reason") or "",
            "estimated_full_day_volume_hands": est.get("estimated_full_day_hands"),
            "median_same_bar_volume_hands": median_same_vol,
            "macd30_bars": macd30.get("bars"),
            "macd30_dif": macd30.get("dif"), "macd30_dea": macd30.get("dea"),
            "macd30_hist": macd30.get("hist"), "macd30_prev_hist": macd30.get("prev_hist"),
            "macd30_hist_up": macd30.get("hist_up"),
            "provisional_daily_hist": prov.get("hist"),
            "provisional_daily_gone": bool(prov.get("gone")),
            "vwap": round(vwap, 4) if vwap is not None else None,
            "vwap_ok": bool(close is not None and vwap is not None and close >= vwap - I.EPS),
            "price_structure_up": structure,
            "relative_strength_pct": round(rs_pct, 6) if rs_pct is not None else None,
            "benchmark": "000300.SH",
            "benchmark_ret_pct": None,
            "relative_strength_diff_pp": None,
            "relative_strength_note": "暂无沪深300盘中基准数据，仅记录个股相对昨收涨跌幅",
            "industry_peers": ind_stat.get("peers"),
            "industry_up_count": ind_stat.get("up"),
            "industry_up_ratio": ind_stat.get("up_ratio"),
            "industry_up_ratio_change": ind_stat.get("up_ratio_change"),
        })
        # 价格单位展示修正：30m 原始价即今日价格（与 premarket price basis 一致）
        rows.append(base)
    counts = {k: 0 for k in ("A", "D", "B", "C", "E", "pending")}
    for r in rows:
        g = r.get("grade")
        if g == "待核":
            counts["pending"] += 1
        elif g in counts:
            counts[g] += 1
    changes = [r["code"] for r in rows if r.get("grade_changed")]
    rep = {
        "schema": I.SCHEMA_SNAPSHOT,
        "indicator_id": I.INDICATOR_ID,
        "indicator_name": I.INDICATOR_NAME,
        "rules_version": I.RULES_VERSION,
        "rules_doc": "底部红柱双回踩策略与 30 分钟监控规则 1223-v2 试行版",
        "report_revision": I.REPORT_REVISION,
        "asof_date": target_date,
        "asof_time": tm,
        "bar_index": h,
        "generated_at_bjt": I.iso_now(),
        "status": "ok",
        "premarket_json": str(premarket_path(target_date)),
        "counts": {
            "total": len(rows),
            "monitorable": sum(1 for r in rows if r.get("monitorable")),
            **counts,
            "grade_changes": len(changes),
        },
        "grade_changes": changes,
        "industry_breadth": breadth,
        "rows": rows,
        "notes": [
            "每次只用已完成的 30 分钟线；评级按 E > D > A > B > C 优先级。",
            "预计全天量 = 当日累计量 ÷ 前 5 个完整交易日同一时点累计量占比中位数；分母无效或样本不足标待估、暂不评 A。",
            "转强三项：本根最低价与收盘价均高于上一根（午后首根对比上午末根）、30分钟柱值高于上一根、收盘不低于分时均价。",
            "VWAP 在数据源无成交额字段时按典型价 (H+L+C)/3 × 成交量估算。",
            "盘中评级只调整观察顺序，不提前成交、不改变持仓；收盘仍按日线规则确认失效与首次 RQ。",
            "相对强度与板块共振仅作备注，不参与 A 级判定；暂无沪深300盘中基准数据时相对强度基准为空。",
        ],
    }
    if write:
        write_json(snapshot_path(target_date, tm), rep)
        write_text(snapshot_md_path(target_date, tm), I.render_snapshot_markdown(rep))
        write_versions({"last_snapshot_date": target_date, "last_snapshot_time": tm})
        refresh_latest()
    return {"ok": True, "status": "ok", "asof_date": target_date,
            "asof_time": tm, "report_json": str(snapshot_path(target_date, tm)),
            "report_md": str(snapshot_md_path(target_date, tm)),
            "counts": rep["counts"]}


def available_slots(date: str) -> list[dict]:
    slots = []
    if premarket_path(date).is_file():
        slots.append({"slot": I.PRE_SLOT, "time": I.PRE_SLOT, "label": "盘前",
                      "hhmm": "0000", "session": "PREMARKET",
                      "file": premarket_path(date).name})
    for t in I.CHECKPOINT_TIMES:
        if snapshot_path(date, t).is_file():
            slots.append({"slot": I.slot_code(t), "time": t, "label": t,
                          "hhmm": I.slot_code(t), "session": "INTRADAY",
                          "file": snapshot_path(date, t).name})
    return slots


def list_dates() -> list[str]:
    dates = set()
    if reports_dir().is_dir():
        for p in reports_dir().glob("premarket_????-??-??.json"):
            dates.add(p.stem.replace("premarket_", ""))
        for p in reports_dir().glob("snapshot_????-??-??_????.json"):
            stem = p.stem
            date = stem[len("snapshot_"):len("snapshot_") + 10]
            dates.add(date)
    return sorted(dates, reverse=True)


def latest_artifact() -> dict | None:
    """返回当前最新产物 (date, time_str, path)。优先最新日期的最新快照，否则盘前。"""
    dates = list_dates()
    if not dates:
        return None
    date = dates[0]
    for t in reversed(I.CHECKPOINT_TIMES):
        p = snapshot_path(date, t)
        rep = _read_json(p)
        if report_is_current(rep, date=date, time_str=t):
            return {"date": date, "time": t, "slot": I.slot_code(t), "path": p, "report": rep}
    p = premarket_path(date)
    rep = _read_json(p)
    if report_is_current(rep, date=date, time_str=I.PRE_SLOT):
        return {"date": date, "time": I.PRE_SLOT, "slot": I.PRE_SLOT, "path": p, "report": rep}
    return None


def refresh_latest() -> dict:
    ensure_dirs()
    found = latest_artifact()
    if not found:
        return {}
    data = found["path"].read_bytes()
    _atomic_write(latest_json_path(), data)
    md = (snapshot_md_path(found["date"], found["time"])
          if found["time"] != I.PRE_SLOT else premarket_md_path(found["date"]))
    if md.is_file():
        _atomic_write(latest_md_path(), md.read_bytes())
    return {"date": found["date"], "time": found["time"], "json": str(latest_json_path())}


def write_versions(extra: dict | None = None) -> dict:
    ensure_dirs()
    info = {
        "schema": I.SCHEMA_VERSION_INFO,
        "indicator_id": I.INDICATOR_ID,
        "indicator_name": I.INDICATOR_NAME,
        "rules_version": I.RULES_VERSION,
        "report_revision": I.REPORT_REVISION,
        "report_schema_premarket": I.SCHEMA_PREMARKET,
        "report_schema_snapshot": I.SCHEMA_SNAPSHOT,
        "updated_at_bjt": I.iso_now(),
        "rule_source": "底部红柱双回踩策略与30分钟监控规则_GPT_1223-v2.md",
        "scope": "盘前价格区间/量上限 + 盘中8时点评级/记录；不含模拟交易、资金轮转、收益回测与自动下单",
    }
    if extra:
        info.update(extra)
    write_json(versions_path(), info)
    return info


def render_markdown(rep: dict) -> str:
    if rep.get("schema") == I.SCHEMA_PREMARKET:
        return I.render_premarket_markdown(rep)
    return I.render_snapshot_markdown(rep)
