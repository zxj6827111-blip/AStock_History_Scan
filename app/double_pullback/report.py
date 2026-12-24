"""底部红柱双回踩：每日 JSON / Markdown / 个股诊断与版本信息。

所有数值来自引擎已计算好的状态，不在本模块重算规则。
文件命名（共享目录 survivor_report_v1/indicators/double_pullback/reports/）：
  double_pullback_YYYY-MM-DD.json / .md
  diagnosis_YYYY-MM-DD.json
  latest.json / latest.md
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config as C

BJT = timezone(timedelta(hours=8))

ROW_FIELDS = (
    "l0", "l0_date", "l0_offset", "l1", "l1_date", "l2", "l2_date",
    "h1", "h1_date", "h2", "h2_date", "retrace1", "retrace2",
    "adv_vol1", "pb_vol1", "vol_ratio1", "adv_vol2", "pb_vol2", "vol_ratio2",
    "hist_min1", "hist_min2", "red_streak", "turn_red_date", "turn_dif", "turn_dea",
    "dif", "dea", "dea_10d_ago", "low60_min", "high_before_l0",
    "close_warning", "low_warning", "prior15_high",
)

DIAG_METRIC_FIELDS = (
    "l0", "l0_date", "l0_offset", "low60_min", "high_before_l0",
    "red_streak", "turn_red_date", "turn_dif", "turn_dea", "dif", "dea",
    "dea_10d_ago", "h1", "h1_date", "h2", "h2_date", "l1", "l1_date",
    "l2", "l2_date", "retrace1", "retrace2", "vol_ratio1", "vol_ratio2",
    "hist_min1", "hist_min2", "prior15_high", "close", "low",
)


def now_bjt() -> datetime:
    return datetime.now(BJT)


def iso_now() -> str:
    return now_bjt().strftime("%Y-%m-%d %H:%M:%S")


def _r(v, n: int = 4):
    if v is None:
        return None
    try:
        return round(float(v), n)
    except (TypeError, ValueError):
        return None


PRICE_SCALE_FIELDS = frozenset((
    "l0", "l1", "l2", "h1", "h2", "low60_min", "high_before_l0",
    "prior15_high", "close_warning", "low_warning", "close", "low",
    "turn_dif", "turn_dea", "dif", "dea", "dea_10d_ago",
    "hist_min1", "hist_min2",
))
RQ_SCALE_FIELDS = frozenset(("close", "ma5", "ma20", "ma20_floor", "l2",
                              "prior15_high", "hist"))


def _scale_val(k: str, v, anchor: float):
    if v is None:
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return v
    a = float(anchor or 1.0)
    if a <= 0:
        a = 1.0
    if k in ("hist_min1", "hist_min2", "turn_dif", "turn_dea", "dif", "dea",
             "dea_10d_ago", "hist"):
        return round(x / a, 6)
    return round(x / a, 4)


def scale_metrics(metrics: dict | None, anchor: float = 1.0) -> dict:
    """内部后复权指标 → 展示用前复权（除以报告日复权因子 anchor）。不修改原 dict。"""
    m = metrics or {}
    a = float(anchor or 1.0)
    if a <= 0:
        a = 1.0
    if abs(a - 1.0) < 1e-15:
        return dict(m)
    out = dict(m)
    for k in PRICE_SCALE_FIELDS:
        if k in out and out[k] is not None:
            out[k] = _scale_val(k, out[k], a)
    return out


def scale_rq(rq: dict | None, anchor: float = 1.0) -> dict:
    r = dict(rq or {})
    a = float(anchor or 1.0)
    if a <= 0:
        a = 1.0
    if abs(a - 1.0) < 1e-15:
        return r
    for k in RQ_SCALE_FIELDS:
        if k in r and r[k] is not None:
            r[k] = _scale_val(k, r[k], a)
    return r


def basis_text(obs: dict) -> str:
    """把关键峰谷/量比/红柱指标拼成一句触发依据。"""
    m = obs.get("metrics") or {}
    parts = []
    if m.get("l0") is not None:
        parts.append(f"L0 {_fmt_price(m.get('l0'))}（{m.get('l0_date', '—')}）")
    if m.get("h1") is not None and m.get("l1") is not None:
        parts.append(f"H1 {_fmt_price(m.get('h1'))}→L1 {_fmt_price(m.get('l1'))}"
                     f"（回撤 {_fmt_pct(m.get('retrace1'))}）")
    if m.get("h2") is not None and m.get("l2") is not None:
        parts.append(f"H2 {_fmt_price(m.get('h2'))}→L2 {_fmt_price(m.get('l2'))}"
                     f"（回撤 {_fmt_pct(m.get('retrace2'))}）")
    if m.get("vol_ratio1") is not None:
        parts.append(f"量比 {_fmt_ratio(m.get('vol_ratio1'))}/{_fmt_ratio(m.get('vol_ratio2'))}")
    if m.get("hist_min1") is not None:
        parts.append(f"红柱谷底 {_fmt_h(m.get('hist_min1'))}→{_fmt_h(m.get('hist_min2'))}")
    return "；".join(parts)


def _fmt_price(v) -> str:
    try:
        return f"{float(v):.2f}"
    except (TypeError, ValueError):
        return "—"


def _fmt_pct(v) -> str:
    try:
        return f"{float(v) * 100:.1f}%"
    except (TypeError, ValueError):
        return "—"


def _fmt_ratio(v) -> str:
    try:
        return f"{float(v) * 100:.1f}%"
    except (TypeError, ValueError):
        return "—"


def _fmt_h(v) -> str:
    try:
        return f"{float(v):.4f}"
    except (TypeError, ValueError):
        return "—"


TERMINAL_CATEGORIES = frozenset((
    "first_rq_main", "first_rq_control", "first_rq_pending", "first_rq",
    "invalid", "expired", "filtered_prior_high",
))
TERMINAL_STAGES = frozenset((
    "first_rq", "first_rq_main", "first_rq_control", "first_rq_pending",
    "invalid", "expired", "prior_high_filtered", "filtered",
))


def row_is_terminal(obs: dict | None, category: str = "") -> bool:
    """按记录实际终态判断：分类、状态、失效/过期/首次判定任一为终态即不再显示剩余观察日。"""
    obs = obs or {}
    status = str(obs.get("status") or "")
    return bool(category in TERMINAL_CATEGORIES
                or status in TERMINAL_STAGES
                or obs.get("invalidation_reason")
                or obs.get("expiry_date")
                or (obs.get("judgment_date") and status.startswith("first_rq")))


def normalize_terminal_remaining(rep: dict) -> int:
    """把已落盘报告中实际已终止行的 remaining_days 清空（定向修复，不改信号/计数）。"""
    changed = 0

    def _fix(rows):
        nonlocal changed
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            if row_is_terminal(row, str(row.get("category") or "")) and row.get("remaining_days") is not None:
                row["remaining_days"] = None
                changed += 1

    for rows in (rep.get("groups") or {}).values():
        _fix(rows)
    _fix(rep.get("rows"))
    return changed


def row_from_obs(obs: dict, category: str, anchor: float = 1.0) -> dict:
    m = scale_metrics(obs.get("metrics") or {}, anchor)
    scaled_obs = dict(obs)
    scaled_obs["metrics"] = m
    scaled_obs["rq"] = scale_rq(obs.get("rq") or {}, anchor)
    scaled_obs["last_check"] = scale_rq(obs.get("last_check") or {}, anchor)
    row = {
        "code": obs.get("code"),
        "name": obs.get("name") or "",
        "category": category,
        "status": obs.get("status"),
        "group": obs.get("group"),
        "warning_date": obs.get("warning_date"),
        "judgment_date": obs.get("judgment_date") or "",
        "last_checked": obs.get("last_checked") or "",
        "checks_done": obs.get("checks_done"),
        "remaining_days": (None if row_is_terminal(obs, category)
                           else obs.get("remaining_days")),
        "group_pending": bool(obs.get("group_pending")),
        "invalidation_reason": obs.get("invalidation_reason") or "",
        "invalidation_date": obs.get("invalidation_date") or "",
        "expiry_date": obs.get("expiry_date") or "",
        "rq": scaled_obs["rq"],
        "last_check": scaled_obs["last_check"],
        "basis": basis_text(scaled_obs),
    }
    for k in ROW_FIELDS:
        row[k] = m.get(k)
    if row["close_warning"] is None:
        row["close_warning"] = m.get("close")
    if row["low_warning"] is None:
        row["low_warning"] = m.get("low")
    return row


def density_window(cal_dates: list[str], end_date: str, warning_counts: dict,
                   universe_count: int, n: int = C.DENSITY_WINDOW_DAYS) -> dict:
    """计算 end_date 及此前 n-1 个交易日的五日预警密度。"""
    try:
        ci = cal_dates.index(end_date)
    except ValueError:
        return {"ok": False, "reason": "date_not_in_calendar", "window": []}
    if ci < n - 1:
        return {"ok": False, "reason": "insufficient_calendar", "window": []}
    window = cal_dates[ci - n + 1:ci + 1]
    counts = []
    missing = []
    for d in window:
        if d in warning_counts:
            counts.append(int(warning_counts[d]))
        else:
            counts.append(0)
            missing.append(d)
    total = sum(counts)
    ok = bool(universe_count and universe_count > 0 and not missing)
    density = (total / float(universe_count)) if (universe_count and universe_count > 0) else None
    threshold_count = None
    if universe_count and universe_count > 0:
        import math
        threshold_count = int(math.ceil(C.DENSITY_THRESHOLD * universe_count - 1e-12))
    return {
        "ok": ok,
        "window": window,
        "daily_counts": counts,
        "new_warnings_5d": total,
        "denominator": int(universe_count or 0),
        "density": density,
        "threshold": C.DENSITY_THRESHOLD,
        "threshold_count": threshold_count,
        "missing_dates": missing,
        "meets_threshold": bool(ok and density is not None
                                and density >= C.DENSITY_THRESHOLD - 1e-12),
    }


def build_report(*, date: str, universe_count: int, health: dict,
                 new_warnings: list, filtered: list, first_rq_main: list,
                 first_rq_control: list, observing: list, invalid: list,
                 expired: list, density: dict, version_info: dict,
                 generated_at: str | None = None, pending_group: list | None = None,
                 data_source_note: str = "", status: str = "ok",
                 anchors: dict | None = None) -> dict:
    gen = generated_at or iso_now()
    new_warnings = new_warnings or []
    first_rq_main = first_rq_main or []
    first_rq_control = first_rq_control or []
    observing = observing or []
    invalid = invalid or []
    expired = expired or []
    filtered = filtered or []
    pending_group = pending_group or []

    anchors = anchors or {}

    def _anchor(code) -> float:
        try:
            return float(anchors.get(code, 1.0))
        except (TypeError, ValueError):
            return 1.0

    rows = []
    for r in first_rq_main:
        rows.append(row_from_obs(r, "first_rq_main", _anchor(r.get("code"))))
    for r in first_rq_control:
        rows.append(row_from_obs(r, "first_rq_control", _anchor(r.get("code"))))
    for r in pending_group:
        rows.append(row_from_obs(r, "first_rq_pending", _anchor(r.get("code"))))
    for r in new_warnings:
        rows.append(row_from_obs(r, "new_warning", _anchor(r.get("code"))))
    for r in observing:
        rows.append(row_from_obs(r, "observing", _anchor(r.get("code"))))
    for r in invalid:
        rows.append(row_from_obs(r, "invalid", _anchor(r.get("code"))))
    for r in expired:
        rows.append(row_from_obs(r, "expired", _anchor(r.get("code"))))
    for r in filtered:
        if isinstance(r, dict) and "metrics" in r and "code" in r:
            row = row_from_obs(r, "filtered_prior_high", _anchor(r.get("code")))
        else:
            row = dict(r)
            row["category"] = "filtered_prior_high"
        rows.append(row)

    # 去重：同一股票可能在多个分组出现（例如 d 日既是新增预警又是 d 日首次 RQ），
    # 保留优先级最高的那一类用于搜索；完整事件仍保留在各分组数组里。
    by_code: dict[str, dict] = {}
    priority = {"first_rq_pending": 0, "first_rq_main": 0, "first_rq_control": 0,
                "invalid": 1, "expired": 1, "observing": 2, "new_warning": 3,
                "filtered_prior_high": 4}
    for row in rows:
        code = row.get("code")
        if not code:
            continue
        cur = by_code.get(code)
        if cur is None or priority.get(row.get("category"), 9) < priority.get(cur.get("category"), 9):
            by_code[code] = row

    counts = {
        "new_warnings_today": len(new_warnings),
        "observing": len(observing),
        "observing_continued": sum(1 for r in observing
                                   if str(r.get("warning_date") or "") < date),
        "first_rq_total": len(first_rq_main) + len(first_rq_control),
        "first_rq_main": len(first_rq_main),
        "first_rq_control": len(first_rq_control),
        "first_rq_pending": len(pending_group),
        "invalid_today": len(invalid),
        "expired_today": len(expired),
        "filtered_prior_high_today": len(filtered),
    }
    report = {
        "schema": C.SCHEMA_REPORT,
        "indicator_id": C.INDICATOR_ID,
        "indicator_name": C.INDICATOR_NAME,
        "rules_version": C.RULES_VERSION,
        "report_revision": C.REPORT_REVISION,
        "asof_date": date,
        "session": "PM",
        "asof_time": "15:00",
        "generated_at_bjt": gen,
        "status": status,
        "methodology_version": C.RULES_VERSION,
        "universe_count": int(universe_count or 0),
        "counts": counts,
        "density": density,
        "groups": {
            "first_rq_main": [row_from_obs(r, "first_rq_main", _anchor(r.get("code")))
                              for r in first_rq_main],
            "first_rq_control": [row_from_obs(r, "first_rq_control", _anchor(r.get("code")))
                                 for r in first_rq_control],
            "first_rq_pending": [row_from_obs(r, "first_rq_pending", _anchor(r.get("code")))
                                 for r in pending_group],
            "new_warnings": [row_from_obs(r, "new_warning", _anchor(r.get("code")))
                             for r in new_warnings],
            "observing": [row_from_obs(r, "observing", _anchor(r.get("code")))
                          for r in observing],
            "invalid_today": [row_from_obs(r, "invalid", _anchor(r.get("code")))
                              for r in invalid],
            "expired_today": [row_from_obs(r, "expired", _anchor(r.get("code")))
                              for r in expired],
            "filtered_today": [row_from_obs(r, "filtered_prior_high", _anchor(r.get("code")))
                               for r in filtered],
        },
        "rows": list(by_code.values()),
        "version_info": version_info or {
            "indicator_id": C.INDICATOR_ID,
            "indicator_name": C.INDICATOR_NAME,
            "rules_version": C.RULES_VERSION,
            "rules_doc": "底部红柱双回踩策略与执行方案 2026-12-23 试行版",
            "scope": "沪深北全部在市 A 股；首版截止首次 RQ/分组/日报/飞书提醒",
        },
        "data_health": health or {},
        "data_source_note": data_source_note or (
            "展示价 = 原始价 × 复权因子 ÷ 报告日复权因子（前复权）；跨日观察与规则判定内部使用"
            "后复权价（原始价 × 原因子），不受后续除权锚点变化影响；成交量用原始手数。"
            "全市场密度分母取判定日在市 A 股名单数（ST、停牌仍计入分母）。"
            "本报告为研究模拟口径，不构成投资建议。"),
        "notes": [],
    }
    return report


def render_markdown(rep: dict) -> str:
    """每日 Markdown 报告（简洁、可下载）。"""
    date = rep.get("asof_date") or ""
    c = rep.get("counts") or {}
    den = rep.get("density") or {}
    lines = [
        f"# 生存者日报｜底部红柱双回踩 {date}",
        "",
        f"> {date} · 日终 · 规则版本 {rep.get('rules_version') or ''} · "
        f"生成 {rep.get('generated_at_bjt') or ''}",
        "",
        "## 一、全市场概览",
        "",
        f"- 全市场在市 A 股（密度分母）：{rep.get('universe_count', 0):,} 只",
        f"- 今日新增 B 预警：{c.get('new_warnings_today', 0)} 只",
        f"- 持续观察：{c.get('observing', 0)} 只（其中今日新增观察 "
        f"{c.get('observing', 0) - c.get('observing_continued', 0)} 只）",
        f"- 首次 RQ：{c.get('first_rq_total', 0)} 只"
        f"（主组 {c.get('first_rq_main', 0)} / 对照组 {c.get('first_rq_control', 0)}"
        + (f" / 待分组 {c.get('first_rq_pending', 0)}" if c.get("first_rq_pending") else "")
        + "）",
        f"- 今日失效：{c.get('invalid_today', 0)} 只；今日过期：{c.get('expired_today', 0)} 只"
        + (f"；前高剔除：{c.get('filtered_prior_high_today', 0)} 只"
           if c.get("filtered_prior_high_today") else ""),
        "",
        "## 二、五日预警密度",
        "",
    ]
    if den.get("ok"):
        lines.append(
            f"- 五日窗口：{'、'.join(den.get('window') or [])}")
        lines.append(
            f"- 五日新增：{den.get('new_warnings_5d', 0)} 只 / 分母 {den.get('denominator', 0):,} 只"
            f" = **{float(den.get('density') or 0) * 100:.4f}%**"
            f"（阈值 1%，对应 {den.get('threshold_count')} 只）")
    else:
        lines.append(f"- 五日密度：{den.get('reason') or '不可用'}")
    lines.append("")

    def _table(title: str, rows: list, extra_cols: list[str] | None = None):
        lines.append(f"## {title}")
        lines.append("")
        if not rows:
            lines.append("（无）")
            lines.append("")
            return
        headers = ["股票", "代码", "B 预警日", "L2", "第一次回撤", "第二次回撤",
                   "量比1/2", "红柱谷底1→2", "触发依据"]
        lines.append("| " + " | ".join(headers) + " |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for r in rows:
            lines.append(
                f"| {r.get('name') or ''} | {r.get('code') or ''} | "
                f"{r.get('warning_date') or ''} | {_fmt_price(r.get('l2'))} | "
                f"{_fmt_pct(r.get('retrace1'))} | {_fmt_pct(r.get('retrace2'))} | "
                f"{_fmt_ratio(r.get('vol_ratio1'))}/{_fmt_ratio(r.get('vol_ratio2'))} | "
                f"{_fmt_h(r.get('hist_min1'))}→{_fmt_h(r.get('hist_min2'))} | "
                f"{r.get('basis') or ''} |")
        lines.append("")

    g = rep.get("groups") or {}
    _table("三、首次 RQ · 主组", g.get("first_rq_main") or [])
    _table("四、首次 RQ · 对照组", g.get("first_rq_control") or [])
    if g.get("first_rq_pending"):
        _table("五、首次 RQ · 待分组（缺数据暂停）", g.get("first_rq_pending") or [])
    _table("六、今日新增 B 预警", g.get("new_warnings") or [])
    _table("七、持续观察名单", g.get("observing") or [])
    _table("八、今日失效", g.get("invalid_today") or [])
    _table("九、今日过期", g.get("expired_today") or [])
    if g.get("filtered_today"):
        _table("十、前高剔除（不计入新增预警/密度）", g.get("filtered_today") or [])
    lines.extend([
        "---",
        "",
        rep.get("data_source_note") or "",
        "",
        "首版仅覆盖 B 预警、观察、首次 RQ 与分组；不包含模拟买卖、资金轮转、收益回测与自动下单。",
        "",
    ])
    return "\n".join(lines)


def compact_diag_metrics(metrics: dict) -> dict:
    out = {}
    for k in DIAG_METRIC_FIELDS:
        if k in metrics and metrics[k] is not None:
            out[k] = metrics[k]
    return out


def build_diagnosis(*, date: str, universe_count: int,
                    records: dict, generated_at: str | None = None,
                    anchors: dict | None = None) -> dict:
    """records: code → {name, stage, failed, metrics, group?, ...}"""
    anchors = anchors or {}
    stocks = {}
    for code, rec in sorted(records.items()):
        try:
            anchor = float(anchors.get(code, 1.0))
        except (TypeError, ValueError):
            anchor = 1.0
        sm = scale_metrics(rec.get("metrics") or {}, anchor)
        if rec.get("basis"):
            basis = basis_text({**rec, "metrics": sm})
        else:
            basis = rec.get("basis") or ""
        stage = rec.get("stage") or ""
        terminal = (stage in TERMINAL_STAGES
                    or bool(rec.get("invalidation_reason"))
                    or bool(rec.get("expiry_date"))
                    or (rec.get("judgment_date") and stage.startswith("first_rq")))
        stocks[code] = {
            "name": rec.get("name") or "",
            "stage": stage,
            "failed": rec.get("failed") or [],
            "metrics": compact_diag_metrics(sm),
            "group": rec.get("group"),
            "warning_date": rec.get("warning_date"),
            "judgment_date": rec.get("judgment_date"),
            "remaining_days": (None if terminal else rec.get("remaining_days")),
            "invalidation_reason": rec.get("invalidation_reason") or "",
            "invalidation_date": rec.get("invalidation_date") or "",
            "last_checked": rec.get("last_checked") or "",
            "checks_done": rec.get("checks_done"),
            "last_check": scale_rq(rec.get("last_check") or {}, anchor),
            "rq": scale_rq(rec.get("rq") or {}, anchor),
            "basis": basis,
            "warning_metrics": compact_diag_metrics(sm),
        }
    return {
        "schema": C.SCHEMA_DIAGNOSIS,
        "indicator_id": C.INDICATOR_ID,
        "rules_version": C.RULES_VERSION,
        "report_revision": C.REPORT_REVISION,
        "asof_date": date,
        "generated_at_bjt": generated_at or iso_now(),
        "universe_count": int(universe_count or 0),
        "count": len(stocks),
        "stocks": stocks,
    }


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def write_json(path: Path, obj: dict) -> None:
    _atomic_write(path, (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def write_text(path: Path, text: str) -> None:
    _atomic_write(path, text.encode("utf-8"))


def write_report(date: str, rep: dict, diag: dict | None = None) -> dict:
    """落盘日报 JSON/MD、诊断与 latest（调用方保证 date 是最新或历史回放）。"""
    C.ensure_dirs()
    jp = C.report_path(date)
    mp = C.markdown_path(date)
    write_json(jp, rep)
    write_text(mp, render_markdown(rep))
    out = {"json": str(jp), "md": str(mp)}
    if diag is not None:
        dp = C.diagnosis_path(date)
        write_json(dp, diag)
        out["diagnosis"] = str(dp)
    return out


def refresh_latest(date: str | None = None) -> dict:
    """把 latest.json/latest.md 指向最新日期报告（按文件名日期最大者）。"""
    C.ensure_dirs()
    files = sorted(C.REPORTS_DIR.glob("double_pullback_????-??-??.json"))
    if not files:
        return {}
    if date:
        jp = C.report_path(date)
        if not jp.is_file():
            return {}
    else:
        jp = files[-1]
        date = jp.stem.replace("double_pullback_", "")
    rep = json.loads(jp.read_text(encoding="utf-8"))
    json_bytes = jp.read_bytes()
    _atomic_write(C.latest_json_path(), json_bytes)
    mp = C.markdown_path(date)
    if mp.is_file():
        _atomic_write(C.latest_md_path(), mp.read_bytes())
    return {"date": date, "json": str(C.latest_json_path()), "md": str(C.latest_md_path())}


def write_version_info(extra: dict | None = None) -> dict:
    info = {
        "schema": C.SCHEMA_VERSION_INFO,
        "indicator_id": C.INDICATOR_ID,
        "indicator_name": C.INDICATOR_NAME,
        "rules_version": C.RULES_VERSION,
        "report_revision": C.REPORT_REVISION,
        "report_schema": C.SCHEMA_REPORT,
        "diagnosis_schema": C.SCHEMA_DIAGNOSIS,
        "state_schema": C.SCHEMA_STATE,
        "updated_at_bjt": iso_now(),
        "rule_source": "底部红柱双回踩策略与执行方案_GPT_试行版_20261223.md",
        "scope": "首版：全市场 B 预警/观察/首次 RQ/分组/日报/飞书提醒；不含模拟交易",
    }
    if extra:
        info.update(extra)
    write_json(C.versions_path(), info)
    return info
