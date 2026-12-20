"""盘后信号定稿：指定归档报告 → 四类策略意图 → 调仓计划（含语义哈希）。

口径（2026-11-23 实施计划 + 261216-v2 方法论 + 261216-v2 执行修正版 2026-12-19）：
- 只读生成器 stdout 指向的归档 JSON；不读 latest.json；
- Regime 优先（261216-v2 §5.1）：Bear/下跌/非下跌三档决定哪些信号可做；
  非下跌市主力信号 735_First（x=12，替代原 S3_D8）；S1_C 仅 Bear/下跌做；S2_D 仅下跌做；
  当月基准 > +5% 强上涨月仓位降为 1/4（§6）；
- 735_First（内部策略键 first735）：非下跌市 S1→S2→S3 末首次满足 0<MTM12≤8% + DIF>DEA + 735 春天/刚进夏天
  （同票当月仅首次，跨段去重）；次日开盘入场；x=12、−5% 止损、不设 +3% 止盈；Bear/下跌严禁；
- D8（内部策略键沿用 b8）：S2 段下跌市 S2_D（+1.24%；x=5；+3% 止盈 / −5% 止损）；
  非下跌市 D8 已降级观察（原 S3_D8 由 735_First 替代）；Bear/下跌禁 S3_D8；
  优先水下金叉；拦截 no_chase / 金叉日 >7% / MA120 刚破位；
- S1/C：仅在月度执行配置的 buy_dates（S1 末交易日）从 C 组生成，过期不追；261216-v2 质量过滤与水下金叉优先；
- A_V1（内部策略键沿用 d_v1）：Bear/非下跌做（Bear +2.37%、非下跌 +1.11%）、下跌不做（+0.04%）；
- A_V2（内部策略键沿用 d_v2）：Bear/下跌市可执行（下跌 +0.88%、Bear +0.95%）；非下跌仅观察；A 块不去重，但同票同月合计 ≤1/2；
- 退出：止损 / 破月初价 / 目标（仅 A 类、S2_D 与 manual 有目标；735_First、S1_C 不设 +3% 止盈）/ S5 减仓 / S6 清仓 /
  261216-v2 分段持有期 x 到期（735_First=12、S1=10、S2=5，仅主策略且明确带 hold_days 或 entry_segment 的新仓）；
- 执行修正版（2026-12-19）：
  · 先查到期日再入场：计划退出日（持有期到期日与月末清仓日取早）≤ 可执行入场日 → 信号已过期，整笔跳过；
  · 停牌/报价缺失延后退出：退出触发后未成交（停牌/无报价/跌停/T+1）→ 持仓记 pending_exit，
    下一可成交报价日开盘继续退出，直到成交（数据末仍无报价的按末价估值，不伪造成交）；
  · 同日边界 T+1：同一票同日不既卖又买；卖出资金下一交易日可用（local_match 执行）；
  · 30 分钟实时合成日线只作观察或预警（build_intraday_intents 只产出观察记录、不生成订单）；
    14:30 尾盘建仓属独立执行分支，不混入次日开盘基线；盘中止损不得冒充收盘确认规则；
  · 目标价仅对信号表明确写了目标条件的 A 类（target_pct）/ S2_D / manual 生效；
    735_First、S1_C 无 target，不追加 +3% 止盈；
  · MA7 限价只能作为独立执行分支（基线仍次日开盘；Bear 市不挂 MA7 回踩单）；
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

MAIN_STRATEGIES = ("b8", "first735", "s1c")   # 主策略（b8=D8 执行档 / first735=735_First / s1c=S1 早买）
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
    "first735", "first735_date", "735_state",
)


def _is_cross_day_chase(row: dict, st: dict) -> bool:
    """261216-v2 质量过滤：金叉当日涨幅 > 阈值（默认 7%）回避追入。"""
    if row.get("cross_day_chase"):
        return True
    max_pct = st.get("max_cross_day_pct")
    gc_pct = row.get("golden_cross_day_pct")
    if max_pct is not None and gc_pct is not None:
        return float(gc_pct) > float(max_pct)
    return False


def _is_ma120_fresh_break(rep: dict) -> bool:
    """261216-v2 质量过滤：代理指数处于「非 Bear 下跌·MA120 上方刚破位」最差 Regime。"""
    proxy = ((rep.get("index_filter") or {}).get("proxy")) or {}
    return bool(proxy.get("ma120_fresh_break"))


def _regime_class(rep: dict) -> str:
    """261216-v2 三档 Regime：Bear / 下跌 / 非下跌（代理指数优先，缺省 Bear）。"""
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
    """261216-v2 §6：当月基准强弱（strong_up >+5% / down <-5% / range）。"""
    return str(((rep.get("baseline") or {}).get("bucket")) or "unknown")


def _block_reason(strategy: str, regime_cls: str, baseline_bucket: str,
                  seg_id: str) -> str | None:
    """261216-v2 闸门：先看当月基准（§6），再按 Regime 信号表（§5.1）；None 放行。"""
    if strategy == "first735":
        # 735_First 严格锁死非下跌 Regime；Bear/下跌严禁（S3_735 −4.04% 与 S3_D8 同样是大坑）
        if regime_cls != "非下跌":
            return (f"735_First 仅非下跌市可做（261216-v2：Bear −4.04%/下跌 期望≈0，严禁）；"
                    f"当前 {regime_cls}")
        return None
    if strategy == "b8":
        if baseline_bucket == "strong_up":
            return "当月基准 >+5% 强上涨月：261216-v2 只做 735_First/S1_C/A_V1（≤1/4），D8 不新买"
        if seg_id == "S2":
            # S2 段 D 组 = S2_D（仅下跌 +1.24%）
            if regime_cls != "下跌":
                return f"S2_D 仅在下跌市有正期望（261216-v2：下跌 +1.24%；{regime_cls} 观察）"
            return None
        if regime_cls == "非下跌":
            return "S3_D8 在非下跌已由 735_First 替代（261216-v2：非下跌 D8 降级为观察）"
        return (f"S3_D8 在 {regime_cls} 为负期望"
                f"（Bear −4.11%/下跌 −3.28%，261216-v2 禁止）")
    if strategy == "s1c":
        if regime_cls == "非下跌":
            return "S1_C 在非下跌仅 +0.47%，261216-v2 降为观察"
        return None   # Bear/下跌 1/2；强上涨月按 §6 降至 ≤1/4（权重减半）
    if strategy == "d_v1":
        if regime_cls == "下跌":
            return "A_V1 在下跌市仅 +0.04%，261216-v2 不值得做（改用 A_V2）"
        return None   # Bear 1/2、非下跌 1/4；强上涨月 ≤1/4（_d_weight 已按 1/4）
    if strategy == "d_v2":
        if baseline_bucket == "strong_up":
            return "强上涨月 261216-v2 不做 A_V2（只做 735_First/S1_C/A_V1 ≤1/4）"
        return None
    return None


def _d_weight(strategy: str, regime_cls: str, st: dict) -> float:
    """A 块按 Regime 仓位（261216-v2 §5.2）：A_V1 Bear 1/2、下跌 不做、非下跌 1/4；
    A_V2 下跌 1/2、Bear 1/4、非下跌 1/4。以 per_name_weight 为满仓口径。"""
    base = float(st.get("per_name_weight", 5.0))
    if strategy == "d_v1":
        return base if regime_cls == "Bear" else base / 2.0
    return base if regime_cls == "下跌" else base / 2.0


def _resolve_hold_days(strategy: str, seg_id: str, rules: dict) -> int | None:
    """读取 261216-v2 分段持有期 x（735_First=12、S1=10、S2=5）；未配置返回 None。"""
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

    261216-v2：Regime 档位与当月基准桶决定哪些信号可做，必须纳入哈希——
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
             "is_probe", "weight_target", "entry_segment", "hold_days",
             "pending_exit")}


def _planned_exit_date(hold_days, execute_date: str | None,
                       trade_dates: list[str] | None,
                       final_liq: str) -> str | None:
    """计划退出日 = min(持有期到期日, 月末清仓日)；无法确定返回 None。

    执行修正版 #1：先检查到期日，再决定入场——计划退出日不晚于可执行入场日
    则该信号已过期，整笔跳过（不得在到期日或到期日之后买入）。
    """
    cands: list[str] = []
    if hold_days and int(hold_days) > 0 and execute_date:
        hd = pcal.add_trading_days(execute_date, int(hold_days) - 1, trade_dates)
        if hd:
            cands.append(hd)
    if final_liq:
        cands.append(final_liq)
    return min(cands) if cands else None


def build_intents(rep: dict, rules: dict, held: list, month_positions: list,
                  trade_dates: list[str] | None = None,
                  execute_date: str | None = None) -> dict:
    """纯函数：报告 + 月度规则 + 当前持仓 → {buys, exits, holds, excluded, warnings, ...}。

    held: 活跃持仓（含 adopted 基线仓；weight 取自最近一次成功回读）；
    month_positions: 本月全部开仓记录（含已平仓，供同月去重）；
    trade_dates: 升序交易日历（用于 261216-v2 分段持有期 x 到期判断）；
    execute_date: 计划可执行入场日（用于执行修正版「先查到期日再入场」，None 跳过该检查）；
    holds 可能带 trailing_updated=True（S4+ 移动止损只上移，引擎负责回写）；
    holds 可能带 pending_exit：前次退出因停牌/无报价未成交，下一可成交报价日继续退出。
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

    # ---- 1) 持仓退出（报告缺行情不卖，只告警；pending_exit 延后退出） ----
    for h in sorted(held, key=lambda x: x.get("code") or ""):
        code = str(h.get("code") or "")
        strategy = str(h.get("strategy") or "")
        row = rows.get(code)
        close = (row or {}).get("close")
        pending = str(h.get("pending_exit") or "")
        if row is None or close is None:
            if pending:
                warnings.append(
                    f"{code}: 退出待成交（{pending}）但停牌/无报价，延后至下一可成交报价日开盘退出")
                h = {**h, "pending_exit": pending}
            else:
                warnings.append(f"{code}: 报告缺行情，退出检查跳过（不卖）")
            holds.append(_hold(h))
            held_codes.add(code)
            continue
        reason = f"退出待成交续执行：{pending}" if pending else None
        if reason is None and (strategy in MAIN_STRATEGIES or strategy == "adopted"):
            bl = row.get("break_level")
            if bl is not None and close < float(bl):
                reason = f"收盘 {close} < 破月初价 {bl}"
        if reason is None:
            stop = h.get("stop")
            if stop is not None and close < float(stop):
                reason = f"收盘 {close} < 止损 {stop}"
        # 目标价只对信号表明确写了目标条件的策略生效（A 类 / S2_D 的 target_pct / manual；735_First、S1_C 无 target）
        if reason is None:
            tgt = h.get("target")
            if tgt is not None and close >= float(tgt):
                reason = f"收盘 {close} ≥ 目标 {tgt}"
        # 261216-v2 分段持有期 x 到期退出：仅作用于主策略（b8/first735/s1c）且记录了 hold_days 或 entry_segment 的仓位
        if reason is None and strategy in MAIN_STRATEGIES:
            hd = h.get("hold_days")
            if hd is None and h.get("entry_segment"):
                hd = _resolve_hold_days(strategy, str(h.get("entry_segment") or ""), rules)
            entry_dt = str(h.get("entry_date") or "")
            if hd is not None and int(hd) > 0 and entry_dt and signal_date:
                held_days = pcal.trading_days_held(entry_dt, signal_date, trade_dates)
                if held_days >= int(hd):
                    reason = f"持有期到期（已持 {held_days}/{int(hd)} 交易日，261216-v2 分段 x={int(hd)}）"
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
                if h.get("strategy") in ("b8", "first735", "s1c", "adopted")]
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

    # ---- 4) 新买（策略优先级；同月去重；总仓上限；当日卖出的票同日不买回） ----
    total = round(sum(float(h.get("weight") or 0.0) for h in holds), 4)
    opened = {(str(m.get("strategy")), str(m.get("code"))) for m in month_positions}
    exit_codes = {str(e.get("code")) for e in exits}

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
        if code in exit_codes:
            excluded.append({"code": code, "strategy": strategy,
                             "blocked_reason": "same_day_exit",
                             "reason": "同日不可既卖又买（执行修正版 #3：买入与卖出必须发生在不同交易日）"})
            return
        if (strategy, code) in opened:
            excluded.append({"code": code, "strategy": strategy,
                             "reason": "本月已开过仓（不重复）"})
            return
        st = strategies[strategy]
        hold_days = _resolve_hold_days(strategy, seg_id, rules) if strategy in MAIN_STRATEGIES else None
        # 执行修正版 #1：先检查到期日，再决定入场（计划退出日 ≤ 可执行入场日 → 信号已过期，整笔跳过）
        if execute_date:
            planned_exit = _planned_exit_date(hold_days, execute_date, trade_dates, final_liq)
            if planned_exit and planned_exit <= execute_date:
                excluded.append({
                    "code": code, "strategy": strategy,
                    "blocked_reason": "signal_expired",
                    "reason": (f"信号已过期：计划退出日 {planned_exit} ≤ 可执行入场日 {execute_date}"
                               f"（执行修正版：不得在到期日或之后买入）")})
                return
        if total + weight > cap + 1e-9:
            excluded.append({"code": code, "strategy": strategy,
                             "reason": f"总仓 {total:.1f}%+{weight:.1f}% 超 {cap:.0f}% 上限"})
            return
        stop_pct = float(st.get("stop_pct", -5.0))
        tgt_pct = st.get("target_pct")
        entry_ref = float(row.get("close"))
        stop = round(entry_ref * (1 + stop_pct / 100.0), 2)
        target = (round(entry_ref * (1 + float(tgt_pct) / 100.0), 2)
                  if tgt_pct is not None else None)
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

    # 735_First（内部键 first735；261216-v2 非下跌市主力）：
    # 仅非下跌 Regime；月内首次满足（报告 first735）且触发日=信号日（次日开盘入场，过期不追）；
    # 固定 −5% 止损、不设 +3% 止盈、x=12；强上涨月（基准>+5%）仓位 ≤1/4。
    st = strategies.get("first735") or {}
    if st.get("enabled"):
        allowed = set(st.get("buy_segments") or ["S1", "S2", "S3"])
        cands = [r for r in (rep.get("rows") or []) if r.get("first735")]
        for r in sorted(cands, key=lambda x: (-len(str(x.get("first735_date") or "")),
                                             -float(x.get("mtd_pct") or 0))):
            code = str(r.get("code"))
            block = _block_reason("first735", regime_cls, baseline_bucket, seg_id)
            if block:
                excluded.append({"code": code, "strategy": "first735",
                                 "blocked_reason": "regime_gate", "reason": block})
                continue
            if seg_id not in allowed:
                excluded.append({"code": code, "strategy": "first735",
                                 "reason": f"段 {seg_id or '—'} 不允许 735_First 新买"})
                continue
            trig = str(r.get("first735_date") or "")
            if trig != signal_date:
                excluded.append({"code": code, "strategy": "first735",
                                 "blocked_reason": "first735_stale",
                                 "reason": f"735_First 触发日 {trig or '—'} 已过次日开盘入场窗口（不追）"})
                continue
            weight = float(st.get("per_name_weight", 10.0))
            if baseline_bucket == "strong_up":
                weight = round(weight / 2.0, 2)   # §6：强上涨月 735_First 仓位 ≤1/4
            _try_buy("first735", code, r, weight,
                     f"735_First 首次触发（{regime_cls}·{r.get('first735_state') or '735'}·MTD {r.get('mtd_pct')}%）")

    # D8 执行档（内部键 b8；261216-v2：S2 下跌 S2_D 仍用；S3 非下跌 D8 已由 735_First 替代、Bear/下跌禁止；优先水下金叉；拦截 no_chase / 金叉日>7% / MA120刚破位）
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
                                 "reason": "金叉当日涨幅 >7% 回避追入（261216-v2）"})
                continue
            if ma120_break and st.get("avoid_ma120_fresh_break"):
                excluded.append({"code": code, "strategy": "b8",
                                 "blocked_reason": "ma120_fresh_break",
                                 "reason": "代理指数在 MA120 上方刚破位，回避新开仓（261216-v2）"})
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

    # S1/C 早买（只在 buy_dates 当天定稿的 C 组；过期不追；261216-v2 Bear/下跌才做、强上涨月 ≤1/4）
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
                                     "reason": "金叉当日涨幅 >7% 回避追入（261216-v2）"})
                    continue
                if ma120_break and st.get("avoid_ma120_fresh_break"):
                    excluded.append({"code": code, "strategy": "s1c",
                                     "blocked_reason": "ma120_fresh_break",
                                     "reason": "代理指数在 MA120 上方刚破位，回避新开仓（261216-v2）"})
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
            if baseline_bucket == "strong_up":
                weight = round(weight / 2.0, 2)   # §6：强上涨月仓位 ≤1/4
            is_st = "ST" in name.upper()
            if is_st and st_w is not None:
                weight = float(st_w) / 2.0 if regime_cls != "Bear" else float(st_w)
            _try_buy("d_v1", code, r, weight,
                     f"A_V1 首次收盘跌破月初价，次日开盘买（{regime_cls}）"
                     + ("（ST 再半）" if is_st and st_w is not None else ""))

    # A_V2（内部键 d_v2；261216-v2：Bear/下跌市可执行（下跌 1/2、Bear 1/4）；非下跌/强上涨月仅观察）
    st = strategies.get("d_v2") or {}
    if st.get("enabled"):
        d_v2_live = st.get("execution_mode") == "live"
        for r in sorted(rep.get("rows") or [], key=lambda x: str(x.get("code"))):
            if not r.get("a_v2_signal"):
                continue
            block = _block_reason("d_v2", regime_cls, baseline_bucket, seg_id)
            if (not d_v2_live) or block or regime_cls == "非下跌":
                reason = block or ("A_V2 在非下跌无正期望，261216-v2 仅观察"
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
    """盘中意图（INTRADAY 档）：261216-v2 §7.3 + 执行修正版（2026-12-19）#4/#5。

    30 分钟实时合成日线只作观察或预警，**不生成订单**（返回 buys 永远是空列表）：
    - 09:30–14:00 雷达期：只标记观察/异动；
    - 14:30 收盘前合成日线满足段末信号：只生成观察记录（observations）；
      14:30 提前建仓属于不同的入场方式，必须作为独立执行分支单独记录和评估，
      不得与次日开盘回测混为一组；
    - 持仓的盘中止损也不得冒充「收盘确认、下一报价日开盘退出」的历史规则。
    """
    rep = N.normalize_report(rep)
    regime = (rep.get("index_filter") or {}).get("regime") or "Bear"
    cap = float((rules.get("regime_total_cap") or {}).get(regime, 50.0))
    seg_id = str((rep.get("current_segment") or {}).get("id") or "")
    signal_date = str(rep.get("asof_date") or "")
    asof_time = str(rep.get("asof_time") or "")
    strategies = rules.get("strategies") or {}
    regime_cls = _regime_class(rep)
    baseline_bucket = _baseline_bucket(rep)
    observations: list[dict] = []
    base_out = {"buys": [], "observations": observations, "excluded": [],
                "regime": regime, "segment_id": seg_id,
                "total_weight_cap": cap,
                "total_after": round(sum(float(h.get("weight") or 0.0) for h in held), 2)}

    def _observe(strategy: str, row: dict, why: str, extra_reason: str = "") -> None:
        observations.append({
            "code": str(row.get("code")), "name": row.get("name"),
            "strategy": strategy, "signal_only": True,
            "blocked_reason": "intraday_observe",
            "asof_time": asof_time or "", "entry_ref": row.get("close"),
            "reason": f"[观察记录｜不生成订单] {why}{extra_reason}"})

    if asof_time != "14:30":
        for r in (rep.get("rows") or []):
            if r.get("first735") and str(r.get("first735_date") or "") == signal_date:
                _observe("first735", r,
                         f"735_First 雷达观察（{r.get('first735_state') or '735'}）")
        return {**base_out,
                "warnings": [f"{asof_time or '盘中'} 雷达期：合成日线仅标记观察/异动，不下单"
                             f"（261216-v2 §7.3 + 执行修正版 #4：30 分钟数据只作观察或预警）"]}

    # 14:30 尾盘观察：合成日线满足段末信号 → 只生成观察记录（不生成订单）
    held_codes = {str(h.get("code")) for h in held}
    opened = {(str(m.get("strategy")), str(m.get("code"))) for m in month_positions}
    seg_block = "" if new_buy_allowed(rules, seg_id) else f"（段 {seg_id or '—'} 禁新开仓）"

    st = strategies.get("first735") or {}
    if st.get("enabled"):
        allowed = set(st.get("buy_segments") or ["S1", "S2", "S3"])
        for r in sorted((r for r in (rep.get("rows") or []) if r.get("first735")),
                        key=lambda x: -float(x.get("mtd_pct") or 0)):
            code = str(r.get("code"))
            if code in held_codes or ("first735", code) in opened:
                continue
            if str(r.get("first735_date") or "") != signal_date:
                continue
            why = f"735_First 首次触发（{regime_cls}·{r.get('first735_state') or '735'}）"
            block = _block_reason("first735", regime_cls, baseline_bucket, seg_id)
            if block:
                _observe("first735", r, why, f"；基线不可做：{block}")
                continue
            if seg_id not in allowed:
                _observe("first735", r, why,
                         f"；段 {seg_id or '—'} 禁止新开仓（no_new_buy_segments），只作观察")
                continue
            _observe("first735", r, why,
                     f"{seg_block}；14:30 提前建仓属独立执行分支，不计入次日开盘基线")

    st = strategies.get("s1c") or {}
    if st.get("enabled"):
        buy_dates = {str(d) for d in st.get("buy_dates") or []}
        if signal_date in buy_dates:
            for r in sorted((r for r in (rep.get("rows") or []) if r.get("group") == "C"),
                            key=lambda x: (0 if x.get("underwater_cross") else 1,
                                           -float(x.get("mtd_pct") or 0))):
                code = str(r.get("code"))
                if code in held_codes or ("s1c", code) in opened:
                    continue
                why = f"S1 末 C 组（{regime_cls}·基准 {baseline_bucket}）"
                block = _block_reason("s1c", regime_cls, baseline_bucket, seg_id)
                if block or _is_cross_day_chase(r, st):
                    _observe("s1c", r, why, f"；基线不可做：{block or '金叉日 >7%'}")
                    continue
                _observe("s1c", r, why,
                         f"{seg_block}；14:30 提前建仓属独立执行分支，不计入次日开盘基线")

    st = strategies.get("d_v1") or {}
    if st.get("enabled"):
        for r in sorted(rep.get("rows") or [], key=lambda x: str(x.get("code"))):
            if r.get("a_v1_state") != "first_break_today":
                continue
            code = str(r.get("code"))
            if code in held_codes or ("d_v1", code) in opened:
                continue
            why = f"A_V1 首次收盘跌破月初价（{regime_cls}）"
            block = _block_reason("d_v1", regime_cls, baseline_bucket, seg_id)
            if block:
                _observe("d_v1", r, why, f"；基线不可做：{block}")
                continue
            _observe("d_v1", r, why,
                     f"{seg_block}；14:30 提前建仓属独立执行分支，不计入次日开盘基线")

    st = strategies.get("d_v2") or {}
    if st.get("enabled") and st.get("execution_mode") == "live":
        for r in sorted(rep.get("rows") or [], key=lambda x: str(x.get("code"))):
            if not r.get("a_v2_signal"):
                continue
            code = str(r.get("code"))
            if code in held_codes or ("d_v2", code) in opened:
                continue
            block = _block_reason("d_v2", regime_cls, baseline_bucket, seg_id)
            _observe("d_v2", r, f"A_V2 MTM 上拐（{regime_cls}）",
                     f"；基线不可做：{block or ('A_V2 非下跌仅观察' if regime_cls == '非下跌' else '')}")

    return {**base_out,
            "warnings": ["14:30 合成日线尾盘观察：只生成观察记录，不生成订单"
                         "（执行修正版 #4：14:30 提前建仓属独立执行分支；#5 不给持仓追加 +3% 卖出）"]}


def build_plan(rep: dict, rules: dict, held: list, month_positions: list,
               execute_trade_date: str, portfolio_label: str,
               source_report: str, trade_dates: list[str] | None = None) -> dict:
    """组装次日调仓计划（纯函数；created_at_bjt 由引擎填）。"""
    intents = build_intents(rep, rules, held, month_positions,
                            trade_dates=trade_dates, execute_date=execute_trade_date)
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
