"""底部红柱双回踩每日引擎：扫描 → 观察 → 首次 RQ → 分组 → 日报。

状态机（按交易日顺序）：
  1. 当日全部在市非 ST 股票：评估 B 预警；同股 19 个交易日去重；再做前高剔除。
  2. 所有观察中股票（含当日新增）：先查失效，再查首次 RQ（20/5 日均线 + 3/10 日均量）。
  3. 首次 RQ：用判定日及此前四个交易日新增 B 数 ÷ 判定日在市 A 股数算五日密度；
     >=1% 主组，否则对照组；锁定后不因后续密度变化换组。
  4. 输出日报/诊断/最新指针；状态原子落盘，重启后连续。

价格使用复权价，成交量使用原始手数；不包含模拟买卖/资金轮转/收益回测。
"""
from __future__ import annotations

import json
import math
import os
import time
from datetime import datetime
from pathlib import Path

from . import config as C
from . import report as R
from . import rules
from . import store as S

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None


class EnginePaused(RuntimeError):
    """交易日历/状态缺失，暂停推进（绝不把缺失日历退化为当天）。"""


# ---------------------------------------------------------------- 状态

def default_state() -> dict:
    return {
        "schema": C.SCHEMA_STATE,
        "indicator_id": C.INDICATOR_ID,
        "rules_version": C.RULES_VERSION,
        "last_processed_date": "",
        "dedupe_last": {},
        "observations": {},
        "daily_warning_counts": {},
        "daily_warning_codes": {},
        "updated_at_bjt": "",
    }


def load_state() -> dict:
    p = C.state_path()
    try:
        st = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default_state()
    if not isinstance(st, dict) or st.get("schema") != C.SCHEMA_STATE:
        return default_state()
    if "dedupe_last" not in st or "dedupe_until" in st:
        # 旧版 state（dedupe_until 按未来日历日）整体不可信：回到空状态，由默认/显式回放
        # 重新建立去重、观察和五日计数，避免带着错误窗口继续增量。
        return default_state()
    base = default_state()
    base.update(st)
    return base


def save_state(state: dict) -> None:
    state["updated_at_bjt"] = R.iso_now()
    C.ensure_dirs()
    tmp = C.state_path().with_name(C.state_path().name + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, C.state_path())


def _prune_state(state: dict, cur_date: str, cal_dates: list[str]) -> None:
    """只保留仍在生效的去重/观察和最近 60 个交易日的预警计数。"""
    keep_dates = set(cal_dates[-60:])
    # 最后一次被采纳的触发日（新增 B 或前高剔除）保留最近 60 个交易日即可
    state["dedupe_last"] = {
        c: d for c, d in (state.get("dedupe_last") or {}).items()
        if d and d in keep_dates
    }
    state["daily_warning_counts"] = {
        d: int(v) for d, v in state["daily_warning_counts"].items() if d in keep_dates
    }
    state["daily_warning_codes"] = {
        d: list(v) for d, v in state["daily_warning_codes"].items() if d in keep_dates
    }


# ---------------------------------------------------------------- 载入市场序列

def _load_series_from_db(con, end_date: str, max_bars: int,
                         cal_index: dict[str, int]) -> dict:
    """载入截至 end_date 每只股票最近 max_bars 根日线并构造 StockSeries。"""
    df = con.execute("""
        SELECT code, date, "open", "high", "low", "close", volume, adj_factor
        FROM (
            SELECT code, date, "open", "high", "low", "close", volume, adj_factor,
                   row_number() OVER (PARTITION BY code ORDER BY date DESC) AS rn
            FROM bars WHERE date <= ?
        ) WHERE rn <= ?
    """, [end_date, max_bars]).df()
    if df.empty:
        return {}
    df = df.sort_values(["code", "date"])
    out = {}
    for code, g in df.groupby("code", sort=False):
        rows = g[["date", "open", "high", "low", "close", "volume", "adj_factor"]].to_dict("records")
        out[str(code)] = rules.build_series(str(code), rows, cal_index)
    return out


