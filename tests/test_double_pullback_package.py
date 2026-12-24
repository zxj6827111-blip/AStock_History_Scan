"""客户机更新包：双回踩报告日期校验（过期报告不得冒充当日结果）。"""
from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
BUP_PATH = REPO.parent / "scripts" / "build_update_package.py"


def _load_bup():
    spec = importlib.util.spec_from_file_location("dp_bup_under_test", BUP_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class TestDoublePullbackPackage(unittest.TestCase):
    def setUp(self):
        self._saved = os.environ.get("BAZI_DP_PACKAGE")
        os.environ["BAZI_DP_PACKAGE"] = "1"
        self.B = _load_bup()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        d = self.root / "survivor_report_v1/indicators/double_pullback/reports"
        d.mkdir(parents=True)
        self.d = d
        good = {"schema": "double_pullback_daily_report_v1", "asof_date": "2026-12-22",
                "status": "ok", "report_revision": "20261223-r2",
                "indicator_id": "double_pullback",
                "universe_count": 1, "counts": {"new_warnings_today": 11},
                "groups": {"new_warnings": [], "observing": [], "first_rq_main": [],
                           "first_rq_control": [], "first_rq_pending": [],
                           "invalid_today": [], "expired_today": [], "filtered_today": []},
                "density": {"ok": False, "reason": "x"}, "data_source_note": "note"}
        (d / "double_pullback_2026-12-22.json").write_text(
            json.dumps(good, ensure_ascii=False), encoding="utf-8")
        (d / "double_pullback_2026-12-22.md").write_text("m22", encoding="utf-8")
        diag = {"schema": "double_pullback_diagnosis_v1", "asof_date": "2026-12-22",
                "report_revision": "20261223-r2", "count": 1, "universe_count": 1,
                "stocks": {"000001.SZ": {"stage": "bottom_fail"}}}
        (d / "diagnosis_2026-12-22.json").write_text(
            json.dumps(diag, ensure_ascii=False), encoding="utf-8")
        (d / "latest.json").write_text(json.dumps(good, ensure_ascii=False), encoding="utf-8")
        (d / "latest.md").write_text("m22", encoding="utf-8")
        v = self.root / "survivor_report_v1/indicators/double_pullback/data/versions.json"
        v.parent.mkdir(parents=True)
        v.write_text(json.dumps({"report_revision": "20261223-r2"}), encoding="utf-8")

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("BAZI_DP_PACKAGE", None)
        else:
            os.environ["BAZI_DP_PACKAGE"] = self._saved
        self._tmp.cleanup()

    def test_default_disabled_for_client_rollout(self):
        os.environ.pop("BAZI_DP_PACKAGE", None)
        st = self.B.double_pullback_status(self.root, "2026-12-22")
        self.assertEqual(st["status"], "disabled")
        self.assertFalse(st["included"])
        self.assertEqual(self.B.double_pullback_files(self.root, "2026-12-22"), [])

    def test_current_date_included(self):
        st = self.B.double_pullback_status(self.root, "2026-12-22")
        self.assertEqual(st["status"], "current")
        self.assertTrue(st["included"])
        files = self.B.double_pullback_files(self.root, "2026-12-22")
        self.assertIn("survivor_report_v1/indicators/double_pullback/reports/"
                      "double_pullback_2026-12-22.json", files)
        self.assertTrue(any(f.endswith("latest.json") for f in files))

    def test_stale_date_excluded_and_marked(self):
        # 包日期 12-23 但双回踩最新仍为 12-22：不得把旧报告打进 12-23 当日包
        st = self.B.double_pullback_status(self.root, "2026-12-23")
        self.assertEqual(st["status"], "stale")
        self.assertFalse(st["included"])
        self.assertEqual(st["latest_date"], "2026-12-22")
        self.assertIn("剔除", st["note"])
        self.assertEqual(self.B.double_pullback_files(self.root, "2026-12-23"), [])

    def test_target_exists_but_latest_is_old_rejected(self):
        # 目标报告文件存在但 latest.json 还停在 12-22：仍视为过期，拒绝打包
        (self.d / "double_pullback_2026-12-23.json").write_text(
            json.dumps({"asof_date": "2026-12-23", "status": "ok",
                        "report_revision": "20261223-r2",
                        "indicator_id": "double_pullback", "universe_count": 1}),
            encoding="utf-8")
        st = self.B.double_pullback_status(self.root, "2026-12-23")
        self.assertEqual(st["status"], "stale")
        self.assertFalse(st["included"])
        self.assertIn("latest.json", st["note"])
        self.assertEqual(self.B.double_pullback_files(self.root, "2026-12-23"), [])

    def test_target_report_date_mismatch_rejected(self):
        (self.d / "double_pullback_2026-12-23.json").write_text(
            json.dumps({"asof_date": "2026-12-22", "status": "ok",
                        "report_revision": "20261223-r2"}), encoding="utf-8")
        (self.d / "latest.json").write_text(
            json.dumps({"asof_date": "2026-12-23", "status": "ok",
                        "report_revision": "20261223-r2",
                        "indicator_id": "double_pullback", "universe_count": 1}),
            encoding="utf-8")
        st = self.B.double_pullback_status(self.root, "2026-12-23")
        self.assertEqual(st["status"], "stale")
        self.assertFalse(st["included"])
        self.assertEqual(self.B.double_pullback_files(self.root, "2026-12-23"), [])

    def test_mixed_legacy_diagnosis_rejected(self):
        (self.d / "diagnosis_2026-12-22.json").write_text(json.dumps(
            {"asof_date": "2026-12-22", "stocks": {"000001.SZ": {"stage": "invalid"}}}),
            encoding="utf-8")
        st = self.B.double_pullback_status(self.root, "2026-12-22")
        self.assertEqual(st["status"], "invalid")
        self.assertFalse(st["included"])
        self.assertTrue(any("diagnosis_2026-12-22.json" in x
                            for x in st.get("invalid_files", [])))
        self.assertEqual(self.B.double_pullback_files(self.root, "2026-12-22"), [])

    def test_mixed_legacy_report_in_recent_window_rejected(self):
        old = {"asof_date": "2026-12-21", "status": "ok"}
        (self.d / "double_pullback_2026-12-21.json").write_text(
            json.dumps(old), encoding="utf-8")
        (self.d / "double_pullback_2026-12-21.md").write_text("old", encoding="utf-8")
        st = self.B.double_pullback_status(self.root, "2026-12-22")
        self.assertEqual(st["status"], "invalid")
        self.assertFalse(st["included"])
        self.assertEqual(self.B.double_pullback_files(self.root, "2026-12-22"), [])

    def test_latest_markdown_is_corrected_but_content_mismatch_rejected(self):
        (self.d / "latest.md").write_text("other", encoding="utf-8")
        st = self.B.double_pullback_status(self.root, "2026-12-22")
        self.assertEqual(st["status"], "current")
        self.assertTrue(st["included"])
        self.assertIn("今日新增 B 预警：11 只",
                      (self.d / "latest.md").read_text(encoding="utf-8"))
        # latest.json 内容与目标日不一致同样拒绝
        bad_latest = {"asof_date": "2026-12-22", "status": "ok",
                      "report_revision": "20261223-r2", "counts": {"x": 1}}
        (self.d / "latest.json").write_text(json.dumps(bad_latest), encoding="utf-8")
        st = self.B.double_pullback_status(self.root, "2026-12-22")
        self.assertEqual(st["status"], "invalid")
        self.assertFalse(st["included"])

    def test_old_markdown_is_corrected_from_valid_json(self):
        old_md = "# 生存者日报｜底部红柱双回踩 2026-12-22\n\n- 今日新增 B 预警：87 只\n"
        (self.d / "double_pullback_2026-12-22.md").write_text(old_md, encoding="utf-8")
        st = self.B.double_pullback_status(self.root, "2026-12-22")
        self.assertEqual(st["status"], "current")
        self.assertTrue(st["included"])
        files = self.B.double_pullback_files(self.root, "2026-12-22")
        self.assertEqual(len(files), 6)
        md = (self.d / "double_pullback_2026-12-22.md").read_text(encoding="utf-8")
        self.assertIn("今日新增 B 预警：11 只", md)
        self.assertNotIn("87", md)
        lm = (self.d / "latest.md").read_text(encoding="utf-8")
        self.assertEqual(lm, md)

    def test_missing_diagnosis_rejected(self):
        (self.d / "diagnosis_2026-12-22.json").unlink()
        st = self.B.double_pullback_status(self.root, "2026-12-22")
        self.assertEqual(st["status"], "invalid")
        self.assertFalse(st["included"])
        self.assertEqual(self.B.double_pullback_files(self.root, "2026-12-22"), [])

    def test_diagnosis_missing_count_or_universe_mismatch_rejected(self):
        dg = json.loads((self.d / "diagnosis_2026-12-22.json").read_text(encoding="utf-8"))
        del dg["count"]
        (self.d / "diagnosis_2026-12-22.json").write_text(json.dumps(dg), encoding="utf-8")
        self.assertEqual(self.B.double_pullback_status(self.root, "2026-12-22")["status"],
                         "invalid")
        dg = json.loads((self.d / "diagnosis_2026-12-22.json").read_text(encoding="utf-8")) \
            if False else {"asof_date": "2026-12-22", "report_revision": "20261223-r2",
                           "count": 1, "universe_count": 2,
                           "stocks": {"000001.SZ": {"stage": "bottom_fail"}}}
        (self.d / "diagnosis_2026-12-22.json").write_text(json.dumps(dg), encoding="utf-8")
        self.assertEqual(self.B.double_pullback_status(self.root, "2026-12-22")["status"],
                         "invalid")

    def test_missing_all(self):
        empty = self.root / "empty"
        empty.mkdir()
        st = self.B.double_pullback_status(empty, "2026-12-23")
        self.assertEqual(st["status"], "missing")
        self.assertFalse(st["included"])
        self.assertEqual(self.B.double_pullback_files(empty, "2026-12-23"), [])


if __name__ == "__main__":
    unittest.main()
