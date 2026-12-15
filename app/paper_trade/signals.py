"""盘后信号定稿：指定归档报告 → 四类策略意图 → 调仓计划（含语义哈希）。

口径（2026-11-23 实施计划 + 261213 方法论升级）：
- 只读生成器 stdout 指向的归档 JSON；不读 latest.json；
- Regime 优先（261213 §4.1）：Bear/下跌/非下跌三档决定哪些信号可做；
  D8 仅非下跌可做（Bear −4.14%/下跌 −3.21% 禁止）；S1_C 仅 Bear/下跌做；
  当月基准 > +5% 强上涨月仓位降为 1/4（§5）；
- D8（内部策略键沿用 b8）：group==D 且 d_tier==D8 且 d_tier_action=='执行' 且 no_chase=false 且非金叉日 >7% 追入，且段允许新买、代理指数非 MA120 上方刚破位；优先水下金叉；
- S1/C：仅在月度执行配置的 buy_dates（S1 末交易日）从 C 组生成，过期不追；同样应用 261213 质量过滤与水下金叉优先；
- A_V1（内部策略键沿用 d_v1）：按 Regime 选版本——Bear 用 V1（+2.38%）、下跌用 V2（+0.88%）、非下跌 V1/V2 均可；
- A_V2（内部策略键沿用 d_v2）：Bear/下跌市可执行（下跌 1/2、Bear 1/4）；非下跌仅观察；A 块不去重，但同票同月合计 ≤1/2；
- 退出：止损 / 破月初价 / 目标 / S5 减仓 / S6 清仓 / 261213 分段持有期 x 到期（S1=10、S2=5、S3=3/12，仅主策略且明确带 hold_days 或 entry_segment 的新仓）；
- 已持仓（任意策略）不重复开仓；报告缺行/缺月度执行配置 → 阻止相关计划并告警，绝不解释成卖出；
- 语义哈希只覆盖交易字段（排除 generated_at 等展示字段）：同语义幂等、修订生新计划。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import calendar as pcal
import survivor_naming as N

PLAN_SCHEMA = "paper_plan_v1"
RULES_SCHEMA = "paper_month_rules_v1"

MAIN_STRATEGIES = ("b8", "s1c")     # ABCD 主策略（内部键 b8=D8 执行档 / s1c=S1 早买）
D_STRATEGIES = ("d_v1", "d_v2")     # A 反转独立策略（内部键 d_v1=A_V1、d_v2=A_V2）
DEFAULT_NO_NEW_BUY_SEGMENTS = frozenset(("S4", "S5", "S6"))


def new_buy_allowed(rules: dict, segment_id: str) -> bool:
    """方法论全局段位闸门：禁新买也禁加仓，不能被单策略配置覆盖。"""
    blocked = rules.get("no_new_buy_segments", DEFAULT_NO_NEW_BUY_SEGMENTS)
    return str(segment_id or "") not in {str(s) for s in blocked}


# 语义哈希覆盖的行字段：只取会改变交易决策的
_HASH_ROW_KEYS = (
    "code", "name", "group", "d_tier", "d_tier_action", "no_chase", "advice",
    "underwater_cross", "cross_day_chase", "golden_cross_day_pct",
    "cross_streak_days", "month_full_cross",
    "close", "month_open", "stop_loss", "break_level", "target_3", "target_5",
    "mtd_pct", "mtm_pct", "dif", "dea", "cross",
    "a_v1_state", "a_v1_trigger_date", "a_v1_buy_ref", "a_v2_signal",
)


def _is_cross_day_chase(row: dict, st: dict) -> bool:
    """261213 质量过滤：金叉当日涨幅 > 阈值（默认 7%）回避追入。"""
    if row.get("cross_day_chase"):
        return True
    max_pct = st.get("max_cross_day_pct")
    gc_pct = row.get("golden_cross_day_pct")
    if max_pct is not None and gc_pct is not None:
        return float(gc_pct) > float(max_pct)
    return False


def _is_ma120_fresh_break(rep: dict) -> bool:
    """261213 质量过滤：代理指数处于「非 Bear 下跌·MA120 上方刚破位」最差 Regime。"""
    proxy = ((rep.get("index_filter") or {}).get("proxy")) or {}
    return bool(proxy.get("ma120_fresh_break"))


def _regime_class(rep: dict) -> str:
    """261213 三档 Regime：Bear / 下跌 / 非下跌（代理指数优先，缺省 Bear）。"""
    proxy = ((rep.get("index_filter") or {}).get("proxy")) or {}
    pr = proxy.get("proxy_regime")
    if pr == "Bear":
        return "Bear"
    if pr and str(pr).startswith("Down"):
        return "下跌"
    if pr == "NonDown":
        return "非下跌"
    fb = (rep.get("index_filter") or {}).get("regime") or "Bear"
    return "Bear" if fb == "Bear" else "非下跌"


def _baseline_bucket(rep: dict) -> str:
    """261213 §5：当月基准强弱（strong_up >+5% / down <-5% / range）。"""
    return str(((rep.get("baseline") or {}).get("bucket")) or "unknown")


def _block_reason(strategy: str, regime_cls: str, baseline_bucket: str,
                  seg_id: str) -> str | None:
    """261213 闸门：先看当月基准（§5），再按 Regime 信号表（§4.1）；None 放行。"""
    if strategy == "b8":
        if baseline_bucket == "strong_up":
            return "当月基准 >+5% 强上涨月：261213 只做 S1_C/A_V1（≤1/4），D8 不新买"
        # S2 段 D 组 = S2_D（下跌 +1.20%）；S3 段 D8 仅非下跌（+0.72%）
        if seg_id == "S2":
            if regime_cls != "下跌":
                return f"S2_D 在 {regime_cls} 无正期望（261213：下跌 +1.20%；非下跌 +0.35% 观察）"
        elif regime_cls != "非下跌":
            return (f"S3_D8 在 {regime_cls} 为负期望"
                    f"（Bear −4.14%/下跌 −3.21%，261213 禁止）")
        return None
    if strategy == "s1c":
        if regime_cls == "非下跌":
            return "S1_C 在非下跌仅 +0.46%（45%），261213 降为观察"
        if baseline_bucket == "strong_up":
            return "强上涨月 S1_C 仅 ≤1/4 小仓（261213 §5 少动）"
        return None
    if strategy == "d_v1":
        if regime_cls == "下跌":
            return "A_V1 在下跌市仅 +0.05%，261213 不值得做（改用 A_V2）"
        if baseline_bucket == "strong_up":
            return "强上涨月 A_V1 仅 ≤1/4 小仓（261213 §5 少动）"
        return None
    if strategy == "d_v2":
        if baseline_bucket == "strong_up":
            return "强上涨月 261213 不做 A 反转（只做 S1_C/A_V1 ≤1/4）"
    return None


def _d_weight(strategy: str, regime_cls: str, st: dict) -> float:
    """A 块按 Regime 仓位（261213 §4.2）：A_V1 Bear 1/2、下跌 1/4、非下跌 1/4；
    A_V2 下跌 1/2、Bear 1/4、非下跌 1/4。以 per_name_weight 为满仓口径。"""
    base = float(st.get("per_name_weight", 5.0))
    if strategy == "d_v1":
        return base if regime_cls == "Bear" else base / 2.0
    return base if regime_cls == "下跌" else base / 2.0


def _resolve_hold_days(strategy: str, seg_id: str, rules: dict) -> int | None:
    """读取 261213 分段持有期 x（S1=10、S2=5、S3=3/12）；未配置返回 None。"""
    st = (rules.get("strategies") or {}).get(strategy) or {}
    by_seg = st.get("hold_days_by_segment") or {}
    if seg_id and seg_id in by_seg and by_seg[seg_id] is not None:
        return int(by_seg[seg_id])
    if st.get("hold_days") is not None:
        return int(st["hold_days"])
    return None


class SignalError(Exception):
    """报告/配置不可用或校验失败（调用方跳过并告警，不下单）。"""


def load_report(path, allow_intraday: bool = False) -> dict:
    """读归档报告。盘中试探允许 INTRADAY 档（allow_intraday=True）；
    EOD 定稿仍只认 PM/EOD（盘中档拒收，防订单抖动）。"""
    p = Path(path)
    try:
        rep = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SignalError(f"报告无法读取：{p.name}") from exc
    if rep.get("schema") != "survivor_report_v1":
        raise SignalError(f"schema 不是 survivor_report_v1：{rep.get('schema')}")
    rep = N.normalize_report(rep)
    if not rep.get("rows"):
        raise SignalError("报告 rows 为空（数据不完整，不定稿）")
    sessions = ("PM", "EOD", "INTRADAY") if allow_intraday else ("PM", "EOD")
    if rep.get("session") not in sessions:
        raise SignalError(f"报告档位不符：{rep.get('session')}")
    return rep


def semantic_hash(rep: dict) -> str:
    """交易语义哈希：同语义同哈希（幂等）；展示字段变化不算修订。

    261213：Regime 档位与当月基准桶决定哪些信号可做，必须纳入哈希——
    Regime 翻转但个股字段未变时，计划也应视为新语义并重修订。
    """
    rep = N.normalize_report(rep)
    rows = sorted(rep.get("rows") or [], key=lambda r: r.get("code") or "")
    payload = {
        "month_id": rep.get("month_id"),
        "asof_date": rep.get("asof_date"),
        "regime": (rep.get("index_filter") or {}).get("regime"),
        "regime_class": _regime_class(rep),
        "baseline_bucket": _baseline_bucket(rep),
        "ma120_fresh_break": _is_ma120_fresh_break(rep),
        "segment_id": (rep.get("current_segment") or {}).get("id"),
        "rows": [{k: r.get(k) for k in _HASH_ROW_KEYS} for r in rows],
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def rules_hash(rules: dict) -> str:
    blob = json.dumps(rules, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def load_month_rules(month_id: str, mdir) -> dict:
    p = Path(mdir) / f"month_{month_id}.json"
    if not p.is_file():
        raise SignalError(f"缺月度执行配置：month_{month_id}.json（新月不自动新买）")
    try:
        rules = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SignalError(f"月度执行配置无法读取：{p.name}") from exc
    if rules.get("schema") != RULES_SCHEMA or rules.get("month_id") != month_id:
        raise SignalError(f"月度执行配置不匹配：期望 {month_id}")
    for s in ("b8", "s1c", "d_v1", "d_v2"):
        if s not in (rules.get("strategies") or {}):
            raise SignalError(f"月度执行配置缺策略 {s}")
    return rules


def _hold(h: dict) -> dict:
    return {k: h.get(k) for k in
            ("code", "strategy", "weight", "stop", "target",
             "stop_pct", "target_pct", "entry_date",
             "entry_ref", "approx_entry", "month_id", "trailing_updated",
             "is_probe", "weight_target", "entry_segment", "hold_days")}


def build_intents(rep: dict, rules: dict, held: list, month_positions: list,
                  trade_dates: list[str] | None = None) -> dict:
    """纯函数：报告 + 月度规则 + 当前持仓 → {buys, exits, holds, excluded, warnings, ...}。

    held: 活跃持仓（含 adopted 基线仓；weight 取自最近一次成功回读）；
    month_positions: 本月全部开仓记录（含已平仓，供同月去重）；
    trade_dates: 升序交易日历（用于 261213 分段持有期 x 到期判断）；
    holds 可能带 trailing_updated=True（S4+ 移动止损只上移，引擎负责回写）。
    """
    rep = N.normalize_report(rep)
    rows = {str(r.get("code")): r for r in rep.get("rows") or [] if r.get("code")}
    regime = (rep.get("index_filter") or {}).get("regime") or "Bear"
    cap = float((rules.get("regime_total_cap") or {}).get(regime, 50.0))
    seg_id = str((rep.get("current_segment") or {}).get("id") or "")
    signal_date = str(rep.get("asof_date") or "")
    strategies = rules.get("strategies") or {}
    ma120_break = _is_ma120_fresh_break(rep)
    regime_cls = _regime_class(rep)
    baseline_bucket = _baseline_bucket(rep)

    # D8 收盘可执行代码集（供盘中试探的收盘确认/撤回判断，也供新买）
    b8_st = strategies.get("b8") or {}
    b8_allowed = set(b8_st.get("buy_segments") or [])
    b8_block_ma120 = ma120_break and bool(b8_st.get("avoid_ma120_fresh_break"))
    b8_exec_codes = {
        str(r.get("code")) for r in (rep.get("rows") or [])
        if r.get("group") == "D" and r.get("d_tier") == "D8"
        and r.get("d_tier_action") == "执行" and not r.get("no_chase")
        and not _is_cross_day_chase(r, b8_st)
        and not b8_block_ma120
        and seg_id in b8_allowed
    }

    buys: list[dict] = []
    exits: list[dict] = []
    excluded: list[dict] = []
    warnings: list[str] = []
    holds: list[dict] = []
    held_codes: set[str] = set()

    # ---- 1) 持仓退出（报告缺行情不卖，只告警） ----
    for h in sorted(held, key=lambda x: x.get("code") or ""):
        code = str(h.get("code") or "")
        strategy = str(h.get("strategy") or "")
        row = rows.get(code)
        close = (row or {}).get("close")
        if row is None or close is None:
            warnings.append(f"{code}: 报告缺行情，退出检查跳过（不卖）")
            holds.append(_hold(h))
            held_codes.add(code)
            continue
        reason = None
        if strategy in MAIN_STRATEGIES or strategy == "adopted":
            bl = row.get("break_level")
            if bl is not None and close < float(bl):
                reason = f"收盘 {close} < 破月初价 {bl}"
        if reason is None:
            stop = h.get("stop")
            if stop is not None and close < float(stop):
                reason = f"收盘 {close} < 止损 {stop}"
        if reason is None and (strategy in D_STRATEGIES or strategy == "manual"):
            tgt = h.get("target")
            if tgt is not None and close >= float(tgt):
                reason = f"收盘 {close} ≥ 目标 {tgt}"
        # 261213 分段持有期 x 到期退出：仅作用于主策略（内部键 b8/s1c）且记录了 hold_days 或 entry_segment 的仓位
        if reason is None and strategy in MAIN_STRATEGIES:
            hd = h.get("hold_days")
            if hd is None and h.get("entry_segment"):
                hd = _resolve_hold_days(strategy, str(h.get("entry_segment") or ""), rules)
            entry_dt = str(h.get("entry_date") or "")
            if hd is not None and int(hd) > 0 and entry_dt and signal_date:
                held_days = pcal.trading_days_held(entry_dt, signal_date, trade_dates)
                if held_days >= int(hd):
                    reason = f"持有期到期（已持 {held_days}/{int(hd)} 交易日，261213 分段 x={int(hd)}）"
        if reason is not None:
            exits.append({"code": code, "strategy": strategy,
                          "month_id": h.get("month_id"),
                          "weight": float(h.get("weight") or 0.0),
                          "reason": reason, "close": close})
            continue
        # S4+ 移动止损：close×0.95，只上移不下移
        if strategy in MAIN_STRATEGIES and seg_id in ("S4", "S5", "S6"):
            new_stop = round(float(close) * 0.95, 2)
            old_stop = h.get("stop")
            if old_stop is None or new_stop > float(old_stop):
                h = {**h, "stop": new_stop, "trailing_updated": True}
        holds.append(_hold(h))
        held_codes.add(code)

    # ---- 1.5) 今日盘中试探票的收盘处置：确认→补满；未确认→撤回 ----
    # （按报告 S3 打法：盘中 1/3 试探，收盘三条件仍成立→补仓，不成立→撤）
    probe_ratio = float(b8_st.get("probe_ratio", 1.0 / 3.0))
    full_w = float(b8_st.get("per_name_weight", 10.0))
    for h in list(holds):
        if not int(h.get("is_probe") or 0):
            continue
        if str(h.get("entry_date") or "") != signal_date:
            continue   # 只处理"今天试探、今天收盘"的票
        code = str(h["code"])
        if code in b8_exec_codes:
            actual = float(h.get("weight") or 0.0)
            delta = round(max(0.0, full_w - actual), 2)
            total_now = sum(float(x.get("weight") or 0.0) for x in holds)
            if delta > 0 and total_now + delta <= cap + 1e-9:
                h["weight_target"] = full_w   # 补满目标（引擎写回 is_probe=0）
                warnings.append(f"{code}: 收盘确认，试探加仓至 {full_w}%")
            elif delta > 0:
                warnings.append(f"{code}: 收盘确认但总仓上限不足，维持试探仓位")
        else:
            exits.append({"code": code, "strategy": str(h.get("strategy") or ""),
                          "month_id": h.get("month_id"),
                          "weight": float(h.get("weight") or 0.0),
                          "reason": "试探未确认（收盘不再可执行），撤回",
                          "close": (rows.get(code) or {}).get("close")})
            holds = [x for x in holds if x["code"] != code]
            held_codes.discard(code)

    # ---- 2) S6 末强制清仓（月窗最后开市日及以后不持有） ----
    final_liq = str(rules.get("final_liquidate_date") or "")
    if final_liq and signal_date >= final_liq:
        for h in list(holds):
            exits.append({"code": h["code"], "strategy": str(h.get("strategy") or ""),
                          "month_id": h.get("month_id"),
                          "weight": float(h.get("weight") or 0.0),
                          "reason": f"S6 清仓（{final_liq} 后不持有）",
                          "close": (rows.get(h["code"]) or {}).get("close")})
        holds = []

    # ---- 3) S5 减仓：主策略总仓压到配置上限（弱势先卖：当日 MTD 升序） ----
    s5_cap = rules.get("s5_max_total_weight")
    if seg_id == "S5" and s5_cap is not None:
        main = [h for h in holds
                if h.get("strategy") in ("b8", "s1c", "adopted")]
        total_main = sum(float(h.get("weight") or 0.0) for h in main)
        if total_main > float(s5_cap) + 1e-9:
            def _weak(h):
                return float(((rows.get(h["code"]) or {}).get("mtd_pct")) or 0.0)
            for h in sorted(main, key=_weak):
                if total_main <= float(s5_cap) + 1e-9:
                    break
                exits.append({"code": h["code"], "strategy": str(h.get("strategy") or ""),
                              "month_id": h.get("month_id"),
                              "weight": float(h.get("weight") or 0.0),
                              "reason": (f"S5 减仓（主策略 {total_main:.1f}% "
                                         f"> 上限 {s5_cap}%）"),
                              "close": (rows.get(h["code"]) or {}).get("close")})
                holds = [x for x in holds if x["code"] != h["code"]]
                total_main -= float(h.get("weight") or 0.0)
                warnings.append(f"S5 减仓：卖出 {h['code']}（弱势优先）")

    # 禁买段同样禁止已有仓补仓；原持仓及原权重保留，不做机械卖出。
    if not new_buy_allowed(rules, seg_id):
        adjusted_holds = []
        for h in holds:
            target = h.get("weight_target")
            if (target is not None
                    and float(target) > float(h.get("weight") or 0.0) + 1e-9):
                h = dict(h)
                h.pop("weight_target", None)
                excluded.append({"code": h["code"], "strategy": h.get("strategy"),
                                 "blocked_reason": "segment_no_new_buy",
                                 "reason": f"段 {seg_id} 禁止已有仓补仓，仅管理退出"})
            adjusted_holds.append(h)
        holds = adjusted_holds

    # ---- 4) 新买（策略优先级；同月去重；总仓上限） ----
    total = round(sum(float(h.get("weight") or 0.0) for h in holds), 4)
    opened = {(str(m.get("strategy")), str(m.get("code"))) for m in month_positions}

    def _try_buy(strategy: str, code: str, row: dict, weight: float, why: str) -> None:
        nonlocal total
        if not new_buy_allowed(rules, seg_id):
            excluded.append({"code": code, "name": row.get("name"),
                             "strategy": strategy,
                             "blocked_reason": "segment_no_new_buy",
                             "reason": f"段 {seg_id or '—'} 全策略禁止新开仓/加仓"})
            return
        if code in held_codes:
            excluded.append({"code": code, "strategy": strategy,
                             "reason": "已持仓（任意策略不重复开仓）"})
            return
        if (strategy, code) in opened:
            excluded.append({"code": code, "strategy": strategy,
                             "reason": "本月已开过仓（不重复）"})
            return
        if total + weight > cap + 1e-9:
            excluded.append({"code": code, "strategy": strategy,
                             "reason": f"总仓 {total:.1f}%+{weight:.1f}% 超 {cap:.0f}% 上限"})
            return
        st = strategies[strategy]
        stop_pct = float(st.get("stop_pct", -5.0))
        tgt_pct = st.get("target_pct")
        entry_ref = float(row.get("close"))
        stop = round(entry_ref * (1 + stop_pct / 100.0), 2)
        target = (round(entry_ref * (1 + float(tgt_pct) / 100.0), 2)
                  if tgt_pct is not None else None)
        hold_days = _resolve_hold_days(strategy, seg_id, rules) if strategy in MAIN_STRATEGIES else None
        buys.append({
            "code": code, "name": row.get("name"), "strategy": strategy,
            "weight": weight, "reason": why,
            # entry_ref/stop/target 是信号日口径（计划展示用）；真正落账的
            # 止损/目标由引擎按成交价 × stop_pct/target_pct 重算。
            "entry_ref": entry_ref, "stop": stop, "target": target,
            "stop_pct": stop_pct, "target_pct": tgt_pct,
            "entry_segment": seg_id or None, "hold_days": hold_days,
            "break_level": row.get("break_level"), "approx_entry": True,
        })
        total = round(total + weight, 4)

    # D8 执行档（内部键 b8；261213：Regime 表优先——S3 仅非下跌、S2 仅下跌；优先水下金叉；拦截 no_chase / 金叉日>7% / MA120刚破位）
    st = strategies.get("b8") or {}
    if st.get("enabled"):
        allowed = set(st.get("buy_segments") or [])
        cands = [r for r in (rep.get("rows") or [])
                 if r.get("group") == "D" and r.get("d_tier") == "D8"
                 and r.get("d_tier_action") == "执行"]
        for r in sorted(cands, key=lambda x: (
                0 if x.get("underwater_cross") else 1,
                -float(x.get("mtd_pct") or 0))):
            code = str(r.get("code"))
            if r.get("no_chase"):
                excluded.append({"code": code, "strategy": "b8",
                                 "reason": "MTM>15 不追（no_chase）"})
                continue
            if _is_cross_day_chase(r, st):
                excluded.append({"code": code, "strategy": "b8",
                                 "blocked_reason": "cross_day_chase",
                                 "reason": "金叉当日涨幅 >7% 回避追入（261213）"})
                continue
            if ma120_break and st.get("avoid_ma120_fresh_break"):
                excluded.append({"code": code, "strategy": "b8",
                                 "blocked_reason": "ma120_fresh_break",
                                 "reason": "代理指数在 MA120 上方刚破位，回避新开仓（261213）"})
                continue
            if seg_id not in allowed:
                excluded.append({"code": code, "strategy": "b8",
                                 "reason": f"段 {seg_id or '—'} 不允许 D8 新买"})
                continue
            block = _block_reason("b8", regime_cls, baseline_bucket, seg_id)
            if block:
                excluded.append({"code": code, "strategy": "b8",
                                 "blocked_reason": "regime_gate",
                                 "reason": block})
                continue
            uw_tag = "·水下金叉优先" if r.get("underwater_cross") else ""
            _try_buy("b8", code, r, float(st.get("per_name_weight", 10.0)),
                     f"D8 执行档{uw_tag}（{regime_cls}·MTD {r.get('mtd_pct')}%）")

    # S1/C 早买（只在 buy_dates 当天定稿的 C 组；过期不追；261213 Bear/下跌才做、强上涨月 ≤1/4）
    st = strategies.get("s1c") or {}
    if st.get("enabled"):
        buy_dates = {str(d) for d in st.get("buy_dates") or []}
        if signal_date in buy_dates:
            c_rows = [r for r in rep.get("rows") or [] if r.get("group") == "C"]
            for r in sorted(c_rows, key=lambda x: (
                    0 if x.get("underwater_cross") else 1,
                    -float(x.get("mtd_pct") or 0))):
                code = str(r.get("code"))
                if _is_cross_day_chase(r, st):
                    excluded.append({"code": code, "strategy": "s1c",
                                     "blocked_reason": "cross_day_chase",
                                     "reason": "金叉当日涨幅 >7% 回避追入（261213）"})
                    continue
                if ma120_break and st.get("avoid_ma120_fresh_break"):
                    excluded.append({"code": code, "strategy": "s1c",
                                     "blocked_reason": "ma120_fresh_break",
                                     "reason": "代理指数在 MA120 上方刚破位，回避新开仓（261213）"})
                    continue
                block = _block_reason("s1c", regime_cls, baseline_bucket, seg_id)
                if block:
                    excluded.append({"code": code, "strategy": "s1c",
                                     "blocked_reason": "regime_gate",
                                     "reason": block})
                    continue
                weight = float(st.get("per_name_weight", 10.0))
                if baseline_bucket == "strong_up":
                    weight = round(weight / 2.0, 2)   # §5：强上涨月 ≤1/4 小仓
                uw_tag = "·水下金叉优先" if r.get("underwater_cross") else ""
                _try_buy("s1c", code, r, weight,
                         f"S1 末 C 组早买{uw_tag}（{regime_cls}·基准 {baseline_bucket}）")

    # A_V1（内部键 d_v1，仅 first_break_today；按 Regime 分仓位——Bear 1/2、其余 1/4；下跌市 A_V1 不做）
    st = strategies.get("d_v1") or {}
    if st.get("enabled"):
        st_w = st.get("st_weight")
        for r in sorted(rep.get("rows") or [], key=lambda x: str(x.get("code"))):
            if r.get("a_v1_state") != "first_break_today":
                continue
            code, name = str(r.get("code")), str(r.get("name") or "")
            block = _block_reason("d_v1", regime_cls, baseline_bucket, seg_id)
            if block:
                excluded.append({"code": code, "strategy": "d_v1",
                                 "blocked_reason": "regime_gate",
                                 "reason": block})
                continue
            weight = _d_weight("d_v1", regime_cls, st)
            is_st = "ST" in name.upper()
            if is_st and st_w is not None:
                weight = float(st_w) / 2.0 if regime_cls != "Bear" else float(st_w)
            _try_buy("d_v1", code, r, weight,
                     f"A_V1 首次收盘跌破月初价，次日开盘买（{regime_cls}）"
                     + ("（ST 再半）" if is_st and st_w is not None else ""))

    # A_V2（内部键 d_v2；261213：Bear/下跌市可执行（下跌 1/2、Bear 1/4）；非下跌/强上涨月仅观察）
    st = strategies.get("d_v2") or {}
    if st.get("enabled"):
        d_v2_live = st.get("execution_mode") == "live"
        for r in sorted(rep.get("rows") or [], key=lambda x: str(x.get("code"))):
            if not r.get("a_v2_signal"):
                continue
            block = _block_reason("d_v2", regime_cls, baseline_bucket, seg_id)
            if (not d_v2_live) or block or regime_cls == "非下跌":
                reason = block or ("A_V2 在非下跌无正期望，261213 仅观察"
                                   if regime_cls == "非下跌"
                                   else "A_V2 MTM 上拐；仅观察，不自动下单")
                excluded.append({
                    "code": str(r.get("code")), "name": r.get("name"),
                    "strategy": "d_v2", "signal_only": True,
                    "blocked_reason": "d_v2_signal_only",
                    "entry_ref": r.get("close"), "mtm_pct": r.get("mtm_pct"),
                    "mtm_prev": r.get("mtm_prev"),
                    "reason": reason})
                continue
            _try_buy("d_v2", str(r.get("code")), r,
                     _d_weight("d_v2", regime_cls, st),
                     f"A_V2 MTM 上拐（{regime_cls}）")

    return {"buys": buys, "exits": exits, "holds": holds,
            "excluded": excluded, "warnings": warnings,
            "regime": regime, "segment_id": seg_id,
            "total_weight_cap": cap, "total_after": round(total, 2)}


def build_intraday_intents(rep: dict, rules: dict, held: list,
                           month_positions: list) -> dict:
    """盘中试探意图（INTRADAY 档，交易时段内调用）：只买不卖，D8 新信号买 1/3。

    - 报告自己的 S3 打法：盘中先 1/3 试探，收盘确认再补满（EOD build_intents 处理）；
    - 已持仓/本月已开过仓的票不重复试探；段规则（S4 不新买等）与 EOD 一致；
    - A 策略的触发语义基于收盘（A_V1 次日开盘买），不参与盘中试探。
    """
    rep = N.normalize_report(rep)
    rows = {str(r.get("code")): r for r in rep.get("rows") or [] if r.get("code")}
    regime = (rep.get("index_filter") or {}).get("regime") or "Bear"
    cap = float((rules.get("regime_total_cap") or {}).get(regime, 50.0))
    seg_id = str((rep.get("current_segment") or {}).get("id") or "")
    strategies = rules.get("strategies") or {}
    st = strategies.get("b8") or {}
    buys: list[dict] = []
    excluded: list[dict] = []
    warnings: list[str] = []
    if not new_buy_allowed(rules, seg_id):
        return {"buys": [], "excluded": [],
                "warnings": [f"段 {seg_id or '—'} 全策略禁止新开仓/加仓"],
                "regime": regime, "segment_id": seg_id,
                "total_weight_cap": cap,
                "total_after": round(sum(float(h.get("weight") or 0.0) for h in held), 2)}
    if not st.get("enabled"):
        return {"buys": [], "excluded": [], "warnings": ["D8 未启用"]}
    allowed = set(st.get("buy_segments") or [])
    if seg_id not in allowed:
        return {"buys": [], "excluded": [], "warnings": [f"段 {seg_id or '—'} 不允许 D8 新买"]}
    if _is_ma120_fresh_break(rep) and st.get("avoid_ma120_fresh_break"):
        return {"buys": [], "excluded": [],
                "warnings": ["代理指数在 MA120 上方刚破位，回避 D8 盘中试探（261213）"]}
    regime_cls = _regime_class(rep)
    block = _block_reason("b8", regime_cls, _baseline_bucket(rep), seg_id)
    if block:
        return {"buys": [], "excluded": [],
                "warnings": [f"D8 盘中试探被 Regime 闸门拦截：{block}"]}
    ratio = float(st.get("probe_ratio", 1.0 / 3.0))
    probe_w = round(float(st.get("per_name_weight", 10.0)) * ratio, 2)
    total = round(sum(float(h.get("weight") or 0.0) for h in held), 2)
    held_codes = {str(h.get("code")) for h in held}
    opened = {(str(m.get("strategy")), str(m.get("code"))) for m in month_positions}
    cands = [r for r in (rep.get("rows") or [])
             if r.get("group") == "D" and r.get("d_tier") == "D8"
             and r.get("d_tier_action") == "执行" and not r.get("no_chase")]
    hold_days = _resolve_hold_days("b8", seg_id, rules)
    for r in sorted(cands, key=lambda x: (
            0 if x.get("underwater_cross") else 1,
            -float(x.get("mtd_pct") or 0))):
        code = str(r.get("code"))
        if _is_cross_day_chase(r, st):
            excluded.append({"code": code, "strategy": "b8",
                             "blocked_reason": "cross_day_chase",
                             "reason": "金叉当日涨幅 >7% 回避追入（261213）"})
            continue
        if code in held_codes:
            excluded.append({"code": code, "strategy": "b8",
                             "reason": "已持仓（含今日已试探）"})
            continue
        if ("b8", code) in opened:
            excluded.append({"code": code, "strategy": "b8",
                             "reason": "本月已开过仓（不重复）"})
            continue
        if total + probe_w > cap + 1e-9:
            excluded.append({"code": code, "strategy": "b8",
                             "reason": f"总仓 {total:.1f}%+{probe_w:.1f}% 超 {cap:.0f}% 上限"})
            continue
        entry_ref = float(r.get("close"))
        uw_tag = "·水下金叉" if r.get("underwater_cross") else ""
        buys.append({
            "code": code, "name": r.get("name"), "strategy": "b8",
            "weight": probe_w, "probe": True,
            "reason": f"D8 盘中试探{uw_tag}（{ratio:.0%}，MTD {r.get('mtd_pct')}%）",
            "entry_ref": entry_ref,
            "stop": round(entry_ref * (1 + float(st.get("stop_pct", -5.0)) / 100.0), 2),
            "target": None,
            "stop_pct": float(st.get("stop_pct", -5.0)),
            "target_pct": None,
            "entry_segment": seg_id or None, "hold_days": hold_days,
            "break_level": r.get("break_level"),
            "approx_entry": True,
        })
        total = round(total + probe_w, 2)
        held_codes.add(code)   # 同一档多票不冲突；跨档由台账去重
    return {"buys": buys, "excluded": excluded, "warnings": warnings,
            "regime": regime, "segment_id": seg_id,
            "total_weight_cap": cap, "total_after": total}


def build_plan(rep: dict, rules: dict, held: list, month_positions: list,
               execute_trade_date: str, portfolio_label: str,
               source_report: str, trade_dates: list[str] | None = None) -> dict:
    """组装次日调仓计划（纯函数；created_at_bjt 由引擎填）。"""
    intents = build_intents(rep, rules, held, month_positions, trade_dates=trade_dates)
    sh = semantic_hash(rep)
    plan_id = f"{portfolio_label}|{execute_trade_date}|{sh[:16]}"
    target: dict[str, float] = {}
    for h in intents["holds"]:
        target[h["code"]] = round(float(h.get("weight_target") or h.get("weight") or 0.0), 2)
    for b in intents["buys"]:
        target[b["code"]] = round(float(b["weight"]), 2)
    return {
        "plan_schema": PLAN_SCHEMA,
        "plan_id": plan_id,
        "month_id": rep.get("month_id"),
        "signal_date": rep.get("asof_date"),
        "execute_trade_date": execute_trade_date,
        "source_report": source_report,
        "source_built_at": rep.get("generated_at_bjt"),
        "config_hash": rules_hash(rules),
        "signal_hash": sh,
        "regime": intents["regime"],
        "segment_id": intents["segment_id"],
        "total_weight_cap": intents["total_weight_cap"],
        "buys": intents["buys"],
        "exits": intents["exits"],
        "holds": intents["holds"],
        "excluded": intents["excluded"],
        "warnings": intents["warnings"],
        "target_weights": target,
        "status": "planned",
        "created_at_bjt": None,
    }