def _securities_rows(con) -> list[tuple]:
    rows = con.execute("""
        SELECT code, name, list_date, delist_date FROM securities
        WHERE regexp_matches(code, '^[0-9]{6}\\.(SH|SZ|BJ)$')
    """).fetchall()
    return [(str(c), str(n or ""), str(ld or ""), str(dd or "")) for c, n, ld, dd in rows]


def _listed_codes_on(sec_rows: list[tuple], date: str) -> set[str]:
    return {c for c, _n, ld, dd in sec_rows
            if ld and ld <= date and (not dd or dd > date)}


def _name_lookup(name_spans: dict, sec_name: dict):
    def f(code: str, date: str) -> str:
        for start, end, name in name_spans.get(code, []):
            if start <= date <= end and name:
                return name
        return sec_name.get(code, code)
    return f


def _build_name_map(con) -> tuple[dict, dict]:
    spans: dict[str, list[tuple]] = {}
    for code, start, end, name in S.load_names(con):
        spans.setdefault(str(code), []).append((str(start or ""), str(end or "9999-12-31"),
                                                 str(name or "")))
    for lst in spans.values():
        lst.sort()
    sec_name = {}
    for code, name, _ld, _dd in _securities_rows(con):
        sec_name[code] = name
    return spans, sec_name


class MarketContext:
    def __init__(self, con, end_date: str, replay_start: str,
                 collect_diagnosis: bool = True):
        self.con = con
        self.end_date = end_date
        self.cal_dates = S.calendar_dates(con, end_date)
        self.cal_index = {d: i for i, d in enumerate(self.cal_dates)}
        start_ci = self.cal_index.get(replay_start, max(0, len(self.cal_dates) - 60))
        n_range = max(1, len(self.cal_dates) - start_ci)
        max_bars = 350 + n_range + 20
        self.series = _load_series_from_db(con, end_date, max_bars, self.cal_index)
        self.st_map = S.load_st_map(con, self.cal_dates[max(0, start_ci - 90)], end_date)
        spans, sec_name = _build_name_map(con)
        self.name_of = _name_lookup(spans, sec_name)
        self.sec_rows = _securities_rows(con)
        self._universe_cache: dict[str, tuple[set[str], int]] = {}
        self.collect_diagnosis = collect_diagnosis

    def universe(self, date: str) -> tuple[set[str], int]:
        if date not in self._universe_cache:
            codes = _listed_codes_on(self.sec_rows, date)
            self._universe_cache[date] = (codes, len(codes))
            if len(self._universe_cache) > 400:
                self._universe_cache.pop(next(iter(self._universe_cache)))
        return self._universe_cache[date]


# ---------------------------------------------------------------- 单日处理

def _stage_of(failed: list[str]) -> str:
    if not failed:
        return "passed"
    f = set(failed)
    for code, stage in (("no_quote", "no_quote"), ("st", "st"),
                        ("valid_quotes_lt_120", "insufficient_quotes"),
                        ("not_continuous_60", "not_continuous_60")):
        if code in f:
            return stage
    if f & {"l0_offset", "l0_near_60d_low", "bottom_drop_lt_15pct"}:
        return "bottom_fail"
    if f & {"red_bars_out_of_range", "turn_not_underwater",
            "dea_not_higher_than_10d", "red_bars_or_macd_fail"}:
        return "macd_fail"
    if "no_two_pullbacks" in f:
        return "structure_fail"
    return "conditions_fail"


def _make_obs(code: str, name: str, date: str, res: dict) -> dict:
    m = dict(res.get("metrics") or {})
    m.setdefault("close_warning", m.get("close"))
    m.setdefault("low_warning", m.get("low"))
    exact_l2 = (res.get("exact") or {}).get("l2")
    if exact_l2 is None:
        exact_l2 = m.get("l2")
    return {
        "code": code, "name": name, "warning_date": date,
        "l2_exact": float(exact_l2) if exact_l2 is not None else None,
        "status": "observing", "group": None, "judgment_date": "",
        "last_checked": date, "checks_done": 1,
        "remaining_days": C.OBSERVE_DAYS,
        "group_pending": False,
        "invalidation_reason": "", "invalidation_date": "", "expiry_date": "",
        "metrics": m, "rq": {}, "last_check": {},
    }


