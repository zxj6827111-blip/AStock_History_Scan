"""生存者报告只读 API：读 survivor_report_v1/reports/ 下的 JSON/Markdown。

报告由 daily_live_job 挂点在切片重建成功后自动生成（盘中 30m 档=半小时版、
午盘档=午盘版、晚间档=日终版）；本模块只读产物，不碰任何业务库。
环境变量 BAZI_SURVIVOR_DIR 可覆盖模块目录（沙箱验收用）。

2026-12-23 起支持多指标：
  - 省略 indicator 或 indicator=macd_mtm：保持旧版 MACD & MTM 行为（完全向后兼容）；
  - indicator=double_pullback：底部红柱双回踩全市场日终日报（每日一份，无档位）。
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SURVIVOR_DIR = Path(os.environ.get("BAZI_SURVIVOR_DIR",
                                   str(ROOT / "survivor_report_v1")))
SLOT_RE = re.compile(r"^survivor_(\d{4}-\d{2}-\d{2})_(\d{4})_([A-Z]+)\.json$")
DP_FILE_RE = re.compile(r"^double_pullback_(\d{4}-\d{2}-\d{2})\.json$")
DP_MD_RE = re.compile(r"^double_pullback_(\d{4}-\d{2}-\d{2})\.md$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# 与 app/double_pullback/config.py 的 REPORT_REVISION 保持一致；旧错误包无此标记
DP_REPORT_REVISION = "20261223-r2"
IA_INDICATOR_ID = "double_pullback_intraday"
IA_REPORT_REVISION = "20261223-v2-r1"
IA_PRE_SLOT = "PRE"
IA_TIMES = ("10:00", "10:30", "11:00", "11:30", "13:30", "14:00", "14:30", "15:00")
IA_TIME_TO_CODE = {t: t.replace(":", "") for t in IA_TIMES}
IA_CODE_TO_TIME = {v: k for k, v in IA_TIME_TO_CODE.items()}
IA_PREMARKET_RE = re.compile(r"^premarket_(\d{4}-\d{2}-\d{2})\.json$")
IA_SNAPSHOT_RE = re.compile(r"^snapshot_(\d{4}-\d{2}-\d{2})_(\d{4})\.json$")
IA_PREMARKET_MD_RE = re.compile(r"^premarket_(\d{4}-\d{2}-\d{2})\.md$")
IA_SNAPSHOT_MD_RE = re.compile(r"^snapshot_(\d{4}-\d{2}-\d{2})_(\d{4})\.md$")


def _valid_date(s) -> bool:
    s = str(s or "")
    if not DATE_RE.match(s):
        return False
    try:
        return datetime.strptime(s, "%Y-%m-%d").strftime("%Y-%m-%d") == s
    except ValueError:
        return False

INDICATORS = [
    {"id": "macd_mtm", "name": "MACD & MTM", "default": True,
     "frequency": "盘中 30 分钟 / 午盘 / 日终",
     "description": "原生存者日报，节气月股票池，保留原有页面与推送"},
    {"id": "double_pullback", "name": "底部红柱双回踩", "default": False,
     "frequency": "每交易日收盘后",
     "description": "沪深北全部在市 A 股；B 预警、观察、首次 RQ、主组/对照组"},
    {"id": "double_pullback_intraday", "name": "底部红柱双回踩·30分钟监控", "default": False,
     "frequency": "盘前 + 10:00/10:30/11:00/11:30/13:30/14:00/14:30/15:00",
     "description": "盘前价格区间/量上限 + 盘中 A/D/B/C/待核/E 观察意见；不含模拟交易与自动下单"},
]


import survivor_naming as N


class SurvivorUnavailable(Exception):
    """报告产物缺失（503）。"""


class SurvivorError(Exception):
    """参数错误（400）。"""


def _report_dir() -> Path:
    d = Path(SURVIVOR_DIR) / "reports"
    if not d.is_dir():
        raise SurvivorUnavailable(f"报告目录不存在：{d}")
    return d


def _dp_dir() -> Path:
    env = os.environ.get("BAZI_DP_INDICATOR_DIR")
    return Path(env) if env else (Path(SURVIVOR_DIR) / "indicators" / "double_pullback")


def _dp_report_dir() -> Path:
    d = _dp_dir() / "reports"
    if not d.is_dir():
        raise SurvivorUnavailable(f"双回踩报告目录不存在：{d}")
    return d


def _dp_read_obj(path: Path):
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def _dp_report_ok(path: Path, date_str: str | None = None):
    """逐文件校验日报：修订标记、日期、状态；文件名日期与 asof_date 必须一致。"""
    obj = _dp_read_obj(path)
    if not obj:
        return None
    if str(obj.get("report_revision") or "") != DP_REPORT_REVISION:
        return None
    if str(obj.get("indicator_id") or "") != "double_pullback":
        return None
    if str(obj.get("status") or "") != "ok":
        return None
    uc = obj.get("universe_count")
    if isinstance(uc, bool) or not isinstance(uc, int) or uc <= 0:
        return None
    d = str(obj.get("asof_date") or "")
    if not _valid_date(d):
        return None
    m = DP_FILE_RE.match(path.name)
    if m and m.group(1) != d:
        return None
    if date_str is not None and d != date_str:
        return None
    return obj


def _dp_diag_ok(path: Path, date_str: str, expected_universe=None):
    """逐文件校验诊断：修订/日期/必填 count+universe_count/明细数/对应日报在市数。"""
    obj = _dp_read_obj(path)
    if not obj:
        return None
    if str(obj.get("report_revision") or "") != DP_REPORT_REVISION:
        return None
    if str(obj.get("asof_date") or "") != date_str:
        return None
    if "count" not in obj or "universe_count" not in obj:
        return None
    stocks = obj.get("stocks")
    if not isinstance(stocks, dict):
        return None
    try:
        declared = int(obj.get("count"))
        universe = int(obj.get("universe_count"))
    except (TypeError, ValueError):
        return None
    if declared != len(stocks) or universe != declared:
        return None
    if expected_universe is not None:
        try:
            if universe != int(expected_universe):
                return None
        except (TypeError, ValueError):
            return None
    return obj


def _dp_report_files(d: Path) -> list[tuple[str, Path, dict]]:
    out = []
    for f in d.glob("double_pullback_????-??-??.json"):
        m = DP_FILE_RE.match(f.name)
        if not m:
            continue
        rep = _dp_report_ok(f, m.group(1))
        if rep is not None:
            out.append((m.group(1), f, rep))
    out.sort(key=lambda x: x[0], reverse=True)
    return out


def _dp_latest_valid(d: Path):
    files = _dp_report_files(d)
    return files[0] if files else None


def _indicator(q: dict) -> str:
    raw = (q.get("indicator") or [""])[0].strip().lower()
    if raw in ("", "macd_mtm", "macd_mtm_v2", "legacy"):
        return "macd_mtm"
    if raw == "double_pullback":
        return "double_pullback"
    if raw in ("double_pullback_intraday", "dp_intraday", "intraday"):
        return "double_pullback_intraday"
    raise SurvivorError(f"未知指标：{raw}")


def _read_json(path: Path) -> dict:
    if not path.is_file():
        raise SurvivorUnavailable(f"缺少数据文件：{path.name}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SurvivorUnavailable(f"数据文件无法读取：{path.name}") from exc


def latest() -> dict:
    rep = N.normalize_report(_read_json(_report_dir() / "latest.json"))
    rep["slots_today"] = _slots_of(rep.get("asof_date") or "")
    rep["indicator"] = "macd_mtm"
    return rep


def dp_latest() -> dict:
    d = _dp_report_dir()
    found = _dp_latest_valid(d)
    if not found:
        raise SurvivorUnavailable("双回踩日报版本过旧或尚未发布有效版本（旧报告已隐藏）")
    _date, _p, rep = found
    rep = dict(rep)
    rep["indicator"] = "double_pullback"
    return rep


def _slots_of(date_str: str) -> list[dict]:
    """某日的全部档位（按时间升序），供网页切换查看。"""
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date_str or ""):
        return []
    out = []
    for f in _report_dir().glob(f"survivor_{date_str}_*.json"):
        m = SLOT_RE.match(f.name)
        if m:
            out.append({"date": m.group(1), "hhmm": m.group(2),
                        "session": m.group(3), "file": f.name})
    out.sort(key=lambda x: (x["hhmm"], x["session"]))
    return out


def slots(q: dict) -> dict:
    date_str = (q.get("date") or [""])[0]
    if not date_str:
        raise SurvivorError("缺少 date 参数（YYYY-MM-DD）")
    return {"date": date_str, "slots": _slots_of(date_str), "indicator": "macd_mtm"}


def dp_slots(q: dict) -> dict:
    date_str = (q.get("date") or [""])[0]
    if not _valid_date(date_str):
        raise SurvivorError("缺少或非法 date 参数（YYYY-MM-DD）")
    try:
        d = _dp_report_dir()
    except SurvivorUnavailable:
        return {"date": date_str, "slots": [], "indicator": "double_pullback"}
    if _dp_report_ok(d / f"double_pullback_{date_str}.json", date_str) is None:
        return {"date": date_str, "slots": [], "indicator": "double_pullback"}
    return {"date": date_str,
            "slots": [{"date": date_str, "hhmm": "1500", "session": "PM",
                       "file": f"double_pullback_{date_str}.json"}],
            "indicator": "double_pullback"}


def dates(_q: dict) -> dict:
    """所有留有报告的交易日（降序）及档位数，供网页直接选历史日期。"""
    counts: dict[str, int] = {}
    for f in _report_dir().glob("survivor_*.json"):
        m = SLOT_RE.match(f.name)
        if m:
            counts[m.group(1)] = counts.get(m.group(1), 0) + 1
    return {"dates": [{"date": d, "slots": n}
                      for d, n in sorted(counts.items(), reverse=True)],
            "indicator": "macd_mtm"}


def dp_dates(_q: dict) -> dict:
    try:
        d = _dp_report_dir()
    except SurvivorUnavailable:
        return {"dates": [], "indicator": "double_pullback"}
    out = [{"date": dt, "slots": 1} for dt, _p, _rep in _dp_report_files(d)]
    return {"dates": out, "indicator": "double_pullback"}


def slot(q: dict) -> dict:
    date_str = (q.get("date") or [""])[0]
    hhmm = (q.get("hhmm") or [""])[0]
    session = (q.get("session") or [""])[0]
    if not (re.match(r"^\d{4}-\d{2}-\d{2}$", date_str)
            and re.match(r"^\d{4}$", hhmm) and re.match(r"^[A-Z]+$", session)):
        raise SurvivorError("参数需 date=YYYY-MM-DD&hhmm=HHMM&session=SESSION")
    return N.normalize_report(_read_json(
        _report_dir() / f"survivor_{date_str}_{hhmm}_{session}.json"))


def dp_slot(q: dict) -> dict:
    date_str = (q.get("date") or [""])[0]
    if not _valid_date(date_str):
        raise SurvivorError("参数需有效 date=YYYY-MM-DD")
    d = _dp_report_dir()
    p = d / f"double_pullback_{date_str}.json"
    if not p.is_file():
        raise SurvivorUnavailable(f"缺少数据文件：{p.name}")
    rep = _dp_report_ok(p, date_str)
    if rep is None:
        raise SurvivorUnavailable("双回踩日报版本过旧或与日期不一致（旧报告已隐藏）")
    rep = dict(rep)
    rep["indicator"] = "double_pullback"
    return rep


def _safe_export(d: Path, name: str, patterns: tuple, latest_name: str) -> tuple[bytes, str]:
    if name != latest_name:
        m = None
        for p in patterns:
            m = p.match(name)
            if m:
                break
        if not m:
            raise SurvivorError("非法文件名")
        if m.groups() and not _valid_date(m.group(1)):
            raise SurvivorError("非法日期")
    p = d / name
    if not p.is_file():
        raise SurvivorUnavailable(f"缺少文件：{name}")
    try:
        return p.read_bytes(), name
    except OSError as exc:
        raise SurvivorUnavailable(f"文件无法读取：{name}") from exc


def export_md(q: dict) -> tuple[bytes, str]:
    indicator = _indicator(q)
    name = (q.get("name") or ["latest.md"])[0]
    if indicator == "double_pullback_intraday":
        return ia_export_md(q)
    if indicator == "double_pullback":
        # 参数校验先于目录检查：非法文件名/日期一律 400（不因目录缺失变成 503）
        if name != "latest.md":
            m = DP_MD_RE.match(name)
            if not m:
                raise SurvivorError("非法文件名")
            if not _valid_date(m.group(1)):
                raise SurvivorError("非法日期")
        d = _dp_report_dir()
        if name == "latest.md":
            found = _dp_latest_valid(d)
            if not found:
                raise SurvivorUnavailable("双回踩日报版本过旧或尚未发布有效版本（旧报告已隐藏）")
            date_str = found[0]
        else:
            date_str = DP_MD_RE.match(name).group(1)
        rep = _dp_report_ok(d / f"double_pullback_{date_str}.json", date_str)
        if rep is None:
            raise SurvivorUnavailable("双回踩日报版本过旧或与日期不一致（旧报告已隐藏）")
        # 以合格 JSON 为准重新渲染 Markdown，旧版/被替换的 md 文件不会进入下载
        try:
            from double_pullback import report as DP_REPORT  # noqa: WPS433
            data = DP_REPORT.render_markdown(rep).encode("utf-8")
        except Exception as exc:  # noqa: BLE001
            raise SurvivorUnavailable(f"双回踩日报 Markdown 渲染失败：{type(exc).__name__}") from exc
        return data, name
    if name != "latest.md" and not SLOT_RE.match(name.replace(".md", ".json")):
        raise SurvivorError("非法文件名")
    p = _report_dir() / name
    if not p.is_file():
        raise SurvivorUnavailable(f"缺少文件：{name}")
    try:
        data = p.read_bytes()
    except OSError as exc:
        raise SurvivorUnavailable(f"文件无法读取：{name}") from exc
    return data, name


def _norm_name(s: str) -> str:
    return re.sub(r"[\s*＊]", "", str(s or "")).upper()


def _normalize_stock_query(q: str) -> str:
    return re.sub(r"\s+", "", str(q or "")).upper()


def stock(q: dict) -> dict:
    """个股诊断查询（双回踩）：按代码精确、代码前缀或名称子串匹配。"""
    indicator = _indicator(q)
    if indicator != "double_pullback":
        raise SurvivorError("个股诊断仅支持 indicator=double_pullback")
    query = (q.get("code") or q.get("q") or [""])[0].strip()
    if not query:
        raise SurvivorError("缺少 code 参数（代码或名称）")
    date_str = (q.get("date") or [""])[0].strip()
    if date_str and not _valid_date(date_str):
        raise SurvivorError("date 需为有效日期 YYYY-MM-DD")
    ddir = _dp_report_dir()
    if not date_str:
        found = _dp_latest_valid(ddir)
        if not found:
            raise SurvivorUnavailable("尚无双回踩有效日报")
        date_str = found[0]
    dp = ddir / f"diagnosis_{date_str}.json"
    rep_path = ddir / f"double_pullback_{date_str}.json"
    rep_ok = _dp_report_ok(rep_path, date_str) if rep_path.is_file() else None
    if rep_ok is None:
        raise SurvivorUnavailable(
            f"{date_str} 缺少合格日报或在市数，无法校验个股诊断")
    expected_universe = rep_ok.get("universe_count")
    diag = _dp_diag_ok(dp, date_str, expected_universe) if dp.is_file() else None
    if diag is not None:
        stocks = diag.get("stocks") or {}
        norm = _normalize_stock_query(query)
        code6 = norm.split(".")[0]
        exact = None
        if norm in stocks:
            exact = norm
        elif "." not in norm:
            for c in stocks:
                if c.startswith(code6 + ".") or c == code6:
                    exact = c
                    break
        if exact:
            rec = dict(stocks[exact] or {})
            rec.update({"code": exact, "date": date_str})
            return {"ok": True, "indicator": "double_pullback", "date": date_str,
                    "query": query, "match": rec, "matches": []}
        nq = _norm_name(norm)
        matches = []
        for c, rec in stocks.items():
            nm = str((rec or {}).get("name") or "")
            if norm in c.upper() or (nq and nq in _norm_name(nm.upper())):
                matches.append({"code": c, "name": nm,
                                "stage": (rec or {}).get("stage"),
                                "group": (rec or {}).get("group"),
                                "failed": (rec or {}).get("failed") or []})
        matches.sort(key=lambda x: x["code"])
        return {"ok": True, "indicator": "double_pullback", "date": date_str,
                "query": query, "match": None, "matches": matches[:30]}
    # 诊断文件缺失：尝试现场重算单只（服务器端可用；客户机只读则失败）
    try:
        from double_pullback import engine as E  # noqa: WPS433
        res = E.diagnose_stock(query, date_str)
        if res.get("ok"):
            return {"ok": True, "indicator": "double_pullback", "date": date_str,
                    "query": query, "match": res, "matches": []}
        raise SurvivorUnavailable(str(res.get("error") or "无该股诊断"))
    except SurvivorUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        raise SurvivorUnavailable(f"缺少 {date_str} 诊断文件且无法现场重算："
                                  f"{type(exc).__name__}") from exc


# ---------------------------------------------------------------- 30分钟监控（只读）

def _ia_reports_dir() -> Path:
    env = os.environ.get("BAZI_DP_INTRADAY_DIR")
    base = Path(env) if env else (_dp_dir() / "intraday")
    d = base / "reports"
    if not d.is_dir():
        raise SurvivorUnavailable(f"30分钟监控报告目录不存在：{d}")
    return d


def _ia_read_obj(path: Path):
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def _ia_report_ok(path: Path, date_str: str | None = None,
                  slot: str | None = None):
    obj = _ia_read_obj(path)
    if not obj:
        return None
    if str(obj.get("report_revision") or "") != IA_REPORT_REVISION:
        return None
    if str(obj.get("indicator_id") or "") != IA_INDICATOR_ID:
        return None
    if str(obj.get("status") or "") != "ok":
        return None
    d = str(obj.get("asof_date") or "")
    if not _valid_date(d):
        return None
    if date_str is not None and d != date_str:
        return None
    s = str(slot or (IA_PRE_SLOT if obj.get("schema") == "double_pullback_intraday_premarket_v1" else ""))
    if s == IA_PRE_SLOT:
        if obj.get("schema") != "double_pullback_intraday_premarket_v1":
            return None
        if obj.get("session") != "PREMARKET":
            return None
    else:
        tm = IA_CODE_TO_TIME.get(s) or (s if s in IA_TIMES else "")
        if not tm:
            return None
        if obj.get("schema") != "double_pullback_intraday_snapshot_v1":
            return None
        if str(obj.get("asof_time") or "") != tm:
            return None
    return obj


def _ia_valid_slots(d: Path, date_str: str) -> list[dict]:
    out = []
    pp = d / f"premarket_{date_str}.json"
    if pp.is_file() and _ia_report_ok(pp, date_str, IA_PRE_SLOT):
        out.append({"slot": IA_PRE_SLOT, "hhmm": "0000", "session": "PREMARKET",
                    "time": IA_PRE_SLOT, "label": "盘前", "file": pp.name})
    for tm in IA_TIMES:
        code = IA_TIME_TO_CODE[tm]
        sp = d / f"snapshot_{date_str}_{code}.json"
        if sp.is_file() and _ia_report_ok(sp, date_str, code):
            out.append({"slot": code, "hhmm": code, "session": "INTRADAY",
                        "time": tm, "label": tm, "file": sp.name})
    return out


def _ia_valid_dates(d: Path) -> list[str]:
    dates = set()
    for p in d.glob("premarket_????-??-??.json"):
        m = IA_PREMARKET_RE.match(p.name)
        if m and _ia_report_ok(p, m.group(1), IA_PRE_SLOT):
            dates.add(m.group(1))
    for p in d.glob("snapshot_????-??-??_????.json"):
        m = IA_SNAPSHOT_RE.match(p.name)
        if m and _ia_report_ok(p, m.group(1), m.group(2)):
            dates.add(m.group(1))
    return sorted(dates, reverse=True)


def _ia_latest_valid(d: Path):
    dates = _ia_valid_dates(d)
    if not dates:
        return None
    date_str = dates[0]
    for tm in reversed(IA_TIMES):
        code = IA_TIME_TO_CODE[tm]
        p = d / f"snapshot_{date_str}_{code}.json"
        rep = _ia_report_ok(p, date_str, code)
        if rep:
            return date_str, code, p, rep
    p = d / f"premarket_{date_str}.json"
    rep = _ia_report_ok(p, date_str, IA_PRE_SLOT)
    if rep:
        return date_str, IA_PRE_SLOT, p, rep
    return None


def ia_latest() -> dict:
    d = _ia_reports_dir()
    found = _ia_latest_valid(d)
    if not found:
        raise SurvivorUnavailable("尚无有效的30分钟监控报告")
    _date, code, _p, rep = found
    rep = dict(rep)
    rep["indicator"] = IA_INDICATOR_ID
    rep["slot"] = code
    return rep


def ia_dates(_q: dict) -> dict:
    try:
        d = _ia_reports_dir()
    except SurvivorUnavailable:
        return {"dates": [], "indicator": IA_INDICATOR_ID}
    out = []
    for dt in _ia_valid_dates(d):
        out.append({"date": dt, "slots": len(_ia_valid_slots(d, dt))})
    return {"dates": out, "indicator": IA_INDICATOR_ID}


def ia_slots(q: dict) -> dict:
    date_str = (q.get("date") or [""])[0]
    if not _valid_date(date_str):
        raise SurvivorError("缺少或非法 date 参数（YYYY-MM-DD）")
    try:
        d = _ia_reports_dir()
    except SurvivorUnavailable:
        return {"date": date_str, "slots": [], "indicator": IA_INDICATOR_ID}
    return {"date": date_str, "slots": _ia_valid_slots(d, date_str),
            "indicator": IA_INDICATOR_ID}


def _ia_slot_arg(q: dict) -> str:
    raw = (q.get("slot") or q.get("time") or q.get("hhmm") or [""])[0].strip()
    if not raw:
        return ""
    if raw.upper() == IA_PRE_SLOT:
        return IA_PRE_SLOT
    if raw in IA_TIMES:
        return IA_TIME_TO_CODE[raw]
    if raw in IA_CODE_TO_TIME:
        return raw
    raise SurvivorError("slot 需为 PRE 或 10:00/1030 等检查时点")


def ia_slot(q: dict) -> dict:
    date_str = (q.get("date") or [""])[0]
    if not _valid_date(date_str):
        raise SurvivorError("参数需有效 date=YYYY-MM-DD")
    d = _ia_reports_dir()
    slot = _ia_slot_arg(q)
    if not slot:
        valid = _ia_valid_slots(d, date_str)
        if not valid:
            raise SurvivorUnavailable(f"缺少 {date_str} 的30分钟监控报告")
        slot = valid[-1]["slot"]
    p = (d / f"premarket_{date_str}.json" if slot == IA_PRE_SLOT
         else d / f"snapshot_{date_str}_{slot}.json")
    rep = _ia_report_ok(p, date_str, slot)
    if rep is None:
        raise SurvivorUnavailable(f"缺少或不合格的30分钟监控报告：{p.name}")
    rep = dict(rep)
    rep["indicator"] = IA_INDICATOR_ID
    rep["slot"] = slot
    return rep


def ia_export_md(q: dict) -> tuple[bytes, str]:
    name = (q.get("name") or ["latest.md"])[0]
    date_str = slot = ""
    if name != "latest.md":
        m = IA_PREMARKET_MD_RE.match(name)
        if m:
            date_str, slot = m.group(1), IA_PRE_SLOT
        else:
            m = IA_SNAPSHOT_MD_RE.match(name)
            if not m:
                raise SurvivorError("非法文件名")
            date_str, slot = m.group(1), m.group(2)
        if not _valid_date(date_str) or (slot != IA_PRE_SLOT and slot not in IA_CODE_TO_TIME):
            raise SurvivorError("非法日期或时点")
    d = _ia_reports_dir()
    if name == "latest.md":
        found = _ia_latest_valid(d)
        if not found:
            raise SurvivorUnavailable("尚无有效的30分钟监控报告")
        date_str, slot = found[0], found[1]
    p = (d / f"premarket_{date_str}.json" if slot == IA_PRE_SLOT
         else d / f"snapshot_{date_str}_{slot}.json")
    rep = _ia_report_ok(p, date_str, slot)
    if rep is None:
        raise SurvivorUnavailable("缺少或不合格的30分钟监控报告")
    try:
        from double_pullback import intraday as IA  # noqa: WPS433
        text = (IA.render_premarket_markdown(rep) if slot == IA_PRE_SLOT
                else IA.render_snapshot_markdown(rep))
    except Exception as exc:  # noqa: BLE001
        raise SurvivorUnavailable(f"30分钟监控 Markdown 渲染失败：{type(exc).__name__}") from exc
    return text.encode("utf-8"), name


def ia_stock(q: dict) -> dict:
    query = (q.get("code") or q.get("q") or [""])[0].strip()
    if not query:
        raise SurvivorError("缺少 code 参数（代码或名称）")
    date_str = (q.get("date") or [""])[0].strip()
    d = _ia_reports_dir()
    if not date_str:
        found = _ia_latest_valid(d)
        if not found:
            raise SurvivorUnavailable("尚无有效的30分钟监控报告")
        date_str = found[0]
    if not _valid_date(date_str):
        raise SurvivorError("date 需为有效日期 YYYY-MM-DD")
    slot = _ia_slot_arg(q)
    if not slot:
        valid = _ia_valid_slots(d, date_str)
        if not valid:
            raise SurvivorUnavailable(f"缺少 {date_str} 的30分钟监控报告")
        slot = valid[-1]["slot"]
    p = (d / f"premarket_{date_str}.json" if slot == IA_PRE_SLOT
         else d / f"snapshot_{date_str}_{slot}.json")
    rep = _ia_report_ok(p, date_str, slot)
    if rep is None:
        raise SurvivorUnavailable(f"缺少或不合格的30分钟监控报告：{p.name}")
    rows = rep.get("rows") or []
    norm = _normalize_stock_query(query)
    code6 = norm.split(".")[0]
    exact = None
    for r in rows:
        c = str(r.get("code") or "")
        if norm == c.upper():
            exact = r
            break
        if "." not in norm and c.split(".")[0] == code6:
            exact = r
            break
    if exact is not None:
        rec = dict(exact)
        rec.update({"date": date_str, "slot": slot})
        return {"ok": True, "indicator": IA_INDICATOR_ID, "date": date_str,
                "slot": slot, "query": query, "match": rec, "matches": []}
    nq = _norm_name(norm)
    matches = []
    for r in rows:
        c = str(r.get("code") or "")
        nm = str(r.get("name") or "")
        if norm in c.upper() or (nq and nq in _norm_name(nm.upper())):
            matches.append({"code": c, "name": nm, "grade": r.get("grade"),
                            "grade_change": r.get("grade_change"),
                            "advice": r.get("advice")})
    matches.sort(key=lambda x: x["code"])
    return {"ok": True, "indicator": IA_INDICATOR_ID, "date": date_str,
            "slot": slot, "query": query, "match": None, "matches": matches[:30]}


def indicators(_q: dict) -> dict:
    return {"indicators": INDICATORS, "default": "macd_mtm"}


def dispatch(path: str, q: dict) -> dict:
    if path == "/api/survivor/indicators":
        return indicators(q)
    indicator = _indicator(q)
    if path == "/api/survivor/latest":
        if indicator == "double_pullback_intraday":
            return ia_latest()
        return dp_latest() if indicator == "double_pullback" else latest()
    if path == "/api/survivor/dates":
        if indicator == "double_pullback_intraday":
            return ia_dates(q)
        return dp_dates(q) if indicator == "double_pullback" else dates(q)
    if path == "/api/survivor/slots":
        if indicator == "double_pullback_intraday":
            return ia_slots(q)
        return dp_slots(q) if indicator == "double_pullback" else slots(q)
    if path == "/api/survivor/slot":
        if indicator == "double_pullback_intraday":
            return ia_slot(q)
        return dp_slot(q) if indicator == "double_pullback" else slot(q)
    if path == "/api/survivor/stock":
        if indicator == "double_pullback_intraday":
            return ia_stock(q)
        return stock(q)
    raise SurvivorError("未知的生存者报告接口")
