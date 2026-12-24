"""底部红柱双回踩飞书卡片构造（纯函数，不联网、不写状态）。

由 survivor_report_v1/scripts/sr_feishu_push.py --indicator double_pullback 复用：
- 卡片标题以「生存者报告」开头，命中现有群机器人关键词安全设置；
- 每日一张，零命中仍发送（蓝色卡）；
- 点击按钮进入生存者日报页的双回踩标签页并定位日期。
"""
from __future__ import annotations

import urllib.parse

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


def _pct(v) -> str:
    try:
        return f"{float(v) * 100:.4f}%"
    except (TypeError, ValueError):
        return "—"


def _row_names(rows: list, limit: int = 5) -> str:
    out = []
    for r in rows[:limit]:
        name = r.get("name") or ""
        code = r.get("code") or ""
        out.append(f"{name}（{code}）" if name else str(code))
    if len(rows) > limit:
        out.append(f"等 {len(rows)} 只")
    return "、".join(out)


def build_report_card(rep: dict, public_base: str = ""):
    """由双回踩日报 JSON 构造飞书 interactive 卡片。返回 (payload, color)。"""
    date = str(rep.get("asof_date") or "")
    counts = rep.get("counts") or {}
    density = rep.get("density") or {}
    groups = rep.get("groups") or {}
    status = str(rep.get("status") or "ok")

    main_rows = groups.get("first_rq_main") or []
    control_rows = groups.get("first_rq_control") or []
    pending_rows = groups.get("first_rq_pending") or []
    warn_rows = groups.get("new_warnings") or []
    obs_rows = groups.get("observing") or []
    invalid_rows = groups.get("invalid_today") or []
    expired_rows = groups.get("expired_today") or []

    if status != "ok":
        color = "red"
    elif main_rows:
        color = "red"
    elif (warn_rows or control_rows or obs_rows or invalid_rows or expired_rows
          or pending_rows):
        color = "orange"
    else:
        color = "blue"

    lines = [f"{_date_cn(date)} · 日终", f"全市场扫描 {int(rep.get('universe_count') or 0):,} 只"]
    if density.get("ok"):
        lines.append(
            f"五日预警密度 {_pct(density.get('density'))}"
            f"（五日新增 {density.get('new_warnings_5d', 0)} 只 / "
            f"{density.get('denominator', 0):,} 只，阈值 1%）")
    else:
        lines.append("五日预警密度：数据不足，暂停分组")
    lines.append("")
    lines.append(f"🔴 首次 RQ 主组　{len(main_rows)} 只")
    lines.append(f"🟠 首次 RQ 对照组　{len(control_rows)} 只")
    if pending_rows:
        lines.append(f"⏳ 首次 RQ 待分组　{len(pending_rows)} 只")
    lines.append(f"🟡 今日新增 B 预警　{len(warn_rows)} 只")
    lines.append(f"🔵 持续观察　{len(obs_rows)} 只")
    lines.append(f"⚪ 今日失效/过期　{len(invalid_rows) + len(expired_rows)} 只")
    if warn_rows:
        lines.append(f"新增预警：{_row_names(warn_rows, 4)}")
    if main_rows:
        lines.append(f"主组：{_row_names(main_rows, 5)}")
    if control_rows:
        lines.append(f"对照组：{_row_names(control_rows, 4)}")
    if not (main_rows or control_rows or warn_rows or obs_rows):
        lines.append("今日全市场无 B 预警命中，零命中仍按日发送。")
    if status != "ok":
        lines.append(f"数据状态：{status}，详见完整日报。")
    lines.append("首版仅到首次 RQ 与分组，不含模拟买卖与自动下单。")

    content = "\n".join(lines).strip()
    if len(content) > MAX_CONTENT:
        content = content[: MAX_CONTENT - 12] + "…（见完整日报）"

    elements = [{"tag": "div", "text": {"tag": "lark_md", "content": content}}]
    if public_base:
        base = public_base.rstrip("/")
        q = urllib.parse.urlencode({"indicator": "double_pullback", "date": date})
        elements.append({"tag": "hr"})
        elements.append({"tag": "action", "actions": [
            {"tag": "button",
             "text": {"tag": "plain_text", "content": "查看完整日报"},
             "type": "primary", "url": f"{base}/survivor?{q}"},
            {"tag": "button",
             "text": {"tag": "plain_text", "content": "查看最新"},
             "type": "default",
             "url": f"{base}/survivor?indicator=double_pullback"},
        ]})

    title = "生存者报告｜【底部红柱双回踩】日终"
    if date:
        title += f" {date[5:]}"
    card = {"config": {"wide_screen_mode": True},
            "header": {"template": color,
                       "title": {"tag": "plain_text", "content": title}},
            "elements": elements}
    return {"msg_type": "interactive", "card": card}, color


def build_failure_card(date: str, error_text: str, when: str = ""):
    """双回踩日报生成/数据完整性异常时的红色故障卡（含「生存者报告」关键词）。"""
    title = "生存者报告｜【底部红柱双回踩】生成失败"
    if date:
        title += f" {str(date)[5:]}"
    content = (f"交易日：{date or '—'}\n"
               f"时间：{str(when or '')[:19]}\n"
               f"原因：{_trunc(str(error_text or '未知错误'), 400)}")
    card = {"config": {"wide_screen_mode": True},
            "header": {"template": "red",
                       "title": {"tag": "plain_text", "content": title}},
            "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": content}}]}
    return {"msg_type": "interactive", "card": card}, "red"
