"""双回踩引擎状态机单测（合成股票序列，不读 DuckDB）。

覆盖：19 日去重、前高剔除、第 5 日首次 RQ、失效、过期、1% 分组边界、
待分组、跨年去重。
"""
from __future__ import annotations

import sys
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

import numpy as np

D = Path(__file__).resolve().parent.parent / "app"
if str(D) not in sys.path:
    sys.path.insert(0, str(D))

from double_pullback import engine as E  # noqa: E402
from double_pullback import rules as R  # noqa: E402


def _weekdays(n: int, start: date = date(2025, 12, 1)) -> list[str]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _flat_series(code: str, dates: list[str], cal_index: dict, base: float = 10.0):
    n = len(dates)
    arr = np.full(n, base)
    return R.StockSeries(
        code=code, dates=list(dates), open=arr.copy(), high=arr.copy(),
        low=arr.copy(), close=arr.copy(), volume=arr.copy() * 100,
        adj_factor=np.ones(n), dif=np.zeros(n), dea=np.zeros(n),
        hist=np.ones(n), cal_pos=np.array([cal_index[d] for d in dates]),
        cont60=np.ones(n, dtype=bool),
        date_to_idx={d: i for i, d in enumerate(dates)})


class FakeCtx:
    def __init__(self, dates: list[str], series: dict, universe_count: int = 5000):
        self.cal_dates = list(dates)
        self.cal_index = {d: i for i, d in enumerate(dates)}
        self.series = series
        self.st_map = {}
        self.universe_count = universe_count
        self._listed = set(series.keys())

    def universe(self, _date):
        return self._listed, self.universe_count

    def name_of(self, code, _date):
        return "测试" + code


def _b_res(code: str, date: str, prior_break: bool = False):
    return {"code": code, "date": date, "passed": True, "failed": [],
            "prior_high_break": prior_break,
            "metrics": {"l0": 9.0, "l2": 10.0, "close": 10.2, "low": 10.0,
                        "h1": 10.5, "l1": 9.5, "h2": 10.8}}


