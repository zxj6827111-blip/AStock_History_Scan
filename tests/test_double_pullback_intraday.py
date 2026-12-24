"""30分钟监控纯规则单测：盘前区间/量上限、量能估计、MACD、评级优先级与 Markdown。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

D = Path(__file__).resolve().parent.parent / "app"
if str(D) not in sys.path:
    sys.path.insert(0, str(D))

from double_pullback import intraday as I  # noqa: E402


class TestPremarket(unittest.TestCase):
    def test_example_603089_bounds_and_cap(self):
        closes = [8.24] * 15 + [8.80, 8.75, 8.60, 8.48]
        self.assertAlmostEqual(sum(closes), 158.23, places=6)
        highs = [9.07] * 15
        vols = [10514.563] * 10 + [0.0, 0.0]
        out = I.compute_premarket_values(
            code="603089.SH", l2=8.30, closes19=closes, highs15=highs,
            volumes12=vols, prev_close=8.72, is_st=False)
        self.assertTrue(out["ok"])
        self.assertEqual(out["price_lower"], 8.51)
        self.assertEqual(out["price_upper"], 8.65)
        self.assertAlmostEqual(out["volume_cap_hands"], 31543.689, places=3)
        self.assertTrue(out["monitorable"])

    def test_example_002149_and_600580_formula(self):
        # 002149: S19=581.20, S4=125.45, prior15=33.50, L2=30.00 -> 31.24~31.36
        closes = [455.75 / 15.0] * 15 + [31.0, 31.4, 31.5, 31.55]
        self.assertAlmostEqual(sum(closes[-19:]), 581.2, places=6)
        out = I.compute_premarket_values(
            code="002149.SZ", l2=30.0, closes19=closes, highs15=[33.5] * 15,
            volumes12=[0.0] * 12, prev_close=30.26)
        self.assertEqual(out["price_lower"], 31.24)
        self.assertEqual(out["price_upper"], 31.36)
        self.assertFalse(out["monitorable"])  # 量上限为 0
        self.assertIn("量上限不为正", out["exclude_reason"])

    def test_price_limit_intersection_and_infeasible(self):
        # 前收 10 元主板涨停 11.00：上限 11.5 被压到 11.00
        out = I.compute_premarket_values(
            code="600000.SH", l2=8.0, closes19=[8.0] * 15 + [12.0] * 4,
            highs15=[12.0] * 15, volumes12=[100.0] * 12, prev_close=10.0)
        self.assertAlmostEqual(out["price_upper"], 11.0, places=2)
        # S19 过高而 S4 过低 -> 下限 > 上限
        closes = [20.0] * 15 + [10.0] * 4
        out2 = I.compute_premarket_values(
            code="600000.SH", l2=9.0, closes19=closes, highs15=[20.0] * 15,
            volumes12=[100.0] * 12, prev_close=20.0)
        self.assertFalse(out2["price_feasible"])
        self.assertFalse(out2["monitorable"])
        self.assertIn("无可行收盘价", out2["exclude_reason"])

    def test_volume_cap_formula_full_precision(self):
        vols = [100, 101, 102, 103, 104, 105, 106, 107, 108, 109, 200, 300]
        out = I.compute_premarket_values(
            code="000001.SZ", l2=5.0, closes19=[10.0] * 19,
            highs15=[12.0] * 15, volumes12=vols, prev_close=10.0)
        exp = sum(vols[-12:-2]) / 10.0 * 3.0 - vols[-2] - vols[-1]
        self.assertAlmostEqual(out["volume_cap_hands"], exp, places=6)


class TestIntradayRules(unittest.TestCase):
    def test_estimate_full_day_volume_median_and_pending(self):
        days = []
        for r in (0.3, 0.4, 0.5, 0.6, 0.7):
            # h=1 累计量占比 r：h1=100*r*100 shares，其余均分
            h1 = int(round(10000 * r))
            rest = 10000 - h1
            day = {1: {"volume": h1}, 2: {"volume": rest}}
            for k in range(3, 9):
                day[k] = {"volume": 0.0}
            days.append(day)
        est = I.estimate_full_day_volume(4000.0, days, 1)
        self.assertEqual(est["status"], "ok")
        self.assertAlmostEqual(est["median_ratio"], 0.5, places=6)
        # 4000 股 / 0.5 = 8000 股 = 80 手
        self.assertAlmostEqual(est["estimated_full_day_hands"], 80.0, places=3)
        est2 = I.estimate_full_day_volume(4000.0, days[:4], 1)
        self.assertEqual(est2["status"], "pending_estimate")

    def test_macd30_hist_improvement(self):
        closes = [10.0 + i * 0.05 for i in range(40)] + [12.0, 12.1]
        m = I.macd30_series(closes)
        self.assertTrue(m["ok"])
        self.assertTrue(m["hist_up"])
        down = [20.0 - i * 0.2 for i in range(40)] + [9.0, 8.5]
        m2 = I.macd30_series(down)
        self.assertFalse(m2["hist_up"])

    def test_provisional_daily_hist(self):
        up = [10.0 + i * 0.1 for i in range(60)]
        res = I.provisional_daily_hist(up, up[-1] + 0.5)
        self.assertTrue(res["ok"])
        self.assertGreater(res["hist"], 0)
        down = [20.0 - i * 0.1 for i in range(60)]
        res2 = I.provisional_daily_hist(down, down[-1] - 1.0)
        self.assertTrue(res2["gone"])

    def _base(self, **over):
        kw = dict(
            h=2, pre_feasible=True, pre_exclude_reason="", volume_cap=100.0,
            current_ok=True, data_pending=[], cum_volume_hands=50.0,
            close=10.2, low=10.1, price_lower=10.0, price_upper=10.5, l2=9.8,
            prev_ref_close=10.15, bar_volume=20.0, median_same_bar_volume=10.0,
            price_structure=True, macd_hist_up=True, vwap=10.1,
            est_status="ok", est_full_day_hands=90.0,
            provisional_daily_hist=0.2, daily_gone=False)
        kw.update(over)
        return I.classify(**kw)

    def test_grade_priority(self):
        # E：盘前不可行
        self.assertEqual(self._base(pre_feasible=False)["grade"], "E")
        # E：累计量超过上限（刚好等于不超）
        self.assertEqual(self._base(cum_volume_hands=100.1)["grade"], "E")
        self.assertNotEqual(self._base(cum_volume_hands=100.0)["grade"], "E")
        # D：跌破 L2、放量下跌、暂算日线柱消失
        d = self._base(low=9.7, close=9.75)
        self.assertEqual(d["grade"], "D")
        self.assertFalse(d["l2_recovered"])
        d2 = self._base(close=10.0, prev_ref_close=10.1, bar_volume=11.0,
                        median_same_bar_volume=10.0)
        self.assertEqual(d2["grade"], "D")
        self.assertIn("放量下跌", d2["risk_reasons"])
        d3 = self._base(provisional_daily_hist=0.0, daily_gone=True)
        self.assertEqual(d3["grade"], "D")
        # A：全部满足
        a = self._base()
        self.assertEqual(a["grade"], "A")
        # 首根不评 A，区间内为 B
        self.assertEqual(self._base(h=1, price_structure=False)["grade"], "B")
        # 预计量待估 -> B 且列缺项
        b = self._base(est_status="pending_estimate", est_full_day_hands=None)
        self.assertEqual(b["grade"], "B")
        self.assertIn("预计全天量待估", b["missing_items"])
        # 区间外 -> C
        c = self._base(close=10.7, price_lower=10.0, price_upper=10.5)
        self.assertEqual(c["grade"], "C")
        self.assertIsNotNone(c["distance_to_upper"])
        # 数据待核
        self.assertEqual(self._base(data_pending=["30分钟线缺失"])["grade"], "待核")

    def test_markdown_renderers(self):
        pre = {"asof_date": "2026-12-23", "source_daily_date": "2026-12-22",
               "rules_version": I.RULES_VERSION, "generated_at_bjt": "x",
               "counts": {"candidates": 1, "monitorable": 1},
               "rows": [{"code": "603089.SH", "name": "正裕工业", "industry": "汽车配件",
                         "warning_date": "2026-12-16", "remaining_days": 1,
                         "price_lower": 8.51, "price_upper": 8.65,
                         "volume_cap_hands": 31543.689, "l2": 8.3,
                         "monitorable": True}]}
        md = I.render_premarket_markdown(pre)
        self.assertIn("30分钟盘前 2026-12-23", md)
        self.assertIn("正裕工业", md)
        snap = {"asof_date": "2026-12-23", "asof_time": "10:00",
                "rules_version": I.RULES_VERSION, "generated_at_bjt": "x",
                "counts": {"total": 1, "monitorable": 1, "A": 0, "D": 0, "B": 1,
                           "C": 0, "pending": 0, "E": 0, "grade_changes": 0},
                "rows": [{"code": "603089.SH", "name": "正裕工业", "grade": "B",
                          "grade_change": "首次", "close": 8.56,
                          "price_lower": 8.51, "price_upper": 8.65,
                          "cum_volume_hands": 100.0, "volume_cap_hands": 1000.0,
                          "estimated_full_day_hands": 800.0,
                          "missing_items": ["预计全天量待估"], "next_check": "下一根复查"}]}
        md2 = I.render_snapshot_markdown(snap)
        self.assertIn("30分钟监控 2026-12-23 10:00", md2)
        self.assertIn("| B |", md2)


class TestIntradayFeishuCards(unittest.TestCase):
    def test_cards_title_color_and_link(self):
        from double_pullback import intraday_feishu as F
        pre = {"asof_date": "2026-12-23", "status": "ok",
               "counts": {"candidates": 2, "monitorable": 1,
                          "no_feasible_price": 1, "no_volume_cap": 0, "data_pending": 0},
               "rows": [{"code": "603089.SH", "name": "正裕工业", "monitorable": True,
                         "price_lower": 8.51, "price_upper": 8.65,
                         "volume_cap_hands": 31543.689, "l2": 8.3,
                         "remaining_days": 1}]}
        p = F.build_premarket_card(pre, "https://astock.example.com")
        card = p["card"]
        self.assertTrue(card["header"]["title"]["content"].startswith(
            "生存者报告｜【底部红柱双回踩·30分钟监控】"))
        self.assertEqual(card["header"]["template"], "orange")
        self.assertIn("正裕工业", card["elements"][0]["text"]["content"])
        url = card["elements"][-1]["actions"][0]["url"]
        self.assertIn("indicator=double_pullback_intraday", url)
        self.assertIn("date=2026-12-23", url)
        snap = {"asof_date": "2026-12-23", "asof_time": "10:30", "status": "ok",
                "counts": {"total": 1, "monitorable": 1, "A": 1, "D": 0, "B": 0,
                           "C": 0, "pending": 0, "E": 0, "grade_changes": 1},
                "rows": [{"code": "603089.SH", "name": "正裕工业", "grade": "A",
                          "grade_change": "B→A", "grade_changed": True,
                          "close": 8.56, "price_lower": 8.51, "price_upper": 8.65,
                          "cum_volume_hands": 100.0, "volume_cap_hands": 1000.0,
                          "next_check": "记录依据，等收盘确认"}]}
        p2 = F.build_snapshot_card(snap, "")
        self.assertEqual(p2["card"]["header"]["template"], "red")
        content = p2["card"]["elements"][0]["text"]["content"]
        self.assertIn("10:30", p2["card"]["header"]["title"]["content"])
        self.assertIn("【底部红柱双回踩·30分钟监控】",
                      p2["card"]["header"]["title"]["content"])
        self.assertIn("正裕工业", content)
        self.assertIn("B→A", content)
        pf = F.build_failure_card("2026-12-23", "10:30", "boom", "2026-12-23 10:31:00")
        ft = pf["card"]["header"]["title"]["content"]
        self.assertIn("【底部红柱双回踩·30分钟监控】", ft)
        self.assertIn("生成失败", ft)


if __name__ == "__main__":
    unittest.main()
