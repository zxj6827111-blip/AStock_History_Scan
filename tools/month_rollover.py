#!/usr/bin/env python3
"""节气月自动转月编排器（本机 Mac 侧）。

一次跑完：源刷新 → nas_source → ETF 源 → post_month(staging+promote) → xw → 市值 →
V5 切片 → 月包。每阶段写 stamp，失败停在上一步，旧数据不动；可重复执行（已完成的阶段自动跳过）。

用法：
  python3 tools/month_rollover.py --status          # 只看：库到哪个月、源到哪天、下一轮是否到期
  python3 tools/month_rollover.py --dry-run         # 打印将要执行哪些阶段
  python3 tools/month_rollover.py --execute         # 真正执行
  python3 tools/month_rollover.py --execute --force post_promote   # 重跑某一阶段
  python3 tools/month_rollover.py --watch           # 常驻：每天 20:00 检查一次，到期就跑
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path

ROOT = Path("/Volumes/workSSD/software development/AStock_History_Scan")
DEV = ROOT / "bazi_month_relation_tengod_dev_v1"
MAIN_DB = ROOT / "bazi_month_relation_local_v1/database/bazi_month_relation_local_v1.sqlite"
CAL = ROOT / "batches/20261016T174105-ff8959dd37/calendar_snapshot.csv"
WORK = DEV / "work" / "rollover"
PY311 = "/Users/zhangxingjin/.cache/stock-analyzer/quality-py311-20261012/bin/python3"
#: 连 NAS 的阶段（源刷新 / ETF 源）需要 paramiko。/tmp 里的临时 venv 一重启就没，
#: 那条链就是这么哑掉的，所以这里逐个探稳定解释器而不是写死一个临时路径。
NAS_PY_CANDS = ("/opt/homebrew/bin/python3.14", "/opt/homebrew/bin/python3",
                "/usr/local/bin/python3", "/usr/bin/python3")
V5PY = str(ROOT / "v5_lowpoint_ui_isolated/.venv/bin/python")
BJT = timezone(timedelta(hours=8))
#: 与 8737 内置月度调度器同一把锁：同一时刻只许一条月度链在跑。
SCHED_LOCK = DEV / "work" / "update.lock"
SCHED_PLAN = DEV / "work" / "update_plan.json"
SCHED_STATE = DEV / "work" / "update_state.json"
#: 支线阶段：失败只登记、不阻断整月入账，也不写 stamp（下次仍会重试）。
SOFT_STAGES = ("etf_source",)
_nas_py = ""


def nas_python() -> str:
    global _nas_py
    if _nas_py:
        return _nas_py
    for c in NAS_PY_CANDS:
        if not os.path.exists(c):
            continue
        try:
            if subprocess.run([c, "-c", "import paramiko"],
                              capture_output=True, timeout=20).returncode == 0:
                _nas_py = c
                return c
        except (OSError, subprocess.SubprocessError):
            continue
    _nas_py = sys.executable
    return _nas_py


def now_iso() -> str:
    return now_bjt().isoformat(timespec="seconds")


def new_run_id() -> str:
    return "MU-" + now_bjt().strftime("%Y%m%dT%H%M%S")


def proc_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
    except (TypeError, ValueError, ProcessLookupError, OSError):
        return False
    return True


def sched_lock(run_id: str) -> bool:
    """原子创建 `work/update.lock`（与调度器同规格：MU-YYYYMMDDTHHMMSS + pid）。

    持锁期间调度器 tick 判 LOCK_HELD 直接跳过，不吃本月自动重试额度；
    锁里的进程已死 ⇒ 照调度器的规矩**改名保留**（绝不删除）后重试一次。
    """
    SCHED_LOCK.parent.mkdir(parents=True, exist_ok=True)
    for attempt in (1, 2):
        try:
            fd = os.open(str(SCHED_LOCK), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            try:
                cur = json.loads(SCHED_LOCK.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                cur = {}
            if attempt == 2 or proc_alive(cur.get("pid")):
                log(f"本轮不跑：月度链锁被占（pid={cur.get('pid')} "
                    f"run_id={cur.get('run_id')} kind={cur.get('kind')}）")
                return False
            stale = SCHED_LOCK.with_name(
                f"update.lock.stale.{cur.get('run_id') or 'unknown'}")
            try:
                SCHED_LOCK.rename(stale)
                log(f"陈旧锁已改名保留 {stale.name}（原 pid={cur.get('pid')} 已死，未删除）")
            except OSError as exc:
                log(f"陈旧锁改名失败（{type(exc).__name__}），本轮不跑")
                return False
            continue
        payload = {"pid": os.getpid(), "port": None, "run_id": run_id,
                   "acquired_at_bjt": now_iso(), "kind": "rollover",
                   "scheduler_build": "T1-rollover-fullchain"}
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        return True
    return False


def sched_release(run_id: str) -> None:
    """只放自己那一把（run_id 对不上就什么都不动），与调度器同口径。"""
    try:
        cur = json.loads(SCHED_LOCK.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if cur.get("run_id") == run_id:
        try:
            SCHED_LOCK.unlink()
        except OSError:
            pass


def report_to_scheduler(month: str, run_id: str, started: datetime,
                        finished_ok: bool, stage_names: list[str],
                        error: str = "") -> None:
    """把整链结果写回 8737 的状态面。

    首页横幅读的是 `plan.succeeded_bjt` 与 `state.status`：不写它们，月转做完了
    页面还会一直显示上一轮的 FAILED——判据必须绑产物真实状态。
    """
    at = now_iso()
    plan = {}
    try:
        plan = json.loads(SCHED_PLAN.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        plan = {}
    if finished_ok:
        plan.update({"month_id": month, "succeeded_bjt": at, "last_status": "SUCCESS"})
    else:
        plan.update({"month_id": month, "last_status": "EXITED_FAILED",
                     "last_attempt_bjt": started.isoformat(timespec="seconds")})
    plan.setdefault("scheduler_build", "T1-sched-2026.10.23-postmonth")
    SCHED_PLAN.write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
    note = (f"{month} 由 month_rollover 全链完成" + (f"；支线未过：{error}" if error else "")
            if finished_ok else f"{month} 月转未完成：{error[:160]}")
    state = {"status": "SUCCESS" if finished_ok else "FAILED",
             "stage": "done" if finished_ok else "rollover",
             "run_id": run_id, "trigger": "rollover", "mode": "full_chain",
             "post_month": True, "target_month": month, "pending_month": month,
             "started_at_bjt": started.isoformat(timespec="seconds"),
             "finished_at_bjt": at, "updated_at_bjt": at,
             "stages": [{"name": n, "status": "OK"} for n in stage_names],
             "pid": None,
             "note": note,
             "error": None if finished_ok else {"code": "ROLLOVER_FAILED",
                                                "message": error[:200]}}
    SCHED_STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")



def now_bjt() -> datetime:
    return datetime.now(BJT)


def log(msg: str) -> None:
    print(f"[{now_bjt().strftime('%F %T')}] {msg}", flush=True)


def read_cal() -> list[dict]:
    with CAL.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def db_max_month() -> str:
    con = sqlite3.connect(MAIN_DB.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        return con.execute("SELECT MAX(month_id) FROM monthly_facts").fetchone()[0]
    finally:
        con.close()


def source_max_date() -> str | None:
    """与调度器同一口径：日更真实产物，不看 README/mtime。"""
    for p, keys in ((ROOT / "source_mirror_live/fetch_manifest.json",
                     ("zip_latest_date_sample", "target_trade_date")),
                    (ROOT / "source_mirror_live/nightly_data_ready.json", ())):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for k in keys:
            v = str(d.get(k) or "")[:10]
            if len(v) == 10:
                return v
        v = str(((d.get("daily") or {}).get("latest_trade_date")) or "")[:10]
        if len(v) == 10:
            return v
    try:
        con = sqlite3.connect((ROOT / "source_input/live/current_month.sqlite").resolve().as_uri()
                              + "?mode=ro", uri=True)
        v = con.execute("SELECT v FROM meta WHERE k='latest_trade_date'").fetchone()[0]
        con.close()
        return v
    except Exception:  # noqa: BLE001
        return None


def last_weekday(d: date) -> date:
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def due_month() -> tuple[str | None, dict]:
    """返回 (到期月, 上下文)。到期 = 月已结束 + 源已覆盖最后一个交易日 + 主库还没有该月。"""
    cur = db_max_month()
    src = source_max_date()
    cal = read_cal()
    future = [r for r in cal if r["month_id"] > cur]
    ctx = {"db_max": cur, "source_max": src, "candidate": future[0]["month_id"] if future else None,
           "now": now_bjt().strftime("%F %T")}
    for r in future[:1]:
        end_at = datetime.fromisoformat(r["end_at"])
        end_d = end_at.date() if end_at.time() >= dtime(9, 30) else (end_at.date() - timedelta(days=1))
        ltd = last_weekday(end_d)
        ctx.update({"end_at": r["end_at"], "last_trading_day": ltd.isoformat()})
        if now_bjt() < end_at:
            ctx["reason"] = "MONTH_NOT_ENDED"
            return None, ctx
        if not src or src < ltd.isoformat():
            ctx["reason"] = "SOURCE_NOT_READY"
            return None, ctx
        ctx["reason"] = "DUE"
        return r["month_id"], ctx
    ctx["reason"] = "NO_FUTURE_MONTH"
    return None, ctx


def prev_month(mid: str) -> str | None:
    ids = sorted({r["month_id"] for r in read_cal()})
    try:
        i = ids.index(mid)
    except ValueError:
        return None
    return ids[i - 1] if i else None


def month_years(month: str) -> list[str]:
    """这个月行情窗口跨到哪几个年份——跨年月（如大雪→小寒）两边都要解压。"""
    row = next((r for r in read_cal() if r["month_id"] == month), None)
    if not row:
        return [month.split("-")[0]]
    return [str(y) for y in range(int(row["start_at"][:4]), int(row["end_at"][:4]) + 1)]


def unfinished_month() -> tuple[str | None, dict]:
    """已 promote 但月包没出 ⇒ 先续跑那个月，别等到下一个流月。

    只看 stamp：`post_promote.done` 在、`pack.done`/`seg.done` 缺任何一个，就是
    「账入了、分发没跟上」。没有这一条时 `due_month()` 只认引擎库最大月，会把这种
    半成品月直接判成「已完成」，于是 xw / cap / v5 / pack 永远落下（2026-12-08 己亥
    就是撞在这上面）。
    """
    if not WORK.is_dir():
        return None, {}
    for p in sorted(WORK.iterdir(), reverse=True):
        if not p.is_dir():
            continue
        if (p / "post_promote.done").is_file() and not all(
                (p / f"{st}.done").is_file() for st in ("pack", "seg")):
            prev = prev_month(p.name)
            if prev is None:
                continue
            return p.name, {"resume": True, "db_max": prev,
                            "reason": "RESUME_UNFINISHED", "stage_done": sorted(
                                q.stem.replace(".done", "") for q in p.glob("*.done"))}
    return None, {}


def stamp_dir(month: str) -> Path:
    p = WORK / month
    p.mkdir(parents=True, exist_ok=True)
    return p


def done(month: str, stage: str) -> bool:
    return (WORK / month / f"{stage}.done").is_file()


def mark(month: str, stage: str, info: dict | None = None) -> None:
    (stamp_dir(month) / f"{stage}.done").write_text(
        json.dumps({"at": now_bjt().strftime("%F %T"), **(info or {})}, ensure_ascii=False),
        encoding="utf-8")


def run(month: str, stage: str, cmds: list[list[str]], env: dict | None = None,
        force: str | None = None) -> None:
    if done(month, stage) and force != stage:
        log(f"SKIP {stage}（已完成）")
        return
    logdir = stamp_dir(month)
    e = dict(os.environ)
    if env:
        e.update(env)
    t0 = time.time()
    for cmd in cmds:
        log("RUN " + " ".join(cmd))
        with (logdir / f"{stage}.log").open("a", encoding="utf-8") as f:
            f.write(f"\n[{now_bjt():%F %T}] $ {' '.join(cmd)}\n")
            f.flush()
            p = subprocess.run(cmd, env=e, stdout=f, stderr=subprocess.STDOUT)
        if p.returncode != 0:
            raise SystemExit(f"阶段 {stage} 失败（rc={p.returncode}），日志：{logdir/f'{stage}.log'}")
    if stage == "post_staging":
        rep = json.loads((DEV / "work/post" / month / "report.json").read_text(encoding="utf-8"))
        checks = rep.get("checks", {})
        h = checks.get("HISTORY_UNCHANGED", {})
        hist_eq = all(v["formal"]["sha256"] == v["staging"]["sha256"]
                      for v in (h.get("history_tables") or {}).values())
        stats_ok = bool((h.get("stats_reproducible") or {}).get("ok"))
        others = [k for k in ("ROW_COUNTS", "SPOT_RECOMPUTE_3", "RELATION_INCREMENT")
                  if not checks.get(k, {}).get("ok")]
        if not (hist_eq and stats_ok) or others:
            raise SystemExit(f"staging 对账未过（history={hist_eq} stats={stats_ok} 其它={others}），"
                             f"不写 approved；日志 {logdir/'post_staging.log'}")
        (DEV / "work/post" / month / "approved").write_text(
            f"auto-approved by month_rollover at {now_bjt():%F %T}\n", encoding="utf-8")
        log("已写 approved（staging 对账通过）")
    mark(month, stage, {"seconds": round(time.time() - t0, 1)})
    log(f"DONE {stage}（{time.time()-t0:.0f}s）")


def snapshot_bases(month: str) -> Path:
    """月包基版快照：main 用 promote 的写前备份；v5/cap 在开工前快照。"""
    base = stamp_dir(month) / "base"
    base.mkdir(exist_ok=True)
    pairs = [("bazi_month_relation_local_v1.sqlite", MAIN_DB),
             ("v5_lowpoint_slice.sqlite", ROOT / "bazi_month_relation_tengod_dev_v1/data/v5_lowpoint_slice.sqlite"),
             ("market_cap_tier_v1.sqlite",
              ROOT / "bazi_month_relation_local_v1/extensions/market_cap_tier_v1/database/market_cap_tier_v1.sqlite")]
    for name, src in pairs:
        dst = base / name
        if not dst.exists() and src.is_file():
            try:
                os.link(src, dst)
            except OSError:
                import shutil
                shutil.copy2(src, dst)
    return base


def plan_stages(month: str, base: Path, base_month: str) -> list[tuple[str, list[list[str]], dict]]:
    d = DEV
    xw = ROOT / "allstock_xun_week_v1"
    stages = []
    stages.append(("source", [[nas_python(), str(ROOT / "scripts/fetch_nas_source.py"),
                               "--from-remote-list"]], {}))
    nas_cur = ROOT / "source_input/nas_source.duckdb"
    nas_old = WORK / month / "nas_source.pre_rollover.duckdb"
    nas_prep = (
        "from pathlib import Path; import shutil, sys; "
        "cur, bak = Path(sys.argv[1]), Path(sys.argv[2]); "
        "bak.parent.mkdir(parents=True, exist_ok=True); "
        "(cur.unlink() if bak.exists() else shutil.move(str(cur), str(bak))) if cur.exists() else None"
    )
    stages.append(("nas_source", [
        [PY311, "-c", nas_prep, str(nas_cur), str(nas_old)],
        [PY311, str(ROOT / "scripts/build_source_input.py")]], {}))
    stages.append(("post_staging", [[PY311, str(d / "tools/post_month.py"), "--month", month,
                                     "--as-of", source_max_date() or "", "--mode", "staging"]], {}))
    stages.append(("post_promote", [[PY311, str(d / "tools/post_month.py"), "--month", month,
                                     "--mode", "promote"]], {}))
    stages.append(("xw", [
        [PY311, str(xw / "scripts/w05_build_cells_multi.py")],
        [PY311, str(xw / "scripts/w06_build_rules_db_multi.py")],
        [PY311, str(xw / "scripts/w07_future_windows_multi.py")],
        [PY311, str(xw / "scripts/w08_presync_gates_multi.py")],
        [PY311, str(xw / "scripts/w09_sync_to_formal.py"), "--replace"]],
        {"XW_BACKUP_DIR": str(Path.home() / f"Backups/astock_local_v1_pre_xw_{month}")}))
    stages.append(("cap", [[PY311, str(ROOT / "bazi_month_relation_local_v1/extensions/market_cap_tier_v1/src/sync_after_main_update.py"),
                            "--accept"]],
                  {"CAP_TIER_MIRROR": str(ROOT / "source_mirror/正式源/全A日K_合并版")}))
    stages.append(("v5", [
        [sys.executable, str(ROOT / "scripts/unzip_year_csv.py"),
         str(ROOT / f"source_mirror/正式源/全A日K_合并版/{y}.zip"),
         str(ROOT / "source_input/v5_year_csv")] for y in month_years(month)] + [
        [V5PY, str(ROOT / "v5_lowpoint_ui_isolated/tools/extend_slice_month.py"),
         "--month", month, "--validate", base_month],
        [V5PY, str(ROOT / "v5_lowpoint_ui_isolated/tools/extend_slice_apply.py"),
         "--month", month]],
        {"V5_YEAR_CSV_DIR": str(ROOT / "source_input/v5_year_csv")}))
    stages.append(("pack", [[V5PY, str(ROOT / "scripts/build_month_pack.py"),
                             "--month", month, "--base-dir", str(base)]], {}))
    # 段库排在月包之后：段库没出来不该把主月包卡住（客户机主库照常入账），
    # 但 stamp 会缺 seg.done ⇒ 下一轮自动续跑（见 unfinished_month）。
    s08 = str(d / "tools/s08_append_month.py")
    stages.append(("seg", [[PY311, s08, "--month", month, "--stage", st]
                          for st in ("cal", "panel", "rows", "apply", "swap", "verify", "publish")] +
                  [[PY311, str(ROOT / "scripts/build_seg_pack.py"), "--month", month]], {}))
    # ETF 是独立支线，排在 A股整条链之后：它的读层验收仍按 2026-11-06 那次一次性补齐的
    # 基线写死（NAS ETF 正式源版本戳停在 2026-10-19），每月复跑必然判 false，
    # 不该把 A股入账一起卡住 ⇒ 列进 SOFT_STAGES：失败只登记、不写 stamp。
    stages.append(("etf_source", [
        [nas_python(), str(ROOT / "bazi_month_relation_etf_v1/catchup_20261106/scripts/01_fetch_source.py")],
        [PY311, str(ROOT / "bazi_month_relation_etf_v1/catchup_20261106/scripts/02_build_read_layer.py")],
        ["cp", str(ROOT / "bazi_month_relation_etf_v1/catchup_20261106/data/etf_source.duckdb"),
         str(ROOT / "bazi_month_relation_etf_v1/data/etf_source.duckdb")]], {}))
    return stages


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--watch", action="store_true")
    ap.add_argument("--force", default=None)
    args = ap.parse_args()
    if args.watch and not args.dry_run:
        args.execute = True

    def one_round(explicit: bool = False) -> int:
        month, ctx = unfinished_month()
        if not month:
            month, ctx = due_month()
        log(json.dumps(ctx, ensure_ascii=False))
        if not month:
            return 0
        if args.dry_run or not args.execute:
            # 只读预览：不建 base 快照、不占锁、不落任何 stamp（base 路径只算不 mkdir）
            for name, _cmds, _env in plan_stages(month, WORK / month / "base", ctx["db_max"]):
                log(("SKIP " if done(month, name) else "TODO ") + name)
            return 0
        run_id = new_run_id()
        if not sched_lock(run_id):
            if explicit:
                raise SystemExit("月度链锁被占：另一条月度链正在跑（work/update.lock），不并发")
            return 0
        started = now_bjt()
        ran: list[str] = []
        soft: list[str] = []
        try:
            base = snapshot_bases(month)
            rs = ROOT / "exports/month_pkgs" / f"rescale_{month}.csv"
            if not rs.is_file():
                log(f"WARN 缺少锚点缩放表 {rs.name}；月包将不含历史前复权缩放（仅影响有分红/送转的票）")
            for name, cmds, env in plan_stages(month, base, ctx["db_max"]):
                try:
                    run(month, name, cmds, env, args.force)
                except SystemExit as exc:
                    if name not in SOFT_STAGES:
                        raise
                    soft.append(name)
                    log(f"WARN 支线 {name} 未过（不阻断 A股入账）：{exc}")
                    continue
                ran.append(name)
            log(f"月转完成：{month}" + (f"（支线未过：{'、'.join(soft)}）" if soft else ""))
            report_to_scheduler(month, run_id, started, True, ran,
                                error="、".join(soft))
            return 0
        except BaseException as exc:
            report_to_scheduler(month, run_id, started, False, ran, str(exc))
            raise
        finally:
            sched_release(run_id)

    if args.status or args.dry_run:
        return one_round()
    if args.watch:
        while True:
            now = now_bjt()
            if 19 <= now.hour <= 23:
                try:
                    one_round()
                except SystemExit as exc:
                    log(f"本轮失败：{exc}；30 分钟后再试")
                except Exception as exc:  # noqa: BLE001
                    log(f"本轮异常：{type(exc).__name__}: {exc}")
                time.sleep(1800)
            else:
                time.sleep(600)
    return one_round(explicit=True)


if __name__ == "__main__":
    raise SystemExit(main())