class TestDedupeAndFilter(unittest.TestCase):
    def setUp(self):
        self.dates = _weekdays(60)
        self.cal_index = {d: i for i, d in enumerate(self.dates)}
        self.series = {"000001.SZ": _flat_series("000001.SZ", self.dates, self.cal_index)}
        self.ctx = FakeCtx(self.dates, self.series)

    def test_dedupe_skips_19_days_then_allows_day20(self):
        state = E.default_state()
        warnings = []
        # 每天都满足全部 B 条件；观察统一判失效，避免首次 RQ 干扰
        def fake_eval(s, date, st_codes=None, cal_index=None):
            return _b_res(s.code, date)
        fake_inv = {"invalid": True, "reason": "missing_quote", "metrics": {}}
        with mock.patch.object(R, "evaluate_b", side_effect=fake_eval), \
             mock.patch.object(R, "check_invalidation", return_value=fake_inv), \
             mock.patch.object(R, "check_rq", return_value={"ok": False, "price_ok": False,
                                                            "vol_ok": False, "metrics": {}}):
            for idx, d in enumerate(self.dates[:30]):
                day = E._process_day(self.ctx, state, d, collect_diagnosis=False)
                if day["new_warnings"]:
                    warnings.append((idx, d, day["new_warnings"][0]["code"]))
        # 第 0 天预警；此后 19 个交易日跳过；第 20 天再次预警（索引 20）
        self.assertEqual([w[0] for w in warnings], [0, 20], warnings)


    def test_dedupe_with_each_day_calendar_truncated(self):
        """复现 P0 反例：每日只加载截至当天的日历，连续 21 天满足条件也只能第 0/20 天触发。"""
        dates = _weekdays(45)
        full_ci = {d: i for i, d in enumerate(dates)}
        series = {"000001.SZ": _flat_series("000001.SZ", dates, full_ci)}
        state = E.default_state()
        got = []
        with mock.patch.object(R, "evaluate_b",
                               side_effect=lambda s, d, st_codes=None, cal_index=None: _b_res(s.code, d)), \
             mock.patch.object(R, "check_invalidation", return_value={"invalid": True,
                                                                    "reason": "missing_quote",
                                                                    "metrics": {}}), \
             mock.patch.object(R, "check_rq", return_value={"ok": False, "price_ok": False,
                                                            "vol_ok": False, "metrics": {}}):
            for idx, d in enumerate(dates[:42]):
                # 每天重建一个日历只到当天的上下文（旧实现会因此把去重截止日退化为当天）
                ctx_day = FakeCtx(dates[:idx + 1], series)
                day = E._process_day(ctx_day, state, d, collect_diagnosis=False)
                if day["new_warnings"]:
                    got.append((idx, d))
        self.assertEqual([g[0] for g in got], [0, 20, 40], got)

    def test_dedupe_skip_does_not_overwrite_active_observation(self):
        dates = self.dates[:12]
        ci = {d: i for i, d in enumerate(dates)}
        series = {"000001.SZ": _flat_series("000001.SZ", dates, ci)}
        ctx = FakeCtx(dates, series)
        state = E.default_state()
        with mock.patch.object(R, "evaluate_b",
                               side_effect=lambda s, d, st_codes=None, cal_index=None: _b_res(s.code, d)), \
             mock.patch.object(R, "check_invalidation", return_value={"invalid": False,
                                                                    "reason": "", "metrics": {}}), \
             mock.patch.object(R, "check_rq", return_value={"ok": False, "price_ok": False,
                                                            "vol_ok": False, "metrics": {}}):
            E._process_day(ctx, state, dates[0], collect_diagnosis=False)
            obs0 = dict(state["observations"]["000001.SZ"])
            self.assertEqual(obs0["warning_date"], dates[0])
            # 后续 5 天即使 evaluate_b 仍返回通过，也必须去重跳过且不改写观察记录
            for d in dates[1:5]:
                day = E._process_day(ctx, state, d, collect_diagnosis=False)
                self.assertEqual(day["new_warnings"], [])
                obs = state["observations"]["000001.SZ"]
                self.assertEqual(obs["warning_date"], dates[0])
                self.assertEqual(obs["metrics"]["l2"], obs0["metrics"]["l2"])
                self.assertEqual(obs["checks_done"], obs0["checks_done"] + dates.index(d))

    def test_prior_high_filter_excluded_but_uses_dedupe(self):
        state = E.default_state()
        seen = []
        def fake_eval(s, date, st_codes=None, cal_index=None):
            return _b_res(s.code, date, prior_break=True)
        with mock.patch.object(R, "evaluate_b", side_effect=fake_eval), \
             mock.patch.object(R, "check_invalidation", return_value={"invalid": True,
                                                                    "reason": "missing_quote",
                                                                    "metrics": {}}):
            for idx, d in enumerate(self.dates[:22]):
                day = E._process_day(self.ctx, state, d, collect_diagnosis=False)
                if day["filtered"]:
                    seen.append((idx, "filtered"))
                if day["new_warnings"]:
                    seen.append((idx, "warning"))
        # 只在第 0 天出现（前高剔除），第 20 天再次被剔除；第 1..19 天被 19 日去重吞掉
        self.assertEqual(seen, [(0, "filtered"), (20, "filtered")], seen)
        self.assertEqual(state["daily_warning_counts"].get(self.dates[0]), 0)

    def test_cross_year_dedupe(self):
        # 日历跨年：12/30 预警，19 个交易日后（跨元旦）才允许再次预警
        dates = _weekdays(75, start=date(2025, 11, 20))
        ci = {d: i for i, d in enumerate(dates)}
        series = {"000001.SZ": _flat_series("000001.SZ", dates, ci)}
        ctx = FakeCtx(dates, series)
        state = E.default_state()
        got = []
        with mock.patch.object(R, "evaluate_b",
                               side_effect=lambda s, d, st_codes=None, cal_index=None: _b_res(s.code, d)), \
             mock.patch.object(R, "check_invalidation", return_value={"invalid": True,
                                                                    "reason": "missing_quote",
                                                                    "metrics": {}}):
            for idx, d in enumerate(dates[:70]):
                day = E._process_day(ctx, state, d, collect_diagnosis=False)
                if day["new_warnings"]:
                    got.append((idx, d))
        self.assertEqual([g[0] for g in got[:3]], [0, 20, 40], got)
        self.assertTrue(got[0][1] < "2026-01-01" and got[2][1] > "2026-01-01", got)


