"""月转链、live 切片、段库与 V5 补月修复的针对性回归测试。"""
from __future__ import annotations

import importlib.util
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

DEV_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = DEV_ROOT.parent
APP_DIR = DEV_ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import api  # noqa: E402

BJT = timezone(timedelta(hours=8))


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _BreakLoop(BaseException):
    pass


class TestLiveWaitingAndFallback(unittest.TestCase):
    def _make_live_db(self, db_path: Path, month_id: str, asof: str) -> None:
        con = sqlite3.connect(str(db_path))
        con.execute(
            "CREATE TABLE bars (code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount REAL)"
        )
        con.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)")
        con.executemany(
            "INSERT INTO meta VALUES (?,?)",
            [
                ("month_id", month_id),
                ("latest_trade_date", asof),
                ("built_at_bjt", "2026-12-07T21:40:00+08:00"),
                ("session", "PM"),
            ],
        )
        con.commit()
        con.close()

    def test_live_snapshot_waiting_across_all_windows_on_term_night(self):
        cur = {
            "month_id": "2026-M11",
            "month_pillar": "庚子",
            "start_at": "2026-12-07T10:52:32.428941+08:00",
            "end_at": "2027-01-05T22:09:57.905843+08:00",
        }
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "current_month.sqlite"
            self._make_live_db(db_path, "2026-M10", "2026-12-07")
            with mock.patch.object(api, "LIVE_DB", db_path):
                # 全月、上旬、中旬、下旬、第1/3/6周、气半月均应返回 waiting，而非 live_not_ready
                cases = [
                    (0, None, None),
                    (0, 5, None),
                    (10, 15, None),
                    (25, None, None),
                    (10, 20, None),
                    (20, None, None),
                    (None, None, (date(2026, 12, 22), date(2027, 1, 5))),
                ]
                for dfrom, dto, bounds in cases:
                    out = api._live_snapshot("600499.SH", "庚子", dfrom, dto, cur, "2026-M11", bounds=bounds)
                    self.assertEqual(out["status"], "waiting", msg=f"case {(dfrom, dto, bounds)} -> {out}")
                    self.assertEqual(out["month_id"], "2026-M11")
                    self.assertGreater(out["days_to_start"], 0)

                table, _meta, err = api._live_window_table("week", "2026-M11", cur["start_at"], cur["end_at"])
                self.assertEqual(err, "")
                self.assertIsNotNone(table)
                self.assertTrue(all(w["status"] == "waiting" for w in table["windows"].values()))

    def test_live_snapshot_stale_after_14_days(self):
        cur = {
            "month_id": "2026-M11",
            "month_pillar": "庚子",
            "start_at": "2026-12-07T10:52:32.428941+08:00",
            "end_at": "2027-01-05T22:09:57.905843+08:00",
        }
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "current_month.sqlite"
            self._make_live_db(db_path, "2026-M10", "2026-11-20")
            with mock.patch.object(api, "LIVE_DB", db_path):
                out = api._live_snapshot("600499.SH", "庚子", 0, None, cur, "2026-M11")
                self.assertEqual(out["status"], "live_not_ready")
                table, _meta, err = api._live_window_table("month", "2026-M11", cur["start_at"], cur["end_at"])
                self.assertIsNone(table)
                self.assertIn("还没更新到", err)

    def test_build_live_slice_weekend_fallback_without_overlay(self):
        bls = _load_module("test_build_live_slice_mod", REPO_ROOT / "scripts/build_live_slice.py")
        m10 = {
            "month_id": "2026-M10",
            "month_pillar": "己亥",
            "start_at": "2026-11-07T17:52:04.819060+08:00",
            "end_at": "2026-12-07T10:52:32.428941+08:00",
            "complete": 0,
        }
        m11 = {
            "month_id": "2026-M11",
            "month_pillar": "庚子",
            "start_at": "2026-12-07T10:52:32.428941+08:00",
            "end_at": "2027-01-05T22:09:57.905843+08:00",
            "complete": 0,
        }

        class FakeDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 12, 20, 0, 0, tzinfo=tz or BJT)

        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            csv_path = tdp / "bars.csv"
            csv_path.write_text(
                "symbol,date,open,high,low,close,volume,turnover\n"
                "600499,2026-12-03,10.0,10.5,9.9,10.2,1000,10000\n"
                "600499,2026-12-04,10.2,10.8,10.1,10.6,1200,12000\n",
                encoding="utf-8",
            )
            out_db = tdp / "current_month.sqlite"
            ui_json = tdp / "live_month.json"
            mirror = tdp / "mirror"
            mirror.mkdir()
            with mock.patch.object(bls, "OUT_DB", out_db), \
                    mock.patch.object(bls, "UI_JSON", ui_json), \
                    mock.patch.object(bls, "MIRROR", mirror), \
                    mock.patch.object(bls, "datetime", FakeDatetime), \
                    mock.patch.object(bls, "load_current_and_prev_month", return_value=(m11, m10)), \
                    mock.patch.object(sys, "argv", ["build_live_slice.py", "--from-csv", str(csv_path)]):
                rc = bls.main()
            self.assertEqual(rc, 0)
            con = sqlite3.connect(str(out_db))
            meta = dict(con.execute("SELECT k, v FROM meta").fetchall())
            con.close()
            self.assertEqual(meta["month_id"], "2026-M10")
            self.assertEqual(meta["latest_trade_date"], "2026-12-04")


