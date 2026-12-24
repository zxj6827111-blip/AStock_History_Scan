"""底部红柱双回踩·30分钟监控飞书卡片（纯函数，不联网、不写状态）。"""
from __future__ import annotations

import urllib.parse

from . import intraday as I

MAX_CONTENT = 2800


def _trunc(s: str, n: int) -> str:
    s = str(s or "")
    return s if len(s) <= n else s[: max(0, n - 1)] + "…"


def _date_cn(date_str: str) -> str:
    try:
        y, m, d = str(date_str).split("-")
        return f"{int(y)} 年 {int(m)} 月 {int(d)} 日"
    except (ValueError, TypeError):
        return str(date_str or "")


def _fmt_price(v) -> str:
    try:
        return f"{float(v):.2f}"
    except (TypeError, ValueError):
        return "—"


def _fmt_vol(v) -> str:
    try:
        return f"{float(v):,.1f}"
    except (TypeError, ValueError):
        return "—"


def _actions(base: str, date: str, slot: str, label: str = "查看监控页"):
    out = []
    if base:
        b = base.rstrip("/")
        q = urllib.parse.urlencode({"indicator": I.INDICATOR_ID, "date": date,
                                    "slot": slot})
        out.append({"tag": "hr"})
        out.append({"tag": "action", "actions": [
            {"tag": "button", "text": {"tag": "plain_text", "content": label},
             "type": "primary", "url": f"{b}/survivor?{q}"},
            {"tag": "button", "text": {"tag": "plain_text", "content": "查看最新"},
             "type": "default",
             "url": f"{b}/survivor?indicator={I.INDICATOR_ID}"},
        ]})
    return out


def _card(title: str, color: str, content: str, elements: list) -> dict:
    if len(content) > MAX_CONTENT:
        content = content[: MAX_CONTENT - 12] + "…（见完整报告）"
    els = [{"tag": "div", "text": {"tag": "lark_md", "content": content}}] + elements
    return {"msg_type": "interactive",
            "card": {"config": {"wide_screen_mode": True},
                     "header": {"template": color,
                                "title": {"tag": "plain_text", "content": title}},
                     "elements": els}}


def build_premarket_card(rep: dict, public_base: str = "") -> dict:
    date = str(rep.get("asof_date") or "")
    c = rep.get("counts") or {}
    rows = [r for r in (rep.get("rows") or []) if r.get("monitorable")]
    color = "orange" if rows else "blue"
    lines = [f"{_date_cn(date)} · 盘前观察", 
             f"日线观察名单 {c.get('candidates', 0)} 只；可继续监控 {c.get('monitorable', 0)} 只",
             f"无可行收盘价 {c.get('no_feasible_price', 0)} 只；量上限不为正 {c.get('no_volume_cap', 0)} 只"]
    if c.get("data_pending"):
        lines.append(f"数据待核 {c.get('data_pending', 0)} 只")
    lines.append("")
    if not rows:
        lines.append("今日没有可继续监控的观察股（零命中仍按日发送）。")
    else:
        shown = rows[:10]
        lines.append("可继续监控（代码 简称 收盘区间/量上限/L2/剩余日数）：")
        for r in shown:
            lines.append(
                f"· {r.get('name') or ''}（{r.get('code')}） "
                f"{_fmt_price(r.get('price_lower'))}–{_fmt_price(r.get('price_upper'))} 元，"
                f"量上限 {_fmt_vol(r.get('volume_cap_hands'))} 手，"
                f"L2 {_fmt_price(r.get('l2'))}，剩 {r.get('remaining_days')} 日")
        if len(rows) > len(shown):
            lines.append(f"… 等 {len(rows)} 只，详见完整报告")
    lines.append("")
    lines.append("盘中按 8 个时点更新 A/D/B/C/待核/E 意见；仅调整观察顺序，不提前成交。")
    title = f"生存者报告｜【底部红柱双回踩·30分钟监控】盘前"
    if date:
        title += f" {date[5:]}"
    return _card(title, color, "\n".join(lines),
                 _actions(public_base, date, I.PRE_SLOT))


