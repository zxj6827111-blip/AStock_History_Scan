#!/usr/bin/env python3
"""客户机应用「100% 段库 v1 → v2 瘦身差量升级包」。

原理：
  1. 校验升级包 manifest.json 与全部成员 sha256；
  2. 前置门禁：确认本地 v1 parquet_n3 在排除覆盖柱（默认 戊戌/己亥）后的行数精确一致；
  3. 磁盘空间门禁：目标盘至少保留 5.5 GiB 可用空间；
  4. 用本地 DuckDB 合并「本地 v1 基线（补 up_n/down_n/exact）+ 包内覆盖柱 + 包内 tol_exact0」
     并原地还原完整 31 列 v2 Parquet 分片到 staging 目录；
  5. 换库前自检门禁：校验 31 列名顺序、总条数、exact=0/1、up/down、max(last_month) 全部匹配；
  6. 先备份旧 parquet_n3 / seg_delta / 元文件到 _update_backup/seg_v2_upgrade_<时间戳>/，
     再原子替换；同步更新 update_state.json 的 seg 游标。

用法：
  py -3 ./bazi_month_relation_tengod_dev_v1/tools/upgrade_seg_v2_slim.py --pack ./seg_upgrade_v1_to_v2_2026-M10.zip --root . --dry-run
  py -3 ./bazi_month_relation_tengod_dev_v1/tools/upgrade_seg_v2_slim.py --pack ./seg_upgrade_v1_to_v2_2026-M10.zip --root .
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

BJT = timezone(timedelta(hours=8))
HERE = Path(__file__).resolve().parent
DEFAULT_ROOT = HERE.parents[1]
MIN_FREE_BYTES = int(5.5 * (1024 ** 3))
EXPECTED_SCHEMA = "astock_seg_upgrade_v1_to_v2"

STANDARD_COLUMNS: tuple[str, ...] = (
    "code", "mkt", "pillar", "direction",
    "n_months", "n_seen", "n_valid", "n_avail",
    "s", "e", "length_bars", "length_days",
    "start_day", "start_time", "end_day", "end_time",
    "mean_pct", "median_pct", "min_pct", "max_pct",
    "year_min", "year_max", "year_span",
    "first_month", "last_month", "month_ids", "month_rets",
    "cycle_years", "up_n", "down_n", "exact",
)


def now_bjt() -> datetime:
    return datetime.now(BJT)


def log(msg: str) -> None:
    print(f"[{now_bjt().strftime('%F %T')}] {msg}", flush=True)


def _sql_str(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _verify_zip_and_manifest(pack: Path) -> tuple[dict, dict[str, bytes]]:
    with zipfile.ZipFile(pack) as zf:
        try:
            man = json.loads(zf.read("manifest.json").decode("utf-8"))
        except (KeyError, ValueError) as exc:
            raise SystemExit(f"升级包缺少或损坏 manifest.json：{exc}")
        if man.get("schema") != EXPECTED_SCHEMA:
            raise SystemExit(f"未知升级包 schema：{man.get('schema')!r}")
        files = man.get("files") or []
        by_path = {f.get("path"): f for f in files}
        need = (
            "payload/tol_exact0.parquet",
            "payload/override_exact1.parquet",
            "slot88_full_market_v1/data/seg_meta.json",
            "slot88_full_market_v1/data/market_sessions_ext.csv",
            "slot88_full_market_v1/data/data_gaps.json",
        )
        for p in need:
            if p not in by_path:
                raise SystemExit(f"manifest.json 缺少必需成员：{p}")
        small_blobs: dict[str, bytes] = {}
        for f in files:
            arc = str(f["path"])
            want_bytes = int(f["bytes"])
            want_sha = str(f["sha256"])
            h = hashlib.sha256()
            got_bytes = 0
            chunks: list[bytes] = []
            keep_in_mem = not arc.startswith("payload/")
            with zf.open(arc) as member:
                while True:
                    buf = member.read(1 << 20)
                    if not buf:
                        break
                    got_bytes += len(buf)
                    h.update(buf)
                    if keep_in_mem:
                        chunks.append(buf)
            if got_bytes != want_bytes:
                raise SystemExit(f"包内文件字节数不符：{arc}（期望 {want_bytes}，实际 {got_bytes}）")
            if h.hexdigest() != want_sha:
                raise SystemExit(f"包内文件 sha256 不符：{arc}")
            if keep_in_mem:
                small_blobs[arc] = b"".join(chunks)
    return man, small_blobs


def _build_derived_select_sql(source_sql: str, is_tol: bool) -> str:
    n_valid_expr = "CAST(4 AS BIGINT)" if is_tol else "CAST(n_valid AS BIGINT)"
    n_avail_expr = "CAST(4 AS BIGINT)" if is_tol else "CAST(n_avail AS BIGINT)"
    cycle_expr = "CAST(5 AS BIGINT)" if is_tol else "CAST(cycle_years AS BIGINT)"
    exact_expr = "CAST(0 AS BIGINT)" if is_tol else "CAST(1 AS BIGINT)"
    return f"""
    SELECT
      CAST(code AS VARCHAR) AS code,
      CAST(split_part(code, '.', 2) AS VARCHAR) AS mkt,
      CAST(pillar AS VARCHAR) AS pillar,
      CAST(direction AS VARCHAR) AS direction,
      CAST(n_months AS BIGINT) AS n_months,
      CAST(n_seen AS BIGINT) AS n_seen,
      {n_valid_expr} AS n_valid,
      {n_avail_expr} AS n_avail,
      CAST(s AS BIGINT) AS s,
      CAST(e AS BIGINT) AS e,
      CAST(e - s + 1 AS BIGINT) AS length_bars,
      CAST(e - s + 1 AS DOUBLE) / 4.0 AS length_days,
      CAST(floor(CAST(s AS DOUBLE) / 4.0) AS BIGINT) + 1 AS start_day,
      CASE CAST(s AS BIGINT) % 4
        WHEN 0 THEN '09:30'
        WHEN 1 THEN '10:30'
        WHEN 2 THEN '13:00'
        ELSE '14:00'
      END AS start_time,
      CAST(floor(CAST(e AS DOUBLE) / 4.0) AS BIGINT) + 1 AS end_day,
      CASE CAST(e AS BIGINT) % 4
        WHEN 0 THEN '10:30'
        WHEN 1 THEN '11:30'
        WHEN 2 THEN '14:00'
        ELSE '15:00'
      END AS end_time,
      CAST(list_avg(rets_pct) AS DOUBLE) AS mean_pct,
      CAST(list_median(rets_pct) AS DOUBLE) AS median_pct,
      CAST(list_min(rets_pct) AS DOUBLE) AS min_pct,
      CAST(list_max(rets_pct) AS DOUBLE) AS max_pct,
      CAST(left(mids[1], 4) AS BIGINT) AS year_min,
      CAST(left(mids[len(mids)], 4) AS BIGINT) AS year_max,
      CAST(left(mids[len(mids)], 4) AS BIGINT) - CAST(left(mids[1], 4) AS BIGINT) AS year_span,
      CAST(mids[1] AS VARCHAR) AS first_month,
      CAST(mids[len(mids)] AS VARCHAR) AS last_month,
      CAST(month_ids AS VARCHAR) AS month_ids,
      CAST(month_rets AS VARCHAR) AS month_rets,
      {cycle_expr} AS cycle_years,
      CAST(up_n AS BIGINT) AS up_n,
      CAST(down_n AS BIGINT) AS down_n,
      {exact_expr} AS exact
    FROM (
      SELECT
        *,
        string_split(month_ids, ';') AS mids,
        list_transform(string_split(month_rets, ';'), x -> CAST(x AS DOUBLE) * 100.0) AS rets_pct
      FROM {source_sql}
    )
    """


def _build_local_base_select_sql(pq_glob: str, override_pillars: list[str], local_has_tol: bool) -> str:
    where_parts = []
    if override_pillars:
        excl = ", ".join(_sql_str(p) for p in override_pillars)
        where_parts.append(f"pillar NOT IN ({excl})")
    if local_has_tol:
        where_parts.append("exact = 1")
    where_sql = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""
    return f"""
    SELECT
      CAST(code AS VARCHAR) AS code,
      CAST(mkt AS VARCHAR) AS mkt,
      CAST(pillar AS VARCHAR) AS pillar,
      CAST(direction AS VARCHAR) AS direction,
      CAST(n_months AS BIGINT) AS n_months,
      CAST(n_seen AS BIGINT) AS n_seen,
      CAST(n_valid AS BIGINT) AS n_valid,
      CAST(n_avail AS BIGINT) AS n_avail,
      CAST(s AS BIGINT) AS s,
      CAST(e AS BIGINT) AS e,
      CAST(length_bars AS BIGINT) AS length_bars,
      CAST(length_days AS DOUBLE) AS length_days,
      CAST(start_day AS BIGINT) AS start_day,
      CAST(start_time AS VARCHAR) AS start_time,
      CAST(end_day AS BIGINT) AS end_day,
      CAST(end_time AS VARCHAR) AS end_time,
      CAST(mean_pct AS DOUBLE) AS mean_pct,
      CAST(median_pct AS DOUBLE) AS median_pct,
      CAST(min_pct AS DOUBLE) AS min_pct,
      CAST(max_pct AS DOUBLE) AS max_pct,
      CAST(year_min AS BIGINT) AS year_min,
      CAST(year_max AS BIGINT) AS year_max,
      CAST(year_span AS BIGINT) AS year_span,
      CAST(first_month AS VARCHAR) AS first_month,
      CAST(last_month AS VARCHAR) AS last_month,
      CAST(month_ids AS VARCHAR) AS month_ids,
      CAST(month_rets AS VARCHAR) AS month_rets,
      CAST(cycle_years AS BIGINT) AS cycle_years,
      CAST(CASE WHEN direction = 'up' THEN n_valid ELSE 0 END AS BIGINT) AS up_n,
      CAST(CASE WHEN direction = 'down' THEN n_valid ELSE 0 END AS BIGINT) AS down_n,
      CAST(1 AS BIGINT) AS exact
    FROM read_parquet({_sql_str(pq_glob)})
    {where_sql}
    """


def _natural_sort_key(path: Path) -> list:
    return [int(tok) if tok.isdigit() else tok for tok in re.split(r"(\d+)", path.name)]


def _rename_staging_parts(staging_dir: Path) -> list[Path]:
    raw_parts = sorted(staging_dir.glob("*.parquet"), key=_natural_sort_key)
    if not raw_parts:
        raise SystemExit("重建完成后未产出任何 Parquet 分片")
    temp_paths: list[Path] = []
    for idx, src in enumerate(raw_parts):
        tmp = staging_dir / f"._rename_tmp_{idx:03d}.parquet"
        os.replace(src, tmp)
        temp_paths.append(tmp)
    final_paths: list[Path] = []
    for idx, tmp in enumerate(temp_paths):
        dst = staging_dir / f"part_{idx:03d}.parquet"
        os.replace(tmp, dst)
        final_paths.append(dst)
    return final_paths


def _validate_staging(con, staging_dir: Path, expected_counts: dict) -> dict:
    st_glob = (staging_dir / "*.parquet").as_posix()
    desc = con.execute(f"DESCRIBE SELECT * FROM read_parquet({_sql_str(st_glob)})").fetchall()
    got_cols = tuple(r[0] for r in desc)
    if got_cols != STANDARD_COLUMNS:
        raise SystemExit(f"还原分片列定义不符：期望 {STANDARD_COLUMNS}，实际 {got_cols}")

    row = con.execute(
        f"""
        SELECT
          count(*) AS total_segments,
          sum(CASE WHEN exact = 1 THEN 1 ELSE 0 END) AS exact1_total,
          sum(CASE WHEN exact = 0 THEN 1 ELSE 0 END) AS tol_exact0,
          sum(CASE WHEN direction = 'up' THEN 1 ELSE 0 END) AS total_up,
          sum(CASE WHEN direction = 'down' THEN 1 ELSE 0 END) AS total_down,
          sum(CASE WHEN exact = 0 AND direction = 'up' THEN 1 ELSE 0 END) AS tol_up,
          sum(CASE WHEN exact = 0 AND direction = 'down' THEN 1 ELSE 0 END) AS tol_down,
          max(last_month) AS max_last_month
        FROM read_parquet({_sql_str(st_glob)})
        """
    ).fetchone()
    got = {
        "total_segments": int(row[0] or 0),
        "exact1_total": int(row[1] or 0),
        "tol_exact0": int(row[2] or 0),
        "total_up": int(row[3] or 0),
        "total_down": int(row[4] or 0),
        "tol_up": int(row[5] or 0),
        "tol_down": int(row[6] or 0),
        "max_last_month": str(row[7] or ""),
    }
    for k, want_val in got.items():
        if want_val != expected_counts.get(k):
            raise SystemExit(
                f"换库门禁失败 [{k}]：期望 {expected_counts.get(k)}，实际 {want_val}"
            )
    return got


def _write_or_backup(root: Path, target: Path, data: bytes, bak_dir: Path) -> None:
    rel = target.relative_to(root.resolve())
    if target.is_file():
        b = bak_dir / rel
        b.parent.mkdir(parents=True, exist_ok=True)
        b.write_bytes(target.read_bytes())
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".new")
    tmp.write_bytes(data)
    for _ in range(10):
        try:
            os.replace(tmp, target)
            return
        except PermissionError:
            time.sleep(0.5)
    tmp.unlink(missing_ok=True)
    raise SystemExit(f"替换失败（文件被占用，请先停止 8737 服务再重新执行）：{rel}")


def _update_client_state(root: Path, target_month: str, pack_name: str) -> None:
    candidates = [
        root / "bazi_month_relation_tengod_dev_v1/work/update_state.json",
        root / "update_state.json",
    ]
    for st_path in candidates:
        if not st_path.is_file():
            continue
        try:
            state = json.loads(st_path.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                continue
            state.update({
                "seg": target_month,
                "seg_file": pack_name,
                "seg_applied_at_bjt": now_bjt().strftime("%Y-%m-%dT%H:%M:%S+08:00"),
            })
            tmp = st_path.with_name(st_path.name + ".tmp")
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, st_path)
            log(f"已更新状态游标 {st_path.name}：seg={target_month}")
        except (OSError, ValueError) as exc:
            log(f"[警告] 更新 {st_path} 失败（不影响段库使用）：{exc}")


def run_upgrade(
    pack: Path,
    root: Path,
    dry_run: bool = False,
    force: bool = False,
    skip_space_check: bool = False,
) -> int:
    try:
        import duckdb  # noqa: PLC0415
    except ImportError as exc:
        raise SystemExit(f"缺少 duckdb 依赖，无法本地还原 v2 段库：{exc}")

    if not pack.is_file():
        raise SystemExit(f"升级包不存在：{pack}")
    root = root.resolve()
    data_dir = root / "slot88_full_market_v1/data"
    pq_dir = data_dir / "parquet_n3"
    if not pq_dir.is_dir() or not any(pq_dir.glob("part_*.parquet")):
        raise SystemExit(f"找不到本地段库分片：{pq_dir}")

    log(f"校验升级包 {pack.name} 完整性…")
    man, small_blobs = _verify_zip_and_manifest(pack)
    override_pillars = [str(p) for p in (man.get("override_pillars") or [])]
    expected_counts = man.get("expected_counts") or {}
    target_month = str(man.get("target_month") or "")
    pq_glob = (pq_dir / "*.parquet").as_posix()

    con = duckdb.connect()
    try:
        cols = {
            r[0]
            for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet({_sql_str(pq_glob)})").fetchall()
        }
        local_has_tol = {"up_n", "down_n", "exact"} <= cols
        if local_has_tol and not force:
            log("本地 parquet_n3 已是 v2 schema（含 up_n/down_n/exact），无需重复升级（可用 --force 强制重做）。")
            return 0

        where_parts = []
        if override_pillars:
            excl = ", ".join(_sql_str(p) for p in override_pillars)
            where_parts.append(f"pillar NOT IN ({excl})")
        if local_has_tol:
            where_parts.append("exact = 1")
        where_sql = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""
        got_base_kept = int(
            con.execute(
                f"SELECT count(*) FROM read_parquet({_sql_str(pq_glob)}) {where_sql}"
            ).fetchone()[0]
            or 0
        )
        want_base_kept = int(expected_counts.get("base_kept_exact1") or -1)
        if got_base_kept != want_base_kept:
            raise SystemExit(
                f"前置门禁失败：本地基线排除 {override_pillars} 后的行数={got_base_kept:,}，"
                f"与升级包期望 {want_base_kept:,} 不符；已终止且未修改任何文件。"
            )
    finally:
        con.close()

    if not skip_space_check:
        free_bytes = shutil.disk_usage(data_dir).free
        if free_bytes < MIN_FREE_BYTES:
            raise SystemExit(
                f"磁盘可用空间不足：当前 {free_bytes / (1024 ** 3):.2f} GiB，"
                f"至少需 {MIN_FREE_BYTES / (1024 ** 3):.1f} GiB（可确认空间后重跑或加 --skip-space-check）"
            )

    log(
        f"门禁预检通过：target_month={target_month}, "
        f"base_kept_exact1={got_base_kept:,}, "
        f"override_exact1={expected_counts.get('override_exact1'):,}, "
        f"tol_exact0={expected_counts.get('tol_exact0'):,}"
    )
    if dry_run:
        log("dry-run 模式：未写入或修改任何数据文件。")
        return 0

    stamp = now_bjt().strftime("%Y%m%d_%H%M%S")
    work_dir = data_dir / f"_v2_upgrade_work_{stamp}"
    staging_dir = data_dir / f"parquet_n3.v2_staging_{stamp}"
    bak_dir = root / "_update_backup" / f"seg_v2_upgrade_{stamp}"
    work_dir.mkdir(parents=True, exist_ok=True)
    staging_dir.mkdir(parents=True, exist_ok=True)

    try:
        log("解压包内差量 Parquet…")
        tol_pq = work_dir / "tol_exact0.parquet"
        ovr_pq = work_dir / "override_exact1.parquet"
        with zipfile.ZipFile(pack) as zf:
            with zf.open("payload/tol_exact0.parquet") as src, tol_pq.open("wb") as dst:
                shutil.copyfileobj(src, dst, length=1 << 20)
            with zf.open("payload/override_exact1.parquet") as src, ovr_pq.open("wb") as dst:
                shutil.copyfileobj(src, dst, length=1 << 20)

        union_sql = "\nUNION ALL\n".join([
            _build_local_base_select_sql(pq_glob, override_pillars, local_has_tol),
            _build_derived_select_sql(f"read_parquet({_sql_str(ovr_pq.as_posix())})", is_tol=False),
            _build_derived_select_sql(f"read_parquet({_sql_str(tol_pq.as_posix())})", is_tol=True),
        ])

        log("使用本地 DuckDB 合并重建 31 列 v2 Parquet 分片（约 1–3 分钟）…")
        con = duckdb.connect()
        try:
            st_posix = _sql_str(staging_dir.as_posix())
            try:
                con.execute(
                    f"COPY ({union_sql}) TO {st_posix} "
                    f"(FORMAT PARQUET, COMPRESSION ZSTD, FILE_SIZE_BYTES '40MB')"
                )
            except duckdb.Error as exc:
                msg = str(exc)
                if "FILE_SIZE_BYTES" in msg or "Parser" in msg or "Binder" in msg:
                    log(f"当前 DuckDB 不支持 FILE_SIZE_BYTES，回退 PER_THREAD_OUTPUT：{exc}")
                    for leftover in staging_dir.glob("*.parquet"):
                        leftover.unlink(missing_ok=True)
                    con.execute(
                        f"COPY ({union_sql}) TO {st_posix} "
                        f"(FORMAT PARQUET, COMPRESSION ZSTD, PER_THREAD_OUTPUT true)"
                    )
                else:
                    raise

            final_parts = _rename_staging_parts(staging_dir)
            log(f"写出 {len(final_parts)} 个分片，执行换库前自检门禁…")
            verified = _validate_staging(con, staging_dir, expected_counts)
            log(f"门禁自检全通过：{json.dumps(verified, ensure_ascii=False)}")
        finally:
            con.close()

        log(f"备份旧数据到 {bak_dir} 并原子换库…")
        bak_dir.mkdir(parents=True, exist_ok=True)
        prev_pq_bak = bak_dir / "parquet_n3_prev"
        replaced = False
        last_err: Exception | None = None
        for _ in range(10):
            try:
                os.replace(pq_dir, prev_pq_bak)
                replaced = True
                break
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.5)
        if not replaced:
            raise SystemExit(
                f"替换失败（文件被占用，请先停止 8737 服务再重新执行）：{last_err}"
            )
        try:
            os.replace(staging_dir, pq_dir)
        except Exception as exc:
            try:
                if prev_pq_bak.is_dir() and not pq_dir.exists():
                    os.replace(prev_pq_bak, pq_dir)
            except OSError:
                pass
            raise SystemExit(f"原子换入新分片失败，已尝试恢复旧目录：{exc}")

        delta_dir = data_dir / "seg_delta"
        if delta_dir.is_dir():
            os.replace(delta_dir, bak_dir / "seg_delta_prev")

        for arc, dst in (
            ("slot88_full_market_v1/data/seg_meta.json", data_dir / "seg_meta.json"),
            ("slot88_full_market_v1/data/market_sessions_ext.csv", data_dir / "market_sessions_ext.csv"),
            ("slot88_full_market_v1/data/data_gaps.json", data_dir / "data_gaps.json"),
        ):
            _write_or_backup(root, dst, small_blobs[arc], bak_dir)

        _update_client_state(root, target_month, pack.name)
        log(
            f"完成：v2 段库升级成功（{len(final_parts)} 分片，边界={target_month}，"
            f"总段数={verified['total_segments']:,}）。请重启 8737 服务并刷新 100% 段页验证。"
        )
        return 0
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="客户机本地应用 100% 段库 v1->v2 瘦身升级包")
    ap.add_argument("--pack", required=True, help="seg_upgrade_v1_to_v2_*.zip 路径")
    ap.add_argument("--root", default=str(DEFAULT_ROOT), help="查询包根目录")
    ap.add_argument("--dry-run", action="store_true", help="仅校验升级包与前置门禁，不修改文件")
    ap.add_argument("--force", action="store_true", help="即使本地已是 v2 也强制重做")
    ap.add_argument("--skip-space-check", action="store_true", help="跳过 5.5 GiB 剩余空间检查")
    args = ap.parse_args(argv)
    return run_upgrade(
        pack=Path(args.pack),
        root=Path(args.root),
        dry_run=args.dry_run,
        force=args.force,
        skip_space_check=args.skip_space_check,
    )


if __name__ == "__main__":
    raise SystemExit(main())
