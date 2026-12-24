"""底部红柱双回踩 · 30 分钟监控规则（1223-v2 试行版，纯规则与格式化）。

依据《底部红柱双回踩策略与 30 分钟监控规则_GPT_1223-v2.md》第一至四节、第七节。
只做盘前区间/量上限与盘中 8 次观察评级；不生成模拟买卖、资金轮转或收益回测。
日线 B/RQ/分组口径沿用现有全市场双回踩引擎（按用户确认保持全市场动态分母）。
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

CHECKPOINT_TIMES = ("10:00", "10:30", "11:00", "11:30",
                    "13:30", "14:00", "14:30", "15:00")
TIME_TO_H = {t: i + 1 for i, t in enumerate(CHECKPOINT_TIMES)}
H_TO_TIME = {i + 1: t for i, t in enumerate(CHECKPOINT_TIMES)}
PRE_SLOT = "PRE"

INDICATOR_ID = "double_pullback_intraday"
INDICATOR_NAME = "底部红柱双回踩·30分钟监控"
RULES_VERSION = "20261223-v2"
REPORT_REVISION = "20261223-v2-r1"
SCHEMA_PREMARKET = "double_pullback_intraday_premarket_v1"
SCHEMA_SNAPSHOT = "double_pullback_intraday_snapshot_v1"
SCHEMA_VERSION_INFO = "double_pullback_intraday_version_v1"

GRADE_ADVICE = {
    "E": "当日排除",
    "D": "风险预警",
    "A": "重点跟踪",
    "B": "等待确认",
    "C": "继续观察",
    "待核": "数据待核",
}
GRADE_ORDER = {"A": 0, "D": 1, "B": 2, "C": 3, "待核": 4, "E": 5}

BJT = timezone(timedelta(hours=8))
EPS = 1e-9


def iso_now() -> str:
    return datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S")


def slot_code(time_str: str) -> str:
    """10:00 -> 1000；PRE 保持 PRE。"""
    t = str(time_str or "")
    if t.upper() == PRE_SLOT:
        return PRE_SLOT
    return t.replace(":", "")[:4]


def slot_time(code: str) -> str:
    c = str(code or "").upper()
    if c == PRE_SLOT:
        return PRE_SLOT
    if len(c) == 4 and c.isdigit():
        return f"{c[:2]}:{c[2:]}"
    return c


def tick_up(x: float) -> float:
    """向上取至 0.01 元有效报价档。"""
    return float((Decimal(str(float(x))) * 100).to_integral_value(rounding="ROUND_CEILING") / 100)


def tick_down(x: float) -> float:
    """向下取至 0.01 元有效报价档。"""
    return float((Decimal(str(float(x))) * 100).to_integral_value(rounding="ROUND_FLOOR") / 100)


def _round2_half_up(x: float) -> float:
    return float(Decimal(str(float(x))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def price_limit_pct(code: str, is_st: bool = False) -> float:
    c = str(code or "")
    code6 = c.split(".")[0]
    if code6.startswith(("4", "8", "92")):
        return 0.30
    if code6.startswith(("300", "301", "688", "689")):
        return 0.20
    return 0.05 if is_st else 0.10


def price_limit_bounds(prev_close: float, code: str, is_st: bool = False) -> tuple[float, float]:
    """交易所涨跌停价近似：按板块/ST 比例、四舍五入到分。返回 (limit_down, limit_up)。"""
    pc = float(prev_close)
    if not math.isfinite(pc) or pc <= 0:
        return (0.0, 0.0)
    pct = price_limit_pct(code, is_st)
    down = _round2_half_up(pc * (1.0 - pct))
    up = _round2_half_up(pc * (1.0 + pct))
    return down, up


def compute_premarket_values(*, code: str, l2: float, closes19: list[float],
                             highs15: list[float], volumes12: list[float],
                             prev_close: float, is_st: bool = False) -> dict:
    """盘前反推价格区间与全天量上限（输入均为今日价格口径/原始手数）。"""
    out = {
        "ok": False, "error": "", "l2": None, "prev_close": None,
        "s19": None, "s4": None, "prior15_high": None,
        "price_lower_raw": None, "price_upper_raw": None,
        "limit_down": None, "limit_up": None,
        "price_lower": None, "price_upper": None,
        "price_feasible": False, "price_reason": "数据缺失",
        "volume_cap_hands": None, "volume_cap_valid": False,
        "monitorable": False, "exclude_reason": "",
    }
    try:
        closes = [float(x) for x in closes19]
        highs = [float(x) for x in highs15]
        vols = [float(x) for x in volumes12]
        l2v = float(l2)
        pc = float(prev_close)
    except (TypeError, ValueError):
        out["error"] = "关键数值缺失"
        out["exclude_reason"] = "数据缺失"
        return out
    if len(closes) < 19 or len(highs) < 15 or len(vols) < 12:
        out["error"] = "历史日线不足（需 19 收盘/15 最高/12 成交量）"
        out["exclude_reason"] = "数据不足"
        return out
    if not (math.isfinite(l2v) and l2v > 0 and math.isfinite(pc) and pc > 0):
        out["error"] = "L2 或前收无效"
        out["exclude_reason"] = "数据缺失"
        return out
    s19 = float(sum(closes[-19:]))
    s4 = float(sum(closes[-4:]))
    prior15_high = float(max(highs[-15:]))
    lower_raw = max(l2v, 1.02 * s19 / 18.98)
    upper_raw = min(s4 / 4.0, prior15_high)
    lower = tick_up(lower_raw)
    upper = tick_down(upper_raw)
    v10 = sum(vols[-12:-2])
    cap = (v10 / 10.0) * 3.0 - vols[-2] - vols[-1]
    limit_down, limit_up = price_limit_bounds(pc, code, is_st)
    # 与当日可成交价格范围取交集
    lower_i = max(lower, limit_down)
    upper_i = min(upper, limit_up)
    price_feasible = bool(lower_i <= upper_i + EPS)
    cap_valid = bool(math.isfinite(cap) and cap > 0)
    reasons = []
    if not price_feasible:
        reasons.append("无可行收盘价")
    if not cap_valid:
        reasons.append("量上限不为正")
    out.update({
        "ok": True, "error": "", "l2": round(l2v, 6), "prev_close": round(pc, 6),
        "s19": round(s19, 6), "s4": round(s4, 6),
        "prior15_high": round(prior15_high, 6),
        "price_lower_raw": round(lower_raw, 6),
        "price_upper_raw": round(upper_raw, 6),
        "limit_down": round(limit_down, 4), "limit_up": round(limit_up, 4),
        "price_lower": round(lower_i, 4) if price_feasible else None,
        "price_upper": round(upper_i, 4) if price_feasible else None,
        "price_feasible": price_feasible,
        "price_reason": "" if price_feasible else "；".join(reasons[:1]),
        "volume_cap_hands": round(cap, 6),
        "volume_cap_valid": cap_valid,
        "monitorable": bool(price_feasible and cap_valid),
        "exclude_reason": "；".join(reasons),
    })
    return out


def ema(values, n: int) -> np.ndarray:
    import numpy as np
    vals = np.asarray(values, dtype=float)
    out = np.empty_like(vals)
    if vals.size == 0:
        return out
    alpha = 2.0 / (n + 1.0)
    out[0] = vals[0]
    for i in range(1, vals.size):
        out[i] = out[i - 1] + alpha * (vals[i] - out[i - 1])
    return out


def compute_macd(closes, fast: int = 12, slow: int = 26, signal: int = 9):
    """DIF=EMA12-EMA26；DEA=EMA9(DIF)；柱值=2*(DIF-DEA)。"""
    import numpy as np
    arr = np.asarray(closes, dtype=float)
    if arr.size == 0:
        z = np.array([], dtype=float)
        return z, z, z
    dif = ema(arr, fast) - ema(arr, slow)
    dea = ema(dif, signal)
    hist = 2.0 * (dif - dea)
    return dif, dea, hist


def macd30_series(closes) -> dict:
    """30 分钟 MACD（跨日连续）；返回最新与上一根柱值等。"""
    import numpy as np
    arr = np.asarray(closes, dtype=float)
    n = int(arr.size)
    if n < 2:
        return {"bars": n, "ok": False, "dif": None, "dea": None,
                "hist": None, "prev_hist": None, "hist_up": False}
    dif, dea, hist = compute_macd(arr)
    h_last = float(hist[-1])
    h_prev = float(hist[-2])
    return {
        "bars": n, "ok": True,
        "dif": round(float(dif[-1]), 6), "dea": round(float(dea[-1]), 6),
        "hist": round(h_last, 6), "prev_hist": round(h_prev, 6),
        "hist_up": bool(h_last > h_prev + EPS),
    }


def provisional_daily_hist(closes_daily, latest_price: float) -> dict:
    """在昨日日线 MACD 状态上代入一次最新价，暂算今日日线柱值。"""
    import numpy as np
    arr = np.asarray(closes_daily, dtype=float)
    if arr.size < 35 or not math.isfinite(float(latest_price)):
        return {"ok": False, "hist": None, "gone": False, "reason": "日线历史不足"}
    e12 = ema(arr, 12)
    e26 = ema(arr, 26)
    dif = e12 - e26
    dea = ema(dif, 9)
    alpha12 = 2.0 / 13.0
    alpha26 = 2.0 / 27.0
    alpha9 = 2.0 / 10.0
    p = float(latest_price)
    ne12 = float(e12[-1]) + alpha12 * (p - float(e12[-1]))
    ne26 = float(e26[-1]) + alpha26 * (p - float(e26[-1]))
    ndif = ne12 - ne26
    ndea = float(dea[-1]) + alpha9 * (ndif - float(dea[-1]))
    nh = 2.0 * (ndif - ndea)
    return {"ok": True, "hist": round(nh, 6), "gone": bool(nh <= 0.0), "reason": ""}


def estimate_full_day_volume(current_cum_shares: float, prev_days: list[dict], h: int) -> dict:
    """用前 5 个完整交易日同 h 时点累计量占比中位数估计全天量。

    prev_days: [{h: {"volume": shares}, ...}]，每个元素为一整天 30m bars（1..8）。
    返回 hands（手）或 status=pending_estimate。
    """
    import numpy as np
    ratios = []
    for day in prev_days or []:
        if not isinstance(day, dict):
            continue
        try:
            total = sum(float((day.get(k) or {}).get("volume") or 0.0) for k in range(1, 9))
            cum = sum(float((day.get(k) or {}).get("volume") or 0.0) for k in range(1, h + 1))
        except (TypeError, ValueError):
            continue
        if total > 0 and cum >= 0:
            ratios.append(cum / total)
    if len(ratios) < 5:
        return {"status": "pending_estimate", "samples": len(ratios),
                "median_ratio": None, "estimated_full_day_hands": None,
                "reason": f"前5日完整样本不足（{len(ratios)}/5）"}
    med = float(np.median(np.array(ratios[-5:], dtype=float)))
    if not math.isfinite(med) or med <= 0:
        return {"status": "pending_estimate", "samples": len(ratios),
                "median_ratio": None, "estimated_full_day_hands": None,
                "reason": "同比例中位数无效"}
    est_shares = float(current_cum_shares) / med
    return {"status": "ok", "samples": len(ratios),
            "median_ratio": round(med, 6),
            "estimated_full_day_hands": round(est_shares / 100.0, 4),
            "reason": ""}


def compute_vwap(day_bars: list[dict], amount_available: bool = False) -> float | None:
    """当日累计 VWAP。数据缺少成交额时用典型价 (H+L+C)/3 × 成交量估算。"""
    amt = 0.0
    vol = 0.0
    for b in day_bars or []:
        try:
            v = float(b.get("volume") or 0.0)
            if v <= 0:
                continue
            if amount_available and b.get("amount") is not None:
                a = float(b.get("amount") or 0.0)
            else:
                tp = (float(b.get("high")) + float(b.get("low")) + float(b.get("close"))) / 3.0
                a = tp * v
            amt += a
            vol += v
        except (TypeError, ValueError):
            continue
    if vol <= 0:
        return None
    return amt / vol


def classify(*, h: int, pre_feasible: bool, pre_exclude_reason: str,
             volume_cap: float | None, current_ok: bool,
             data_pending: list[str] | None, cum_volume_hands: float | None,
             close: float | None, low: float | None,
             price_lower: float | None, price_upper: float | None,
             l2: float | None, prev_ref_close: float | None, bar_volume: float | None,
             median_same_bar_volume: float | None,
             price_structure: bool | None, macd_hist_up: bool | None,
             vwap: float | None, est_status: str, est_full_day_hands: float | None,
             provisional_daily_hist: float | None,
             daily_gone: bool = False) -> dict:
    """按 E > D > A > B > C 优先级给出盘中意见；数据缺失标待核。"""
    pending = list(data_pending or [])
    risk = []
    missing = []
    recovered = None
    # 盘前已判定无可行收盘价或量上限不为正 → E
    if not pre_feasible or volume_cap is None or volume_cap <= 0:
        return _grade_result("E", pre_exclude_reason or "当日排除", risk, missing,
                             None, None)
    if not current_ok:
        if "当前30分钟线缺失" not in pending:
            pending.insert(0, "当前30分钟线缺失")
    if pending:
        return _grade_result("待核", "；".join(pending[:4]), risk, missing,
                             None, None)
    cum_ok = cum_volume_hands is not None and math.isfinite(cum_volume_hands)
    if cum_ok and cum_volume_hands > volume_cap + EPS:
        return _grade_result("E", f"实际累计量已超过全天量上限（{cum_volume_hands:.1f} > {volume_cap:.1f} 手）",
                             risk, missing, None, None)
    # D 风险预警条件
    break_l2 = bool(low is not None and l2 is not None and low < l2 - EPS)
    if break_l2:
        recovered = bool(close is not None and close >= l2 - EPS)
        risk.append("本根曾跌破 L2（已收回）" if recovered else "本根曾跌破 L2（未收回）")
    volume_drop = bool(
        close is not None and prev_ref_close is not None
        and bar_volume is not None and median_same_bar_volume is not None
        and close < prev_ref_close - EPS
        and bar_volume > median_same_bar_volume + EPS)
    if volume_drop:
        risk.append("放量下跌")
    if daily_gone or (provisional_daily_hist is not None and provisional_daily_hist <= 0):
        risk.append("暂算日线红柱已消失")
    if risk:
        return _grade_result("D", "；".join(risk), risk, missing, recovered, None)
    # A/B/C 判断
    in_range = bool(close is not None and price_lower is not None
                    and price_upper is not None
                    and price_lower - EPS <= close <= price_upper + EPS)
    est_ok = bool(est_status == "ok" and est_full_day_hands is not None
                  and est_full_day_hands <= volume_cap + EPS)
    vwap_ok = bool(close is not None and vwap is not None and close >= vwap - EPS)
    structure_ok = bool(price_structure) if h >= 2 else False
    hist_ok = bool(macd_hist_up)
    if h == 1:
        missing.append("首根暂不评A")
    if est_status != "ok":
        missing.append("预计全天量待估")
    elif est_full_day_hands is not None and est_full_day_hands > volume_cap + EPS:
        missing.append("预计全天量超上限")
    if h >= 2 and not structure_ok:
        missing.append("价格结构未同步抬高")
    if not hist_ok:
        missing.append("30分钟柱值未改善")
    if not vwap_ok:
        missing.append("收盘低于分时均价")
    if not in_range:
        missing.append("收盘不在价格区间内")
    if (h >= 2 and in_range and est_ok and structure_ok and hist_ok and vwap_ok):
        return _grade_result("A", "重点跟踪", risk, [], None, close,
                             price_lower, price_upper)
    if in_range:
        return _grade_result("B", "等待确认", risk, missing, None, close,
                             price_lower, price_upper)
    return _grade_result("C", "继续观察", risk, missing, None, close,
                         price_lower, price_upper)


def _grade_result(grade: str, advice: str, risk: list, missing: list,
                  recovered, close, price_lower=None, price_upper=None) -> dict:
    dist_up = dist_down = None
    if close is not None and price_lower is not None and price_upper is not None:
        if close > price_upper + EPS:
            dist_up = round(close - price_upper, 4)
        elif close < price_lower - EPS:
            dist_down = round(price_lower - close, 4)
    return {
        "grade": grade,
        "grade_label": f"{grade} {GRADE_ADVICE.get(grade, '')}".strip(),
        "advice": advice,
        "risk_reasons": risk,
        "missing_items": missing,
        "l2_recovered": recovered,
        "distance_to_upper": dist_up,
        "distance_to_lower": dist_down,
        "in_price_range": bool(
            close is not None and price_lower is not None and price_upper is not None
            and price_lower - EPS <= close <= price_upper + EPS),
    }


def _fmt_price(v) -> str:
    try:
        return f"{float(v):.2f}"
    except (TypeError, ValueError):
        return "—"


def _fmt_pct(v, nd: int = 2) -> str:
    try:
        return f"{float(v) * 100:.{nd}f}%"
    except (TypeError, ValueError):
        return "—"


def _fmt_vol(v) -> str:
    try:
        return f"{float(v):,.1f}"
    except (TypeError, ValueError):
        return "—"


def render_premarket_markdown(rep: dict) -> str:
    date = rep.get("asof_date") or ""
    c = rep.get("counts") or {}
    lines = [
        f"# 生存者日报｜底部红柱双回踩·30分钟盘前 {date}",
        "",
        f"> 目标交易日 {date} · 基于 {rep.get('source_daily_date') or '—'} 收盘 · "
        f"规则版本 {rep.get('rules_version') or ''} · 生成 {rep.get('generated_at_bjt') or ''}",
        "",
        "## 一、盘前概览",
        "",
        f"- 昨日收盘后仍有效且未首次触发的日线 B 预警：{c.get('candidates', 0)} 只",
        f"- 无可行收盘价：{c.get('no_feasible_price', 0)} 只；量上限不为正：{c.get('no_volume_cap', 0)} 只",
        f"- 可继续监控：{c.get('monitorable', 0)} 只",
        "",
        "## 二、可继续监控（盘前区间与全天量上限）",
        "",
    ]
    rows = [r for r in (rep.get("rows") or []) if r.get("monitorable")]
    if not rows:
        lines.append("（无）")
        lines.append("")
    else:
        lines.append("| 代码 | 简称 | 行业 | B预警日 | 收盘区间（元） | 量上限（手） | L2（元） | 剩余日数 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | ---: |")
        for r in rows:
            lines.append(
                f"| {r.get('code') or ''} | {r.get('name') or ''} | {r.get('industry') or '—'} | "
                f"{r.get('warning_date') or ''} | {_fmt_price(r.get('price_lower'))} 至 "
                f"{_fmt_price(r.get('price_upper'))} | {_fmt_vol(r.get('volume_cap_hands'))} | "
                f"{_fmt_price(r.get('l2'))} | {r.get('remaining_days') or 0} |")
        lines.append("")
    lines.extend([
        "## 三、口径与说明",
        "",
        "- 价格下限 = max(L2, 1.02 × S19 ÷ 18.98) 向上取至 0.01 元；价格上限 = min(S4 ÷ 4, 前 15 日最高价) 向下取至 0.01 元。",
        "- 全天量上限 = t−12 至 t−3 的日均成交量 × 3 − t−2 成交量 − t−1 成交量（手，保留完整精度）。",
        "- 价格区间已与当日涨跌停可成交范围取交集；剩余日数含拟监控当天。",
        "- 盘中只做观察意见，不提前成交、不改变持仓；收盘仍按日线规则确认失效与首次 RQ。",
        "",
        "本报告为研究模拟口径，不构成投资建议。",
        "",
    ])
    return "\n".join(lines)


def render_snapshot_markdown(rep: dict) -> str:
    date = rep.get("asof_date") or ""
    tm = rep.get("asof_time") or ""
    c = rep.get("counts") or {}
    lines = [
        f"# 生存者日报｜底部红柱双回踩·30分钟监控 {date} {tm}",
        "",
        f"> {date} {tm} · 规则版本 {rep.get('rules_version') or ''} · 生成 {rep.get('generated_at_bjt') or ''}",
        "",
        "## 一、盘中概览",
        "",
        f"- 监控对象：{c.get('total', 0)} 只（可继续监控 {c.get('monitorable', 0)} 只）",
        f"- 等级分布：A {c.get('A', 0)} / D {c.get('D', 0)} / B {c.get('B', 0)} / "
        f"C {c.get('C', 0)} / 待核 {c.get('pending', 0)} / E {c.get('E', 0)}",
        f"- 等级变化：{c.get('grade_changes', 0)} 只",
        "",
        "## 二、明细",
        "",
    ]
    rows = rep.get("rows") or []
    if not rows:
        lines.append("（无）")
        lines.append("")
    else:
        lines.append("| 等级 | 变化 | 代码 | 简称 | 收盘 | 收盘区间 | 累计量（手） | 量上限（手） | 预计全天（手） | 风险/缺项 | 下次检查 |")
        lines.append("| --- | --- | --- | --- | ---: | --- | ---: | ---: | ---: | --- | --- |")
        for r in sorted(rows, key=lambda x: (GRADE_ORDER.get(x.get("grade"), 9),
                                            -float(x.get("remaining_days") or 0),
                                            str(x.get("code") or ""))):
            issue = "；".join((r.get("risk_reasons") or []) + (r.get("missing_items") or [])) or "—"
            lines.append(
                f"| {r.get('grade') or '—'} | {r.get('grade_change') or '—'} | "
                f"{r.get('code') or ''} | {r.get('name') or ''} | {_fmt_price(r.get('close'))} | "
                f"{_fmt_price(r.get('price_lower'))} 至 {_fmt_price(r.get('price_upper'))} | "
                f"{_fmt_vol(r.get('cum_volume_hands'))} | {_fmt_vol(r.get('volume_cap_hands'))} | "
                f"{_fmt_vol(r.get('estimated_full_day_volume_hands'))} | {issue} | "
                f"{r.get('next_check') or '—'} |")
        lines.append("")
    lines.extend([
        "## 三、口径与说明",
        "",
        "- 每次只用已完成的 30 分钟线；等级按 E > D > A > B > C 从上到下取首个符合项。",
        "- E：无可行收盘价、量上限不为正，或实际累计量已超过上限；D：本根曾跌破 L2、放量下跌或暂算日线红柱已消失；"
        "A：收盘在区间内、预计全天量不超上限且价格结构/30分钟柱值/分时均价三项同时满足；其余为 B/C。",
        "- 盘中评级只调整观察顺序，不提前成交、不改变持仓；收盘仍按日线规则确认失效与首次 RQ。",
        "",
        "本报告为研究模拟口径，不构成投资建议。",
        "",
    ])
    return "\n".join(lines)
