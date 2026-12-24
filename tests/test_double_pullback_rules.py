"""底部红柱双回踩规则单测（纯规则，不读盘）。

跑法（需 numpy）：
  PYTHONPATH=<quality-py311 site-packages> <py311> -m unittest -v tests.test_double_pullback_rules
"""
from __future__ import annotations

import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

import numpy as np

D = Path(__file__).resolve().parent.parent / "app"
if str(D) not in sys.path:
    sys.path.insert(0, str(D))

from double_pullback import rules as R  # noqa: E402


def _weekdays(n: int, start: date = date(2025, 1, 2)) -> list[str]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


class Fixture:
    """构造一条能通过全部 B 条件的 130 根日线（d=129，L0=113）。"""

    N = 130
    D = N - 1
    L0 = 113
    P1, P2 = 118, 124
    L1, L2 = 121, 126

    def __init__(self):
        self.dates = _weekdays(self.N)
        self.cal_index = {d: i for i, d in enumerate(self.dates)}
        n = self.N
        self.high = np.full(n, 10.2)
        self.low = np.full(n, 9.9)
        self.close = np.full(n, 10.0)
        self.open = np.full(n, 10.0)
        # 见底前高点与底部
        for i in range(70, 113):
            self.high[i] = 20.0 if i == 90 else 18.0 - (i - 70) * 0.15
            self.low[i] = self.high[i] - 0.3
            self.close[i] = self.high[i] - 0.1
            self.open[i] = self.close[i] - 0.05
        self.low[self.L0] = 10.0
        self.high[self.L0] = 10.05
        self.close[self.L0] = 10.03
        self.open[self.L0] = 10.04
        # 见底后到 d 的路径
        path = {
            114: (10.10, 10.20, 10.15),
            115: (10.15, 10.25, 10.22),
            116: (10.22, 10.30, 10.28),
            117: (10.28, 10.40, 10.38),
            118: (10.40, 10.60, 10.55),   # 峰 1 H1=10.60
            119: (10.28, 10.50, 10.30),
            120: (10.18, 10.28, 10.20),
            121: (10.10, 10.18, 10.15),   # 谷 1 L1=10.10
            122: (10.15, 10.42, 10.40),
            123: (10.40, 10.50, 10.48),
            124: (10.50, 10.80, 10.75),   # 峰 2 H2=10.80
            125: (10.50, 10.70, 10.55),
            126: (10.35, 10.50, 10.38),   # 谷 2 L2=10.35
            127: (10.36, 10.45, 10.42),
            128: (10.42, 10.55, 10.50),
            129: (10.40, 10.62, 10.60),   # 预警日 d
        }
        for i, (lo, hi, cl) in path.items():
            self.low[i] = lo
            self.high[i] = hi
            self.close[i] = cl
            self.open[i] = min(max((lo + hi) / 2, lo), hi)
        # 成交量：上攻 1000，回踩 800（恰好 80%）
        self.volume = np.full(n, 1000.0)
        for i in list(range(119, 122)) + list(range(125, 127)):
            self.volume[i] = 800.0
        # MACD 手填：t0=115，hist 全正 15 根；两段回踩谷底 0.04 → 0.05
        self.dif = np.full(n, -0.5)
        self.dea = np.full(n, -0.6)
        self.hist = np.full(n, -0.05)
        for i in range(115, n):
            self.dif[i] = -0.5 + 0.03 * (i - 115)
            self.dea[i] = -0.6 + 0.04 * (i - 115)
            self.hist[i] = 0.08
        # 第一段回踩 119..121 最小 0.04；第二段回踩 125..126 最小 0.05
        self.hist[119], self.hist[120], self.hist[121] = 0.10, 0.04, 0.06
        self.hist[125], self.hist[126] = 0.09, 0.05
        self.adj = np.ones(n)

    def series(self, code="000001.SZ") -> R.StockSeries:
        n = self.N
        s = R.StockSeries(
            code=code, dates=list(self.dates),
            open=self.open.copy(), high=self.high.copy(),
            low=self.low.copy(), close=self.close.copy(),
            volume=self.volume.copy(), adj_factor=self.adj.copy(),
            dif=self.dif.copy(), dea=self.dea.copy(), hist=self.hist.copy(),
            cal_pos=np.arange(n, dtype=np.int64),
            cont60=np.ones(n, dtype=bool),
            date_to_idx={d: i for i, d in enumerate(self.dates)},
        )
        return s

    @property
    def date(self):
        return self.dates[self.D]

    @property
    def l0_date(self):
        return self.dates[self.L0]


