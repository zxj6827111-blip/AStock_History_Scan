"""生存者多指标 API 单测：旧 MACD&MTM 向后兼容 + 双回踩只读接口。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

D = Path(__file__).resolve().parent.parent / "app"
if str(D) not in sys.path:
    sys.path.insert(0, str(D))

import survivor_api as S  # noqa: E402


class TestIndicatorApi(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.reports = self.dir / "reports"
        self.reports.mkdir(parents=True)
        self.dp = self.dir / "indicators" / "double_pullback" / "reports"
        self.dp.mkdir(parents=True)
        (self.reports / "survivor_2026-12-22_1500_PM.json").write_text(
            json.dumps({"asof_date": "2026-12-22", "schema": "survivor_report_v1",
                        "methodology_version": "261216-v2", "rows": []}), encoding="utf-8")
        (self.reports / "latest.json").write_text(
            json.dumps({"asof_date": "2026-12-22", "schema": "survivor_report_v1",
                        "methodology_version": "261216-v2", "rows": []}), encoding="utf-8")
        (self.reports / "latest.md").write_text("# MACD\n", encoding="utf-8")
        self._saved = S.SURVIVOR_DIR
        S.SURVIVOR_DIR = self.dir
        rep = {"schema": "double_pullback_daily_report_v1", "asof_date": "2026-12-22",
               "report_revision": "20261223-r2", "indicator_id": "double_pullback",
               "universe_count": 2, "status": "ok",
               "counts": {"new_warnings_today": 87, "observing": 144,
                          "first_rq_total": 7, "first_rq_main": 7, "first_rq_control": 0},
               "density": {"ok": True, "density": 0.086, "new_warnings_5d": 480,
                           "denominator": 5583, "threshold_count": 56},
               "groups": {"first_rq_main": [], "first_rq_control": [], "new_warnings": [],
                          "observing": [], "invalid_today": [], "expired_today": [],
                          "first_rq_pending": [], "filtered_today": []}}
        (self.dp / "double_pullback_2026-12-22.json").write_text(
            json.dumps(rep, ensure_ascii=False), encoding="utf-8")
        (self.dp / "latest.json").write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")
        (self.dp / "double_pullback_2026-12-22.md").write_text("# DP\n", encoding="utf-8")
        (self.dp / "latest.md").write_text("# DP\n", encoding="utf-8")
        vdir = self.dir / "indicators" / "double_pullback" / "data"
        vdir.mkdir(parents=True, exist_ok=True)
        (vdir / "versions.json").write_text(
            json.dumps({"report_revision": "20261223-r2"}), encoding="utf-8")
        diag = {"schema": "double_pullback_diagnosis_v1", "asof_date": "2026-12-22",
                "report_revision": "20261223-r2", "count": 2, "universe_count": 2,
                "stocks": {
                    "000001.SZ": {"name": "平安银行", "stage": "bottom_fail",
                                  "failed": ["l0_offset", "l0_near_60d_low"],
                                  "metrics": {"l0": 11.0, "l0_offset": 8}},
                    "600519.SH": {"name": "贵州茅台", "stage": "conditions_fail",
                                  "failed": ["vol_shrink_1_fail"], "metrics": {}},
                }}
        (self.dp / "diagnosis_2026-12-22.json").write_text(
            json.dumps(diag, ensure_ascii=False), encoding="utf-8")

    def tearDown(self):
        S.SURVIVOR_DIR = self._saved
        self._tmp.cleanup()

    def test_indicators_list(self):
        out = S.dispatch("/api/survivor/indicators", {})
        ids = [x["id"] for x in out["indicators"]]
        self.assertEqual(ids, ["macd_mtm", "double_pullback", "double_pullback_intraday"])
        self.assertEqual(out["default"], "macd_mtm")

    def test_legacy_default_unchanged(self):
        out = S.dispatch("/api/survivor/latest", {})
        self.assertEqual(out["asof_date"], "2026-12-22")
        self.assertEqual(out["schema"], "survivor_report_v1")
        out2 = S.dispatch("/api/survivor/latest", {"indicator": ["macd_mtm"]})
        self.assertEqual(out2["schema"], "survivor_report_v1")
        data, name = S.export_md({})
        self.assertEqual(name, "latest.md")
        self.assertIn(b"MACD", data)

    def test_double_pullback_latest_dates_slot_export(self):
        out = S.dispatch("/api/survivor/latest", {"indicator": ["double_pullback"]})
        self.assertEqual(out["indicator"], "double_pullback")
        self.assertEqual(out["counts"]["first_rq_main"], 7)
        dates = S.dispatch("/api/survivor/dates", {"indicator": ["double_pullback"]})
        self.assertEqual(dates["dates"], [{"date": "2026-12-22", "slots": 1}])
        slots = S.dispatch("/api/survivor/slots", {"indicator": ["double_pullback"],
                                                   "date": ["2026-12-22"]})
        self.assertEqual(slots["slots"][0]["session"], "PM")
        slot = S.dispatch("/api/survivor/slot", {"indicator": ["double_pullback"],
                                                 "date": ["2026-12-22"]})
        self.assertEqual(slot["asof_date"], "2026-12-22")
        data, name = S.export_md({"indicator": ["double_pullback"],
                                  "name": ["double_pullback_2026-12-22.md"]})
        self.assertEqual(name, "double_pullback_2026-12-22.md")
        self.assertIn("生存者日报｜底部红柱双回踩 2026-12-22".encode("utf-8"), data)
        self.assertIn("今日新增 B 预警：87 只".encode("utf-8"), data)
        # 越权文件名拒绝
        with self.assertRaises(S.SurvivorError):
            S.export_md({"indicator": ["double_pullback"], "name": ["../etc/passwd"]})

    def test_double_pullback_missing_slot_503(self):
        with self.assertRaises(S.SurvivorUnavailable):
            S.dispatch("/api/survivor/slot", {"indicator": ["double_pullback"],
                                              "date": ["2026-12-21"]})

    def test_stock_diagnosis_code_name_and_misses(self):
        out = S.dispatch("/api/survivor/stock",
                         {"indicator": ["double_pullback"], "code": ["000001"],
                          "date": ["2026-12-22"]})
        self.assertTrue(out["ok"])
        self.assertEqual(out["match"]["code"], "000001.SZ")
        self.assertEqual(out["match"]["failed"], ["l0_offset", "l0_near_60d_low"])
        # 中文名称子串
        out2 = S.dispatch("/api/survivor/stock",
                          {"indicator": ["double_pullback"], "code": ["茅台"],
                           "date": ["2026-12-22"]})
        self.assertEqual([m["code"] for m in out2["matches"]], ["600519.SH"])
        # 完全未命中
        out3 = S.dispatch("/api/survivor/stock",
                          {"indicator": ["double_pullback"], "code": ["999999"],
                           "date": ["2026-12-22"]})
        self.assertIsNone(out3["match"])
        self.assertEqual(out3["matches"], [])


    def test_double_pullback_rejects_invalid_calendar_date(self):
        for path, q in (
            ("/api/survivor/slot", {"date": ["2026-13-99"]}),
            ("/api/survivor/slots", {"date": ["2026-02-30"]}),
            ("/api/survivor/stock", {"code": ["000001"], "date": ["2026-13-99"]}),
        ):
            q = dict(q, indicator=["double_pullback"])
            with self.assertRaises(S.SurvivorError):
                S.dispatch(path, q)
        with self.assertRaises(S.SurvivorError):
            S.export_md({"indicator": ["double_pullback"],
                         "name": ["double_pullback_2026-13-99.md"]})
        # 即使共享目录缺失，非法日期/文件名也先返回参数错误（400），不是 503
        saved = S.SURVIVOR_DIR
        try:
            S.SURVIVOR_DIR = self.dir / "missing"
            with self.assertRaises(S.SurvivorError):
                S.export_md({"indicator": ["double_pullback"],
                             "name": ["double_pullback_2026-13-99.md"]})
            with self.assertRaises(S.SurvivorError):
                S.export_md({"indicator": ["double_pullback"], "name": ["../x.md"]})
            with self.assertRaises(S.SurvivorError):
                S.dispatch("/api/survivor/slot",
                           {"indicator": ["double_pullback"], "date": ["2026-13-99"]})
            with self.assertRaises(S.SurvivorError):
                S.dispatch("/api/survivor/stock",
                           {"indicator": ["double_pullback"],
                            "code": ["000001"], "date": ["2026-13-99"]})
        finally:
            S.SURVIVOR_DIR = saved

    def test_mixed_legacy_files_hidden_per_file(self):
        # 仅 latest.json/latest.md 为旧文件：latest 仍按最新合格日报返回，Markdown 绑定合格日报
        good_23 = {"schema": "double_pullback_daily_report_v1", "asof_date": "2026-12-23",
                   "report_revision": "20261223-r2", "indicator_id": "double_pullback",
                   "status": "ok", "universe_count": 2, "rules_version": "v",
                   "counts": {"new_warnings_today": 2},
                   "density": {"ok": False, "reason": "x"},
                   "data_source_note": "note",
                   "groups": {"first_rq_main": [], "first_rq_control": [],
                              "new_warnings": [], "observing": [], "invalid_today": [],
                              "expired_today": [], "first_rq_pending": [],
                              "filtered_today": []}}
        (self.dp / "double_pullback_2026-12-23.json").write_text(
            json.dumps(good_23, ensure_ascii=False), encoding="utf-8")
        (self.dp / "double_pullback_2026-12-23.md").write_text("# NEW23\n", encoding="utf-8")
        (self.dp / "latest.json").write_text(json.dumps(
            {"asof_date": "2026-12-22", "counts": {"new_warnings_today": 87}},
            ensure_ascii=False), encoding="utf-8")
        (self.dp / "latest.md").write_text("# OLD\n", encoding="utf-8")
        out = S.dispatch("/api/survivor/latest", {"indicator": ["double_pullback"]})
        self.assertEqual(out["asof_date"], "2026-12-23")
        self.assertEqual(out["counts"]["new_warnings_today"], 2)
        md, name = S.export_md({"indicator": ["double_pullback"], "name": ["latest.md"]})
        self.assertEqual(name, "latest.md")
        self.assertIn("底部红柱双回踩 2026-12-23".encode("utf-8"), md)
        self.assertIn("今日新增 B 预警：2 只".encode("utf-8"), md)
        self.assertNotIn(b"87", md)
        # 旧 md 文件即使仍在磁盘也不影响下载（以合格 JSON 重新渲染）
        self.assertNotIn(b"OLD", md)
        # 旧版无修订标记的按日报告与诊断均隐藏
        (self.dp / "double_pullback_2026-12-22.json").write_text(json.dumps(
            {"asof_date": "2026-12-22", "status": "ok", "counts": {"new_warnings_today": 87}},
            ensure_ascii=False), encoding="utf-8")
        dates = S.dispatch("/api/survivor/dates", {"indicator": ["double_pullback"]})
        self.assertEqual([d["date"] for d in dates["dates"]], ["2026-12-23"])
        with self.assertRaises(S.SurvivorUnavailable):
            S.dispatch("/api/survivor/slot", {"indicator": ["double_pullback"],
                                              "date": ["2026-12-22"]})
        with self.assertRaises(S.SurvivorUnavailable):
            S.export_md({"indicator": ["double_pullback"],
                         "name": ["double_pullback_2026-12-22.md"]})
        (self.dp / "diagnosis_2026-12-22.json").write_text(json.dumps(
            {"asof_date": "2026-12-22", "stocks": {"000001.SZ": {"stage": "invalid"}}},
            ensure_ascii=False), encoding="utf-8")
        # 旧诊断不被采用（服务器端现场重算或不可用，绝不返回旧 invalid）
        try:
            st = S.dispatch("/api/survivor/stock", {
                "indicator": ["double_pullback"], "code": ["000001"],
                "date": ["2026-12-22"]})
            self.assertNotEqual((st.get("match") or {}).get("stage"), "invalid")
        except S.SurvivorUnavailable:
            pass

    def test_stock_requires_valid_report_and_universe(self):
        # 缺少配对合格日报时，个股诊断不可用
        rp = self.dp / "double_pullback_2026-12-22.json"
        backup = rp.read_text(encoding="utf-8")
        rp.unlink()
        with self.assertRaises(S.SurvivorUnavailable):
            S.dispatch("/api/survivor/stock", {"indicator": ["double_pullback"],
                                              "code": ["000001"], "date": ["2026-12-22"]})
        rp.write_text(backup, encoding="utf-8")
        # 日报缺少有效在市数时，日报与个股诊断均不可用
        bad = json.loads(backup)
        bad.pop("universe_count", None)
        rp.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(S.SurvivorUnavailable):
            S.dispatch("/api/survivor/slot", {"indicator": ["double_pullback"],
                                              "date": ["2026-12-22"]})
        with self.assertRaises(S.SurvivorUnavailable):
            S.dispatch("/api/survivor/stock", {"indicator": ["double_pullback"],
                                              "code": ["000001"], "date": ["2026-12-22"]})

    def test_stock_requires_double_pullback(self):
        with self.assertRaises(S.SurvivorError):
            S.dispatch("/api/survivor/stock", {"code": ["000001"]})
        with self.assertRaises(S.SurvivorError):
            S.dispatch("/api/survivor/latest", {"indicator": ["unknown"]})


if __name__ == "__main__":
    unittest.main()


class TestIntradayIndicatorApi(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.reports = self.root / "intraday" / "reports"
        self.reports.mkdir(parents=True)
        self.env = mock.patch.dict(os.environ, {"BAZI_DP_INDICATOR_DIR": str(self.root)})
        self.env.start()
        pre = {
            "schema": "double_pullback_intraday_premarket_v1",
            "indicator_id": "double_pullback_intraday",
            "report_revision": "20261223-v2-r1",
            "asof_date": "2026-12-23", "session": "PREMARKET",
            "source_daily_date": "2026-12-22", "status": "ok",
            "rules_version": "20261223-v2", "generated_at_bjt": "x",
            "counts": {"candidates": 1, "monitorable": 1, "no_feasible_price": 0,
                       "no_volume_cap": 0, "data_pending": 0},
            "rows": [{"code": "603089.SH", "name": "正裕工业", "monitorable": True,
                      "warning_date": "2026-12-16", "remaining_days": 1,
                      "price_lower": 8.51, "price_upper": 8.65, "l2": 8.3,
                      "volume_cap_hands": 31543.689}],
        }
        snap = {
            "schema": "double_pullback_intraday_snapshot_v1",
            "indicator_id": "double_pullback_intraday",
            "report_revision": "20261223-v2-r1",
            "asof_date": "2026-12-23", "asof_time": "10:00", "status": "ok",
            "rules_version": "20261223-v2", "generated_at_bjt": "x",
            "counts": {"total": 1, "monitorable": 1, "A": 0, "D": 0, "B": 1,
                       "C": 0, "pending": 0, "E": 0, "grade_changes": 0},
            "rows": [{"code": "603089.SH", "name": "正裕工业", "grade": "B",
                      "grade_change": "首次", "close": 8.56,
                      "price_lower": 8.51, "price_upper": 8.65,
                      "volume_cap_hands": 1000.0, "cum_volume_hands": 100.0,
                      "risk_reasons": [], "missing_items": ["预计全天量待估"],
                      "next_check": "列出缺项，下一根复查"}],
        }
        (self.reports / "premarket_2026-12-23.json").write_text(
            json.dumps(pre, ensure_ascii=False), encoding="utf-8")
        (self.reports / "snapshot_2026-12-23_1000.json").write_text(
            json.dumps(snap, ensure_ascii=False), encoding="utf-8")
        (self.reports / "latest.json").write_text(
            json.dumps(snap, ensure_ascii=False), encoding="utf-8")

    def tearDown(self):
        self.env.stop()
        self._tmp.cleanup()

    def test_dates_slots_latest_slot_export_stock(self):
        q = {"indicator": ["double_pullback_intraday"]}
        dates = S.dispatch("/api/survivor/dates", q)
        self.assertEqual(dates["dates"], [{"date": "2026-12-23", "slots": 2}])
        slots = S.dispatch("/api/survivor/slots", {**q, "date": ["2026-12-23"]})
        self.assertEqual([x["slot"] for x in slots["slots"]], ["PRE", "1000"])
        latest = S.dispatch("/api/survivor/latest", q)
        self.assertEqual(latest["asof_time"], "10:00")
        pre = S.dispatch("/api/survivor/slot", {**q, "date": ["2026-12-23"],
                                               "slot": ["PRE"]})
        self.assertEqual(pre["counts"]["monitorable"], 1)
        snap = S.dispatch("/api/survivor/slot", {**q, "date": ["2026-12-23"],
                                                "slot": ["10:00"]})
        self.assertEqual(snap["rows"][0]["grade"], "B")
        md, name = S.export_md({**q, "name": ["premarket_2026-12-23.md"]})
        self.assertEqual(name, "premarket_2026-12-23.md")
        from double_pullback import intraday as I
        self.assertEqual(md.decode("utf-8"), I.render_premarket_markdown(pre))
        md2, _ = S.export_md({**q, "name": ["snapshot_2026-12-23_1000.md"]})
        self.assertEqual(md2.decode("utf-8"), I.render_snapshot_markdown(snap))
        st = S.dispatch("/api/survivor/stock", {**q, "date": ["2026-12-23"],
                                                "slot": ["1000"], "code": ["603089"]})
        self.assertEqual(st["match"]["grade"], "B")

    def test_old_missing_revision_hidden(self):
        bad = json.loads((self.reports / "snapshot_2026-12-23_1000.json")
                         .read_text(encoding="utf-8"))
        bad.pop("report_revision")
        (self.reports / "snapshot_2026-12-23_1000.json").write_text(
            json.dumps(bad, ensure_ascii=False), encoding="utf-8")
        q = {"indicator": ["double_pullback_intraday"]}
        dates = S.dispatch("/api/survivor/dates", q)
        self.assertEqual(dates["dates"], [{"date": "2026-12-23", "slots": 1}])
        with self.assertRaises(S.SurvivorUnavailable):
            S.dispatch("/api/survivor/slot", {**q, "date": ["2026-12-23"],
                                              "slot": ["1000"]})
        with self.assertRaises(S.SurvivorError):
            S.dispatch("/api/survivor/slot", {**q, "date": ["2026-12-23"],
                                              "slot": ["99:99"]})