class TestObservationTransitions(unittest.TestCase):
    def setUp(self):
        self.dates = _weekdays(40)
        self.cal_index = {d: i for i, d in enumerate(self.dates)}
        self.series = {"000001.SZ": _flat_series("000001.SZ", self.dates, self.cal_index)}
        self.ctx = FakeCtx(self.dates, self.series, universe_count=5583)

    def _obs(self, d_idx=0, l2=10.0):
        return {"code": "000001.SZ", "name": "测试", "warning_date": self.dates[d_idx],
                "status": "observing", "group": None, "judgment_date": "",
                "last_checked": self.dates[d_idx], "checks_done": 1, "remaining_days": 5,
                "group_pending": False, "invalidation_reason": "", "invalidation_date": "",
                "expiry_date": "", "metrics": {"l2": l2, "close": 10.2},
                "rq": {}, "last_check": {}}

    def test_day5_trigger_and_grouping(self):
        state = E.default_state()
        state["observations"]["000001.SZ"] = self._obs()
        # 判定日（dates[5]）及前四日新增合计 56 只 / 5583 = 1.003% -> 主组
        for k in range(1, 6):
            state["daily_warning_counts"][self.dates[k]] = 12 if k == 5 else 11  # 56 total
        with mock.patch.object(R, "evaluate_b", return_value={
                "code": "000001.SZ", "date": self.dates[5], "passed": False,
                "failed": ["no_quote"], "metrics": {}}), \
             mock.patch.object(R, "check_invalidation", return_value={"invalid": False,
                                                                    "reason": "", "metrics": {}}), \
             mock.patch.object(R, "check_rq", return_value={
                 "ok": False, "price_ok": False, "vol_ok": False, "metrics": {}}):
            # d+1..d+4 未触发
            for day_i in range(1, 5):
                day = E._process_day(self.ctx, state, self.dates[day_i], collect_diagnosis=False)
                self.assertEqual(day["first_rq_main"] + day["first_rq_control"], [])
                self.assertIn("000001.SZ", state["observations"])
            # d+5 触发
            with mock.patch.object(R, "check_rq", return_value={
                    "ok": True, "price_ok": True, "vol_ok": True,
                    "metrics": {"close": 10.2, "ma5": 10.3, "ma20": 10.0,
                                "ma20_floor": 10.2, "vol3": 100, "vol10": 120}}):
                day5 = E._process_day(self.ctx, state, self.dates[5], collect_diagnosis=False)
        self.assertEqual(len(day5["first_rq_main"]), 1)
        obs = day5["first_rq_main"][0]
        self.assertEqual(obs["judgment_date"], self.dates[5])
        self.assertEqual(obs["group"], "main")
        self.assertNotIn("000001.SZ", state["observations"])
        self.assertAlmostEqual(obs["rq"]["density"], 56 / 5583, places=6)

    def test_control_group_boundary_55_of_5575(self):
        dates = self.dates
        ctx = FakeCtx(dates, self.series, universe_count=5575)
        state = E.default_state()
        state["observations"]["000001.SZ"] = self._obs()
        for k, d in enumerate(dates[:5]):
            state["daily_warning_counts"][d] = 11 if k < 4 else 11  # 55 total
        with mock.patch.object(R, "evaluate_b", return_value={
                "code": "000001.SZ", "date": dates[4], "passed": False,
                "failed": ["no_quote"], "metrics": {}}), \
             mock.patch.object(R, "check_invalidation", return_value={"invalid": False,
                                                                    "reason": "", "metrics": {}}), \
             mock.patch.object(R, "check_rq", return_value={
                 "ok": True, "price_ok": True, "vol_ok": True, "metrics": {}}):
            day = E._process_day(ctx, state, dates[4], collect_diagnosis=False)
        self.assertEqual(len(day["first_rq_control"]), 1)
        self.assertEqual(day["first_rq_main"], [])
        self.assertEqual(day["first_rq_control"][0]["group"], "control")

    def test_missing_counts_pauses_grouping_pending(self):
        state = E.default_state()
        state["observations"]["000001.SZ"] = self._obs()
        # 缺 5 日窗口计数（只有当天计数）
        with mock.patch.object(R, "evaluate_b", return_value={
                "code": "000001.SZ", "date": self.dates[0], "passed": False,
                "failed": ["no_quote"], "metrics": {}}), \
             mock.patch.object(R, "check_invalidation", return_value={"invalid": False,
                                                                    "reason": "", "metrics": {}}), \
             mock.patch.object(R, "check_rq", return_value={
                 "ok": True, "price_ok": True, "vol_ok": True, "metrics": {}}):
            day = E._process_day(self.ctx, state, self.dates[0], collect_diagnosis=False)
        self.assertEqual(len(day["pending_group"]), 1)
        self.assertEqual(day["first_rq_main"] + day["first_rq_control"], [])
        self.assertEqual(state["observations"]["000001.SZ"]["status"], "first_rq_pending")

    def test_pending_group_retained_and_backfilled_when_counts_recover(self):
        state = E.default_state()
        obs = self._obs(d_idx=5)
        state["observations"]["000001.SZ"] = obs
        # 判定日 d=dates[5]，窗口 dates[1..5] 中 dates[1] 缺计数 → 暂停分组
        for k in range(2, 6):
            state["daily_warning_counts"][self.dates[k]] = 11
        with mock.patch.object(R, "evaluate_b", return_value={
                "code": "000001.SZ", "date": self.dates[5], "passed": False,
                "failed": ["no_quote"], "metrics": {}}), \
             mock.patch.object(R, "check_invalidation", return_value={"invalid": False,
                                                                    "reason": "", "metrics": {}}), \
             mock.patch.object(R, "check_rq", return_value={
                 "ok": True, "price_ok": True, "vol_ok": True, "metrics": {}}):
            day = E._process_day(self.ctx, state, self.dates[5], collect_diagnosis=False)
        self.assertEqual(len(day["pending_group"]), 1)
        self.assertEqual(state["observations"]["000001.SZ"]["status"], "first_rq_pending")
        self.assertEqual(state["observations"]["000001.SZ"]["pending_noted_date"], self.dates[5])
        # 下一交易日补齐缺失计数（保留原判定日），应在原判定窗口上补齐分组
        state["daily_warning_counts"][self.dates[1]] = 12  # 合计 56 / 5583 -> 主组
        with mock.patch.object(R, "evaluate_b", return_value={
                "code": "000001.SZ", "date": self.dates[6], "passed": False,
                "failed": ["no_quote"], "metrics": {}}), \
             mock.patch.object(R, "check_invalidation", return_value={"invalid": False,
                                                                    "reason": "", "metrics": {}}):
            day2 = E._process_day(self.ctx, state, self.dates[6], collect_diagnosis=False)
        self.assertEqual(len(day2["first_rq_main"]), 1)
        self.assertEqual(day2["first_rq_main"][0]["judgment_date"], self.dates[5])
        self.assertEqual(day2["first_rq_main"][0]["group"], "main")
        self.assertNotIn("000001.SZ", state["observations"])

    def test_engine_paused_when_calendar_history_missing(self):
        state = E.default_state()
        state["dedupe_last"]["000001.SZ"] = "2020-01-02"
        with mock.patch.object(R, "evaluate_b",
                               side_effect=lambda s, d, st_codes=None, cal_index=None: _b_res(s.code, d)):
            with self.assertRaises(E.EnginePaused):
                E._process_day(self.ctx, state, self.dates[0], collect_diagnosis=False)
        self.assertEqual(state["observations"], {})
        # 观察期需要历史日历：预警日不在当前日历也暂停
        state2 = E.default_state()
        obs = self._obs()
        obs["warning_date"] = "2020-01-02"
        state2["observations"]["000001.SZ"] = obs
        with mock.patch.object(R, "evaluate_b", return_value={
                "code": "000001.SZ", "date": self.dates[0], "passed": False,
                "failed": ["no_quote"], "metrics": {}}):
            with self.assertRaises(E.EnginePaused):
                E._process_day(self.ctx, state2, self.dates[0], collect_diagnosis=False)

    def test_invalidation_suspension_and_day5_expiry(self):
        state = E.default_state()
        state["observations"]["000001.SZ"] = self._obs()
        # 缺报价 -> 失效，记录原因并移除
        with mock.patch.object(R, "evaluate_b", return_value={
                "code": "000001.SZ", "date": self.dates[1], "passed": False,
                "failed": ["no_quote"], "metrics": {}}), \
             mock.patch.object(R, "check_invalidation", return_value={
                 "invalid": True, "reason": "missing_quote", "metrics": {}}):
            day = E._process_day(self.ctx, state, self.dates[1], collect_diagnosis=False)
        self.assertEqual(len(day["invalid"]), 1)
        self.assertEqual(day["invalid"][0]["invalidation_reason"], "missing_quote")
        self.assertNotIn("000001.SZ", state["observations"])

        # 到 d+5 仍未触发 -> 过期
        state2 = E.default_state()
        state2["observations"]["000001.SZ"] = self._obs()
        with mock.patch.object(R, "evaluate_b", return_value={
                "code": "000001.SZ", "date": self.dates[5], "passed": False,
                "failed": ["no_quote"], "metrics": {}}), \
             mock.patch.object(R, "check_invalidation", return_value={"invalid": False,
                                                                    "reason": "", "metrics": {}}), \
             mock.patch.object(R, "check_rq", return_value={
                 "ok": False, "price_ok": True, "vol_ok": False, "metrics": {}}):
            day5 = E._process_day(self.ctx, state2, self.dates[5], collect_diagnosis=False)
        self.assertEqual(len(day5["expired"]), 1)
        self.assertEqual(day5["expired"][0]["status"], "expired")
        self.assertNotIn("000001.SZ", state2["observations"])


if __name__ == "__main__":
    unittest.main()