class TestEvaluateB(unittest.TestCase):
    def test_valid_setup_passes_all(self):
        f = Fixture()
        res = R.evaluate_b(f.series(), f.date)
        self.assertTrue(res["passed"], res["failed"])
        self.assertEqual(res["failed"], [])
        m = res["metrics"]
        self.assertEqual(m["l0_date"], f.l0_date)
        self.assertEqual(m["l0_offset"], f.D - f.L0)
        self.assertAlmostEqual(m["l1"], 10.10, places=4)
        self.assertAlmostEqual(m["l2"], 10.35, places=4)
        self.assertAlmostEqual(m["h1"], 10.60, places=4)
        self.assertAlmostEqual(m["h2"], 10.80, places=4)
        self.assertAlmostEqual(m["vol_ratio1"], 0.80, places=4)
        self.assertAlmostEqual(m["vol_ratio2"], 0.80, places=4)
        self.assertAlmostEqual(m["hist_min1"], 0.04, places=6)
        self.assertAlmostEqual(m["hist_min2"], 0.05, places=6)
        self.assertFalse(res["prior_high_break"])

    def _vol(self, f, idxs, value):
        for i in idxs:
            f.volume[i] = value

    def test_volume_ratio_80_passes_81_fails(self):
        f = Fixture()
        # 第一轮回踩 81% → 失败
        self._vol(f, range(119, 122), 810.0)
        res = R.evaluate_b(f.series(), f.date)
        self.assertFalse(res["passed"])
        self.assertIn("vol_shrink_1_fail", res["failed"])
        # 第二轮 81% → 失败
        f2 = Fixture()
        self._vol(f2, range(125, 127), 810.0)
        res2 = R.evaluate_b(f2.series(), f2.date)
        self.assertFalse(res2["passed"])
        self.assertIn("vol_shrink_2_fail", res2["failed"])
        # 恰好 80% 通过
        f3 = Fixture()
        self.assertTrue(R.evaluate_b(f3.series(), f3.date)["passed"])

    def test_equal_retracement_fails(self):
        f = Fixture()
        # 令 L2/H2 == L1/H1（两次回撤完全相等）
        l2 = 10.80 * (10.10 / 10.60)
        f.low[f.L2] = l2
        f.close[f.L2] = l2 + 0.02
        f.low[f.D] = max(f.low[f.D], l2)
        f.close[f.D] = max(f.close[f.D], l2 * 1.01)
        res = R.evaluate_b(f.series(), f.date)
        self.assertFalse(res["passed"])
        self.assertIn("retrace_not_shallower", res["failed"])

    def test_equal_hist_min_fails_and_strictly_higher_passes(self):
        f = Fixture()
        f.hist[125] = 0.04  # 第二段谷底与第一段相等
        res = R.evaluate_b(f.series(), f.date)
        self.assertFalse(res["passed"])
        self.assertIn("hist_min_not_higher", res["failed"])
        f2 = Fixture()
        f2.hist[125] = 0.041
        f2.hist[126] = 0.05
        self.assertTrue(R.evaluate_b(f2.series(), f2.date)["passed"])

    def test_low_must_rise_strictly(self):
        f = Fixture()
        f.low[f.L2] = 10.10  # L2 == L1
        f.close[f.D] = 10.60
        res = R.evaluate_b(f.series(), f.date)
        self.assertFalse(res["passed"])
        self.assertIn("low_not_rising", res["failed"])

    def test_warning_day_close_and_low_limits(self):
        f = Fixture()
        f.low[f.D] = 10.34  # < L2
        res = R.evaluate_b(f.series(), f.date)
        self.assertIn("warning_low_below_l2", res["failed"])
        f2 = Fixture()
        f2.close[f.D] = 10.35 * 1.0099  # < 1.01 * L2
        f2.high[f.D] = max(f2.high[f.D], f2.close[f.D])
        res2 = R.evaluate_b(f2.series(), f2.date)
        self.assertIn("warning_close_below_1.01_l2", res2["failed"])
        # 恰好 1.01 倍通过
        f3 = Fixture()
        f3.close[f.D] = 10.35 * 1.01
        f3.high[f.D] = max(f3.high[f.D], f3.close[f.D])
        self.assertTrue(R.evaluate_b(f3.series(), f3.date)["passed"])

    def test_l0_tie_takes_latest(self):
        f = Fixture()
        # 在更近的 d-10 处放一个同价 10.0 → 最近一次是 offset=10，应失败
        idx = f.D - 10
        f.low[idx] = 10.0
        f.close[idx] = 10.2
        f.high[idx] = 10.3
        res = R.evaluate_b(f.series(), f.date)
        self.assertFalse(res["passed"])
        self.assertIn("l0_offset", res["failed"])
        self.assertEqual(res["metrics"]["l0_date"], f.dates[idx])

    def test_bottom_drop_less_than_15pct_fails(self):
        f = Fixture()
        # 把见底前 60 日窗口内最高价压到 11.5，则 10.0 相对 11.5 仅跌 13%
        for i in range(f.D - 59, f.L0 + 1):
            f.high[i] = min(f.high[i], 11.5)
            f.low[i] = min(f.low[i], 11.4)
        f.low[f.L0] = 10.0
        res = R.evaluate_b(f.series(), f.date)
        self.assertIn("bottom_drop_lt_15pct", res["failed"])

    def test_macd_streak_range_and_underwater(self):
        f = Fixture()
        # 连续 9 根正柱（t0=121）→ 不足 10
        for i in range(f.L0, f.N):
            f.hist[i] = -0.01
        for i in range(121, f.N):
            f.hist[i] = 0.05
        res = R.evaluate_b(f.series(), f.date)
        self.assertFalse(res["passed"])
        self.assertIn("red_bars_out_of_range", res["failed"])
        self.assertEqual(res["metrics"]["red_streak"], 9)
        # 转红当天 DIF 或 DEA 不为负 → 失败
        f2 = Fixture()
        f2.dif[115] = 0.01
        res2 = R.evaluate_b(f2.series(), f2.date)
        self.assertIn("turn_not_underwater", res2["failed"])
        # DEA 不高于 10 日前
        f3 = Fixture()
        for i in range(115, f3.N):
            f3.dea[i] = -0.6 if i <= 119 else -0.7 + 0.001 * (i - 120)
            f3.hist[i] = max(0.01, 2 * (f3.dif[i] - f3.dea[i]))
        res3 = R.evaluate_b(f3.series(), f3.date)
        self.assertIn("dea_not_higher_than_10d", res3["failed"])

    def test_prior_high_break_flag(self):
        f = Fixture()
        f.close[f.D] = 11.00  # 高于此前 15 日最高 10.80
        f.high[f.D] = 11.05
        res = R.evaluate_b(f.series(), f.date)
        self.assertTrue(res["passed"], res["failed"])
        self.assertTrue(res["prior_high_break"])

    def test_suspension_breaks_continuous_60(self):
        f = Fixture()
        s = f.series()
        s.cont60[f.D] = False
        res = R.evaluate_b(s, f.date)
        self.assertFalse(res["passed"])
        self.assertIn("not_continuous_60", res["failed"])

    def test_st_excluded_and_insufficient_quotes(self):
        f = Fixture()
        res = R.evaluate_b(f.series(), f.date, st_codes={f.series().code})
        self.assertFalse(res["passed"])
        self.assertIn("st", res["failed"])
        # 只有 119 根历史（i+1=119）→ 不足 120
        s = f.series()
        s2 = R.StockSeries(code=s.code, dates=s.dates[-119:],
                           open=s.open[-119:], high=s.high[-119:],
                           low=s.low[-119:], close=s.close[-119:],
                           volume=s.volume[-119:], adj_factor=s.adj_factor[-119:],
                           dif=s.dif[-119:], dea=s.dea[-119:], hist=s.hist[-119:],
                           cal_pos=s.cal_pos[-119:], cont60=s.cont60[-119:],
                           date_to_idx={d: i for i, d in enumerate(s.dates[-119:])})
        res2 = R.evaluate_b(s2, f.date)
        self.assertIn("valid_quotes_lt_120", res2["failed"])

    def test_latest_valid_peak_pair_locked_no_fallback(self):
        """最近一对满足 3% 波动的峰谷锁定后，即使回撤变浅失败也不回找更早组合。"""
        f = Fixture()
        # 在更早位置造一对也可能满足的峰谷（p1'=116, p2'=118? 会改变峰值）。
        # 这里改为让最近一对（118,124）的回撤变浅失败：L1 不变，L2 抬高使回撤更浅？
        # 反向：让第一次回撤很小但 >=3%，第二次回撤更大 → 失败。
        f.high[118] = 10.42  # H1; L1=10.10 → 回撤 3.07%
        f.low[121] = 10.10
        f.high[124] = 10.80
        f.low[126] = 10.35  # 回撤 4.17% > 3.07% → 第二次更深，失败
        res = R.evaluate_b(f.series(), f.date)
        self.assertFalse(res["passed"])
        self.assertIn("retrace_not_shallower", res["failed"])

    def test_no_two_pullbacks_when_swing_under_3pct(self):
        f = Fixture()
        # 第一轮回撤仅 1.94%：H1 10.30 → L1 10.10；H2=10.30 反弹 1.98% 也不足 3%
        f.high[116], f.high[117], f.high[118] = 10.20, 10.25, 10.30
        f.high[119], f.high[120], f.high[121] = 10.28, 10.25, 10.20
        res = R.evaluate_b(f.series(), f.date)
        self.assertFalse(res["passed"])
        self.assertIn("no_two_pullbacks", res["failed"])