def build_snapshot_card(rep: dict, public_base: str = "") -> dict:
    date = str(rep.get("asof_date") or "")
    tm = str(rep.get("asof_time") or "")
    c = rep.get("counts") or {}
    rows = rep.get("rows") or []
    if c.get("A", 0):
        color = "red"
    elif c.get("D", 0) or c.get("grade_changes", 0):
        color = "orange"
    else:
        color = "blue"
    lines = [f"{_date_cn(date)} {tm} · 30分钟监控",
             f"监控 {c.get('total', 0)} 只（可继续监控 {c.get('monitorable', 0)} 只）",
             f"A {c.get('A', 0)} / D {c.get('D', 0)} / B {c.get('B', 0)} / "
             f"C {c.get('C', 0)} / 待核 {c.get('pending', 0)} / E {c.get('E', 0)}",
             f"等级变化 {c.get('grade_changes', 0)} 只"]
    active = [r for r in rows if r.get("grade") in ("A", "D", "B", "C", "待核")]
    active.sort(key=lambda r: (I.GRADE_ORDER.get(r.get("grade"), 9),
                               -float(r.get("remaining_days") or 0)))
    if not rows:
        lines.append("今日没有监控对象（零命中仍按日发送）。")
    elif not active:
        lines.append("全部观察股为 E 当日排除：无可行收盘价/量上限不为正/累计量超上限。")
    else:
        lines.append("")
        show = active[:12]
        for r in show:
            issue = "；".join((r.get("risk_reasons") or []) + (r.get("missing_items") or []))
            lines.append(
                f"· {r.get('grade')} {r.get('name') or ''}（{r.get('code')}）"
                + (f" {r.get('grade_change')}" if r.get("grade_changed") else "")
                + f" 现价 {_fmt_price(r.get('close'))} / 区间 "
                  f"{_fmt_price(r.get('price_lower'))}–{_fmt_price(r.get('price_upper'))}"
                  f" / 累计 {_fmt_vol(r.get('cum_volume_hands'))} 手"
                  f" / 上限 {_fmt_vol(r.get('volume_cap_hands'))} 手"
                + (f" / {issue}" if issue else "")
                + (f" / {r.get('next_check')}" if r.get("next_check") else ""))
        if len(active) > len(show):
            lines.append(f"… 等 {len(active)} 只见完整报告")
    if c.get("grade_changes", 0):
        changed = [r for r in rows if r.get("grade_changed")]
        names = "、".join(f"{r.get('name') or ''}({r.get('code')}) {r.get('grade_change')}"
                          for r in changed[:8])
        lines.append(f"等级变化：{names}" + ("…" if len(changed) > 8 else ""))
    lines.append("")
    lines.append("盘中意见不提前成交、不改变持仓；收盘按日线规则复核失效与首次 RQ。")
    title = f"生存者报告｜【底部红柱双回踩·30分钟监控】{tm}"
    if date:
        title += f" {date[5:]}"
    return _card(title, color, "\n".join(lines),
                 _actions(public_base, date, I.slot_code(tm)))


def build_failure_card(date: str, slot: str, error_text: str, when: str = "") -> dict:
    title = "生存者报告｜【底部红柱双回踩·30分钟监控】生成失败"
    if date:
        title += f" {str(date)[5:]}"
    content = (f"交易日：{date or '—'}　时点：{slot or '—'}\n"
               f"时间：{str(when or '')[:19]}\n"
               f"原因：{_trunc(str(error_text or '未知错误'), 400)}")
    return {"msg_type": "interactive",
            "card": {"config": {"wide_screen_mode": True},
                     "header": {"template": "red",
                                "title": {"tag": "plain_text", "content": title}},
                     "elements": [{"tag": "div",
                                   "text": {"tag": "lark_md", "content": content}}]}}
