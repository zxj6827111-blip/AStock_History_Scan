"""客户机更新器容错回归：白名单外/越界条目跳过、不中断整包（2026-11-20）。

背景：发布端新增页面数据（如 survivor_report_v1/reports/）时，旧客户机不能因此
整包拒收、连数据都停更——更新器逐条目跳过不认识/越界的条目即可，安全边界不变
（从不向允许目录外写文件）。新老客户机可并存，无更新时限。

跑法：python3 -m unittest -v tests.test_client_update_skip（在 tengod 根目录）
"""
import importlib.util
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

CU = Path(__file__).resolve().parent.parent / "tools" / "client_update.py"


def _load():
    spec = importlib.util.spec_from_file_location("client_update_under_test", CU)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestApplyPackageSkip(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "root"
        self.root.mkdir()
        self.zip = Path(self._tmp.name) / "update_20261120.zip"
        with zipfile.ZipFile(self.zip, "w") as zf:
            zf.writestr("source_input/live/current_month.sqlite", b"db")
            zf.writestr("survivor_report_v1/reports/latest.json", b"{}")
            zf.writestr("future_feature_v1/data/x.json", b"{}")
            zf.writestr("../evil.txt", b"x")
            zf.writestr("/etc/evil.txt", b"x")

    def tearDown(self):
        self._tmp.cleanup()

    def test_new_client_applies_known_and_skips_unknown(self):
        cu = _load()
        count, skipped = cu.apply_package(self.root, self.zip, "2026-11-20")
        self.assertEqual(count, 2)              # 当月层 + 生存者报告
        self.assertEqual(len(skipped), 3)       # 未知目录 + 两个越界
        self.assertTrue((self.root / "survivor_report_v1/reports/latest.json").is_file())
        self.assertFalse((self.root.parent / "evil.txt").exists())
        self.assertFalse((Path("/etc/evil.txt")).exists())

    def test_old_whitelist_still_updates_data(self):
        """旧客户机（白名单还没有 survivor）遇到带报告的新包：数据照常更新，不报错。"""
        cu = _load()
        cu.ALLOWED_PREFIXES = tuple(p for p in cu.ALLOWED_PREFIXES
                                    if "survivor" not in p)
        count, skipped = cu.apply_package(self.root, self.zip, "2026-11-20")
        self.assertEqual(count, 1)              # 数据文件照常落地
        self.assertFalse((self.root / "survivor_report_v1").exists())
        self.assertTrue(skipped)


class TestLegacyDoublePullbackQuarantine(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "root"
        self.root.mkdir()
        self.cu = _load()

    def tearDown(self):
        self._tmp.cleanup()

    def _legacy_zip(self) -> Path:
        p = Path(self._tmp.name) / "old_20261223.zip"
        dp = "survivor_report_v1/indicators/double_pullback"
        with zipfile.ZipFile(p, "w") as zf:
            zf.writestr(f"{dp}/reports/double_pullback_2026-12-22.json",
                        json.dumps({"asof_date": "2026-12-22",
                                    "counts": {"new_warnings_today": 87}}))
            zf.writestr(f"{dp}/reports/latest.json",
                        json.dumps({"asof_date": "2026-12-22"}))
            zf.writestr(f"{dp}/data/versions.json", "{}")
            zf.writestr("source_input/live/current_month.sqlite", b"db")
        return p

    def _clean_zip(self) -> Path:
        p = Path(self._tmp.name) / "clean_20261223.zip"
        with zipfile.ZipFile(p, "w") as zf:
            zf.writestr("source_input/live/current_month.sqlite", b"db2")
        return p

    def test_old_package_then_clean_package_hides_legacy_report_keep_original(self):
        old = self._legacy_zip()
        count, _skipped = self.cu.apply_package(self.root, old, "2026-12-23")
        self.assertGreaterEqual(count, 1)
        active = self.root / "survivor_report_v1/indicators/double_pullback"
        self.assertFalse((active / "reports/latest.json").exists())
        qdir = self.root / "survivor_report_v1/indicators/_quarantine_bad_dp/20261223"
        self.assertTrue(qdir.is_dir())
        moved = list(qdir.rglob("double_pullback_2026-12-22.json"))
        self.assertEqual(len(moved), 1)
        self.assertEqual(json.loads(moved[0].read_text(encoding="utf-8"))
                         ["counts"]["new_warnings_today"], 87)
        # 新干净包（无双回踩文件）不会再暴露旧报告
        self.cu.apply_package(self.root, self._clean_zip(), "2026-12-23")
        self.assertFalse((active / "reports/latest.json").exists())

    def _seed_mixed_tree(self):
        dp = "survivor_report_v1/indicators/double_pullback/reports"
        reports = self.root / dp
        reports.mkdir(parents=True, exist_ok=True)
        rep22 = {"asof_date": "2026-12-22", "status": "ok",
                 "report_revision": "20261223-r2", "indicator_id": "double_pullback",
                 "universe_count": 1, "counts": {"new_warnings_today": 11}}
        rep23 = {"asof_date": "2026-12-23", "status": "ok",
                 "report_revision": "20261223-r2", "indicator_id": "double_pullback",
                 "universe_count": 1, "counts": {"new_warnings_today": 2}}
        (reports / "double_pullback_2026-12-22.json").write_text(
            json.dumps(rep22), encoding="utf-8")
        (reports / "double_pullback_2026-12-22.md").write_text("new22", encoding="utf-8")
        (reports / "double_pullback_2026-12-23.json").write_text(
            json.dumps(rep23), encoding="utf-8")
        (reports / "double_pullback_2026-12-23.md").write_text("new23", encoding="utf-8")
        diag = {"asof_date": "2026-12-22", "report_revision": "20261223-r2",
                "count": 1, "universe_count": 1,
                "stocks": {"600792.SH": {"stage": "bottom_fail"}}}
        (reports / "diagnosis_2026-12-22.json").write_text(json.dumps(diag), encoding="utf-8")
        (reports / "latest.json").write_text(json.dumps(rep23), encoding="utf-8")
        (reports / "latest.md").write_text("new23", encoding="utf-8")
        return reports

    def test_mixed_legacy_diag_latest_and_day_files_quarantined_per_file(self):
        reports = self._seed_mixed_tree()
        old_diag = {"asof_date": "2026-12-22",
                    "stocks": {"600792.SH": {"stage": "invalid"}}}
        (reports / "diagnosis_2026-12-22.json").write_text(
            json.dumps(old_diag), encoding="utf-8")
        (reports / "latest.json").write_text(json.dumps(
            {"asof_date": "2026-12-22", "counts": {"new_warnings_today": 87}}),
            encoding="utf-8")
        (reports / "latest.md").write_text("old87", encoding="utf-8")
        (reports / "double_pullback_2026-12-22.json").write_text(json.dumps(
            {"asof_date": "2026-12-22", "counts": {"new_warnings_today": 87}}),
            encoding="utf-8")
        (reports / "double_pullback_2026-12-22.md").write_text("old22", encoding="utf-8")
        self.cu.apply_package(self.root, self._clean_zip(), "2026-12-23")
        active = reports
        # 合格 r2 文件保留
        self.assertTrue((active / "double_pullback_2026-12-23.json").is_file())
        self.assertEqual(json.loads((active / "double_pullback_2026-12-23.json")
                                    .read_text(encoding="utf-8"))
                         ["counts"]["new_warnings_today"], 2)
        # 不合格 JSON/诊断移出活动目录；旧 Markdown 隔离原件后按合格 JSON 自动纠正
        for name in ("latest.json", "double_pullback_2026-12-22.json",
                     "double_pullback_2026-12-22.md", "diagnosis_2026-12-22.json"):
            self.assertFalse((active / name).exists(), name)
        self.assertTrue((active / "latest.md").is_file())
        self.assertTrue((active / "double_pullback_2026-12-23.md").is_file())
        self.assertIn("今日新增 B 预警：2 只",
                      (active / "latest.md").read_text(encoding="utf-8"))
        q = self.root / "survivor_report_v1/indicators/_quarantine_bad_dp"
        qfiles = {p.name: p for p in q.rglob("*") if p.is_file()}
        self.assertIn("latest.json", qfiles)
        self.assertEqual(json.loads(qfiles["diagnosis_2026-12-22.json"]
                                    .read_text(encoding="utf-8"))
                         ["stocks"]["600792.SH"]["stage"], "invalid")
        self.assertEqual(json.loads(qfiles["latest.json"].read_text(encoding="utf-8"))
                         ["counts"]["new_warnings_today"], 87)
        self.assertEqual(qfiles["double_pullback_2026-12-22.md"].read_text(
            encoding="utf-8"), "old22")
        self.assertEqual(qfiles["latest.md"].read_text(encoding="utf-8"), "old87")

    def test_current_revision_report_not_quarantined(self):
        p = Path(self._tmp.name) / "current.zip"
        dp = "survivor_report_v1/indicators/double_pullback/reports"
        rep = {"asof_date": "2026-12-23", "report_revision": "20261223-r2",
               "indicator_id": "double_pullback", "universe_count": 1,
               "status": "ok"}
        with zipfile.ZipFile(p, "w") as zf:
            zf.writestr(f"{dp}/double_pullback_2026-12-23.json", json.dumps(rep))
            zf.writestr(f"{dp}/latest.json", json.dumps(rep))
            zf.writestr("source_input/live/current_month.sqlite", b"db")
        self.cu.apply_package(self.root, p, "2026-12-23")
        active = self.root / dp
        self.assertTrue((active / "latest.json").is_file())
        self.assertTrue((active / "latest.md").is_file())
        self.assertTrue((active / "double_pullback_2026-12-23.md").is_file())
        self.assertFalse((self.root / "survivor_report_v1/indicators/_quarantine_bad_dp").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