class TestRolloverAndSegFixes(unittest.TestCase):
    def test_month_rollover_done_no_mkdir_and_due_month_0930(self):
        mr = _load_module("test_month_rollover_mod", DEV_ROOT / "tools/month_rollover.py")
        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "rollover"
            work.mkdir()
            with mock.patch.object(mr, "WORK", work):
                self.assertFalse(mr.done("2026-M99", "pack"))
                self.assertFalse((work / "2026-M99").exists())

        cal_early = [{
            "month_id": "2026-M12",
            "end_at": "2027-01-06T08:00:00+08:00",  # 周三早盘前交节 → 归上月最后交易日为 2027-01-05
            "start_at": "2026-12-07T10:52:32+08:00",
        }]
        with mock.patch.object(mr, "db_max_month", return_value="2026-M11"), \
                mock.patch.object(mr, "source_max_date", return_value="2027-01-05"), \
                mock.patch.object(mr, "read_cal", return_value=cal_early), \
                mock.patch.object(mr, "now_bjt", return_value=datetime(2027, 1, 6, 10, 0, tzinfo=BJT)):
            mid, ctx = mr.due_month()
            self.assertEqual(mid, "2026-M12")
            self.assertEqual(ctx["last_trading_day"], "2027-01-05")
            self.assertEqual(ctx["reason"], "DUE")

        cal_late = [{
            "month_id": "2026-M12",
            "end_at": "2027-01-06T10:30:00+08:00",  # 盘中交节 → 需覆盖 2027-01-06
            "start_at": "2026-12-07T10:52:32+08:00",
        }]
        with mock.patch.object(mr, "db_max_month", return_value="2026-M11"), \
                mock.patch.object(mr, "source_max_date", return_value="2027-01-05"), \
                mock.patch.object(mr, "read_cal", return_value=cal_late), \
                mock.patch.object(mr, "now_bjt", return_value=datetime(2027, 1, 6, 20, 0, tzinfo=BJT)):
            mid, ctx = mr.due_month()
            self.assertIsNone(mid)
            self.assertEqual(ctx["last_trading_day"], "2027-01-06")
            self.assertEqual(ctx["reason"], "SOURCE_NOT_READY")

    def test_month_rollover_watch_implies_execute_unless_dry_run(self):
        mr = _load_module("test_month_rollover_watch_mod", DEV_ROOT / "tools/month_rollover.py")
        with mock.patch.object(mr, "unfinished_month", return_value=(None, {})), \
                mock.patch.object(mr, "due_month", return_value=("2026-M99", {"db_max": "2026-M98"})), \
                mock.patch.object(mr, "now_bjt", return_value=datetime(2026, 12, 8, 20, 0, tzinfo=BJT)), \
                mock.patch.object(mr, "plan_stages", return_value=[]), \
                mock.patch.object(mr, "sched_lock", return_value=False) as m_lock, \
                mock.patch.object(mr.time, "sleep", side_effect=_BreakLoop), \
                mock.patch.object(sys, "argv", ["month_rollover.py", "--watch"]):
            with self.assertRaises(_BreakLoop):
                mr.main()
            self.assertEqual(m_lock.call_count, 1)

        with mock.patch.object(mr, "unfinished_month", return_value=(None, {})), \
                mock.patch.object(mr, "due_month", return_value=("2026-M99", {"db_max": "2026-M98"})), \
                mock.patch.object(mr, "now_bjt", return_value=datetime(2026, 12, 8, 20, 0, tzinfo=BJT)), \
                mock.patch.object(mr, "plan_stages", return_value=[]), \
                mock.patch.object(mr, "done", return_value=False), \
                mock.patch.object(mr, "sched_lock", return_value=False) as m_lock, \
                mock.patch.object(sys, "argv", ["month_rollover.py", "--watch", "--dry-run"]):
            rc = mr.main()
            self.assertEqual(rc, 0)
            self.assertEqual(m_lock.call_count, 0)

    def test_s08_stage_swap_checks_meta_not_just_pillar_rows(self):
        s08 = _load_module("test_s08_mod", DEV_ROOT / "tools/s08_append_month.py")
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            out_db = tdp / "seg.sqlite"
            con = sqlite3.connect(str(out_db))
            con.execute("CREATE TABLE segments (pillar TEXT)")
            con.execute("INSERT INTO segments VALUES ('己亥')")
            con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            con.execute("INSERT INTO meta VALUES ('library_last_month', '2026-M09')")
            con.execute("INSERT INTO meta VALUES ('library_extra_months', '2026-M06,2026-M07,2026-M08,2026-M09')")
            con.commit()
            con.close()

            with mock.patch.object(s08, "OUT_DB", str(out_db)), \
                    mock.patch.object(s08, "PARQ_NEW", str(tdp / "missing_parq")), \
                    mock.patch.object(s08, "DB_NEW", str(tdp / "missing_db")), \
                    mock.patch.object(s08, "MONTH", "2026-M10"), \
                    mock.patch.object(s08, "PILLAR", "己亥"):
                self.assertFalse(s08._db_has_month(str(out_db), "2026-M10"))
                with self.assertRaises(SystemExit):
                    s08.stage_swap()

                con = sqlite3.connect(str(out_db))
                con.execute("INSERT OR REPLACE INTO meta VALUES ('library_last_month', '2026-M10')")
                con.commit()
                con.close()
                self.assertTrue(s08._db_has_month(str(out_db), "2026-M10"))
                s08.stage_swap()


