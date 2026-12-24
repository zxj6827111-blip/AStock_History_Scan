"""双回踩飞书卡片与推送去重单测（不联网、不写真实状态）。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
APP = REPO / "app"
OUTER = REPO.parent
SCRIPTS = OUTER / "survivor_report_v1" / "scripts"
for p in (str(APP), str(SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

from double_pullback import feishu as F  # noqa: E402


def _rep(**kw):
    base = {
        "schema": "double_pullback_daily_report_v1", "asof_date": "2026-12-22",
        "status": "ok", "universe_count": 5583,
        "counts": {"new_warnings_today": 0, "observing": 0, "first_rq_total": 0,
                   "first_rq_main": 0, "first_rq_control": 0},
        "density": {"ok": True, "density": 0.0, "new_warnings_5d": 0,
                    "denominator": 5583, "threshold_count": 56},
        "groups": {"first_rq_main": [], "first_rq_control": [], "new_warnings": [],
                   "observing": [], "invalid_today": [], "expired_today": [],
                   "first_rq_pending": [], "filtered_today": []},
    }
    for k, v in kw.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            base[k] = {**base[k], **v}
        else:
            base[k] = v
    return base


class TestCards(unittest.TestCase):
    def test_zero_hit_still_builds_blue_card(self):
        payload, color = F.build_report_card(_rep(), "https://astock.example")
        self.assertEqual(color, "blue")
        card = payload["card"]
        title = card["header"]["title"]["content"]
        self.assertIn("生存者报告", title)
        self.assertIn("【底部红柱双回踩】", title)
        self.assertIn("日终", title)
        content = card["elements"][0]["text"]["content"]
        self.assertIn("全市场扫描 5,583 只", content)
        self.assertIn("零命中", content)
        # 按钮指向双回踩标签页 + 日期
        btn = card["elements"][-1]["actions"][0]
        self.assertEqual(btn["url"],
                         "https://astock.example/survivor?indicator=double_pullback&date=2026-12-22")

    def test_main_group_red_and_lists_names(self):
        rep = _rep(groups={"first_rq_main": [
            {"code": "000001.SZ", "name": "平安银行"},
            {"code": "600519.SH", "name": "贵州茅台"}],
            "new_warnings": [{"code": "000002.SZ", "name": "万科A"}],
            "first_rq_control": [{"code": "000003.SZ", "name": "国华退"}]})
        payload, color = F.build_report_card(rep)
        self.assertEqual(color, "red")
        content = payload["card"]["elements"][0]["text"]["content"]
        self.assertIn("首次 RQ 主组　2 只", content)
        self.assertIn("平安银行（000001.SZ）", content)
        self.assertIn("今日新增 B 预警　1 只", content)
        # 无 public_base 不加按钮
        self.assertEqual(len(payload["card"]["elements"]), 1)

    def test_control_or_warning_orange(self):
        rep = _rep(groups={"new_warnings": [{"code": "000001.SZ", "name": "平安银行"}]})
        _, color = F.build_report_card(rep)
        self.assertEqual(color, "orange")
        rep2 = _rep(groups={"first_rq_control": [{"code": "000001.SZ", "name": "X"}]})
        _, color2 = F.build_report_card(rep2)
        self.assertEqual(color2, "orange")

    def test_failure_card_red_with_keyword(self):
        payload, color = F.build_failure_card("2026-12-22", "数据不完整", "2026-12-22 19:10:00")
        self.assertEqual(color, "red")
        title = payload["card"]["header"]["title"]["content"]
        self.assertIn("生存者报告", title)
        self.assertIn("【底部红柱双回踩】", title)
        self.assertIn("生成失败", title)
        content = payload["card"]["elements"][0]["text"]["content"]
        self.assertIn("数据不完整", content)


class TestPushEntryDedupe(unittest.TestCase):
    def setUp(self):
        import sr_feishu_push as P
        self.P = P
        self._tmp = tempfile.TemporaryDirectory()
        self.rep_path = Path(self._tmp.name) / "double_pullback_2026-12-22.json"
        self.rep_path.write_text(json.dumps(_rep(), ensure_ascii=False), encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def _args(self, **kw):
        base = dict(report="", trigger="PM", built_at="", failure=False, error="",
                    indicator="", enqueue_only=False, drain=False, resend="", dry_run=False)
        base.update(kw)
        return SimpleNamespace(**base)

    def test_event_id_per_indicator_and_trade_date(self):
        e1 = self.P._make_entry(self._args(indicator="double_pullback",
                                           report=str(self.rep_path), built_at="2026-12-22"))
        self.assertEqual(e1["event_id"], "report:double_pullback:2026-12-22")
        self.assertEqual(e1["indicator"], "double_pullback")
        self.assertEqual(e1["indicator_date"], "2026-12-22")
        # 同一天重复生成/重启：event_id 不变 → journal 合并去重
        e2 = self.P._make_entry(self._args(indicator="double_pullback",
                                           report=str(self.rep_path), built_at="2026-12-22"))
        state = {"events": {}}
        added1, _, _ = self.P._merge_journal(state, [json.dumps(e1, ensure_ascii=False)])
        added2, dup, _ = self.P._merge_journal(state, [json.dumps(e2, ensure_ascii=False)])
        self.assertEqual((added1, added2, dup), (1, 0, 1))
        self.assertEqual(list(state["events"])[0], "report:double_pullback:2026-12-22")
        self.assertEqual(state["events"]["report:double_pullback:2026-12-22"]["indicator"],
                         "double_pullback")
        # 历史补算另一交易日是不同事件
        e3 = self.P._make_entry(self._args(indicator="double_pullback",
                                           report="/tmp/double_pullback_2026-12-21.json",
                                           built_at="2026-12-21"))
        self.assertEqual(e3["event_id"], "report:double_pullback:2026-12-21")

    def test_failure_event_id_distinct_from_report(self):
        ef = self.P._make_entry(self._args(indicator="double_pullback", failure=True,
                                           built_at="2026-12-22", error="boom"))
        self.assertEqual(ef["event_id"], "failure:double_pullback:2026-12-22")
        self.assertEqual(ef["indicator"], "double_pullback")
        self.assertEqual(ef["indicator_date"], "2026-12-22")

    def test_old_events_unchanged(self):
        e = self.P._make_entry(self._args(report="/x/survivor_2026-12-22_1500_PM.json",
                                          built_at="2026-12-22T15:05"))
        self.assertEqual(e["event_id"], "report:survivor_2026-12-22_1500_PM:2026-12-22T15:05")
        self.assertNotIn("indicator", e)

    def test_payload_for_dp_event(self):
        ev = {"kind": "report", "indicator": "double_pullback",
              "indicator_date": "2026-12-22", "report_path": str(self.rep_path),
              "enqueued_at": "2026-12-22T19:10:00+08:00"}
        payload = self.P._payload_for_event(ev, {"public_report_url": "https://x.example"})
        self.assertIsNotNone(payload)
        self.assertEqual(payload["msg_type"], "interactive")
        self.assertIn("底部红柱双回踩",
                      payload["card"]["header"]["title"]["content"])
        evf = {"kind": "failure", "indicator": "double_pullback",
               "indicator_date": "2026-12-22", "error_text": "超时",
               "enqueued_at": "2026-12-22T19:10:00+08:00"}
        payload2 = self.P._payload_for_event(evf, {})
        self.assertEqual(payload2["card"]["header"]["template"], "red")
        self.assertIn("超时", payload2["card"]["elements"][0]["text"]["content"])


if __name__ == "__main__":
    unittest.main()
