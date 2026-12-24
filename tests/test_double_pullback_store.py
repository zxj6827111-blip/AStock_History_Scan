"""数据底座辅助件单测：年度包选择、跨年合并、就绪快照冻结。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

D = Path(__file__).resolve().parent.parent / "app"
if str(D) not in sys.path:
    sys.path.insert(0, str(D))

from double_pullback import store as S  # noqa: E402


class TestYearZipSelection(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.live = self.root / "live"
        self.formal = self.root / "formal"
        self.live.mkdir()
        self.formal.mkdir()
        self._saved = (S.C.LIVE_ZIP_DIR, S.C.YEAR_ZIP_DIR, S.READINESS_DIR)
        S.C.LIVE_ZIP_DIR = self.live
        S.C.YEAR_ZIP_DIR = self.formal
        S.READINESS_DIR = self.root / "readiness"

    def tearDown(self):
        S.C.LIVE_ZIP_DIR, S.C.YEAR_ZIP_DIR, S.READINESS_DIR = self._saved
        self._tmp.cleanup()

    def test_prefers_live_then_formal_and_no_hardcoded_year(self):
        (self.live / "2027.zip").write_bytes(b"live")
        (self.formal / "2027.zip").write_bytes(b"formal")
        (self.formal / "2026.zip").write_bytes(b"formal2026")
        self.assertEqual(S._zip_for_year(2027), self.live / "2027.zip")
        self.assertEqual(S._zip_for_year(2026), self.formal / "2026.zip")
        self.assertIsNone(S._zip_for_year(2028))
        self.assertEqual(S._available_zip_years(), [2026, 2027])

    def test_consolidate_multiple_years_cross_year(self):
        def _mkzip(path, rows):
            with zipfile.ZipFile(path, "w") as zf:
                body = S.CSV_HEADER + "\n" + "\n".join(rows) + "\n"
                zf.writestr("2026/000001.SZ.csv", body)

        def _row(code, d):
            cols = [""] * 26
            cols[0], cols[1] = code, d
            for i in range(2, 26):
                cols[i] = "1"
            return ",".join(cols)

        _mkzip(self.formal / "2026.zip", [_row("000001.SZ", "2026-12-31")])
        _mkzip(self.live / "2027.zip", [_row("000001.SZ", "2027-01-04")])
        out = self.root / "merged.csv"
        n = S._consolidate_years_csv(out, [2026, 2027])
        self.assertEqual(n, 2)
        txt = out.read_text(encoding="utf-8")
        self.assertIn("2026-12-31", txt)
        self.assertIn("2027-01-04", txt)

    def test_readiness_snapshot_bound_to_date(self):
        ready = {"created_at": "x",
                 "daily": {"latest_trade_date": "2027-01-04",
                           "symbols_on_target_date": 5500},
                 "index": {"hollow_symbols": ["920001"]}}
        (self.live / "nightly_data_ready.json").write_text(
            json.dumps(ready), encoding="utf-8")
        path = S.freeze_readiness("2027-01-04")
        self.assertTrue(path and Path(path).is_file())
        self.assertEqual(S.load_readiness("2027-01-04")["daily"]["symbols_on_target_date"], 5500)
        # 日期不匹配不冻结
        self.assertEqual(S.freeze_readiness("2027-01-05"), "")
        self.assertEqual(S.load_readiness("2027-01-05"), {})


class TestStrictHealth(unittest.TestCase):
    def _con(self, path):
        try:
            import duckdb
        except ImportError:
            self.skipTest("duckdb 不可用（健康检查单测需要 quality-py311 环境）")
        con = duckdb.connect(str(path))
        S._create_schema(con)
        con.execute("INSERT INTO calendar VALUES ('2027-01-04')")
        con.execute("INSERT INTO securities VALUES ('000001.SZ','A','2020-01-01',NULL,'SZ','L')")
        con.execute("INSERT INTO securities VALUES ('000002.SZ','B','2020-01-01',NULL,'SZ','L')")
        con.execute("INSERT INTO st_coverage VALUES ('2027-01-04')")
        con.execute("INSERT INTO bars VALUES ('000001.SZ','2027-01-04',10,10.2,9.9,10,100,1000,1.0)")
        con.execute("INSERT INTO factors VALUES ('000001.SZ','2027-01-04',1.0)")
        return con

    def test_missing_quote_without_suspension_fails_then_confirmed_ok(self):
        with tempfile.TemporaryDirectory() as td:
            con = self._con(Path(td) / "h.duckdb")
            h = S.data_health(con, "2027-01-04")
            self.assertFalse(h["ok"])
            self.assertEqual(h["missing_without_suspension"], 1)
            self.assertIn("无行情且无停牌凭据", "; ".join(h["problems"]))
            con.execute("INSERT INTO suspension VALUES ('000002.SZ','2027-01-04','S')")
            con.execute("INSERT INTO suspend_coverage VALUES ('2027-01-04')")
            h2 = S.data_health(con, "2027-01-04")
            self.assertTrue(h2["ok"], h2["problems"])
            self.assertEqual(h2["missing_quotes"], 1)
            self.assertEqual(h2["suspended_confirmed"], 1)
            con.close()

    def test_factor_gap_and_extra_code_fail_health(self):
        with tempfile.TemporaryDirectory() as td:
            con = self._con(Path(td) / "h2.duckdb")
            con.execute("INSERT INTO suspension VALUES ('000002.SZ','2027-01-04','S')")
            con.execute("INSERT INTO suspend_coverage VALUES ('2027-01-04')")
            # 原始因子缺口：不能沿用历史/补 1.0 冒充完整
            con.execute("DELETE FROM factors WHERE date='2027-01-04'")
            h = S.data_health(con, "2027-01-04")
            self.assertFalse(h["ok"])
            self.assertGreater(h["factor_raw_gaps"], 0)
            con.execute("INSERT INTO factors VALUES ('000001.SZ','2027-01-04',1.0)")
            # 非在市名单的额外行情记录
            con.execute("INSERT INTO bars VALUES ('000003.SZ','2027-01-04',10,10.2,9.9,10,100,1000,1.0)")
            con.execute("INSERT INTO factors VALUES ('000003.SZ','2027-01-04',1.0)")
            h2 = S.data_health(con, "2027-01-04")
            self.assertFalse(h2["ok"])
            self.assertEqual(h2["extra_codes_count"], 1)
            con.close()

    def test_calendar_middle_gap_detected_but_normal_holiday_not(self):
        with tempfile.TemporaryDirectory() as td:
            con = self._con(Path(td) / "h3.duckdb")
            # 补 2027-01-05 为有行情的交易日，但不放入 calendar；2027-02-01 为判定日
            con.execute("INSERT INTO bars VALUES ('000001.SZ','2027-01-05',10,10.2,9.9,10,100,1000,1.0)")
            con.execute("INSERT INTO factors VALUES ('000001.SZ','2027-01-05',1.0)")
            con.execute("INSERT INTO suspension VALUES ('000002.SZ','2027-01-05','S')")
            con.execute("INSERT INTO calendar VALUES ('2027-02-01')")
            con.execute("INSERT INTO st_coverage VALUES ('2027-02-01')")
            con.execute("INSERT INTO suspend_coverage VALUES ('2027-01-05')")
            con.execute("INSERT INTO suspend_coverage VALUES ('2027-02-01')")
            con.execute("INSERT INTO bars VALUES ('000001.SZ','2027-02-01',10,10.2,9.9,10,100,1000,1.0)")
            con.execute("INSERT INTO factors VALUES ('000001.SZ','2027-02-01',1.0)")
            con.execute("INSERT INTO suspension VALUES ('000002.SZ','2027-02-01','S')")
            h = S.data_health(con, "2027-02-01")
            self.assertFalse(h["ok"])
            self.assertEqual(h["calendar_missing_dates"], ["2027-01-05"])
            self.assertIn("交易日历缺失", "; ".join(h["problems"]))
            con.close()


if __name__ == "__main__":
    unittest.main()
