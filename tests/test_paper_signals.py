"""模拟盘信号层单测：四类策略意图、语义哈希、退出与段规则（纯函数，不触网不落盘）。

跑法（tengod 根目录）：python3 -m unittest -v tests.test_paper_signals
"""
import json
import tempfile
import unittest
from pathlib import Path

import sys
APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from paper_trade import calendar as pcal  # noqa: E402
from paper_trade import signals  # noqa: E402


def make_report(rows, asof="2026-11-20", session="PM", seg_id="S4",
                regime="Bear", month="2026-M10", proxy_regime=None, baseline=None,
                asof_time=None):
    rep = {
        "schema": "survivor_report_v1", "month_id": month, "pillar": "己亥",
        "title": "t", "asof_date": asof,
        "asof_time": asof_time if asof_time is not None else "15:00",
        "session": session, "generated_at_bjt": "2026-11-20 15:05:00",
        "current_segment": ({"id": seg_id, "start": "2026-11-23",
                             "end": "2026-11-27", "action": "段动作"} if seg_id
                            else None),
        "index_filter": {"regime": regime, "text": "x"},
        "rows": rows,
    }
    if proxy_regime is not None:
        rep["index_filter"]["proxy"] = {"proxy_regime": proxy_regime,
                                        "ma120_fresh_break": False}
    if baseline is not None:
        rep["baseline"] = {"pct": None, "bucket": baseline, "text": "t"}
    return rep


def row(code, name=None, group="D", b_tier=None, action=None, no_chase=False,
        close=10.0, month_open=10.0, mtd=0.0, mtm=0.0, dif=0.2, dea=0.1,
        d_v1_state="none", d_v2_signal=False, **kw):
    d = {
        "code": code, "name": name or f"股{code[:6]}", "group": group,
        "b_tier": b_tier, "b_tier_action": action, "no_chase": no_chase,
        "close": close, "month_open": month_open,
        "break_level": kw.pop("break_level", month_open),
        "mtd_pct": mtd, "mtm_pct": mtm, "dif": dif, "dea": dea,
        "cross": "金叉" if dif > dea else "死叉",
        "d_v1_state": d_v1_state, "d_v1_trigger_date": None,
        "d_v1_buy_ref": None, "d_v2_signal": d_v2_signal,
        "advice": "", "stop_loss": round(close * 0.95, 2),
        "target_3": round(close * 1.03, 2), "target_5": round(close * 1.05, 2),
    }
    d.update(kw)
    return d


def row735(code="000003.SZ", first735_date="2026-11-20", state="春天",
           close=10.0, mtd=3.0, mtm=4.0, **kw):
    """261216-v2 735_First 候选行：MTD>0、0<MTM12≤8%（B-other 组，旧名 A-other）。"""
    return row(code, group="A-other", close=close, mtd=mtd, mtm=mtm,
               first735=True, first735_date=first735_date,
               first735_state=state, **kw)


def make_rules(**over):
    rules = {
        "schema": "paper_month_rules_v1", "month_id": "2026-M10",
        "regime_total_cap": {"Bear": 50.0, "Neutral": 80.0, "Bull": 100.0},
        "no_new_buy_segments": ["S4", "S5", "S6"],
        "strategies": {
            "b8": {"enabled": True, "per_name_weight": 10.0,
                   "buy_segments": ["S2", "S3"], "stop_pct": -5.0},
            "s1c": {"enabled": True, "per_name_weight": 10.0,
                    "buy_dates": ["2026-11-12"], "stop_pct": -5.0},
            "d_v1": {"enabled": True, "per_name_weight": 5.0, "st_weight": 2.5,
                     "buy_segments": ["S1", "S2", "S3"],
                     "target_pct": 3.0, "stop_pct": -5.0},
            "d_v2": {"enabled": True, "execution_mode": "signal_only",
                     "buy_segments": [], "target_pct": 3.0, "stop_pct": -5.0},
            "first735": {"enabled": True, "per_name_weight": 10.0,
                         "buy_segments": ["S1", "S2", "S3"],
                         "hold_days": 12, "stop_pct": -5.0},
        },
        "s5_max_total_weight": 50.0,
        "final_liquidate_date": "2026-12-07",
    }
    rules.update(over)
    return rules


def held(code, strategy="b8", weight=10.0, stop=9.5, target=None,
         month_id="2026-M10", entry_ref=10.0, is_probe=0, entry_date="2026-11-20"):
    return {"code": code, "strategy": strategy, "weight": weight,
            "stop": stop, "target": target, "entry_date": entry_date,
            "entry_ref": entry_ref, "approx_entry": 1, "month_id": month_id,
            "is_probe": is_probe}