def _update_diag(diag: dict | None, obs: dict, stage: str) -> None:
    """写入事件股诊断：必须保留失效/过期/待分组依据，不能把空 failed 当“全部通过”。"""
    if diag is None:
        return
    if stage == "invalid":
        failed = [obs.get("invalidation_reason") or "invalid"]
    elif stage == "expired":
        failed = ["not_triggered_by_d5"]
    elif stage == "first_rq_pending":
        failed = ["group_data_missing"]
    elif stage in ("warning", "observing", "first_rq_main", "first_rq_control",
                   "first_rq"):
        failed = []
    else:
        failed = list(obs.get("failed") or [])
    diag[obs["code"]] = {
        "name": obs.get("name") or "",
        "stage": stage,
        "failed": failed,
        "metrics": obs.get("metrics") or {},
        "group": obs.get("group"),
        "warning_date": obs.get("warning_date"),
        "judgment_date": obs.get("judgment_date"),
        "remaining_days": obs.get("remaining_days"),
        "last_checked": obs.get("last_checked") or "",
        "checks_done": obs.get("checks_done"),
        "last_check": obs.get("last_check") or {},
        "rq": obs.get("rq") or {},
        "invalidation_reason": obs.get("invalidation_reason") or "",
        "invalidation_date": obs.get("invalidation_date") or "",
        "basis": R.basis_text(obs) if obs.get("metrics") else "",
    }


def _group_for_date(ctx: MarketContext, state: dict, date: str) -> dict:
    """按 state 中已有的每日新增预警数计算某判定日的五日密度与分组。"""
    ci = ctx.cal_index.get(date)
    if ci is None:
        return {"ok": False, "reason": "date_not_in_calendar"}
    if ci < C.DENSITY_WINDOW_DAYS - 1:
        return {"ok": False, "reason": "insufficient_calendar"}
    window = ctx.cal_dates[ci - C.DENSITY_WINDOW_DAYS + 1:ci + 1]
    counts = []
    missing = []
    for d in window:
        if d in state["daily_warning_counts"]:
            counts.append(int(state["daily_warning_counts"][d]))
        else:
            missing.append(d)
    if missing:
        return {"ok": False, "reason": "missing_warning_counts",
                "missing_dates": missing, "window": window}
    _, denom = ctx.universe(date)
    dec = rules.density_decision(sum(counts), denom)
    dec["window"] = window
    dec["daily_counts"] = counts
    return dec


