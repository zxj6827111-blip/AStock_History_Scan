#!/usr/bin/env python3
"""底部红柱双回踩：真实数据验收（独立预期 + 反例回归 + 逐日增量一致性）。

用法（tengod 仓库根，含 duckdb/pandas 的解释器）：
  python tools/verify_double_pullback.py --date 2026-12-22
  BAZI_DP_INDICATOR_DIR=/tmp/xxx python tools/verify_double_pullback.py --date 2026-12-22 --skip-consistency

检查项：
 1. 数据健康（逐日在市/行情/停牌/ST/复权因子/成交量/日历）；
 2. 交易日绑定的就绪记录逐只对账（行情行数 − 空心股 = 就绪记录）；
 3. 独立预期逐日对照（tests/fixtures/dp_expected_daily_2026-12.csv）：
    在市股数、新增 B、观察中、首次 RQ 主/对照、失效、过期、五日新增、密度；
 4. 375 条去重反例全部消失、41 条首次 RQ 差异全部按对照修正；
 5. 连续逐日增量 vs 全量回放逐日一致（末 N 个交易日）；
 6. 产物存在性（日报 JSON/MD、latest、versions、诊断）。
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
APP = REPO / "app"
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

from double_pullback import config as C  # noqa: E402
from double_pullback import store as S  # noqa: E402

FIXTURES = REPO / "tests" / "fixtures"
EXPECTED_DAILY = FIXTURES / "dp_expected_daily_2026-12.csv"
DEDUPE_CASES = FIXTURES / "dp_dedupe_counterexamples.csv"
RQ_DIFF_CASES = FIXTURES / "dp_first_rq_diff.csv"


def _run(script: Path, args: list[str], env_extra: dict | None = None,
         timeout: int = 900) -> tuple[int, str]:
    import os
    env = os.environ.copy()
    env.update(env_extra or {})
    r = subprocess.run([sys.executable, str(script), *args],
                       cwd=str(REPO), env=env, capture_output=True, text=True,
                       timeout=timeout)
    return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()


def _report_core(path: Path) -> dict:
    rep = json.loads(path.read_text(encoding="utf-8"))
    return {k: rep.get(k) for k in ("asof_date", "status", "universe_count",
                                    "counts", "density", "groups", "rows")}


def _csv_rows(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def _pct4(s: str) -> float:
    return round(float(str(s).replace("%", "").strip()), 4)


def _load_report(date: str):
    p = C.report_path(date)
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def check_readiness(date: str, health: dict, con=None) -> dict:
    snap = S.load_readiness(date)
    if not snap:
        return {"ok": False, "reason": f"缺少 {date} 的冻结就绪快照"}
    daily = snap.get("daily") or {}
    if str(daily.get("latest_trade_date") or "") != date:
        return {"ok": False,
                "reason": f"就绪快照日期不匹配：{daily.get('latest_trade_date')} != {date}"}
    expected = daily.get("symbols_on_target_date")
    hollow = list(((snap.get("index") or {}).get("hollow_symbols") or []))
    bars_n = health.get("bars_count")
    hollow_in_bars = None
    if con is not None and hollow:
        marks = ",".join("?" for _ in hollow)
        hollow_in_bars = int(con.execute(
            f"SELECT count(DISTINCT substr(code,1,6)) FROM bars WHERE date = ? "
            f"AND substr(code,1,6) IN ({marks})", [date, *hollow]).fetchone()[0])
    ok = (expected is not None and bars_n is not None
          and int(bars_n) - len(hollow) == int(expected)
          and (hollow_in_bars is None or hollow_in_bars == len(hollow)))
    return {
        "ok": bool(ok),
        "readiness_expected_symbols": expected,
        "bars_on_date": bars_n,
        "hollow_symbols_count": len(hollow),
        "hollow_symbols_in_bars": hollow_in_bars,
        "bars_minus_hollow_equals_readiness": bool(
            expected is not None and bars_n is not None
            and int(bars_n) - len(hollow) == int(expected)),
        "created_at": snap.get("created_at"),
        "frozen_from": snap.get("frozen_from") or "nightly_data_ready.json",
    }


def check_expected_daily(fixture: Path = EXPECTED_DAILY) -> dict:
    rows = _csv_rows(fixture)
    if not rows:
        return {"ok": True, "skipped": True, "reason": "无预期对照夹具"}
    mismatches = []
    checked = 0
    for row in rows:
        d = row.get("交易日", "")
        rep = _load_report(d)
        if rep is None:
            mismatches.append({"date": d, "field": "report",
                               "expected": "存在", "actual": "缺失"})
            continue
        checked += 1
        c = rep.get("counts") or {}
        dens = rep.get("density") or {}
        checks = [
            ("在市股数", row.get("在市股数"), rep.get("universe_count")),
            ("新增B", row.get("新增B·去重对照"), c.get("new_warnings_today")),
            ("观察中", row.get("观察中·去重对照"), c.get("observing")),
            ("首次RQ主组", row.get("首次RQ主组·去重对照"), c.get("first_rq_main")),
            ("首次RQ对照组", row.get("首次RQ对照组·去重对照"), c.get("first_rq_control")),
            ("失效", row.get("失效·去重对照"), c.get("invalid_today")),
            ("过期", row.get("过期·去重对照"), c.get("expired_today")),
            ("五日新增", row.get("五日新增·去重对照"), dens.get("new_warnings_5d")),
        ]
        for name, exp, act in checks:
            try:
                if int(str(exp).strip()) != int(act if act is not None else -1):
                    mismatches.append({"date": d, "field": name,
                                       "expected": exp, "actual": act})
            except (TypeError, ValueError):
                mismatches.append({"date": d, "field": name,
                                   "expected": exp, "actual": act})
        if dens.get("ok"):
            exp_d = _pct4(row.get("五日密度·去重对照", "0%"))
            act_d = round(float(dens.get("density") or 0) * 100, 4)
            if abs(exp_d - act_d) > 1e-4:
                mismatches.append({"date": d, "field": "五日密度%",
                                   "expected": exp_d, "actual": act_d})
        else:
            mismatches.append({"date": d, "field": "五日密度",
                               "expected": "ok", "actual": dens.get("reason")})
    return {"ok": not mismatches, "checked_days": checked,
            "mismatch_count": len(mismatches), "mismatches": mismatches[:20]}


def check_dedupe_cases(fixture: Path = DEDUPE_CASES) -> dict:
    rows = _csv_rows(fixture)
    if not rows:
        return {"ok": True, "skipped": True, "cases": 0}
    violations = []
    checked = 0
    cache: dict[str, dict] = {}
    for row in rows:
        d = row.get("发生日期", "")
        code = row.get("证券代码", "")
        ev = row.get("原报事件", "")
        if d not in cache:
            cache[d] = _load_report(d) or {}
        rep = cache[d]
        checked += 1
        groups = rep.get("groups") or {}
        present = None
        if ev == "新增B":
            if any(r.get("code") == code for r in (groups.get("new_warnings") or [])):
                present = "new_warnings"
        elif ev == "前高剔除":
            if any(r.get("code") == code for r in (groups.get("filtered_today") or [])):
                present = "filtered_today"
        else:
            if any(r.get("code") == code for r in (groups.get("new_warnings") or [])):
                present = "new_warnings"
        if present:
            violations.append({"date": d, "code": code, "event": ev,
                               "found_in": present})
    return {"ok": not violations, "checked_cases": checked,
            "violation_count": len(violations), "violations": violations[:20]}


def check_first_rq_cases(fixture: Path = RQ_DIFF_CASES) -> dict:
    rows = _csv_rows(fixture)
    if not rows:
        return {"ok": True, "skipped": True, "cases": 0}
    mismatches = []
    cache: dict[str, dict] = {}

    def _r2g(s: str):
        s = (s or "").strip()
        return {"主组": "main", "对照组": "control"}.get(s, "" if s in ("", "无") else s)

    for row in rows:
        d = row.get("判定日", "")
        code = row.get("证券代码", "")
        exp_warn = (row.get("对照预警日") or "").strip()
        exp_group = _r2g(row.get("对照组别") or "")
        if d not in cache:
            cache[d] = _load_report(d) or {}
        rep = cache[d]
        groups = rep.get("groups") or {}
        found = None
        for cat in ("first_rq_main", "first_rq_control"):
            for r in groups.get(cat) or []:
                if r.get("code") == code:
                    found = r
                    break
            if found:
                break
        if not exp_warn:
            if found is not None:
                mismatches.append({"date": d, "code": code, "expected": "不出现",
                                   "actual": {"warning_date": found.get("warning_date"),
                                              "group": found.get("group")}})
        else:
            if found is None:
                mismatches.append({"date": d, "code": code, "expected": {
                    "warning_date": exp_warn, "group": exp_group}, "actual": "缺失"})
            elif (found.get("warning_date") != exp_warn
                  or found.get("group") != exp_group):
                mismatches.append({"date": d, "code": code, "expected": {
                    "warning_date": exp_warn, "group": exp_group},
                    "actual": {"warning_date": found.get("warning_date"),
                               "group": found.get("group")}})
    return {"ok": not mismatches, "checked_cases": len(rows),
            "mismatch_count": len(mismatches), "mismatches": mismatches[:20]}


def check_review_counterexamples() -> dict:
    """复核报告点名的具体反例（12-14 分组、12-22 多报、000630/000626）。"""
    problems = []
    r14 = _load_report("2026-12-14") or {}
    r22 = _load_report("2026-12-22") or {}
    c14 = r14.get("counts") or {}
    d14 = r14.get("density") or {}
    g14 = r14.get("groups") or {}
    c22 = r22.get("counts") or {}
    d22 = r22.get("density") or {}
    g22 = r22.get("groups") or {}

    def _eq(name, act, exp):
        if act != exp:
            problems.append({"check": name, "actual": act, "expected": exp})

    _eq("12-14 universe", r14.get("universe_count"), 5582)
    _eq("12-14 first_rq_main", c14.get("first_rq_main"), 0)
    _eq("12-14 first_rq_control", c14.get("first_rq_control"), 2)
    _eq("12-14 control codes",
        sorted(r.get("code") for r in (g14.get("first_rq_control") or [])),
        ["300785.SZ", "301119.SZ"])
    _eq("12-14 density new_warnings_5d", d14.get("new_warnings_5d"), 51)
    _eq("12-14 density denominator", d14.get("denominator"), 5582)
    _eq("12-14 threshold_count", d14.get("threshold_count"), 56)
    _eq("12-14 density", round(float(d14.get("density") or 0) * 100, 4), 0.9137)

    _eq("12-22 universe", r22.get("universe_count"), 5583)
    _eq("12-22 new warnings", c22.get("new_warnings_today"), 11)
    _eq("12-22 observing", c22.get("observing"), 102)
    _eq("12-22 first_rq_main", c22.get("first_rq_main"), 4)
    _eq("12-22 invalid", c22.get("invalid_today"), 16)
    _eq("12-22 expired", c22.get("expired_today"), 6)
    _eq("12-22 density new_warnings_5d", d22.get("new_warnings_5d"), 186)
    _eq("12-22 density denominator", d22.get("denominator"), 5583)
    _eq("12-22 threshold_count", d22.get("threshold_count"), 56)
    _eq("12-22 density", round(float(d22.get("density") or 0) * 100, 4), 3.3315)
    rq22 = {r.get("code") for r in ((g22.get("first_rq_main") or []) +
                                    (g22.get("first_rq_control") or []))}
    for bad_code in ("300723.SZ", "301329.SZ", "301399.SZ", "688681.SH"):
        if bad_code in rq22:
            problems.append({"check": "12-22 overreported RQ", "code": bad_code})
    # 000630.SZ：12-15 至 12-22 只允许出现一次新增预警（12-15）
    d630 = []
    for d in ("2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18",
              "2026-12-21", "2026-12-22"):
        rep = _load_report(d) or {}
        if any(r.get("code") == "000630.SZ"
               for r in ((rep.get("groups") or {}).get("new_warnings") or [])):
            d630.append(d)
    _eq("000630.SZ warning days", d630, ["2026-12-15"])
    # 000626.SZ：12-21 前高剔除，12-22 不得再入选新增或剔除
    g21 = ((_load_report("2026-12-21") or {}).get("groups") or {})
    if not any(r.get("code") == "000626.SZ"
               for r in (g21.get("filtered_today") or [])):
        problems.append({"check": "000626.SZ 12-21 filtered", "actual": "缺失"})
    if any(r.get("code") == "000626.SZ"
           for r in ((g22.get("new_warnings") or []) + (g22.get("filtered_today") or []))):
        problems.append({"check": "000626.SZ 12-22 re-emitted", "actual": "出现"})
    return {"ok": not problems, "problems": problems}


_VERIFY_LISTED_CACHE: dict = {}


def _listed_codes_for_verify(date: str) -> set[str]:
    """一次读取证券名单并在内存计算指定日在市代码（供逐日归档核对复用）。"""
    if "rows" not in _VERIFY_LISTED_CACHE:
        con = S.connect(True)
        try:
            rows = con.execute("""
                SELECT code, list_date, delist_date FROM securities
                WHERE regexp_matches(code, '^[0-9]{6}\\.(SH|SZ|BJ)$')
                  AND list_date IS NOT NULL
            """).fetchall()
        finally:
            con.close()
        _VERIFY_LISTED_CACHE["rows"] = [
            (str(c), str(ld), str(dd or "")) for c, ld, dd in rows]
    return {c for c, ld, dd in _VERIFY_LISTED_CACHE["rows"]
            if ld and ld <= date and (not dd or dd > date)}


def check_archive_integrity(date: str) -> dict:
    """核对实际待验归档（不是临时回放副本）：日期/计数/密度/诊断/latest 指针。"""
    problems: list = []
    rp = C.report_path(date)
    if not rp.is_file():
        return {"ok": False, "problems": [f"目标日报不存在：{rp.name}"]}
    try:
        rep = json.loads(rp.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"ok": False, "problems": [f"目标日报无法解析：{exc}"]}
    if rep.get("asof_date") != date:
        problems.append(f"报告 asof_date={rep.get('asof_date')} != 目标日 {date}")
    if rep.get("status") != "ok":
        problems.append(f"报告 status={rep.get('status')} 非 ok")
    if rep.get("report_revision") != C.REPORT_REVISION:
        problems.append(
            f"报告 report_revision={rep.get('report_revision')} != {C.REPORT_REVISION}")
    uc_rep = rep.get("universe_count")
    if isinstance(uc_rep, bool) or not isinstance(uc_rep, int) or uc_rep <= 0:
        problems.append(f"报告 universe_count 非法或缺失：{uc_rep!r}")
    counts = rep.get("counts") or {}
    groups = rep.get("groups") or {}
    group_map = (
        ("new_warnings_today", "new_warnings"),
        ("observing", "observing"),
        ("first_rq_main", "first_rq_main"),
        ("first_rq_control", "first_rq_control"),
        ("first_rq_pending", "first_rq_pending"),
        ("invalid_today", "invalid_today"),
        ("expired_today", "expired_today"),
        ("filtered_prior_high_today", "filtered_today"),
    )
    for ck, gk in group_map:
        rows = groups.get(gk) or []
        if counts.get(ck) != len(rows):
            problems.append(
                f"counts.{ck}={counts.get(ck)} 与 groups.{gk} 明细 {len(rows)} 不一致")
    den = rep.get("density") or {}
    if not den.get("ok"):
        problems.append(f"五日密度不可用：{den.get('reason')}")
    else:
        total = int(den.get("new_warnings_5d") or 0)
        daily = den.get("daily_counts") or []
        if sum(int(x or 0) for x in daily) != total:
            problems.append(
                f"density.daily_counts 合计 {sum(daily)} != new_warnings_5d {total}")
        denom = int(den.get("denominator") or 0)
        if denom != int(rep.get("universe_count") or 0):
            problems.append(
                f"density.denominator={denom} != universe_count={rep.get('universe_count')}")
        if denom > 0:
            if abs(float(den.get("density") or 0) - total / float(denom)) > 1e-12:
                problems.append("density 比例与 五日新增/分母 不一致")
            thr = int(math.ceil(0.01 * denom - 1e-12))
            if den.get("threshold_count") is not None and int(den["threshold_count"]) != thr:
                problems.append(
                    f"threshold_count={den.get('threshold_count')} != {thr}")
        for d, cnt in zip(den.get("window") or [], daily):
            p2 = C.report_path(d)
            if p2.is_file():
                try:
                    r2 = json.loads(p2.read_text(encoding="utf-8"))
                    actual = len(((r2.get("groups") or {}).get("new_warnings") or []))
                    if actual != int(cnt or 0):
                        problems.append(
                            f"窗口 {d} 日报新增明细 {actual} != 当日密度计数 {cnt}")
                except (OSError, ValueError):
                    problems.append(f"窗口日报 {d} 无法解析")
    # 报告内终态记录不得残留正数剩余观察日（同日新增并首次 RQ 等）
    terminal_stages = {"first_rq", "first_rq_main", "first_rq_control",
                       "first_rq_pending", "invalid", "expired",
                       "prior_high_filtered", "filtered"}
    terminal_cats = {"first_rq_main", "first_rq_control", "first_rq_pending",
                     "first_rq", "invalid", "expired", "filtered_prior_high"}
    for gk, grows in groups.items():
        for row in grows or []:
            code = row.get("code") or "?"
            cat = str(row.get("category") or gk)
            st = str(row.get("status") or "")
            if (cat in terminal_cats or st in terminal_stages
                    or row.get("invalidation_reason") or row.get("expiry_date")):
                if row.get("remaining_days") is not None:
                    problems.append(
                        f"{date} 报告终态行 {code} 仍显示 remaining_days="
                        f"{row.get('remaining_days')}（category={cat}, status={st}）")
    dp = C.diagnosis_path(date)
    diag = None
    if not dp.is_file():
        problems.append(f"诊断文件不存在：{dp.name}")
    else:
        try:
            diag = json.loads(dp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            problems.append(f"诊断文件无法解析：{dp.name}")
    if diag is not None:
        if diag.get("report_revision") != C.REPORT_REVISION:
            problems.append(
                f"{date} 诊断 report_revision={diag.get('report_revision')} != {C.REPORT_REVISION}")
        if diag.get("asof_date") != date:
            problems.append(f"诊断 asof_date={diag.get('asof_date')} != {date}")
        if "count" not in diag or "universe_count" not in diag:
            problems.append(f"{date} 诊断缺少必填 count/universe_count 字段")
        stocks = diag.get("stocks")
        if not isinstance(stocks, dict):
            problems.append(f"{date} 诊断 stocks 不是对象")
            stocks = {}
        declared = diag.get("count")
        actual = len(stocks)
        universe = int(rep.get("universe_count") or 0)
        try:
            declared_i = int(declared) if declared is not None else -1
        except (TypeError, ValueError):
            declared_i = -1
        if declared_i != actual:
            problems.append(
                f"{date} 诊断明细数量不一致：声明 count={declared}，实际 stocks={actual}")
        if actual != universe:
            problems.append(
                f"{date} 诊断实际明细数 {actual} != 在市名单 {universe}")
        try:
            if int(diag.get("universe_count")) != universe:
                problems.append(
                    f"{date} 诊断 universe_count={diag.get('universe_count')} != 在市名单 {universe}")
        except (TypeError, ValueError):
            problems.append(f"{date} 诊断 universe_count 非法：{diag.get('universe_count')!r}")
        try:
            listed = _listed_codes_for_verify(date)
            stock_codes = set(stocks.keys())
            missing_codes = sorted(listed - stock_codes)
            extra_codes = sorted(stock_codes - listed)
            if missing_codes:
                problems.append(
                    f"{date} 诊断缺少在市代码 {len(missing_codes)} 只："
                    + ",".join(missing_codes[:12]))
            if extra_codes:
                problems.append(
                    f"{date} 诊断含非在市/错误代码 {len(extra_codes)} 只："
                    + ",".join(extra_codes[:12]))
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{date} 无法核对在市集合：{type(exc).__name__}: {exc}")
        # 报告名单/状态与诊断逐只交叉核对
        expected_stage = {}
        expected_meta = {}
        for gk, grows in groups.items():
            for row in grows or []:
                code = row.get("code")
                if not code:
                    continue
                cat = str(row.get("category") or gk)
                st = str(row.get("status") or "")
                if cat == "first_rq_main":
                    stage = "first_rq_main"
                elif cat == "first_rq_control":
                    stage = "first_rq_control"
                elif cat == "first_rq_pending":
                    stage = "first_rq_pending"
                elif cat in ("invalid",):
                    stage = "invalid"
                elif cat in ("expired",):
                    stage = "expired"
                elif cat in ("filtered_prior_high",):
                    stage = "prior_high_filtered"
                elif st == "first_rq":
                    grp = row.get("group")
                    stage = ("first_rq_main" if grp == "main"
                             else "first_rq_control" if grp == "control"
                             else "first_rq_pending")
                elif st in ("observing", "invalid", "expired"):
                    stage = st
                else:
                    # observing 分组中的行 status 通常为 observing
                    stage = st or "observing"
                expected_stage[code] = stage
                expected_meta[code] = row
        for code, stage in sorted(expected_stage.items()):
            rec = stocks.get(code)
            if not isinstance(rec, dict):
                problems.append(f"{date} 报告名单 {code} 在诊断中缺失")
                continue
            actual_stage = str(rec.get("stage") or "")
            if actual_stage != stage:
                problems.append(
                    f"{date} 诊断状态错配 {code}：诊断 stage={actual_stage or '—'}，"
                    f"报告应为 {stage}")
            row = expected_meta.get(code) or {}
            if stage == "invalid" and row.get("invalidation_reason"):
                if str(rec.get("invalidation_reason") or "") != str(row.get("invalidation_reason")):
                    problems.append(
                        f"{date} 诊断失效依据错配 {code}："
                        f"{rec.get('invalidation_reason') or '—'} != {row.get('invalidation_reason')}")
            if stage == "expired" and "not_triggered_by_d5" not in (rec.get("failed") or []):
                problems.append(f"{date} 诊断过期依据缺失 {code}：failed 未含 not_triggered_by_d5")
            if stage.startswith("first_rq"):
                if str(rec.get("group") or "") != str(row.get("group") or ""):
                    problems.append(
                        f"{date} 诊断分组错配 {code}：{rec.get('group')} != {row.get('group')}")
                jd = row.get("judgment_date") or row.get("warning_date")
                if jd and str(rec.get("judgment_date") or "") != str(jd):
                    problems.append(
                        f"{date} 诊断首次 RQ 日期错配 {code}："
                        f"{rec.get('judgment_date') or '—'} != {jd}")
        for code, rec in stocks.items():
            if not isinstance(rec, dict):
                continue
            st = str(rec.get("stage") or "")
            if st in terminal_stages and rec.get("remaining_days") is not None:
                problems.append(
                    f"{date} 诊断终态 {code} 仍显示 remaining_days="
                    f"{rec.get('remaining_days')}（stage={st}）")
    # 实际最新日与 latest 指针（历史日也按实际最新日核验指针）
    report_files = sorted(C.REPORTS_DIR.glob("double_pullback_????-??-??.json"))
    actual_latest = (report_files[-1].stem.replace("double_pullback_", "")
                     if report_files else "")
    lj = C.latest_json_path()
    lm = C.latest_md_path()
    if not actual_latest:
        problems.append("归档目录没有日报")
    else:
        if not lj.is_file():
            problems.append("latest.json 缺失")
        else:
            try:
                latest = json.loads(lj.read_text(encoding="utf-8"))
                if latest.get("asof_date") != actual_latest:
                    problems.append(
                        f"latest.json 指向 {latest.get('asof_date')} != 实际最新日 {actual_latest}")
                actual_json = C.report_path(actual_latest)
                if actual_json.is_file() and lj.read_bytes() != actual_json.read_bytes():
                    problems.append(f"latest.json 与实际最新日报 {actual_latest} 字节不一致")
            except (OSError, ValueError):
                problems.append("latest.json 无法解析")
        if not lm.is_file():
            problems.append("latest.md 缺失")
        else:
            actual_md = C.markdown_path(actual_latest)
            if actual_md.is_file() and lm.read_bytes() != actual_md.read_bytes():
                problems.append(f"latest.md 与实际最新日报 {actual_latest} 字节不一致")
    return {"ok": not problems, "target_date": date,
            "actual_latest": actual_latest, "problems": problems}


def check_consistency(date: str, days: int = 5) -> dict:
    """连续逐日增量 vs 全量回放：取末 days 个交易日，逐日比较完整报告核心字段。"""
    con = S.connect(True)
    try:
        cal = S.calendar_dates(con, date)
    finally:
        con.close()
    if date not in cal:
        return {"ok": False, "error": "日期不在交易日历"}
    idx = cal.index(date)
    days = max(1, min(days, idx + 1))
    window = cal[idx - days + 1: idx + 1]
    script = REPO / "tools" / "run_double_pullback.py"
    tmp = Path(tempfile.mkdtemp(prefix="dp_verify_"))
    try:
        d_full, d_inc = tmp / "replay", tmp / "incremental"
        env_full = {"BAZI_DP_INDICATOR_DIR": str(d_full)}
        env_inc = {"BAZI_DP_INDICATOR_DIR": str(d_inc)}
        rc_full, out_full = _run(script, ["--asof", date, "--rebuild",
                                          "--replay-from", window[0]], env_full)
        if rc_full != 0:
            return {"ok": False, "error": "全量回放失败", "rc": rc_full,
                    "tail": out_full[-400:], "window": window}
        rc0, out0 = _run(script, ["--asof", window[0], "--rebuild",
                                  "--replay-from", window[0]], env_inc)
        if rc0 != 0:
            return {"ok": False, "error": "增量基线失败", "rc": rc0,
                    "tail": out0[-400:], "window": window}
        diffs = []
        per_day = []
        archive_diffs = []
        archive_diag_diffs = []
        archive_days = 0
        archive_diag_days = 0
        for i, d in enumerate(window):
            if i > 0:
                rc_i, out_i = _run(script, ["--asof", d], env_inc)
                if rc_i != 0:
                    diffs.append({"date": d, "error": "增量失败", "rc": rc_i,
                                  "tail": out_i[-300:]})
                    continue
            p_full = d_full / "reports" / f"double_pullback_{d}.json"
            p_inc = d_inc / "reports" / f"double_pullback_{d}.json"
            if not (p_full.is_file() and p_inc.is_file()):
                diffs.append({"date": d, "error": "报告缺失"})
                continue
            r_full = _report_core(p_full)
            r_inc = _report_core(p_inc)
            same = (r_full == r_inc)
            per_day.append({"date": d, "identical": same})
            if not same:
                diffs.append({"date": d, "diff_keys": [k for k in r_full
                                                       if r_full[k] != r_inc.get(k)]})
            # 实际待验归档也必须与新回放一致（逐日必须有归档日报，缺日不得跳过）
            ap = C.report_path(d)
            archive_days += 1
            if not ap.is_file():
                archive_diffs.append(
                    {"date": d, "error": f"归档日报文件缺失：{ap.name}"})
            else:
                try:
                    r_arch = _report_core(ap)
                except Exception as exc:  # noqa: BLE001
                    archive_diffs.append({"date": d, "error": f"归档读取失败：{exc}"})
                else:
                    if r_full != r_arch:
                        archive_diffs.append({
                            "date": d,
                            "diff_keys": [k for k in r_full if r_full[k] != r_arch.get(k)],
                        })
            # 实际归档诊断也必须与回放一致（逐只状态/字段，防止缺行/换码/状态错配）
            df_full = d_full / "reports" / f"diagnosis_{d}.json"
            df_arch = C.diagnosis_path(d)
            archive_diag_days += 1
            if not df_full.is_file():
                archive_diag_diffs.append(
                    {"date": d, "error": "回放诊断缺失（内部错误）"})
                continue
            if not df_arch.is_file():
                archive_diag_diffs.append(
                    {"date": d, "error": f"归档诊断文件缺失：{df_arch.name}"})
                continue
            if True:
                try:
                    g_full = json.loads(df_full.read_text(encoding="utf-8"))
                    g_arch = json.loads(df_arch.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    archive_diag_diffs.append(
                        {"date": d, "error": f"诊断读取失败：{type(exc).__name__}: {exc}"})
                    continue
                top_keys = ("asof_date", "report_revision", "universe_count", "count")
                top_diff = [k for k in top_keys if g_full.get(k) != g_arch.get(k)]
                if top_diff:
                    archive_diag_diffs.append({"date": d, "diff_keys": top_diff})
                s_full = g_full.get("stocks") if isinstance(g_full.get("stocks"), dict) else {}
                s_arch = g_arch.get("stocks") if isinstance(g_arch.get("stocks"), dict) else {}
                missing = sorted(set(s_full) - set(s_arch))
                extra = sorted(set(s_arch) - set(s_full))
                if missing or extra:
                    archive_diag_diffs.append({
                        "date": d, "missing_codes": missing[:12],
                        "extra_codes": extra[:12],
                    })
                field_diffs = []
                for code in sorted(set(s_full) & set(s_arch)):
                    if s_full[code] != s_arch[code]:
                        rec_f = s_full[code] if isinstance(s_full[code], dict) else {}
                        rec_a = s_arch[code] if isinstance(s_arch[code], dict) else {}
                        keys = sorted(k for k in set(rec_f) | set(rec_a)
                                      if rec_f.get(k) != rec_a.get(k))
                        field_diffs.append({"code": code, "keys": keys[:8]})
                        if len(field_diffs) >= 12:
                            break
                if field_diffs:
                    archive_diag_diffs.append({"date": d, "stocks": field_diffs})
        archive_res = {"ok": not archive_diffs,
                       "checked_days": archive_days,
                       "mismatches": archive_diffs[:10]}
        archive_diag_res = {"ok": not archive_diag_diffs,
                            "checked_days": archive_diag_days,
                            "mismatches": archive_diag_diffs[:10]}
        return {"ok": (not diffs and not archive_diffs and not archive_diag_diffs),
                "identical_days": sum(1 for x in per_day if x["identical"]),
                "days": len(window), "window": window, "per_day": per_day,
                "diffs": diffs[:10], "archive_matches_replay": archive_res,
                "archive_diagnosis_matches_replay": archive_diag_res}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="latest")
    ap.add_argument("--skip-consistency", action="store_true")
    ap.add_argument("--consistency-days", type=int, default=5)
    ap.add_argument("--expected-daily", default=str(EXPECTED_DAILY))
    ap.add_argument("--dedupe-cases", default=str(DEDUPE_CASES))
    ap.add_argument("--rq-cases", default=str(RQ_DIFF_CASES))
    a = ap.parse_args(argv)
    checks: dict = {}
    ok_all = True

    con = S.connect(True)
    try:
        date = a.date
        if date == "latest":
            date = S.latest_trade_date(con)
        health = S.data_health(con, date)
        checks["symbol_reconciliation"] = check_readiness(date, health, con)
    finally:
        con.close()
    checks["data_health"] = health
    if not health.get("ok"):
        ok_all = False
    if not checks["symbol_reconciliation"].get("ok"):
        ok_all = False

    checks["expected_daily"] = check_expected_daily(Path(a.expected_daily))
    checks["dedupe_counterexamples"] = check_dedupe_cases(Path(a.dedupe_cases))
    checks["first_rq_cases"] = check_first_rq_cases(Path(a.rq_cases))
    checks["review_counterexamples"] = check_review_counterexamples()
    checks["archive_integrity"] = check_archive_integrity(date)
    for k in ("expected_daily", "dedupe_counterexamples", "first_rq_cases",
              "review_counterexamples", "archive_integrity"):
        if not checks[k].get("ok", True):
            ok_all = False

    if not a.skip_consistency:
        try:
            checks["sequential_incremental_consistency"] = check_consistency(
                date, a.consistency_days)
            if not checks["sequential_incremental_consistency"].get("ok"):
                ok_all = False
        except Exception as exc:  # noqa: BLE001
            checks["sequential_incremental_consistency"] = {
                "ok": False, "error": f"{type(exc).__name__}: {exc}"}
            ok_all = False

    rp = C.report_path(date)
    checks["artifacts"] = {
        "report_json": rp.is_file(),
        "report_md": C.markdown_path(date).is_file(),
        "latest_json": C.latest_json_path().is_file(),
        "latest_md": C.latest_md_path().is_file(),
        "versions": C.versions_path().is_file(),
        "diagnosis": C.diagnosis_path(date).is_file(),
    }
    if not all(checks["artifacts"].values()):
        ok_all = False

    print(json.dumps({"ok": ok_all, "date": date, "checks": checks},
                     ensure_ascii=False, indent=2))
    return 0 if ok_all else 2


if __name__ == "__main__":
    raise SystemExit(main())