class TestV5AndRescaleHelpers(unittest.TestCase):
    def test_v5_anchor_date_bounds_0930_rule(self):
        v5m = _load_module("test_v5_extend_mod", REPO_ROOT / "v5_lowpoint_ui_isolated/tools/extend_slice_month.py")
        self.assertEqual(
            v5m.anchor_date_bounds({
                "start_at": "2026-02-04T04:02:08.050978+08:00",
                "end_at": "2026-03-05T21:58:59.894445+08:00",
            }),
            ("2026-02-04", "2026-03-05"),
        )
        self.assertEqual(
            v5m.anchor_date_bounds({
                "start_at": "2026-11-07T17:52:04.819060+08:00",
                "end_at": "2026-12-07T10:52:32.428941+08:00",
            }),
            ("2026-11-08", "2026-12-07"),
        )
        self.assertEqual(
            v5m.anchor_date_bounds({
                "start_at": "2025-09-07T16:51:56.344929+08:00",
                "end_at": "2025-10-08T08:41:11.132684+08:00",
            }),
            ("2025-09-08", "2025-10-07"),
        )

    def test_rescale_pos_float_guards_zero_and_invalid(self):
        br = _load_module("test_build_rescale_mod", REPO_ROOT / "scripts/build_rescale_table.py")
        for bad in (0, 0.0, "0", "0.0", None, "", -1.5, float("nan"), float("inf")):
            self.assertIsNone(br._pos_float(bad), msg=f"expected None for {bad!r}")
        self.assertEqual(br._pos_float(1.25), 1.25)
        self.assertEqual(br._pos_float("2.5"), 2.5)


if __name__ == "__main__":
    unittest.main()