def _process_day(ctx: MarketContext, state: dict, date: str,
                 collect_diagnosis: bool = True) -> dict:
    """处理一个交易日；返回当日事件与更新后的 state（原地修改）。"""
    ci = ctx.cal_index.get(date)
    if ci is None:
        raise ValueError(f"日期不在交易日历：{date}")
    listed_codes, universe_count = ctx.universe(date)
    st_today = ctx.st_map.get(date, {})
    st_codes = set(st_today.keys())

    new_warnings: list[dict] = []
    filtered: list[dict] = []
    invalid: list[dict] = []
    expired: list[dict] = []
    first_main: list[dict] = []
    first_control: list[dict] = []
    pending_group: list[dict] = []
    diag: dict | None = {} if collect_diagnosis else None

    # 1) 当日 B 预警扫描（只在市股票；ST 不计预警但仍进诊断）
    for code, s in ctx.series.items():
        if code not in listed_codes:
            continue
        name = ctx.name_of(code, date)
        if date not in s.date_to_idx:
            if diag is not None:
                diag[code] = {"name": name,
                              "stage": "st" if code in st_codes else "no_quote",
                              "failed": ["st" if code in st_codes else "no_quote"],
                              "metrics": {}}
            continue
        res = rules.evaluate_b(s, date, st_codes, ctx.cal_index)
        if res["passed"]:
            # 去重：按「最后一次被采纳的触发日」与当前日的市场交易日间隔计数
            # （新增 B 与前高剔除都占用 19 个交易日；跳过的日子不延长窗口）。
            # 只依赖已经过的历史日历，不需要未来第 19 个交易日，日历截断/跨年重启均成立。
            last_emit = (state.get("dedupe_last") or {}).get(code)
            if last_emit:
                last_ci = ctx.cal_index.get(last_emit)
                if last_ci is None:
                    raise EnginePaused(
                        f"去重需要历史交易日历：{code} 最后触发日 {last_emit} 不在日历中")
                if ci - last_ci <= C.DEDUPE_SKIP_DAYS:  # 间隔 1..19 个交易日跳过，第 20 日才可再触发
                    if diag is not None:
                        diag[code] = {"name": name, "stage": "dedupe_skip",
                                      "failed": ["dedupe_skip"],
                                      "metrics": res.get("metrics") or {}}
                    continue
            # 已有观察记录时绝不覆盖（防御状态缺失导致的异常路径）
            existing = state["observations"].get(code)
            if existing and existing.get("status") in ("observing", "first_rq_pending"):
                if diag is not None:
                    diag[code] = {"name": name, "stage": "dedupe_skip",
                                  "failed": ["active_observation_exists"],
                                  "metrics": res.get("metrics") or {}}
                continue
            # 通过全部策略条件且不在去重窗口 → 记录本次触发日（前高剔除也占用窗口）
            state.setdefault("dedupe_last", {})[code] = date
            if res["prior_high_break"]:
                obs = _make_obs(code, name, date, res)
                obs["status"] = "filtered"
                filtered.append(obs)
                if diag is not None:
                    diag[code] = {"name": name, "stage": "prior_high_filtered",
                                  "failed": ["close_above_prior_high"],
                                  "metrics": res.get("metrics") or {}}
                continue
            obs = _make_obs(code, name, date, res)
            new_warnings.append(obs)
            state["observations"][code] = obs
            state["daily_warning_counts"][date] = \
                int(state["daily_warning_counts"].get(date, 0)) + 1
            state["daily_warning_codes"].setdefault(date, []).append(code)
            if diag is not None:
                _update_diag(diag, obs, "warning")
        else:
            if diag is not None:
                diag[code] = {"name": name, "stage": _stage_of(res["failed"]),
                              "failed": res["failed"],
                              "metrics": res.get("metrics") or {}}
    # 在市但窗口内完全没有日线的股票（长期停牌/新上市无历史）也要进诊断，保证诊断名单与在市名单一致
    if diag is not None:
        for code in listed_codes:
            if code in ctx.series:
                continue
            diag[code] = {
                "name": ctx.name_of(code, date),
                "stage": "st" if code in st_codes else "no_quote",
                "failed": ["st" if code in st_codes else "no_quote"],
                "metrics": {},
            }
    state["daily_warning_counts"].setdefault(date, 0)
    state["daily_warning_codes"].setdefault(date, [])

    # 2) 观察中股票：先查失效，再查首次 RQ；当日新增预警也在其中（从 d 开始检查）
    for code in list(state["observations"].keys()):
        obs = state["observations"][code]
        status = obs.get("status")
        if status == "first_rq_pending":
            # 上次缺数据未能分组：重试按原判定日分组；只在首次待分组当天写入报告，
            # 避免跨月/历史回放时一条待分组记录反复出现在每日名单里。
            jd = obs.get("judgment_date") or date
            dec = _group_for_date(ctx, state, jd)
            if dec.get("ok"):
                obs["group"] = dec["group"]
                obs["status"] = "first_rq"
                obs["group_pending"] = False
                obs["rq"].update({k: dec.get(k) for k in
                                  ("density", "new_warning_count_5d", "denominator",
                                   "threshold_count", "group", "window")})
                (first_main if dec["group"] == "main" else first_control).append(obs)
                state["observations"].pop(code, None)
                _update_diag(diag, obs, "first_rq_" + dec["group"])
            else:
                if not obs.get("pending_noted_date"):
                    obs["pending_noted_date"] = date
                    pending_group.append(obs)
                # 超过 30 个交易日仍无法分组（缺数据窗口已不可恢复）则释放状态
                jd_ci = ctx.cal_index.get(jd)
                if jd_ci is not None and ci - jd_ci > 30:
                    state["observations"].pop(code, None)
            continue
        if status != "observing":
            continue
        s = ctx.series.get(code)
        d_idx = ctx.cal_index.get(obs["warning_date"])
        if d_idx is None:
            raise EnginePaused(
                f"观察期需要历史交易日历：{code} 预警日 {obs['warning_date']} 不在日历中")
        offset = ci - d_idx
        if s is None:
            obs["status"] = "invalid"
            obs["invalidation_date"] = date
            obs["invalidation_reason"] = "missing_quote"
            obs["last_checked"] = date
            invalid.append(obs)
            state["observations"].pop(code, None)
            _update_diag(diag, obs, "invalid")
            continue
        if offset > C.OBSERVE_DAYS:
            obs["status"] = "expired"
            obs["expiry_date"] = obs.get("expiry_date") or date
            expired.append(obs)
            state["observations"].pop(code, None)
            _update_diag(diag, obs, "expired")
            continue
        inv = rules.check_invalidation(s, obs, date, st_codes)
        obs["last_checked"] = date
        obs["checks_done"] = offset + 1
        obs["remaining_days"] = max(0, C.OBSERVE_DAYS - offset)
        if inv["invalid"]:
            obs["status"] = "invalid"
            obs["invalidation_date"] = date
            obs["invalidation_reason"] = inv["reason"]
            obs["last_check"] = inv.get("metrics") or {}
            invalid.append(obs)
            state["observations"].pop(code, None)
            _update_diag(diag, obs, "invalid")
            continue
        rq = rules.check_rq(s, date)
        obs["last_check"] = rq.get("metrics") or {}
        if rq["ok"]:
            dec = _group_for_date(ctx, state, date)
            obs["judgment_date"] = date
            obs["rq"] = {**(rq.get("metrics") or {}),
                         "price_ok": rq["price_ok"], "vol_ok": rq["vol_ok"]}
            if dec.get("ok"):
                obs["group"] = dec["group"]
                obs["status"] = "first_rq"
                obs["group_pending"] = False
                obs["rq"].update({k: dec.get(k) for k in
                                  ("density", "new_warning_count_5d", "denominator",
                                   "threshold_count", "group", "window")})
                (first_main if dec["group"] == "main" else first_control).append(obs)
                state["observations"].pop(code, None)
                _update_diag(diag, obs, "first_rq_" + dec["group"])
            else:
                obs["status"] = "first_rq_pending"
                obs["group_pending"] = True
                obs["pending_noted_date"] = date
                obs["rq"].update({"reason": dec.get("reason")})
                pending_group.append(obs)
                _update_diag(diag, obs, "first_rq_pending")
        else:
            if offset >= C.OBSERVE_DAYS:
                obs["status"] = "expired"
                obs["expiry_date"] = date
                expired.append(obs)
                state["observations"].pop(code, None)
                _update_diag(diag, obs, "expired")
            else:
                obs["status"] = "observing"
                _update_diag(diag, obs, "observing")

    # 当日结束仍在观察中的（含新预警）
    observing = [o for o in state["observations"].values()
                 if o.get("status") == "observing"]

    density = R.density_window(ctx.cal_dates, date, state["daily_warning_counts"],
                               universe_count)
    return {
        "date": date, "universe_count": universe_count,
        "new_warnings": new_warnings, "filtered": filtered,
        "first_rq_main": first_main, "first_rq_control": first_control,
        "pending_group": pending_group, "observing": observing,
        "invalid": invalid, "expired": expired,
        "density": density, "diag": diag,
    }