class TestObservationRules(unittest.TestCase):
    def _obs(self, l2=10.35):
        return {"code": "000001.SZ", "warning_date": "x", "l2": l2}

    def test_invalidation_missing_st_red_bar_close(self):
        f = Fixture()
        s = f.series()
        obs = self._obs()
        # 正常日期 d 不失效
        inv = R.check_invalidation(s, obs, f.date)
        self.assertFalse(inv["invalid"], inv)
        # 缺报价
        inv = R.check_invalidation(s, obs, "2099-01-01")
        self.assertTrue(inv["invalid"])
        self.assertEqual(inv["reason"], "missing_quote")
        # 转 ST
        inv = R.check_invalidation(s, obs, f.date, st_codes={"000001.SZ"})
        self.assertTrue(inv["invalid"])
        self.assertEqual(inv["reason"], "became_st")
        # 红柱消失
        s2 = f.series()
        s2.hist[f.D] = 0.0
        inv = R.check_invalidation(s2, obs, f.date)
        self.assertEqual(inv["reason"], "red_bar_gone")
        # 收盘低于 L2
        s3 = f.series()
        s3.close[f.D] = 10.30
        inv = R.check_invalidation(s3, obs, f.date)
        self.assertEqual(inv["reason"], "close_below_l2")
        # 收盘高于此前 15 日最高价
        s4 = f.series()
        s4.close[f.D] = 11.00
        inv = R.check_invalidation(s4, obs, f.date)
        self.assertEqual(inv["reason"], "close_above_prior_high")

    def test_rq_price_and_volume_boundaries(self):
        n = 40
        dates = _weekdays(n)
        close = np.full(n, 10.0)
        volume = np.full(n, 1000.0)
        # 令最后一天收盘 10.30：MA20≈10.015*1.02≈10.215 ≤10.30，MA5 需 >=10.30
        close[-5:] = 10.30
        volume[-3:] = 1000.0
        volume[-13:-3] = 1000.0  # 3 日均量 == 10 日均量 → 通过
        s = R.StockSeries(code="X", dates=dates, open=close, high=close, low=close,
                          close=close, volume=volume, adj_factor=np.ones(n),
                          dif=np.zeros(n), dea=np.zeros(n), hist=np.ones(n),
                          cal_pos=np.arange(n), cont60=np.ones(n, bool),
                          date_to_idx={d: i for i, d in enumerate(dates)})
        rq = R.check_rq(s, dates[-1])
        self.assertTrue(rq["ok"], rq)
        # 3 日均量略高于 10 日均量 → 失败
        volume[-3:] = 1000.1
        rq = R.check_rq(s, dates[-1])
        self.assertFalse(rq["vol_ok"])
        self.assertTrue(rq["price_ok"])
        # 收盘高于 MA5 → 失败
        volume[-3:] = 1000.0
        close[-1] = 10.31
        # MA5 = (10.30*4 + 10.31)/5 = 10.302 < 10.31 → price fail
        rq = R.check_rq(s, dates[-1])
        self.assertFalse(rq["price_ok"])
        # 收盘低于 MA20*1.02 → 失败
        close[-5:] = 10.0
        rq = R.check_rq(s, dates[-1])
        self.assertFalse(rq["price_ok"])

    def test_density_boundaries(self):
        # 全市场 5575：55 只=0.9865% <1% → 对照组；56 只=1.0045% → 主组
        d55 = R.density_decision(55, 5575)
        self.assertEqual(d55["group"], "control")
        d56 = R.density_decision(56, 5575)
        self.assertEqual(d56["group"], "main")
        # 5500：55 只恰好 1% → 主组
        self.assertEqual(R.density_decision(55, 5500)["group"], "main")
        self.assertEqual(R.density_decision(54, 5500)["group"], "control")
        # 旧固定名单 3013：30 只=0.9957% 对照，31 只=1.0289% 主组
        self.assertEqual(R.density_decision(30, 3013)["group"], "control")
        self.assertEqual(R.density_decision(31, 3013)["group"], "main")
        self.assertFalse(R.density_decision(1, 0)["ok"])