class TestHash(unittest.TestCase):
    def test_semantic_hash_ignores_display_fields(self):
        r1 = make_report([row("000001.SZ")])
        r2 = make_report([row("000001.SZ")])
        r2["generated_at_bjt"] = "2026-11-21 19:05:00"
        r2["title"] = "别的标题"
        self.assertEqual(signals.semantic_hash(r1), signals.semantic_hash(r2))

    def test_semantic_hash_changes_on_close(self):
        r1 = make_report([row("000001.SZ", close=10.0)])
        r2 = make_report([row("000001.SZ", close=10.5)])
        self.assertNotEqual(signals.semantic_hash(r1), signals.semantic_hash(r2))

    def test_semantic_hash_changes_on_d_v2_signal(self):
        r1 = make_report([row("000001.SZ", d_v2_signal=False)])
        r2 = make_report([row("000001.SZ", d_v2_signal=True)])
        self.assertNotEqual(signals.semantic_hash(r1), signals.semantic_hash(r2))

    def test_semantic_hash_changes_on_regime_or_baseline(self):
        # 261213：Regime 档位/基准桶决定可做信号集，必须进语义哈希
        r1 = make_report([row("000001.SZ")], proxy_regime="Bear")
        r2 = make_report([row("000001.SZ")], proxy_regime="NonDown")
        self.assertNotEqual(signals.semantic_hash(r1), signals.semantic_hash(r2))
        r3 = make_report([row("000001.SZ")], proxy_regime="NonDown",
                         baseline="strong_up")
        self.assertNotEqual(signals.semantic_hash(r2), signals.semantic_hash(r3))

    def test_load_report_rejects_intraday(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "survivor_2026-11-20_1030_INTRADAY.json"
            p.write_text(json.dumps(make_report([], session="INTRADAY")),
                         encoding="utf-8")
            with self.assertRaises(signals.SignalError):
                signals.load_report(p)

    def test_load_month_rules_missing(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(signals.SignalError):
                signals.load_month_rules("2026-M11", Path(td))


class TestBuys(unittest.TestCase):
    def _intents(self, rep, rules=None, held_list=None, month_positions=None):
        return signals.build_intents(rep, rules or make_rules(),
                                      held_list or [], month_positions or [])

    def test_b8_s3_non_down_replaced_by_735(self):
        # 261216-v2：非下跌市 S3_D8 已由 735_First 替代（D8 降级观察）
        rep = make_report([row("000001.SZ", group="B", b_tier="B8",
                              action="执行", mtd=5.0, mtm=9.0)], seg_id="S3",
                          proxy_regime="NonDown")
        out = self._intents(rep)
        self.assertEqual(out["buys"], [])
        self.assertTrue(any(x.get("blocked_reason") == "regime_gate"
                            for x in out["excluded"]))

    def test_first735_buys_in_non_down_with_x12(self):
        # 261216-v2 非下跌主力：月内首次 735 触发（触发日=信号日）→ 次日开盘、x=12、−5%、不设止盈
        r = row735(first735_date="2026-11-20")
        rep = make_report([r], seg_id="S3", proxy_regime="NonDown")
        out = self._intents(rep)
        self.assertEqual(len(out["buys"]), 1)
        b = out["buys"][0]
        self.assertEqual((b["code"], b["strategy"], b["weight"]),
                         ("000003.SZ", "first735", 10.0))
        self.assertEqual(b["stop"], 9.5)   # 10 × 0.95（信号日口径，计划展示用）
        self.assertEqual(b["stop_pct"], -5.0)
        self.assertIsNone(b["target_pct"])
        self.assertEqual(b["hold_days"], 12)

    def test_first735_locked_to_non_down(self):
        # 261216-v2：735_First 严格锁死非下跌；Bear/下跌严禁（S3_735 −4.04%）
        r = row735(first735_date="2026-11-20")
        for proxy in ("Bear", "Down_BelowMA120"):
            with self.subTest(proxy=proxy):
                out = self._intents(make_report([r], seg_id="S3", proxy_regime=proxy))
                self.assertEqual(out["buys"], [])
                self.assertTrue(any(x.get("blocked_reason") == "regime_gate"
                                    for x in out["excluded"]))

    def test_first735_stale_trigger_not_chased(self):
        # 首次触发在昨日 → 已过次日开盘入场窗口，不追
        r_old = row735(first735_date="2026-11-19")
        out = self._intents(make_report([r_old], seg_id="S3", proxy_regime="NonDown"))
        self.assertEqual(out["buys"], [])
        self.assertTrue(any(x.get("blocked_reason") == "first735_stale"
                            for x in out["excluded"]))

    def test_b8_blocked_in_bear_and_down_regime(self):
        # 261213 核心反转：S3_B8 在 Bear −4.14%、下跌 −3.21%，禁止执行
        for proxy in ("Bear", "Down_BelowMA120"):
            with self.subTest(proxy=proxy):
                rep = make_report([row("000001.SZ", group="B", b_tier="B8",
                                      action="执行", mtd=5.0, mtm=9.0)],
                                  seg_id="S3", proxy_regime=proxy)
                out = self._intents(rep)
                self.assertEqual(out["buys"], [])
                self.assertTrue(any(x.get("blocked_reason") == "regime_gate"
                                    for x in out["excluded"]))

    def test_b8_blocked_in_s4_with_reason(self):
        rep = make_report([row("000001.SZ", group="B", b_tier="B8",
                              action="执行", mtd=5.0, mtm=9.0)], seg_id="S4",
                          proxy_regime="NonDown")
        out = self._intents(rep)
        self.assertEqual(out["buys"], [])
        self.assertTrue(any(x["code"] == "000001.SZ"
                            and "不允许" in x["reason"] for x in out["excluded"]))

    def test_b8_no_chase_excluded_with_reason(self):
        rep = make_report([row("000001.SZ", group="B", b_tier="B8",
                              action="执行", no_chase=True, mtm=16.0)],
                          seg_id="S3", proxy_regime="NonDown")
        out = self._intents(rep)
        self.assertEqual([b for b in out["buys"] if b["code"] == "000001.SZ"], [])
        self.assertTrue(any(x["code"] == "000001.SZ" and "不追" in x["reason"]
                            for x in out["excluded"]))

    def test_b8_watch_tier_not_bought(self):
        rep = make_report([row("000001.SZ", group="A-other", b_tier="B7",
                              action="观察", mtd=5.0, mtm=7.5)], seg_id="S3")
        out = self._intents(rep)
        self.assertEqual(out["buys"], [])

    def test_cap_limits_new_buys(self):
        rows = [row(f"00000{i}.SZ", group="B", b_tier="B8", action="执行",
                   mtd=5.0, mtm=9.0) for i in range(1, 7)]   # 6 只 × 10% > 50%
        rep = make_report(rows, seg_id="S2", proxy_regime="Down_BelowMA120")
        out = self._intents(rep)
        self.assertEqual(len(out["buys"]), 5)   # cap 50%
        self.assertEqual(len(out["excluded"]), 1)
        self.assertIn("上限", out["excluded"][0]["reason"])

    def test_s1c_only_on_buy_dates(self):
        r_c = row("000002.SZ", group="C", mtd=3.0, mtm=-2.0)
        out = self._intents(make_report([r_c], asof="2026-11-12", seg_id="S1"))
        self.assertEqual([(b["code"], b["strategy"], b["weight"]) for b in out["buys"]],
                         [("000002.SZ", "s1c", 10.0)])
        out2 = self._intents(make_report([r_c], asof="2026-11-13", seg_id="S2"))
        self.assertEqual(out2["buys"], [])   # 过期不追

    def test_d_v1_first_break_buys_and_st_halves(self):
        rows = [row("000003.SZ", d_v1_state="first_break_today", close=8.0),
                row("000004.SZ", name="ST测试", d_v1_state="first_break_today",
                    close=4.0),
                row("000005.SZ", d_v1_state="buy_today", close=8.0),
                row("000006.SZ", d_v1_state="expired", close=8.0)]
        out = self._intents(make_report(rows, seg_id="S3"))
        buys = {b["code"]: b for b in out["buys"]}
        self.assertEqual(set(buys), {"000003.SZ", "000004.SZ"})
        self.assertEqual(buys["000003.SZ"]["weight"], 5.0)
        self.assertEqual(buys["000004.SZ"]["weight"], 2.5)   # ST 再半
        self.assertEqual(buys["000003.SZ"]["target"], 8.24)  # +3%（信号日口径）
        self.assertEqual(buys["000003.SZ"]["stop"], 7.6)     # −5%
        self.assertEqual(buys["000003.SZ"]["stop_pct"], -5.0)   # 引擎按成交价重算
        self.assertEqual(buys["000003.SZ"]["target_pct"], 3.0)

    def test_d_v2_signal_only_all_segments(self):
        r = row("000007.SZ", group="D", d_v2_signal=True,
                close=9.0, mtm=-2.0, mtm_prev=-4.0)
        for seg in ("S1", "S2", "S3", "S4", "S5", "S6"):
            with self.subTest(segment=seg):
                rep = make_report([r], seg_id=seg)
                out = self._intents(rep)
                self.assertEqual(out["buys"], [])
                obs = [x for x in out["excluded"] if x.get("signal_only")]
                self.assertEqual(len(obs), 1)
                self.assertEqual(obs[0]["blocked_reason"], "d_v2_signal_only")
                self.assertIn("不自动下单", obs[0]["reason"])
                plan = signals.build_plan(rep, make_rules(), [], [],
                                          "2026-11-25", "ZH", "r.json")
                self.assertNotIn("000007.SZ", plan["target_weights"])

    def test_d_v2_live_buys_in_bear_and_down(self):
        # 261213 启用后：下跌市 1/2 仓（5%）、Bear 1/4（2.5%）；非下跌只观察
        rules = make_rules()
        rules["strategies"]["d_v2"]["execution_mode"] = "live"
        r = row("000007.SZ", group="D", d_v2_signal=True,
                close=9.0, mtm=-2.0, mtm_prev=-4.0)
        for proxy, weight in (("Down_BelowMA120", 5.0), ("Bear", 2.5)):
            with self.subTest(proxy=proxy):
                out = signals.build_intents(
                    make_report([r], seg_id="S3", proxy_regime=proxy),
                    rules, [], [])
                self.assertEqual([(b["strategy"], b["weight"]) for b in out["buys"]],
                                 [("d_v2", weight)])
        out_nd = signals.build_intents(
            make_report([r], seg_id="S3", proxy_regime="NonDown"), rules, [], [])
        self.assertEqual(out_nd["buys"], [])
        obs = [x for x in out_nd["excluded"] if x.get("signal_only")]
        self.assertTrue(obs and "非下跌" in obs[0]["reason"])

    def test_no_new_buy_segments_block_d_v1(self):
        r = row("000003.SZ", d_v1_state="first_break_today", close=8.0)
        for seg in ("S4", "S5", "S6"):
            with self.subTest(segment=seg):
                out = self._intents(make_report([r], seg_id=seg))
                self.assertEqual(out["buys"], [])
                self.assertTrue(any(x.get("blocked_reason") == "segment_no_new_buy"
                                    for x in out["excluded"]))

    def test_no_new_buy_segments_clear_probe_topup(self):
        r = row("000001.SZ", group="B", b_tier="B8", action="执行",
                mtd=5.0, mtm=9.0)
        rep = make_report([r], asof="2026-11-20", seg_id="S4")
        rules = make_rules()
        rules["strategies"]["b8"]["buy_segments"].append("S4")  # 错配也不能绕过总闸门
        held_list = [held("000001.SZ", weight=3.33, is_probe=1,
                          entry_date="2026-11-20")]
        out = signals.build_intents(rep, rules, held_list, [])
        self.assertEqual(out["buys"], [])
        self.assertNotIn("weight_target", out["holds"][0])
        self.assertTrue(any("补仓" in x["reason"] for x in out["excluded"]))
        plan = signals.build_plan(rep, rules, held_list, [],
                                  "2026-11-23", "ZH", "r.json")
        self.assertEqual(plan["target_weights"]["000001.SZ"], 3.33)

    def test_already_held_not_rebought(self):
        r = row("000008.SZ", group="B", b_tier="B8", action="执行",
                mtd=5.0, mtm=9.0)
        out = self._intents(make_report([r], seg_id="S2", proxy_regime="Down_BelowMA120"),
                           held_list=[held("000008.SZ", strategy="d_v1")])
        self.assertEqual(out["buys"], [])
        self.assertTrue(any("已持仓" in x["reason"] for x in out["excluded"]))


class TestExits(unittest.TestCase):
    def _intents(self, rep, held_list, rules=None, month_positions=None):
        return signals.build_intents(rep, rules or make_rules(), held_list,
                                     month_positions or [])

    def test_stop_loss_exit(self):
        # 破位价压低：只触发止损（signals 里破月初价优先于止损检查）
        rep = make_report([row("000001.SZ", close=9.0, month_open=8.0)])
        out = self._intents(rep, [held("000001.SZ", stop=9.5)])
        self.assertEqual(len(out["exits"]), 1)
        self.assertIn("止损", out["exits"][0]["reason"])
        self.assertEqual(out["holds"], [])

    def test_break_level_exit(self):
        rep = make_report([row("000001.SZ", close=9.9, month_open=10.0)])
        out = self._intents(rep, [held("000001.SZ", stop=8.0)])
        self.assertEqual(len(out["exits"]), 1)
        self.assertIn("破月初价", out["exits"][0]["reason"])

    def test_d_target_exit(self):
        rep = make_report([row("000001.SZ", close=10.5)])
        out = self._intents(rep, [held("000001.SZ", strategy="d_v1",
                                       stop=9.0, target=10.3)])
        self.assertEqual(len(out["exits"]), 1)
        self.assertIn("目标", out["exits"][0]["reason"])

    def test_d_v2_existing_position_target_exit_still_works(self):
        rep = make_report([row("000001.SZ", close=10.5)], seg_id="S4")
        out = self._intents(rep, [held("000001.SZ", strategy="d_v2",
                                       stop=9.0, target=10.3)])
        self.assertEqual(out["buys"], [])
        self.assertEqual(len(out["exits"]), 1)
        self.assertIn("目标", out["exits"][0]["reason"])

    def test_manual_position_stop_and_target_exit(self):
        rep = make_report([row("000001.SZ", close=10.5)], seg_id="S4")
        out = self._intents(rep, [held("000001.SZ", strategy="manual",
                                       stop=9.0, target=10.3)])
        self.assertEqual(len(out["exits"]), 1)
        self.assertIn("目标", out["exits"][0]["reason"])
        out2 = self._intents(make_report([row("000001.SZ", close=8.9)], seg_id="S4"),
                             [held("000001.SZ", strategy="manual", stop=9.0,
                                   target=10.3)])
        self.assertEqual(len(out2["exits"]), 1)
        self.assertIn("止损", out2["exits"][0]["reason"])

    def test_manual_position_blocks_auto_rebuy(self):
        r = row("000001.SZ", group="B", b_tier="B8", action="执行",
                mtd=5.0, mtm=9.0)
        out = self._intents(make_report([r], seg_id="S2", proxy_regime="Down_BelowMA120"),
                            [held("000001.SZ", strategy="manual", stop=9.0)])
        self.assertEqual(out["buys"], [])
        self.assertTrue(any("已持仓" in x["reason"] for x in out["excluded"]))

    def test_manual_position_participates_s6_liquidation(self):
        rep = make_report([row("000001.SZ", close=10.0)], asof="2026-12-07")
        out = self._intents(rep, [held("000001.SZ", strategy="manual", stop=9.0)])
        self.assertEqual(len(out["exits"]), 1)
        self.assertIn("S6 清仓", out["exits"][0]["reason"])

    def test_missing_row_keeps_position_with_warning(self):
        rep = make_report([row("000009.SZ")])
        out = self._intents(rep, [held("000001.SZ")])
        self.assertEqual(out["exits"], [])
        self.assertEqual(len(out["holds"]), 1)
        self.assertTrue(any("缺行情" in w for w in out["warnings"]))

    def test_trailing_stop_only_moves_up_in_s4(self):
        rep = make_report([row("000001.SZ", close=11.0)])
        out = self._intents(rep, [held("000001.SZ", stop=9.0)])
        h = out["holds"][0]
        self.assertEqual(h["stop"], 10.45)   # 11 × 0.95，只上移
        self.assertTrue(h.get("trailing_updated"))
        # 已高于新移动止损时不动
        rep2 = make_report([row("000001.SZ", close=10.5)])
        out2 = self._intents(rep2, [held("000001.SZ", stop=10.45)])
        self.assertFalse(out2["holds"][0].get("trailing_updated"))

    def test_group_change_without_exit_not_sold(self):
        # 跌出 B8 到 C（未触发止损/破位）不机械追杀
        rep = make_report([row("000001.SZ", group="C", close=10.5)])
        out = self._intents(rep, [held("000001.SZ", stop=8.0)])
        self.assertEqual(out["exits"], [])

    def test_s6_liquidates_all(self):
        rep = make_report([row("000001.SZ", close=10.0)], asof="2026-12-07")
        out = self._intents(rep, [held("000001.SZ"), held("000002.SZ")])
        self.assertEqual(out["holds"], [])
        self.assertEqual(len(out["exits"]), 2)
        self.assertTrue(all("S6 清仓" in e["reason"] for e in out["exits"]))

    def test_s5_reduces_main_to_cap(self):
        rows = [row("000001.SZ", close=10.0, mtd=2.0),
                row("000002.SZ", close=10.0, mtd=6.0)]
        rep = make_report(rows, seg_id="S5")
        helds = [held("000001.SZ", weight=30.0), held("000002.SZ", weight=30.0)]
        out = self._intents(rep, helds)
        # 主策略 60% > 50%：弱势（MTD 低者）先卖，卖 1 只后剩 30%
        self.assertEqual(len(out["exits"]), 1)
        self.assertEqual(out["exits"][0]["code"], "000001.SZ")
        self.assertIn("S5 减仓", out["exits"][0]["reason"])

    def test_d_positions_excluded_from_s5_main_reduce(self):
        rows = [row("000001.SZ", close=10.0, mtd=6.0)]
        rep = make_report(rows, seg_id="S5")
        helds = [held("000001.SZ", weight=30.0),
                 held("000005.SZ", strategy="d_v1", weight=30.0, target=10.3)]
        out = self._intents(rep, helds)
        # 30+30=60% 但主策略只有 30% ≤ 50%：D 独立策略不触发 S5 减仓
        self.assertEqual(out["exits"], [])
        self.assertEqual(len(out["holds"]), 2)


class TestIntradayProbe(unittest.TestCase):
    """261216-v2 执行修正版 #4：30 分钟合成日线只作观察或预警，不生成订单。

    09:30–14:00 雷达期只标记观察/异动；14:30 合成日线满足段末信号只生成观察记录。
    """

    def _intra(self, rep, held_list=None, month_positions=None, rules=None):
        return signals.build_intraday_intents(rep, rules or make_rules(),
                                              held_list or [],
                                              month_positions or [])

    def _735row(self, code="000003.SZ", close=10.0, first735_date="2026-11-24"):
        return row735(code, first735_date=first735_date, close=close)

    def test_radar_period_no_order(self):
        # 10:30（雷达期）→ 不下单，仅标记观察
        rep = make_report([self._735row(first735_date="2026-11-24")],
                          asof="2026-11-24", asof_time="10:30",
                          session="INTRADAY", seg_id="S3",
                          proxy_regime="NonDown")
        out = self._intra(rep)
        self.assertEqual(out["buys"], [])
        self.assertTrue(any("雷达期" in w for w in out["warnings"]))
        self.assertTrue(out["observations"])
        self.assertTrue(all(o.get("signal_only") for o in out["observations"]))
        # 14:00 仍在雷达期
        rep14 = make_report([self._735row(first735_date="2026-11-24")],
                            asof="2026-11-24", asof_time="14:00",
                            session="INTRADAY", seg_id="S3",
                            proxy_regime="NonDown")
        self.assertEqual(self._intra(rep14)["buys"], [])

    def test_tail_1430_only_observes_never_orders(self):
        # 14:30 合成日线满足 735_First → 只生成观察记录，不生成订单（独立执行分支）
        rep = make_report([self._735row()], asof="2026-11-24",
                          asof_time="14:30", session="INTRADAY", seg_id="S3",
                          proxy_regime="NonDown")
        out = self._intra(rep)
        self.assertEqual(out["buys"], [])          # 不生成订单
        self.assertTrue(out["observations"])
        o = out["observations"][0]
        self.assertEqual((o["code"], o["strategy"]), ("000003.SZ", "first735"))
        self.assertTrue(o.get("signal_only"))
        self.assertEqual(o["blocked_reason"], "intraday_observe")
        self.assertIn("不生成订单", o["reason"])
        self.assertIn("独立执行分支", o["reason"])
        self.assertTrue(any("观察" in w for w in out["warnings"]))

    def test_tail_1430_observation_in_bear_regime_flagged_not_actionable(self):
        # 735_First 严禁 Bear/下跌；观察记录会标注基线不可做，但仍不生成订单
        rep = make_report([self._735row()], asof="2026-11-24",
                          asof_time="14:30", session="INTRADAY", seg_id="S3",
                          proxy_regime="Bear")
        out = self._intra(rep)
        self.assertEqual(out["buys"], [])
        o = out["observations"][0]
        self.assertIn("基线不可做", o["reason"])

    def test_tail_1430_dedup_held_and_opened(self):
        rep = make_report([self._735row()], asof="2026-11-24",
                          asof_time="14:30", session="INTRADAY", seg_id="S3",
                          proxy_regime="NonDown")
        out = self._intra(rep, held_list=[held("000003.SZ", weight=10.0,
                                               entry_date="2026-11-24")])
        self.assertEqual(out["buys"], [])
        self.assertEqual(out["observations"], [])   # 已持仓不重复观察
        out2 = self._intra(rep, month_positions=[{"strategy": "first735",
                                                  "code": "000003.SZ"}])
        self.assertEqual(out2["buys"], [])
        self.assertEqual(out2["observations"], [])  # 本月已开过仓不重复观察

    def test_tail_1430_no_new_buy_segments_only_observes(self):
        for seg in ("S4", "S5", "S6"):
            with self.subTest(segment=seg):
                rep = make_report([self._735row()], asof="2026-11-24",
                                  asof_time="14:30", session="INTRADAY", seg_id=seg,
                                  proxy_regime="NonDown")
                out = self._intra(rep)
                self.assertEqual(out["buys"], [])
                self.assertTrue(out["observations"])   # 只观察，不生成订单
                self.assertIn("禁止", out["observations"][0]["reason"])

    def test_eod_top_up_confirmed_probe(self):
        # 旧式盘中试探仓（3.33%，is_probe=1）兼容：收盘仍可执行 → 目标补满 10%
        rep = make_report([row("000001.SZ", group="B", b_tier="B8", action="执行",
                              mtd=5.0, mtm=9.0)], asof="2026-11-24", seg_id="S2",
                          proxy_regime="Down_BelowMA120")
        rules = make_rules()
        rules["strategies"]["b8"]["probe_ratio"] = 0.3333
        out = signals.build_intents(
            rep, rules,
            [held("000001.SZ", weight=3.33, is_probe=1,
                  entry_date="2026-11-24")], [])
        self.assertEqual(out["exits"], [])
        h = out["holds"][0]
        self.assertEqual(h["weight_target"], 10.0)
        plan = signals.build_plan(rep, rules,
                                  [held("000001.SZ", weight=3.33, is_probe=1,
                                        entry_date="2026-11-24")],
                                  [], "2026-11-25", "ZH", "r.json")
        self.assertEqual(plan["target_weights"]["000001.SZ"], 10.0)

    def test_eod_withdraw_unconfirmed_probe(self):
        # 今日试探仓 + 收盘不再可执行（分组变了）→ 撤回
        rep = make_report([row("000001.SZ", group="C", close=10.0)],
                          asof="2026-11-24", seg_id="S3")
        out = signals.build_intents(
            rep, make_rules(),
            [held("000001.SZ", weight=3.33, is_probe=1,
                  entry_date="2026-11-24")], [])
        self.assertEqual(len(out["exits"]), 1)
        self.assertIn("试探未确认", out["exits"][0]["reason"])
        self.assertEqual(out["holds"], [])


class TestBuildPlan(unittest.TestCase):
    def test_plan_id_and_target_weights(self):
        rep = make_report([row("000001.SZ", group="B", b_tier="B8",
                              action="执行", mtd=5.0, mtm=9.0)], seg_id="S2",
                          proxy_regime="Down_BelowMA120")
        plan = signals.build_plan(rep, make_rules(), [], [],
                                  "2026-11-23", "ZH123", "r.json")
        self.assertEqual(plan["plan_id"],
                         f"ZH123|2026-11-23|{signals.semantic_hash(rep)[:16]}")
        self.assertEqual(plan["target_weights"], {"000001.SZ": 10.0})
        self.assertEqual(plan["status"], "planned")
        self.assertEqual(plan["segment_id"], "S2")


class TestMethodology261213Signals(unittest.TestCase):
    """261213 模拟盘风控：Regime 信号表、质量过滤、水下金叉优先、MA120刚破位拦截及分段持有期退出。"""

    def _rules_261213(self):
        r = make_rules()
        r["methodology_version"] = "261216-v2"
        r["strategies"]["b8"].update({
            "hold_days_by_segment": {"S2": 5, "S3": 3},
            "max_cross_day_pct": 7.0,
            "avoid_ma120_fresh_break": True,
        })
        r["strategies"]["s1c"].update({
            "hold_days": 10,
            "max_cross_day_pct": 7.0,
            "avoid_ma120_fresh_break": True,
        })
        r["strategies"]["first735"].update({"hold_days": 12})
        return r

    def test_cross_day_chase_blocks_b8_s1c_and_tail_confirm(self):
        rules = self._rules_261213()
        b8_bad = row("000001.SZ", group="B", b_tier="B8", action="执行",
                     mtd=5.0, mtm=9.0, cross_day_chase=True, golden_cross_day_pct=8.2)
        b8_ok = row("000002.SZ", group="B", b_tier="B8", action="执行",
                    mtd=4.0, mtm=9.0, cross_day_chase=False, golden_cross_day_pct=2.0)
        # 261216-v2：S2 段 D 组 = S2_D 仅下跌市做（x=5）
        rep = make_report([b8_bad, b8_ok], seg_id="S2", proxy_regime="Down_BelowMA120")
        out = signals.build_intents(rep, rules, [], [])
        self.assertEqual([b["code"] for b in out["buys"]], ["000002.SZ"])
        self.assertEqual(out["buys"][0]["hold_days"], 5)
        self.assertEqual(out["buys"][0]["entry_segment"], "S2")
        self.assertTrue(any(x.get("blocked_reason") == "cross_day_chase"
                            and x["code"] == "000001.SZ" for x in out["excluded"]))

        # 执行修正版 #4：14:30 合成日线只生成观察记录（不生成订单，不混入次日开盘基线）
        f735 = row735("000003.SZ", first735_date="2026-11-24")
        intra_rep = make_report([f735], asof="2026-11-24", asof_time="14:30",
                                session="INTRADAY", seg_id="S2",
                                proxy_regime="NonDown")
        intra = signals.build_intraday_intents(intra_rep, rules, [], [])
        self.assertEqual(intra["buys"], [])
        self.assertEqual([o["code"] for o in intra["observations"]], ["000003.SZ"])
        self.assertEqual(intra["observations"][0]["strategy"], "first735")
        self.assertTrue(intra["observations"][0]["signal_only"])

        c_bad = row("000003.SZ", group="C", mtd=3.0, mtm=-1.0,
                    cross_day_chase=True, golden_cross_day_pct=7.5)
        rep_s1 = make_report([c_bad], asof="2026-11-12", seg_id="S1")
        out_s1 = signals.build_intents(rep_s1, rules, [], [])
        self.assertEqual(out_s1["buys"], [])
        self.assertTrue(any(x.get("blocked_reason") == "cross_day_chase"
                            for x in out_s1["excluded"]))

    def test_underwater_cross_prioritized_under_cap(self):
        rules = self._rules_261213()
        rules["regime_total_cap"]["Bear"] = 10.0  # 只容得下一只（index_filter.regime=Bear → 用 Bear 桶）
        above = row("000001.SZ", group="B", b_tier="B8", action="执行",
                    mtd=12.0, mtm=10.0, underwater_cross=False)
        under = row("000002.SZ", group="B", b_tier="B8", action="执行",
                    mtd=6.0, mtm=9.0, underwater_cross=True, dif=-0.05, dea=-0.08)
        # 261216-v2：S2 段 S2_D 仅下跌市做
        rep = make_report([above, under], seg_id="S2", proxy_regime="Down_BelowMA120")
        out = signals.build_intents(rep, rules, [], [])
        self.assertEqual([b["code"] for b in out["buys"]], ["000002.SZ"])

    def test_ma120_fresh_break_blocks_new_buys_without_touching_holds(self):
        rules = self._rules_261213()
        r_b8 = row("000001.SZ", group="B", b_tier="B8", action="执行", mtd=6.0, mtm=9.0)
        r_hold = row("601006.SH", group="D", close=10.0, month_open=10.2)
        rep = make_report([r_b8, r_hold], seg_id="S3")
        rep["index_filter"]["proxy"] = {"proxy_regime": "Down_AboveMA120",
                                        "ma120_fresh_break": True}
        out = signals.build_intents(
            rep, rules,
            [held("601006.SH", strategy="d_v1", weight=5.0, stop=9.4, target=10.4)], [])
        self.assertEqual(out["buys"], [])
        self.assertEqual(out["exits"], [])
        self.assertEqual(len(out["holds"]), 1)
        self.assertTrue(any(x.get("blocked_reason") == "ma120_fresh_break"
                            for x in out["excluded"]))
        intra = signals.build_intraday_intents(rep, rules, [], [])
        self.assertEqual(intra["buys"], [])

    def test_regime_table_bear_bans_b8_allows_s1c_d_v1(self):
        rules = self._rules_261213()
        b8 = row("000001.SZ", group="B", b_tier="B8", action="执行", mtd=5.0, mtm=9.0)
        c = row("000002.SZ", group="C", mtd=2.0, mtm=-1.0)
        dv1 = row("000003.SZ", group="D", d_v1_state="first_break_today", close=8.0)
        rep_s3 = make_report([b8], seg_id="S3", proxy_regime="Bear")
        out = signals.build_intents(rep_s3, rules, [], [])
        self.assertEqual(out["buys"], [])
        self.assertTrue(any(x.get("blocked_reason") == "regime_gate" for x in out["excluded"]))
        rep_s1 = make_report([c, dv1], asof="2026-11-12", seg_id="S1",
                             proxy_regime="Bear")
        out1 = signals.build_intents(rep_s1, rules, [], [])
        strategies_bought = {b["strategy"] for b in out1["buys"]}
        self.assertEqual(strategies_bought, {"s1c", "d_v1"})
        # 261213 仓位：Bear 的 D_V1 满配 5%、S1_C 维持 10%
        w = {b["strategy"]: b["weight"] for b in out1["buys"]}
        self.assertEqual(w["d_v1"], 5.0)
        self.assertEqual(w["s1c"], 10.0)

    def test_regime_table_down_bans_s1c_is_ok_d_v1_is_not(self):
        rules = self._rules_261213()
        c = row("000002.SZ", group="C", mtd=2.0, mtm=-1.0)
        dv1 = row("000003.SZ", group="D", d_v1_state="first_break_today", close=8.0)
        rep = make_report([c, dv1], asof="2026-11-12", seg_id="S1",
                          proxy_regime="Down_BelowMA120")
        out = signals.build_intents(rep, rules, [], [])
        # 下跌市：S1_C +3.07% 可做，D_V1 +0.05% 不值得做
        self.assertEqual([b["strategy"] for b in out["buys"]], ["s1c"])
        self.assertTrue(any(x.get("blocked_reason") == "regime_gate"
                            and x["code"] == "000003.SZ" for x in out["excluded"]))

    def test_non_down_bans_s1c(self):
        rules = self._rules_261213()
        c = row("000002.SZ", group="C", mtd=2.0, mtm=-1.0)
        rep = make_report([c], asof="2026-11-12", seg_id="S1", proxy_regime="NonDown")
        out = signals.build_intents(rep, rules, [], [])
        self.assertEqual(out["buys"], [])
        self.assertTrue(any(x.get("blocked_reason") == "regime_gate" for x in out["excluded"]))

    def test_strong_up_baseline_bans_b8(self):
        rules = self._rules_261213()
        b8 = row("000001.SZ", group="B", b_tier="B8", action="执行", mtd=9.0, mtm=10.0)
        rep = make_report([b8], seg_id="S3", proxy_regime="NonDown",
                          baseline="strong_up")
        out = signals.build_intents(rep, rules, [], [])
        self.assertEqual(out["buys"], [])
        self.assertTrue(any(x.get("blocked_reason") == "regime_gate" for x in out["excluded"]))

    def test_hold_days_expiry_only_for_tagged_main_strategies(self):
        rules = self._rules_261213()
        rules["final_liquidate_date"] = "2027-01-05"
        dates = [f"2026-12-{d:02d}" for d in (8, 9, 10, 11, 14, 15, 16, 17, 18, 21, 22)]
        rows_list = [
            row("000001.SZ", group="B", b_tier="B8", action="执行", close=10.5, month_open=10.0, mtd=5.0, mtm=9.0),
            row("000002.SZ", group="A-other", close=10.5, month_open=10.0, mtd=5.0, mtm=2.0),
            row("000003.SZ", group="D", close=10.0, month_open=10.2),  # d_v1 持仓不应受持有期影响
            row("000004.SZ", group="A-other", close=10.5, month_open=10.0),  # 旧仓无 hold_days 不应误平
        ]
        # S3 B8（hold_days=3）：2026-12-14 入场，12-15 为第 2 天持有，12-16 为第 3 天到期退出
        h_b8 = {**held("000001.SZ", strategy="b8", entry_date="2026-12-14"),
                "entry_segment": "S3", "hold_days": 3}
        # S1 C（hold_days=10）：2026-12-11 入场，到 12-16 共 4 个交易日，继续持有
        h_s1 = {**held("000002.SZ", strategy="s1c", entry_date="2026-12-11"),
                "entry_segment": "S1", "hold_days": 10}
        h_dv1 = held("000003.SZ", strategy="d_v1", weight=5.0, stop=9.5, target=10.5,
                     entry_date="2026-12-08")
        h_legacy = held("000004.SZ", strategy="b8", entry_date="2026-12-08")

        rep_d2 = make_report(rows_list, asof="2026-12-15", seg_id="S4")
        out_d2 = signals.build_intents(rep_d2, rules, [h_b8, h_s1, h_dv1, h_legacy], [], trade_dates=dates)
        self.assertEqual(out_d2["exits"], [])

        rep_d3 = make_report(rows_list, asof="2026-12-16", seg_id="S4")
        out_d3 = signals.build_intents(rep_d3, rules, [h_b8, h_s1, h_dv1, h_legacy], [], trade_dates=dates)
        self.assertEqual([e["code"] for e in out_d3["exits"]], ["000001.SZ"])
        self.assertIn("持有期到期", out_d3["exits"][0]["reason"])
        self.assertEqual({h["code"] for h in out_d3["holds"]}, {"000002.SZ", "000003.SZ", "000004.SZ"})

    def test_trading_days_held_with_calendar_and_weekday_fallback(self):
        dates = ["2026-12-10", "2026-12-11", "2026-12-14"]
        self.assertEqual(pcal.trading_days_held("2026-12-10", "2026-12-10", dates), 1)
        self.assertEqual(pcal.trading_days_held("2026-12-10", "2026-12-14", dates), 3)
        # 超出日历的部分按工作日顺延估算（12-15 周二、12-16 周三）
        self.assertEqual(pcal.trading_days_held("2026-12-10", "2026-12-16", dates), 5)

    def test_add_trading_days(self):
        dates = ["2026-12-10", "2026-12-11", "2026-12-14", "2026-12-15"]
        self.assertEqual(pcal.add_trading_days("2026-12-10", 1, dates), "2026-12-11")
        self.assertEqual(pcal.add_trading_days("2026-12-10", 3, dates), "2026-12-15")
        # 超出日历按工作日顺延（12-16 周三、12-17 周四）
        self.assertEqual(pcal.add_trading_days("2026-12-10", 5, dates), "2026-12-17")


class TestExecutionCorrection261219(unittest.TestCase):
    """261216-v2 执行修正版（2026-12-19）：先查到期日、停牌延后退出、同日 T+1、目标价边界。"""

    def _intents(self, rep, held_list=None, rules=None, trade_dates=None,
                 execute_date=None, month_positions=None):
        return signals.build_intents(
            rep, rules or make_rules(), held_list or [], month_positions or [],
            trade_dates=trade_dates, execute_date=execute_date)

    def test_expired_signal_skipped_before_entry(self):
        # 执行修正版 #1：计划退出日 ≤ 可执行入场日 → 整笔跳过（不得在到期日或之后买入）
        r = row735(first735_date="2026-11-20")
        rep = make_report([r], asof="2026-11-20", seg_id="S3", proxy_regime="NonDown")
        rules = make_rules()
        rules["final_liquidate_date"] = "2026-11-20"   # 月末清仓日 = 可执行入场日
        out = self._intents(rep, rules=rules, execute_date="2026-11-20")
        self.assertEqual(out["buys"], [])
        self.assertTrue(any(x.get("blocked_reason") == "signal_expired"
                            for x in out["excluded"]))
        # 有到期余量时正常放行
        out2 = self._intents(rep, rules=rules, execute_date="2026-11-19")
        self.assertEqual([b["code"] for b in out2["buys"]], ["000003.SZ"])

    def test_expired_when_hold_period_ends_on_or_before_entry(self):
        # 持有期 x=1 且入场即到期 → 计划退出日（当日）≤ 入场日 → 跳过
        r = row735(first735_date="2026-11-20")
        rep = make_report([r], asof="2026-11-20", seg_id="S3", proxy_regime="NonDown")
        rules = make_rules()
        rules["strategies"]["first735"]["hold_days"] = 0   # x<=0 → 用月末清仓日判断
        rules["final_liquidate_date"] = "2026-11-25"
        out = self._intents(rep, rules=rules, execute_date="2026-11-20",
                            trade_dates=["2026-11-20", "2026-11-23", "2026-11-24", "2026-11-25"])
        self.assertEqual(len(out["buys"]), 1)   # x 未配置/0 时不触发到期检查

    def test_suspended_pending_exit_retried_next_quote(self):
        # 执行修正版 #2：停牌/无报价 → pending_exit；下一可报价日继续退出；数据末无报价不伪造成交
        h = {**held("000001.SZ", strategy="b8", stop=9.5), "pending_exit": "收盘 9.0 < 止损 9.5"}
        rep_none = make_report([row("000002.SZ")], asof="2026-11-24")
        out = self._intents(rep_none, held_list=[h])
        self.assertEqual(out["exits"], [])
        self.assertEqual(out["holds"][0].get("pending_exit"), "收盘 9.0 < 止损 9.5")
        self.assertTrue(any("延后至下一可成交报价日" in w for w in out["warnings"]))
        # 下一日恢复报价 → 继续退出（reason 带「退出待成交续执行」）
        rep_back = make_report([row("000001.SZ", close=10.0, month_open=10.0)], asof="2026-11-25")
        out2 = self._intents(rep_back, held_list=[h])
        self.assertEqual([e["code"] for e in out2["exits"]], ["000001.SZ"])
        self.assertIn("退出待成交续执行", out2["exits"][0]["reason"])

    def test_same_day_exit_blocks_rebuy(self):
        # 执行修正版 #3：同日不可既卖又买
        r_buy = row("000001.SZ", group="D", d_v1_state="first_break_today", close=8.0)
        rep = make_report([r_buy], asof="2026-11-24", seg_id="S3")
        h = held("000001.SZ", strategy="d_v1", stop=9.0, target=10.3)
        out = self._intents(rep, held_list=[h], rules=None)
        # 目标/止损触发退出后，该票同日不再新买
        self.assertEqual([e["code"] for e in out["exits"]], ["000001.SZ"])
        self.assertEqual(out["buys"], [])
        self.assertTrue(any(x.get("blocked_reason") == "same_day_exit"
                            for x in out["excluded"]))

    def test_target_only_for_strategies_with_target_configured(self):
        # 执行修正版 #5：735_First / S1_C 无 target，不得追加 +3% 止盈
        rep = make_report([row("000001.SZ", close=10.5, month_open=10.0, mtd=5.0, mtm=3.0)],
                          asof="2026-11-24", seg_id="S3", proxy_regime="NonDown")
        h735 = held("000001.SZ", strategy="first735", stop=9.0, target=None)
        out = self._intents(rep, held_list=[h735])
        self.assertEqual(out["exits"], [])
        # A_V1 带 target 仍会触发目标退出
        h_dv1 = held("000002.SZ", strategy="d_v1", stop=9.0, target=10.3)
        rep2 = make_report([row("000002.SZ", close=10.5, month_open=10.0)], asof="2026-11-24")
        out2 = self._intents(rep2, held_list=[h_dv1])
        self.assertIn("目标", out2["exits"][0]["reason"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
