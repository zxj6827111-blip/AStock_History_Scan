"""v1→v2 段库瘦身差量升级、月度配置生成与无重叠日桥接单元测试。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

import duckdb

REPO_ROOT = Path(__file__).resolve().parents[1]
PROJECT_ROOT = REPO_ROOT.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "tools"))
sys.path.insert(0, str(PROJECT_ROOT / "survivor_report_v1/scripts"))

import build_seg_v2_slim_upgrade as builder  # noqa: E402
import upgrade_seg_v2_slim as upgrader  # noqa: E402
import sr_build_month_config as cfg_builder  # noqa: E402
import sr_gen_report as sr_gen  # noqa: E402


V2_ROWS = [
    # code, pillar, direction, n_months, n_seen, n_valid, n_avail, s, e, month_ids, month_rets, cycle_years, up_n, down_n, exact
    ("000001.SZ", "癸未", "up", 5, 5, 5, 5, 0, 3,
     "2000-M06;2005-M06;2010-M06;2015-M06;2020-M06",
     "0.010000;0.020000;0.030000;0.040000;0.050000", 5, 5, 0, 1),
    ("600000.SH", "甲申", "down", 4, 4, 4, 4, 4, 7,
     "2000-M07;2005-M07;2010-M07;2015-M07",
     "-0.010000;-0.020000;-0.030000;-0.040000", 5, 0, 4, 1),
    # 戊戌（覆盖柱，v2 版本与 v1 不同）
    ("000001.SZ", "戊戌", "up", 5, 5, 5, 5, 1, 2,
     "2006-M09;2011-M09;2016-M09;2021-M09;2026-M09",
     "0.010000;0.010000;0.020000;0.020000;0.030000", 5, 5, 0, 1),
    # 己亥（新月柱）
    ("000001.SZ", "己亥", "up", 5, 5, 5, 5, 2, 5,
     "2006-M10;2011-M10;2016-M10;2021-M10;2026-M10",
     "0.015000;0.025000;0.035000;0.005000;0.010000", 5, 5, 0, 1),
    # exact=0（3/4 容错段）
    ("000001.SZ", "甲申", "up", 5, 4, 4, 4, 3, 6,
     "2000-M07;2005-M07;2015-M07;2020-M07",
     "0.010000;-0.015000;0.020000;0.030000", 5, 3, 1, 0),
    ("600000.SH", "戊戌", "down", 4, 4, 4, 4, 0, 1,
     "2011-M09;2016-M09;2021-M09;2026-M09",
     "-0.010000;0.005000;-0.020000;-0.030000", 5, 1, 3, 0),
]

V1_ROWS = [
    V2_ROWS[0],
    V2_ROWS[1],
    # v1 里的旧 戊戌（还原后应被覆盖替换）
    ("000001.SZ", "戊戌", "up", 4, 4, 4, 4, 0, 3,
     "2006-M09;2011-M09;2016-M09;2021-M09",
     "0.010000;0.010000;0.020000;0.020000", 5, 4, 0, 1),
]


def _write_synthetic_parquet(out_file: Path, raw_rows: list[tuple], include_v2_cols: bool) -> None:
    con = duckdb.connect()
    try:
        con.execute("""
            CREATE TEMP TABLE src (
              code VARCHAR, pillar VARCHAR, direction VARCHAR,
              n_months BIGINT, n_seen BIGINT, n_valid BIGINT, n_avail BIGINT,
              s BIGINT, e BIGINT, month_ids VARCHAR, month_rets VARCHAR,
              cycle_years BIGINT, up_n BIGINT, down_n BIGINT, exact BIGINT
            )
        """)
        con.executemany("INSERT INTO src VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", raw_rows)
        v2_tail = ", up_n, down_n, exact" if include_v2_cols else ""
        con.execute(f"""
            COPY (
              SELECT
                code,
                split_part(code, '.', 2) AS mkt,
                pillar,
                direction,
                n_months,
                n_seen,
                n_valid,
                n_avail,
                s,
                e,
                e - s + 1 AS length_bars,
                CAST(e - s + 1 AS DOUBLE) / 4.0 AS length_days,
                CAST(floor(CAST(s AS DOUBLE) / 4.0) AS BIGINT) + 1 AS start_day,
                CASE s % 4 WHEN 0 THEN '09:30' WHEN 1 THEN '10:30' WHEN 2 THEN '13:00' ELSE '14:00' END AS start_time,
                CAST(floor(CAST(e AS DOUBLE) / 4.0) AS BIGINT) + 1 AS end_day,
                CASE e % 4 WHEN 0 THEN '10:30' WHEN 1 THEN '11:30' WHEN 2 THEN '14:00' ELSE '15:00' END AS end_time,
                list_avg(rets_pct) AS mean_pct,
                list_median(rets_pct) AS median_pct,
                list_min(rets_pct) AS min_pct,
                list_max(rets_pct) AS max_pct,
                CAST(left(mids[1], 4) AS BIGINT) AS year_min,
                CAST(left(mids[len(mids)], 4) AS BIGINT) AS year_max,
                CAST(left(mids[len(mids)], 4) AS BIGINT) - CAST(left(mids[1], 4) AS BIGINT) AS year_span,
                mids[1] AS first_month,
                mids[len(mids)] AS last_month,
                month_ids,
                month_rets,
                cycle_years
                {v2_tail}
              FROM (
                SELECT *,
                  string_split(month_ids, ';') AS mids,
                  list_transform(string_split(month_rets, ';'), x -> CAST(x AS DOUBLE) * 100.0) AS rets_pct
                FROM src
              )
            ) TO '{out_file.as_posix()}' (FORMAT PARQUET, COMPRESSION ZSTD)
        """)
    finally:
        con.close()


class TestSegV2SlimUpgrade(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="seg_v2_slim_test_"))
        self.srv_data = self.tmp / "srv/slot88_full_market_v1/data"
        self.srv_pq = self.srv_data / "parquet_n3"
        self.srv_pq.mkdir(parents=True)
        _write_synthetic_parquet(self.srv_pq / "part_000.parquet", V2_ROWS, include_v2_cols=True)
        (self.srv_data / "seg_meta.json").write_text(json.dumps({
            "schema": "astock_seg_meta_v2",
            "library_last_month": "2026-M10",
            "n_segments": 6,
        }, ensure_ascii=False), encoding="utf-8")
        (self.srv_data / "market_sessions_ext.csv").write_text("month_id,date\n2026-M10,2026-12-07\n", encoding="utf-8")
        (self.srv_data / "data_gaps.json").write_text('{"gaps": []}\n', encoding="utf-8")

        self.pack_path = self.tmp / "seg_upgrade_test.zip"
        builder.build_slim_upgrade_pack(
            parquet_dir=self.srv_pq,
            data_dir=self.srv_data,
            out_path=self.pack_path,
            override_pillars=("戊戌", "己亥"),
        )

        self.cli_root = self.tmp / "client"
        self.cli_data = self.cli_root / "slot88_full_market_v1/data"
        self.cli_pq = self.cli_data / "parquet_n3"
        self.cli_delta = self.cli_data / "seg_delta"
        self.cli_pq.mkdir(parents=True)
        self.cli_delta.mkdir(parents=True)
        _write_synthetic_parquet(self.cli_pq / "part_000.parquet", V1_ROWS, include_v2_cols=False)
        (self.cli_delta / "戊戌.parquet").write_bytes(b"old_delta")
        (self.cli_data / "seg_meta.json").write_text('{"schema":"astock_seg_meta_v1","library_last_month":"2026-M09"}', encoding="utf-8")
        (self.cli_data / "market_sessions_ext.csv").write_text("old\n", encoding="utf-8")
        (self.cli_data / "data_gaps.json").write_text("{}", encoding="utf-8")
        state_file = self.cli_root / "bazi_month_relation_tengod_dev_v1/work/update_state.json"
        state_file.parent.mkdir(parents=True)
        state_file.write_text('{"date": "2026-12-08", "seg": "2026-M09"}', encoding="utf-8")

    def test_dry_run_mismatch_upgrade_and_idempotent(self):
        # 1. dry-run 不修改本地文件
        rc = upgrader.run_upgrade(self.pack_path, self.cli_root, dry_run=True, skip_space_check=True)
        self.assertEqual(rc, 0)
        self.assertTrue(self.cli_delta.is_dir())
        self.assertIn("astock_seg_meta_v1", (self.cli_data / "seg_meta.json").read_text(encoding="utf-8"))

        # 2. 完整升级
        rc = upgrader.run_upgrade(self.pack_path, self.cli_root, skip_space_check=True)
        self.assertEqual(rc, 0)
        self.assertFalse(self.cli_delta.exists(), "旧 seg_delta 应已移入备份")
        self.assertTrue(any((self.cli_root / "_update_backup").glob("seg_v2_upgrade_*/parquet_n3_prev")))
        cli_meta = json.loads((self.cli_data / "seg_meta.json").read_text(encoding="utf-8"))
        self.assertEqual(cli_meta["library_last_month"], "2026-M10")
        st = json.loads((self.cli_root / "bazi_month_relation_tengod_dev_v1/work/update_state.json").read_text(encoding="utf-8"))
        self.assertEqual(st["seg"], "2026-M10")

        # 3. 与源 v2 逐列比对
        con = duckdb.connect()
        try:
            cols = tuple(r[0] for r in con.execute(
                f"DESCRIBE SELECT * FROM read_parquet('{(self.cli_pq / '*.parquet').as_posix()}')"
            ).fetchall())
            self.assertEqual(cols, upgrader.STANDARD_COLUMNS)
            got = con.execute(
                f"SELECT * FROM read_parquet('{(self.cli_pq / '*.parquet').as_posix()}') "
                f"ORDER BY code, pillar, direction, s, e"
            ).fetchall()
            want = con.execute(
                f"SELECT * FROM read_parquet('{(self.srv_pq / '*.parquet').as_posix()}') "
                f"ORDER BY code, pillar, direction, s, e"
            ).fetchall()
            self.assertEqual(len(got), len(want))
            for g, w in zip(got, want):
                for idx, (gv, wv) in enumerate(zip(g, w)):
                    if isinstance(gv, float):
                        self.assertAlmostEqual(gv, wv, delta=1e-4, msg=f"col {upgrader.STANDARD_COLUMNS[idx]}")
                    else:
                        self.assertEqual(gv, wv, msg=f"col {upgrader.STANDARD_COLUMNS[idx]}")
        finally:
            con.close()

        # 4. 幂等：再次执行跳过（仍返回 0）
        rc2 = upgrader.run_upgrade(self.pack_path, self.cli_root, skip_space_check=True)
        self.assertEqual(rc2, 0)

    def test_base_count_mismatch_rejected_before_touching_files(self):
        # 把本地基线少放 1 行，必须触发门禁拒绝且不创建 backup
        bad_pq = self.cli_pq / "part_000.parquet"
        _write_synthetic_parquet(bad_pq, V1_ROWS[:1], include_v2_cols=False)
        with self.assertRaises(SystemExit) as ctx:
            upgrader.run_upgrade(self.pack_path, self.cli_root, skip_space_check=True)
        self.assertIn("前置门禁失败", str(ctx.exception))
        self.assertFalse((self.cli_root / "_update_backup").exists())


class TestSurvivorConfigAndBridge(unittest.TestCase):
    def test_m10_pool_exact_match_and_m11_segments(self):
        m10_want = {
            x["code"]
            for x in json.loads((PROJECT_ROOT / "survivor_report_v1/config/month_2026-M10.json").read_text())["pool"]
        }
        cfg10, _rules10, _ = cfg_builder.build_configs("2026-M10")
        self.assertEqual({x["code"] for x in cfg10["pool"]}, m10_want)

        cfg11, rules11, summary11 = cfg_builder.build_configs("2026-M11")
        self.assertEqual(cfg11["pillar"], "庚子")
        self.assertEqual(len(cfg11["pool"]), 11)
        self.assertEqual(len(cfg11["segments"]), 6)
        self.assertEqual(cfg11["segments"][0]["start"], "2026-12-08")
        self.assertEqual(cfg11["segments"][-1]["end"], "2027-01-05")
        for a, b in zip(cfg11["segments"], cfg11["segments"][1:]):
            self.assertLess(a["end"], b["start"])
        self.assertEqual(summary11["trading_days"], 20)
        self.assertEqual(rules11["strategies"]["s1c"]["buy_dates"], ["2026-12-11"])
        self.assertEqual(rules11["final_liquidate_date"], "2027-01-05")

    def test_bridge_no_overlap_fallback_k(self):
        # 冻结库只到 2026-12-07（hfq = close * 10），切片首日 2026-12-08（qfq）
        fz = [(f"2026-11-{d:02d}", 100.0 + d) for d in range(10, 21)] + [("2026-12-07", 120.0)]
        sl = [("2026-12-08", 12.1, 12.6)]

        # 无 fallback_k 时仍拒接
        s_none, w_none = sr_gen.bridge_series(fz, sl, "2026-12-08")
        self.assertIsNone(s_none)
        self.assertIn("无重叠日", w_none[0])

        # 有 fallback_k=10.0 且间隔 1 天时成功接龙
        series, warns = sr_gen.bridge_series(fz, sl, "2026-12-08", fallback_k=10.0)
        self.assertIsNotNone(series)
        self.assertEqual(series[-2], ("2026-12-07", 12.0))
        self.assertEqual(series[-1], ("2026-12-08", 12.6))
        self.assertTrue(any("复权因子 10.000000 接龙" in w for w in warns))

        # 间隔超过 14 天时不回退
        sl_far = [("2027-01-05", 12.1, 12.6)]
        s_far, _ = sr_gen.bridge_series(fz, sl_far, "2027-01-05", fallback_k=10.0)
        self.assertIsNone(s_far)


if __name__ == "__main__":
    unittest.main()