class TestMacdAndSeries(unittest.TestCase):
    def test_macd_identity_and_sign(self):
        closes = np.array([10, 10.2, 9.8, 9.5, 9.3, 9.6, 10.0, 10.4, 10.8, 11.0], dtype=float)
        dif, dea, hist = R.compute_macd(closes)
        self.assertTrue(np.allclose(hist, 2 * (dif - dea)))
        self.assertEqual(len(dif), len(closes))

    def test_build_series_adjusted_price_continuous_across_ex_rights(self):
        # 原始价 10 → 5（除权），复权因子 1 → 2：后复权价连续（展示前复权则除以 anchor=2）
        dates = _weekdays(5)
        rows = []
        for i, d in enumerate(dates):
            raw = 10.0 if i < 2 else 5.0
            fac = 1.0 if i < 2 else 2.0
            rows.append({"date": d, "open": raw, "high": raw, "low": raw,
                         "close": raw, "volume": 100.0, "adj_factor": fac})
        s = R.build_series("000001.SZ", rows, {d: i for i, d in enumerate(dates)})
        self.assertTrue(np.allclose(s.close, 10.0))
        self.assertTrue(np.allclose(s.low, 10.0))
        self.assertEqual(s.anchor, 2.0)


    def test_observation_l2_stable_across_ex_rights_anchor_change(self):
        """P0 复权锚点反例：预警日后除权，L2 按原因子保存为后复权，不会误判跌破。"""
        dates = _weekdays(3)
        rows = [
            {"date": dates[0], "open": 10, "high": 10.2, "low": 9.9, "close": 10.0,
             "volume": 100, "adj_factor": 1.0},
            {"date": dates[1], "open": 4.6, "high": 4.7, "low": 4.5, "close": 4.6,
             "volume": 100, "adj_factor": 2.2},   # hfq close=10.12，未跌破 hfq L2=10
            {"date": dates[2], "open": 4.5, "high": 4.6, "low": 4.4, "close": 4.5,
             "volume": 100, "adj_factor": 2.2},
        ]
        s = R.build_series("000001.SZ", rows, {d: i for i, d in enumerate(dates)})
        self.assertAlmostEqual(s.anchor, 2.2)
        self.assertAlmostEqual(float(s.close[1]), 10.12, places=6)
        obs = {"code": "000001.SZ", "l2": 10.0, "metrics": {"l2": 10.0}}
        inv = R.check_invalidation(s, obs, dates[1])
        self.assertFalse(inv["invalid"], inv)

    def test_report_scales_hfq_metrics_to_qfq_for_display(self):
        from double_pullback import report as RP
        obs = {"code": "000001.SZ", "name": "测试", "status": "observing",
               "metrics": {"l0": 9.0, "l2": 10.0, "h1": 10.6, "l1": 9.5, "h2": 10.8,
                           "hist_min1": 0.08, "hist_min2": 0.11,
                           "close_warning": 10.2, "low_warning": 10.0},
               "rq": {"close": 10.3, "ma5": 10.4, "ma20": 10.0, "ma20_floor": 10.2,
                      "vol3": 100, "vol10": 120}}
        row = RP.row_from_obs(obs, "observing", anchor=2.0)
        self.assertAlmostEqual(row["l2"], 5.0)
        self.assertAlmostEqual(row["l0"], 4.5)
        self.assertAlmostEqual(row["hist_min1"], 0.04, places=6)
        self.assertAlmostEqual(row["rq"]["close"], 5.15)
        self.assertEqual(row["rq"]["vol3"], 100)
        # 原件不被修改（状态仍是后复权）
        self.assertEqual(obs["metrics"]["l2"], 10.0)
        md = RP.basis_text(obs)
        self.assertIn("10.00", md)  # basis_text 直接接收 metrics 时仍是输入口径

    def test_build_series_cont60_cross_year(self):
        dates = _weekdays(70, start=date(2025, 10, 1))
        # 只取后 60 天连续 + 更早 10 天稀疏
        rows = []
        for i, d in enumerate(dates):
            if i >= 5 and i < 10:
                continue
            rows.append({"date": d, "open": 10, "high": 10.1, "low": 9.9,
                         "close": 10, "volume": 100, "adj_factor": 1})
        s = R.build_series("000001.SZ", rows, {d: i for i, d in enumerate(dates)})
        self.assertTrue(bool(s.cont60[-1]))  # 最后 60 个交易日连续
        self.assertFalse(bool(s.cont60[10]))  # 早期有缺口的日期不连续

    def test_build_series_rejects_missing_factor(self):
        dates = _weekdays(3)
        rows = [{"date": d, "open": 10, "high": 10.1, "low": 9.9,
                 "close": 10, "volume": 100, "adj_factor": None} for d in dates]
        with self.assertRaises(ValueError):
            R.build_series("000001.SZ", rows, {d: i for i, d in enumerate(dates)})

    def test_scale_rq_scales_prior_high_and_hist(self):
        from double_pullback import report as RP
        out = RP.scale_rq({"close": 20.0, "prior15_high": 22.0, "hist": -0.4}, anchor=2.0)
        self.assertAlmostEqual(out["close"], 10.0)
        self.assertAlmostEqual(out["prior15_high"], 11.0)
        self.assertAlmostEqual(out["hist"], -0.2, places=6)

    def test_remaining_days_cleared_for_same_day_first_rq(self):
        from double_pullback import report as RP
        obs = {"code": "001270.SZ", "name": "铖昌科技", "status": "first_rq",
               "group": "main", "warning_date": "2026-12-21",
               "judgment_date": "2026-12-21", "remaining_days": 5,
               "metrics": {"l2": 10.0}, "rq": {}}
        row = RP.row_from_obs(obs, "new_warning")
        self.assertIsNone(row["remaining_days"])
        # 仍在观察的正常股票保留剩余天数
        obs2 = {"code": "000001.SZ", "name": "平安银行", "status": "observing",
                "warning_date": "2026-12-21", "remaining_days": 3,
                "metrics": {"l2": 10.0}, "rq": {}}
        self.assertEqual(RP.row_from_obs(obs2, "observing")["remaining_days"], 3)
        diag = RP.build_diagnosis(
            date="2026-12-21", universe_count=1,
            records={"001270.SZ": {"name": "铖昌科技", "stage": "first_rq_main",
                                   "remaining_days": 5, "metrics": {}}})
        self.assertIsNone(diag["stocks"]["001270.SZ"]["remaining_days"])


if __name__ == "__main__":
    unittest.main()