# ---------------------------------------------------------------- 编排

def _version_info() -> dict:
    return {
        "indicator_id": C.INDICATOR_ID,
        "indicator_name": C.INDICATOR_NAME,
        "rules_version": C.RULES_VERSION,
        "rules_doc": "底部红柱双回踩策略与执行方案 2026-12-23 试行版",
        "scope": "沪深北全部在市 A 股；首版截止 B 预警/观察/首次 RQ/分组/日报/飞书提醒",
        "price_basis": "展示为前复权价（后复权内部价 ÷ 报告日复权因子）；跨日判定用原因子后复权价",
        "volume_basis": "原始手数",
    }


def run(asof: str | None = None, replay_from: str | None = None,
        rebuild: bool = False, push: bool = False,
        collect_diagnosis_days: int | None = None) -> dict:
    """运行日终引擎。返回摘要 dict（含 report_json / counts / status）。"""
    C.ensure_dirs()
    started = time.time()
    con = S.connect(True)
    try:
        latest = S.latest_trade_date(con)
        asof = asof or latest
        if not asof:
            return {"ok": False, "status": "no_data", "error": "数据底座为空"}
        if asof > latest:
            return {"ok": False, "status": "incomplete", "asof_date": asof,
                    "error": f"最新行情只到 {latest}，判定日 {asof} 尚无数据"}
        cal_dates = S.calendar_dates(con, asof)
        if asof not in cal_dates:
            return {"ok": False, "status": "incomplete", "asof_date": asof,
                    "error": f"{asof} 不是交易日历中的交易日"}
        state = load_state()
        last_state = state.get("last_processed_date") or ""
        do_rebuild = bool(rebuild or replay_from)
        # 确定要处理的交易日序列
        if last_state and asof <= last_state and not do_rebuild:
            # 已处理过该日：幂等返回已有报告（必须核验修订/指标/日期/状态，旧版不可复用）
            rp = C.report_path(asof)
            if rp.is_file():
                try:
                    rep = json.loads(rp.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    return {"ok": False, "status": "invalid_report", "asof_date": asof,
                            "report_json": str(rp), "counts": {"new_warnings_today": 0},
                            "density": {},
                            "error": (f"已有报告 {rp.name} 无法解析（{type(exc).__name__}）；"
                                      "已保留原件，请用 --rebuild 重新生成")}
                if (not isinstance(rep, dict)
                        or rep.get("report_revision") != C.REPORT_REVISION
                        or rep.get("indicator_id") != C.INDICATOR_ID
                        or rep.get("asof_date") != asof
                        or rep.get("status") != "ok"):
                    return {"ok": False, "status": "invalid_report", "asof_date": asof,
                            "report_json": str(rp), "counts": {"new_warnings_today": 0},
                            "density": {},
                            "error": (f"已有报告 {rp.name} 修订/指标/日期/状态不合格"
                                      f"（revision={rep.get('report_revision') if isinstance(rep, dict) else None}, "
                                      f"asof={rep.get('asof_date') if isinstance(rep, dict) else None}, "
                                      f"status={rep.get('status') if isinstance(rep, dict) else None}）；"
                                      "旧版不可复用，已保留原件，请用 --rebuild 重新生成")}
                return {"ok": True, "status": "skipped", "asof_date": asof,
                        "report_json": str(rp), "report_md": str(C.markdown_path(asof)),
                        "built_at": asof, "counts": rep.get("counts") or {},
                        "density": rep.get("density") or {}}
            # 状态已推进到更晚交易日但该日报告缺失：绝不倒序处理覆盖状态，明确要求重建
            return {"ok": False, "status": "incomplete", "asof_date": asof,
                    "error": f"状态已推进到 {last_state}，缺少 {asof} 报告；请用 --rebuild 回放补齐"}
        last = "" if do_rebuild else last_state
        if last and last not in cal_dates:
            return {"ok": False, "status": "incomplete", "asof_date": asof,
                    "error": f"状态日 {last} 不在交易日历中（疑似交易日历缺失）；已暂停且未推进状态"}
        if not last:
            if replay_from:
                if replay_from not in cal_dates:
                    return {"ok": False, "status": "incomplete", "asof_date": asof,
                            "error": f"回放起始日 {replay_from} 不在交易日历中（疑似交易日历缺失）"}
                start = replay_from
            else:
                idx = cal_dates.index(asof)
                start = cal_dates[max(0, idx - C.DEFAULT_REPLAY_TRADING_DAYS)]
        else:
            nxt = [d for d in cal_dates if d > last]
            start = nxt[0] if nxt else asof
        publish_start = start
        publish_start_idx = cal_dates.index(publish_start)
        asof_idx = cal_dates.index(asof)
        # 首次回放/重建时向前多处理足够交易日作为预热：19 日去重窗口 + 5 日观察期 +
        # 5 日密度窗口都从预热状态起算（仅 4 日会让首日去重/观察缺前置状态）。
        # 预热日**不发布日报/诊断**（不是正式历史产物）。
        warmup_days = C.WARMUP_TRADING_DAYS if not last else 0
        start_idx = max(0, publish_start_idx - warmup_days)
        if start_idx > asof_idx:
            start_idx = asof_idx
        # 日历完整性预检：覆盖本次增量/回放区间（含预热与状态日）以及历史依赖窗口
        # （最近 60 日连续报价 / 19 日去重 / MACD 预热等）。有行情但无日历记录的日期
        # 必须报明并暂停，且绝不能在跳过该日后推进状态。
        gap_idx = max(0, start_idx - 120)
        gap_start = (cal_dates[gap_idx] if gap_idx < len(cal_dates) else start)
        if last and last < gap_start:
            gap_start = last
        gap_missing = S.calendar_gap_dates(con, gap_start, asof)
        if gap_missing:
            return {"ok": False, "status": "incomplete", "asof_date": asof,
                    "error": ("交易日历缺口：有行情但缺少交易日记录 "
                              + ",".join(gap_missing[:12])
                              + "；已暂停且未推进状态"),
                    "calendar_missing_dates": gap_missing}
        health = S.data_health(con, asof)
        if not health["ok"]:
            S.write_json(C.health_path(), health)
            return {"ok": False, "status": "incomplete", "asof_date": asof,
                    "error": "; ".join(health["problems"]), "health": health}
        if do_rebuild:
            state = default_state()
        health_cache: dict = {}

        def _healthy(d: str) -> bool:
            if d not in health_cache:
                health_cache[d] = S.data_health(con, d)
            return bool(health_cache[d].get("ok"))

        # 遇到首个不完整交易日即停（不跳过缺口继续推进状态，避免五日密度缺计数）
        dates = []
        skipped_gap = []
        gap_started = False
        for d in cal_dates[start_idx:asof_idx + 1]:
            if not gap_started and _healthy(d):
                dates.append(d)
            else:
                gap_started = True
                skipped_gap.append(d)
        if not dates:
            return {"ok": False, "status": "incomplete", "asof_date": asof,
                    "error": "回放区间无数据完整交易日"}
        if skipped_gap and asof in skipped_gap:
            return {"ok": False, "status": "incomplete", "asof_date": asof,
                    "error": f"交易日数据不完整，已暂停到 {dates[-1]}："
                             + "; ".join(str(x) for x in (health_cache.get(skipped_gap[0]) or {}).get("problems", [])),
                    "health": health_cache.get(skipped_gap[0]) or {}}
        ctx = MarketContext(con, asof, dates[0])
        processed = []
        warmup_processed = []
        summaries = []
        warmup_cleaned = False
        for k, date in enumerate(dates):
            is_warmup = date < publish_start
            if not is_warmup and not warmup_cleaned:
                # 预热日不发布：仅清掉预热期产生且窗口落在预热起点之前的未决分组
                # （它们缺前置五日计数、永远无法补齐，留着会阻塞后续合法预警）；
                # 正式交易日的待分组（>= publish_start）一律保留、缺数据恢复后补齐。
                if warmup_days > 0:
                    for c in list(state["observations"].keys()):
                        o = state["observations"].get(c) or {}
                        if (o.get("status") == "first_rq_pending"
                                and str(o.get("judgment_date") or "") < publish_start):
                            state["observations"].pop(c, None)
                warmup_cleaned = True
            if is_warmup:
                collect_diag = False
            elif collect_diagnosis_days is None:
                collect_diag = True
            else:
                pub_dates = [d for d in dates if d >= publish_start]
                idx_in_pub = pub_dates.index(date) if date in pub_dates else len(pub_dates) - 1
                collect_diag = ((idx_in_pub >= len(pub_dates) - max(1, collect_diagnosis_days))
                                or (date == asof))
            try:
                day = _process_day(ctx, state, date, collect_diagnosis=collect_diag)
            except EnginePaused as exc:
                save_state(state)
                return {"ok": False, "status": "incomplete", "asof_date": asof,
                        "error": str(exc), "processed": processed}
            state["last_processed_date"] = date
            _prune_state(state, date, cal_dates[:cal_dates.index(date) + 1])
            if is_warmup:
                warmup_processed.append(date)
                save_state(state)
                continue
            # 展示用前复权锚点按「报告日当天」取，历史报告不随后续除权/重放终点漂移
            anchors = {code: s.anchor_at(date) for code, s in ctx.series.items()}
            rep = R.build_report(
                date=date, universe_count=day["universe_count"],
                health=health_cache.get(date) or S.data_health(con, date),
                new_warnings=day["new_warnings"], filtered=day["filtered"],
                first_rq_main=day["first_rq_main"], first_rq_control=day["first_rq_control"],
                observing=day["observing"], invalid=day["invalid"], expired=day["expired"],
                density=day["density"], version_info=_version_info(),
                pending_group=day["pending_group"], status="ok",
                anchors=anchors)
            diag = None
            if collect_diag:
                diag = R.build_diagnosis(date=date, universe_count=day["universe_count"],
                                         records=day["diag"] or {}, anchors=anchors)
            R.write_report(date, rep, diag)
            processed.append(date)
            summaries.append({"date": date,
                              "new": len(day["new_warnings"]),
                              "first_rq": len(day["first_rq_main"]) + len(day["first_rq_control"]),
                              "observing": len(day["observing"])})
            save_state(state)
            R.refresh_latest(date)
        R.refresh_latest(asof)
        R.write_version_info({"last_processed_date": state.get("last_processed_date")})
        S.write_json(C.health_path(), health)
        # 只输出 asof 的摘要给调用方（调度/飞书）
        asof_report = json.loads(C.report_path(asof).read_text(encoding="utf-8"))
        return {
            "ok": True, "status": "ok", "asof_date": asof,
            "report_json": str(C.report_path(asof)),
            "report_md": str(C.markdown_path(asof)),
            "diagnosis_json": str(C.diagnosis_path(asof)) if C.diagnosis_path(asof).is_file() else "",
            "built_at": asof,
            "counts": asof_report.get("counts") or {},
            "density": asof_report.get("density") or {},
            "processed": processed,
            "warmup_processed": warmup_processed,
            "skipped_gap": skipped_gap,
            "seconds": round(time.time() - started, 1),
        }
    finally:
        con.close()


def diagnose_stock(code: str, date: str | None = None) -> dict:
    """单只股票即时诊断（读已落盘诊断文件；不存在则按最新数据实时重算）。"""
    C.ensure_dirs()
    if not date:
        lj = C.latest_json_path()
        if lj.is_file():
            try:
                date = json.loads(lj.read_text(encoding="utf-8")).get("asof_date")
            except (OSError, ValueError):
                date = None
    if not date:
        return {"ok": False, "error": "没有可用日期"}
    dp = C.diagnosis_path(date)
    if dp.is_file():
        try:
            diag = json.loads(dp.read_text(encoding="utf-8"))
            rec = (diag.get("stocks") or {}).get(code)
            if rec:
                return {"ok": True, "date": date, "code": code, **rec}
        except (OSError, ValueError):
            pass
    # 现场重算该股
    con = S.connect(True)
    try:
        cal_dates = S.calendar_dates(con, date)
        if date not in cal_dates:
            return {"ok": False, "error": "日期不是交易日"}
        ci = cal_dates.index(date)
        cal_index = {d: i for i, d in enumerate(cal_dates)}
        rows = con.execute("""
            SELECT date, "open", "high", "low", "close", volume, adj_factor
            FROM (
                SELECT date, "open", "high", "low", "close", volume, adj_factor,
                       row_number() OVER (PARTITION BY code ORDER BY date DESC) AS rn
                FROM bars WHERE code = ? AND date <= ?
            ) WHERE rn <= 360 ORDER BY date
        """, [code, date]).df()
        if rows.empty:
            return {"ok": False, "code": code, "date": date, "error": "无该股行情"}
        try:
            s = rules.build_series(code, rows.to_dict("records"), cal_index)
        except ValueError as exc:
            return {"ok": False, "code": code, "date": date, "error": str(exc)}
        st_codes = set((S.load_st_map(con, date, date).get(date) or {}).keys())
        res = rules.evaluate_b(s, date, st_codes, cal_index)
        sm = R.scale_metrics(res["metrics"], s.anchor)
        return {"ok": True, "date": date, "code": code,
                "name": "", "stage": _stage_of(res["failed"]) if not res["passed"] else "passed",
                "failed": res["failed"], "metrics": sm,
                "basis": R.basis_text({"metrics": sm})}
    finally:
        con.close()
