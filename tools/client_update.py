#!/usr/bin/env python3
"""客户机数据更新器（只用标准库，Python 3.9+，不需要 pip 装任何东西）。

它做的事：
  1. 读查询包根目录的 update_client.json（服务器地址 + 更新口令）
  2. 向 /api/update/manifest 查最新包日期，比本地 update_state.json 新才继续
  3. 下载 → 校验 sha256 与字节数 → 逐文件备份到 _update_backup/<日期>/ → 原子替换
  4. 写 update_state.json，页面下次请求就读到新数据（换数据不用重启页面服务）

失败一律保留旧数据：服务器不在（CF 530/1033/502）、口令不对（401）、哈希不符、
文件被占用（Windows 正在读）都只记日志，下个周期再试，绝不让页面打不开。
包内出现本机不认识的条目（服务端新增的页面数据等）只跳过该条目并记一行日志，
绝不中断整包——新老客户机可以并存，没有「必须赶在某时间前更新」的要求。

运行方式（2026-11-10 起由查询程序自己拉起，不再依赖根目录的旧脚本）：
    python tools/client_update.py --loop      # 常驻：启动即查，19:00-22:59 每 30 分钟，其余每 3 小时
    python tools/client_update.py --once      # 只查一次（页面「日更」按钮走这条）
    python tools/client_update.py --once --verbose

位置约定：
  * 脚本在 `bazi_month_relation_tengod_dev_v1/tools/`（跟 git 走）；
  * 配置与日志在**查询包根目录**（`update_client.json`、`update.log`、`update_state.json`），
    与 `Start_Windows.bat` 并排；配置不进仓库，git pull 不会动它。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

BJT = timezone(timedelta(hours=8))
# 与 app/double_pullback/config.py 的 REPORT_REVISION 保持一致：旧错误包无此标记
DP_REPORT_REVISION = "20261223-r2"
DP_ACTIVE_DIR = "survivor_report_v1/indicators/double_pullback"
DP_QUARANTINE_DIR = "survivor_report_v1/indicators/_quarantine_bad_dp"
HERE = Path(__file__).resolve().parent          # .../bazi_month_relation_tengod_dev_v1/tools
PKG_DIR = HERE.parent                            # .../bazi_month_relation_tengod_dev_v1
QUERY_ROOT = HERE.parents[1]                     # 查询包根（客户机上能看到 Start_Windows.bat 的那层）
DEFAULT_CFG = QUERY_ROOT / "update_client.json"
STATE_NAME = "update_state.json"
LOG_NAME = "update.log"

# 只允许更新页面数据所在的目录；包外路径一律跳过不写盘（防恶意/损坏包写到系统目录），
# 但不中断整包——新老版本可以并存，旧客户机遇到新功能文件照常更新其它数据。
ALLOWED_PREFIXES = (
    "source_input/live/",
    "bazi_month_relation_tengod_dev_v1/",
    "slot88_full_market_v1/",
    "today_watch_v1/ledger/",
    "today_watch_v1/data/",
    # 2026-11-20：生存者报告产物随更新包下发（当天各档 + latest）
    "survivor_report_v1/reports/",
    # 2026-12-23：多指标——双回踩日报/诊断/版本信息随更新包下发（只读）
    "survivor_report_v1/indicators/",
)

AM_WINDOW = (9 * 60 + 35, 15 * 60 + 25)   # 09:35–15:25 每 20 分钟查（盘中每 30 分钟更新，含 15:05 收盘包）
AM_INTERVAL = 20 * 60
DAY_WINDOW = (19 * 60, 22 * 60 + 59)      # 19:00–22:59 每 30 分钟查（晚间全天更）
DAY_INTERVAL = 30 * 60
NIGHT_INTERVAL = 180 * 60
_auth_printed = False


def now_bjt() -> datetime:
    return datetime.now(BJT)


def _log(root: Path, msg: str, also_print: bool = True) -> None:
    line = f"[{now_bjt().strftime('%F %T')}] {msg}\n"
    try:
        p = root / LOG_NAME
        if p.is_file() and p.stat().st_size > 2_000_000:
            p.replace(p.with_suffix(".log.1"))
        with p.open("a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass
    if also_print:
        try:
            print(line.rstrip(), flush=True)
        except OSError:
            pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_json(path: Path, obj: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def interval_for(now: datetime) -> int:
    mins = now.hour * 60 + now.minute
    if now.weekday() < 5:
        if AM_WINDOW[0] <= mins <= AM_WINDOW[1]:
            return AM_INTERVAL
        if DAY_WINDOW[0] <= mins <= DAY_WINDOW[1]:
            return DAY_INTERVAL
    return NIGHT_INTERVAL


def due(now: datetime, last_ts: float) -> bool:
    return (now.timestamp() - last_ts) >= interval_for(now)


class Offline(Exception):
    """服务器不可达/通道没开——保留旧数据，下个周期再试。"""


class AuthBad(Exception):
    """口令不对——重试也没用，需要重新安装配置。"""


class NoPackage(Exception):
    """服务器还没有任何包——等下一档。"""


def _request(url: str, token: str, timeout: float):
    req = urllib.request.Request(url, headers={
        "X-Update-Token": token,
        "User-Agent": "astock-updater/1.0",
    })
    return urllib.request.urlopen(req, timeout=timeout)


def fetch_manifest(base: str, token: str) -> dict:
    url = base.rstrip("/") + "/api/update/manifest"
    last = None
    for attempt in range(3):
        try:
            with _request(url, token, 20) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise AuthBad("更新口令不正确（401），请重新安装更新器配置") from exc
            if exc.code in (404, 503):
                raise NoPackage(f"服务器还没有更新包（HTTP {exc.code}）") from exc
            last = f"HTTP {exc.code}"
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(2 + attempt * 2)
    raise Offline(f"取清单失败：{last}")


def download(base: str, token: str, dest: Path, timeout: float = 300,
             path: str = "/api/update/package") -> None:
    url = base.rstrip("/") + (path if path.startswith("/") else "/" + path)
    last = None
    for attempt in range(3):
        try:
            with _request(url, token, timeout) as r, dest.open("wb") as f:
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
            return
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise AuthBad("下载被拒（401）：口令不正确") from exc
            if exc.code in (404, 503):
                raise NoPackage(f"包暂不可下载（HTTP {exc.code}）") from exc
            last = f"HTTP {exc.code}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = f"{type(exc).__name__}: {exc}"
        dest.unlink(missing_ok=True)
        time.sleep(3 + attempt * 3)
    raise Offline(f"下载失败：{last}")


def _resolve_member(root: Path, name: str) -> Path:
    """校验包内路径并解析到本地目标；不合法/不在白名单抛 ValueError。

    调用方决定语义：日更包逐条跳过（新老客户机并存），段增量包视为损坏整包报错。
    """
    rel = name.replace("\\", "/").lstrip("/")
    if not rel or ".." in Path(rel).parts:
        raise ValueError(f"包内路径非法：{name!r}")
    if not any(rel.startswith(p) for p in ALLOWED_PREFIXES):
        raise ValueError(f"包内路径不在允许范围：{name!r}")
    target = (root / rel).resolve()
    if not target.is_relative_to(root.resolve()):
        raise ValueError(f"包内路径越界：{name!r}")
    return target


def _replace_file(root: Path, rel: str, data: bytes, stamp: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    backup = root / "_update_backup" / stamp / rel
    if target.exists() and not backup.exists():
        backup.parent.mkdir(parents=True, exist_ok=True)
        try:
            backup.write_bytes(target.read_bytes())
        except OSError:
            pass
    tmp = target.with_name(target.name + ".new")
    tmp.write_bytes(data)
    err = None
    # Windows 下文件可能正被查询请求打开；逐秒重试，最多 60 秒
    for _ in range(60):
        try:
            os.replace(tmp, target)
            return
        except PermissionError as exc:
            err = exc
            time.sleep(1)
    tmp.unlink(missing_ok=True)
    raise PermissionError(f"替换失败（文件被占用）：{rel} {err}")


DP_FILE_NAME_RE = re.compile(r"^double_pullback_(\d{4}-\d{2}-\d{2})\.json$")
DP_MD_NAME_RE = re.compile(r"^double_pullback_(\d{4}-\d{2}-\d{2})\.md$")
DP_DIAG_NAME_RE = re.compile(r"^diagnosis_(\d{4}-\d{2}-\d{2})\.json$")


def _valid_date_str(s) -> bool:
    s = str(s or "")
    if len(s) != 10:
        return False
    try:
        return datetime.strptime(s, "%Y-%m-%d").strftime("%Y-%m-%d") == s
    except ValueError:
        return False


def _dp_read_json(path: Path):
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def _dp_render_markdown(rep: dict):
    """以合格 JSON 重新渲染 Markdown（与主仓 report.render_markdown 一致）；不可用时返回 None。"""
    try:
        app_dir = Path(__file__).resolve().parent.parent / "app"
        if str(app_dir) not in sys.path:
            sys.path.insert(0, str(app_dir))
        from double_pullback.report import render_markdown  # noqa: WPS433
        return render_markdown(rep)
    except Exception:  # noqa: BLE001
        return None


def _dp_md_matches(path: Path, rep: dict) -> bool | None:
    exp = _dp_render_markdown(rep)
    if exp is None:
        return None
    try:
        return path.is_file() and path.read_bytes() == exp.encode("utf-8")
    except OSError:
        return False


def _dp_report_valid(path: Path, date_str: str | None = None) -> bool:
    """逐文件校验日报：修订标记、指标身份、状态、在市数、日期与文件名一致。"""
    obj = _dp_read_json(path)
    if not obj:
        return False
    if str(obj.get("report_revision") or "") != DP_REPORT_REVISION:
        return False
    if str(obj.get("indicator_id") or "") != "double_pullback":
        return False
    if str(obj.get("status") or "") != "ok":
        return False
    uc = obj.get("universe_count")
    if isinstance(uc, bool) or not isinstance(uc, int) or uc <= 0:
        return False
    d = str(obj.get("asof_date") or "")
    if not _valid_date_str(d):
        return False
    m = DP_FILE_NAME_RE.match(path.name)
    if m and m.group(1) != d:
        return False
    if date_str is not None and d != date_str:
        return False
    return True


def _dp_diag_valid(path: Path, date_str: str | None = None) -> bool:
    """逐文件校验诊断：修订/日期/必填 count+universe_count/明细数，并与同日在市数一致。"""
    obj = _dp_read_json(path)
    if not obj:
        return False
    if str(obj.get("report_revision") or "") != DP_REPORT_REVISION:
        return False
    d = str(obj.get("asof_date") or "")
    if not _valid_date_str(d):
        return False
    m = DP_DIAG_NAME_RE.match(path.name)
    if m and m.group(1) != d:
        return False
    if date_str is not None and d != date_str:
        return False
    if "count" not in obj or "universe_count" not in obj:
        return False
    stocks = obj.get("stocks")
    if not isinstance(stocks, dict):
        return False
    try:
        declared = int(obj.get("count"))
        universe = int(obj.get("universe_count"))
    except (TypeError, ValueError):
        return False
    if declared != len(stocks) or universe != declared:
        return False
    # 若同日报告存在且合格，诊断在市数必须与报告一致；孤立诊断（报告缺失/不合格）
    # 保留原件但不在此处误判为合格，读取端会依赖同日合格日报拒绝查询。
    rep_path = path.parent / f"double_pullback_{d}.json"
    if rep_path.is_file() and _dp_report_valid(rep_path, d):
        rep = _dp_read_json(rep_path) or {}
        try:
            if int(rep.get("universe_count")) != universe:
                return False
        except (TypeError, ValueError):
            return False
    return True


def _dp_valid_report_dates(reports: Path) -> list[str]:
    dates = []
    for p in reports.glob("double_pullback_????-??-??.json"):
        m = DP_FILE_NAME_RE.match(p.name)
        if m and _dp_report_valid(p, m.group(1)):
            dates.append(m.group(1))
    return sorted(set(dates))


def _dp_latest_json_ok(reports: Path, latest_date: str) -> bool:
    """latest.json 必须带修订标记、日期为最新有效日、内容与最新日报一致。"""
    lj = reports / "latest.json"
    latest_rep = reports / f"double_pullback_{latest_date}.json"
    if not lj.is_file() or not latest_rep.is_file():
        return False
    obj = _dp_read_json(lj)
    rep = _dp_read_json(latest_rep)
    if not obj or not rep:
        return False
    if str(obj.get("report_revision") or "") != DP_REPORT_REVISION:
        return False
    return obj == rep


def _dp_latest_md_ok(reports: Path, latest_date: str) -> bool:
    lm = reports / "latest.md"
    if not lm.is_file():
        return False
    rep = _dp_read_json(reports / f"double_pullback_{latest_date}.json")
    if not rep:
        return False
    return bool(_dp_md_matches(lm, rep))


def _dp_report_revision(path: Path) -> str:
    obj = _dp_read_json(path)
    return str(obj.get("report_revision") or "") if obj else ""


def _quarantine_legacy_dp(root: Path, stamp: str) -> str:
    """把旧错误包遗留/不合格的双回踩文件移出默认展示（保留原件，不删除）。

    - 没有任何带本版修订标记的有效日报：整个活动目录移入隔离区（旧包/干净包场景）；
    - 有有效日报但存在混存：逐文件移走无修订标记、日期错配、内容不一致的
      日报/对应 MD/诊断/latest.json/latest.md，保留合格 r2 文件。
    """
    active = root / DP_ACTIVE_DIR
    if not active.is_dir():
        return ""
    reports = active / "reports"
    if not reports.is_dir():
        return ""
    valid_dates = _dp_valid_report_dates(reports)
    base = root / DP_QUARANTINE_DIR / stamp
    if not valid_dates:
        if not any(reports.iterdir()):
            return ""
        base.mkdir(parents=True, exist_ok=True)
        dst = base / "double_pullback"
        i = 1
        while dst.exists():
            i += 1
            dst = base / f"double_pullback_{i}"
        try:
            shutil.move(str(active), str(dst))
        except OSError as exc:
            _log(root, f"双回踩旧报告隔离失败（保留原处）：{type(exc).__name__}: {exc}",
                 also_print=False)
            return ""
        _log(root, f"双回踩旧版/未校验报告已移出默认展示（原件保留于 {dst}）",
             also_print=False)
        return str(dst)

    latest_date = valid_dates[-1]
    dst = base / "legacy_files"
    i = 1
    while dst.exists():
        i += 1
        dst = base / f"legacy_files_{i}"
    moved = 0
    moved_names: set[str] = set()

    def _move(q: Path) -> None:
        nonlocal moved
        if not q.is_file() or q.name in moved_names:
            return
        dst.mkdir(parents=True, exist_ok=True)
        target = dst / q.name
        if target.exists():
            target = dst / f"{q.stem}_{time.time_ns()}{q.suffix}"
        try:
            shutil.move(str(q), str(target))
            moved += 1
            moved_names.add(q.name)
        except OSError as exc:
            _log(root, f"双回踩旧文件隔离失败 {q.name}："
                       f"{type(exc).__name__}: {exc}", also_print=False)

    def _repair_after_quarantine(md_path: Path, rep: dict) -> None:
        """隔离旧 Markdown 后，以合格 JSON 重新生成正确文件（保留隔离原件）。"""
        exp = _dp_render_markdown(rep)
        if exp is None:
            return
        try:
            tmp = md_path.with_name(md_path.name + ".new")
            tmp.write_bytes(exp.encode("utf-8"))
            os.replace(tmp, md_path)
        except OSError:
            pass

    for p in sorted(reports.iterdir(), key=lambda x: x.name):
        if not p.is_file():
            continue
        name = p.name
        m = DP_FILE_NAME_RE.match(name)
        if m:
            if not _dp_report_valid(p, m.group(1)):
                _move(p)
                _move(p.with_suffix(".md"))
            else:
                rep = _dp_read_json(p) or {}
                md_path = p.with_suffix(".md")
                same = _dp_md_matches(md_path, rep)
                if same is False:
                    _move(md_path)
                    _repair_after_quarantine(md_path, rep)
            continue
        m = DP_MD_NAME_RE.match(name)
        if m:
            j = p.with_suffix(".json")
            if not (j.is_file() and _dp_report_valid(j, m.group(1))):
                _move(p)
            else:
                rep = _dp_read_json(j) or {}
                if _dp_md_matches(p, rep) is False:
                    _move(p)
                    _repair_after_quarantine(p, rep)
            continue
        m = DP_DIAG_NAME_RE.match(name)
        if m:
            if not _dp_diag_valid(p, m.group(1)):
                _move(p)
            continue
        if name == "latest.json":
            if not _dp_latest_json_ok(reports, latest_date):
                _move(p)
            continue
        if name == "latest.md":
            if not _dp_latest_md_ok(reports, latest_date):
                _move(p)
                rep_latest = _dp_read_json(reports / f"double_pullback_{latest_date}.json")
                if rep_latest:
                    _repair_after_quarantine(p, rep_latest)
            continue
    # 遍历结束后单独做 latest.md 存在性检查：完全缺失时也要按最新合格日报补建
    lm_path = reports / "latest.md"
    if not _dp_latest_md_ok(reports, latest_date):
        _move(lm_path)
        rep_latest = _dp_read_json(reports / f"double_pullback_{latest_date}.json")
        if rep_latest:
            _repair_after_quarantine(lm_path, rep_latest)
    if moved:
        _log(root, f"双回踩旧版/不合格文件 {moved} 个已移出默认展示（原件保留于 {dst}）",
             also_print=False)
    return str(dst) if moved else ""


def apply_package(root: Path, zpath: Path, date: str) -> tuple[int, list[str]]:
    """应用日更包：逐文件校验并替换。

    白名单外的条目（如服务端新增的页面数据目录）只跳过并记录，不中断整包——
    老客户机遇到新包照常更新数据，跑完代码更新后自然开始接收新文件。
    返回 (已应用文件数, 跳过条目列表)。
    """
    stamp = date.replace("-", "")
    count = 0
    skipped: list[str] = []
    with zipfile.ZipFile(zpath) as zf:
        names = [i.filename for i in zf.infolist() if not i.is_dir()]
        for name in names:
            try:
                target = _resolve_member(root, name)
            except ValueError as exc:
                skipped.append(f"{name}（{exc}）")
                continue
            rel = str(target.relative_to(root.resolve())).replace(os.sep, "/")
            _replace_file(root, rel, zf.read(name), stamp)
            count += 1
    # 旧错误包被安装过的客户机：无修订标记的双回踩报告退出默认展示，原件备查
    _quarantine_legacy_dp(root, stamp)
    _prune_backups(root, keep=3)
    return count, skipped


def _prune_backups(root: Path, keep: int = 3) -> None:
    base = root / "_update_backup"
    if not base.is_dir():
        return
    dirs = sorted([d for d in base.iterdir() if d.is_dir()], key=lambda d: d.name,
                  reverse=True)
    for d in dirs[keep:]:
        for p in sorted(d.rglob("*"), reverse=True):
            try:
                p.unlink() if p.is_file() else p.rmdir()
            except OSError:
                pass
        try:
            d.rmdir()
        except OSError:
            pass


def run_cycle(root: Path, cfg: dict, quiet: bool = False, verbose: bool = False) -> str:
    """一轮更新：先拿本轮互斥锁，再交给 `_run_cycle_body`。

    锁分成两把是 2026-11-10 的改动：
      * `update_loop.lock` —— 只证明「已有一个 --loop 常驻在跑」，拿不到就退出；
      * `update.lock`      —— 每次真正下载/替换时占用，跑完即放。
    以前 --loop 一启动就把唯一的锁攥到进程结束，页面的「日更」按钮永远被判成
    「已有另一个更新器在运行」，等于按钮不存在。拆开后，后台巡检与手动点一下
    互斥但都可以真正执行：谁先拿到谁跑，另一个明确回 busy。
    """
    lock = _acquire_lock(root / "update.lock")
    if lock is None:
        _log(root, "已有另一个更新器正在更新，本次跳过", also_print=not quiet)
        return "busy"
    try:
        return _run_cycle_body(root, cfg, quiet=quiet, verbose=verbose)
    finally:
        try:
            lock.close()
        except OSError:
            pass


def _local_max_month(root: Path) -> str | None:
    db = root / "bazi_month_relation_local_v1/database/bazi_month_relation_local_v1.sqlite"
    if not db.is_file():
        return None
    try:
        con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            return con.execute("SELECT MAX(month_id) FROM monthly_facts").fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error:
        return None


def _month_pack_matches(root: Path, pm: dict) -> tuple[bool, str]:
    """应用前先核对每一库的基版指纹；任何一库不符就整包不装，避免半更新。"""
    try:
        import apply_month as AM
    except Exception as exc:  # noqa: BLE001
        return False, f"无法导入 apply_month：{exc}"
    for dbname, rel in AM.TARGETS.items():
        fi = (pm.get("databases") or {}).get(dbname)
        if not fi:
            continue
        base_fp = (fi.get("fingerprints") or {}).get("base")
        target = root / rel
        if not base_fp or not target.is_file():
            continue
        try:
            con = sqlite3.connect(target.resolve().as_uri() + "?mode=ro", uri=True)
            try:
                got = AM.fingerprint(con, AM.FP_TABLE[dbname])
            finally:
                con.close()
        except sqlite3.Error as exc:
            return False, f"{dbname} 读取失败：{exc}"
        diff = {k: (base_fp.get(k), got.get(k)) for k in base_fp
                if base_fp.get(k) != got.get(k)}
        if diff:
            return False, f"{dbname} 指纹不符 {diff}"
    return True, ""


def _apply_daily(root: Path, base: str, token: str, man: dict, state: dict,
                 state_path: Path, say: bool) -> str:
    date = str(man.get("date") or "")
    if len(date) != 10:
        raise ValueError(f"清单日期非法：{date!r}")
    remote_sha = str(man.get("sha256") or "")
    local_date = str(state.get("date") or "")
    local_sha = str(state.get("sha256") or "")
    if local_date and (
        date < local_date
        or (date == local_date and (not remote_sha or remote_sha == local_sha))
    ):
        _log(root, f"日更已是最新（{state['date']}）", also_print=say)
        return "current"
    name = str(man.get("file") or "")
    if not name.startswith("update_") or not name.endswith(".zip"):
        raise ValueError(f"清单文件名非法：{name!r}")
    session = str((man.get("slice") or {}).get("session") or "")
    tag = f" {session}" if session else ""
    _log(root, f"发现日更包 {date}{tag}（本地 {state.get('date') or '—'}），开始下载")
    tmp = root / "_update_download.zip"
    tmp.unlink(missing_ok=True)
    download(base, token, tmp)
    size = tmp.stat().st_size
    if int(man.get("bytes") or -1) != size:
        tmp.unlink(missing_ok=True)
        raise ValueError(f"字节数不符：清单 {man.get('bytes')} 实际 {size}")
    digest = sha256_file(tmp)
    if digest != str(man.get("sha256") or ""):
        tmp.unlink(missing_ok=True)
        raise ValueError(f"sha256 不符：清单 {str(man.get('sha256'))[:12]} 实际 {digest[:12]}")
    count, skipped = apply_package(root, tmp, date)
    tmp.unlink(missing_ok=True)
    state.setdefault("schema", "astock_client_update_v1")
    state.update({
        "date": date, "file": name, "sha256": digest, "entries": count,
        "skipped_entries": len(skipped),
        "session": session or "PM",
        "applied_at_bjt": now_bjt().strftime("%Y-%m-%dT%H:%M:%S+08:00"),
    })
    save_json(state_path, state)
    if skipped:
        _log(root, f"跳过 {len(skipped)} 个本机不认识的包内条目（不影响数据更新）："
                   + "；".join(skipped[:3]) + ("…" if len(skipped) > 3 else ""))
    _log(root, f"日更完成：数据已到 {date}（{count} 个文件）")
    return "updated"


def _apply_month_packs(root: Path, base: str, token: str, man: dict, state: dict,
                       state_path: Path, say: bool) -> str:
    packs = man.get("month_packs") or []
    if not packs:
        return "skipped"
    latest = max(str(p.get("month")) for p in packs)
    if state.get("month") and str(state["month"]) >= latest:
        return "current"
    local = _local_max_month(root)
    if not local:
        _log(root, "主库不存在或读不到月份，跳过月包")
        return "skipped"
    updated = False
    for _ in range(6):
        if str(local) >= latest:
            break
        pack = next((p for p in packs if str(p.get("base_max_month")) == str(local)), None)
        if not pack:
            _log(root, f"[需全量] 主库在 {local}，没有以它为基版的月包（最新 {latest}）")
            return "gap"
        name = str(pack.get("file") or "")
        if not name.startswith("month_pack_") or not name.endswith(".zip"):
            raise ValueError(f"月包文件名非法：{name!r}")
        _log(root, f"月包 {pack.get('month')}（{pack.get('base_max_month')}→"
                   f"{pack.get('target_max_month')}）开始下载", also_print=say)
        tmp = root / "_update_month.zip"
        tmp.unlink(missing_ok=True)
        download(base, token, tmp, timeout=900,
                 path=f"/api/update/month_package?month={pack.get('month')}")
        size = tmp.stat().st_size
        if int(pack.get("bytes") or -1) != size:
            tmp.unlink(missing_ok=True)
            raise ValueError(f"月包字节数不符：清单 {pack.get('bytes')} 实际 {size}")
        digest = sha256_file(tmp)
        if digest != str(pack.get("sha256") or ""):
            tmp.unlink(missing_ok=True)
            raise ValueError(f"月包 sha256 不符：{str(pack.get('sha256'))[:12]} vs {digest[:12]}")
        with zipfile.ZipFile(tmp) as zf:
            pm = json.loads(zf.read("manifest.json").decode("utf-8"))
        ok, why = _month_pack_matches(root, pm)
        if not ok:
            tmp.unlink(missing_ok=True)
            _log(root, f"[需全量] 月包 {pack.get('month')} 无法套用：{why}")
            return "gap"
        rc = subprocess.run(
            [sys.executable, str(HERE / "apply_month.py"),
             "--pack", str(tmp), "--root", str(root)],
            capture_output=True, text=True)
        tmp.unlink(missing_ok=True)
        for line in (rc.stdout or "").strip().splitlines()[-4:]:
            _log(root, "  " + line, also_print=say)
        if rc.returncode != 0:
            _log(root, f"[失败] 月包应用失败：{(rc.stdout or '')[-300:]}{(rc.stderr or '')[-300:]}")
            return "failed"
        local = str(pack.get("target_max_month") or pack.get("month"))
        state.update({"month": str(pack.get("month")), "month_file": name,
                      "month_applied_at_bjt": now_bjt().strftime("%Y-%m-%dT%H:%M:%S+08:00")})
        save_json(state_path, state)
        updated = True
    return "updated" if updated else "current"


def _apply_seg_pack(root: Path, base: str, token: str, man: dict, state: dict,
                    state_path: Path, say: bool) -> str:
    seg = man.get("seg_pack")
    if not seg or not seg.get("month"):
        return "skipped"
    month = str(seg.get("month"))
    if state.get("seg") and str(state["seg"]) >= month:
        return "current"
    if not (root / "slot88_full_market_v1/data/parquet_n3").is_dir():
        _log(root, "[需全量] 缺少 100%段基础库（parquet_n3），无法只装增量")
        return "gap"
    name = str(seg.get("file") or "")
    if not name.startswith("seg_pack_") or not name.endswith(".zip"):
        raise ValueError(f"增量包文件名非法：{name!r}")
    _log(root, f"100%段增量 {month} 开始下载", also_print=say)
    tmp = root / "_update_seg.zip"
    tmp.unlink(missing_ok=True)
    download(base, token, tmp, timeout=900, path="/api/update/seg_package")
    size = tmp.stat().st_size
    if int(seg.get("bytes") or -1) != size:
        tmp.unlink(missing_ok=True)
        raise ValueError(f"增量包字节数不符：清单 {seg.get('bytes')} 实际 {size}")
    digest = sha256_file(tmp)
    if digest != str(seg.get("sha256") or ""):
        tmp.unlink(missing_ok=True)
        raise ValueError(f"增量包 sha256 不符：{str(seg.get('sha256'))[:12]} vs {digest[:12]}")
    stamp = "seg_" + month.replace("-", "")
    count = 0
    with zipfile.ZipFile(tmp) as zf:
        try:
            pm = json.loads(zf.read("manifest.json").decode("utf-8"))
        except KeyError:
            tmp.unlink(missing_ok=True)
            raise ValueError("增量包缺少 manifest.json")
        if pm.get("schema") not in ("astock_seg_pack_v1", "astock_seg_pack_v2"):
            tmp.unlink(missing_ok=True)
            raise ValueError(f"未知增量包格式：{pm.get('schema')}")
        if pm.get("schema") == "astock_seg_pack_v2":
            local = {}
            try:
                local = json.loads(
                    (root / "slot88_full_market_v1/data/seg_meta.json")
                    .read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
            if local.get("schema") != "astock_seg_meta_v2":
                tmp.unlink(missing_ok=True)
                _log(root, "[需全量] 100%段基础库还是旧 schema，跳过本次 v2 增量；"
                           "请先替换 parquet_n3 基础库（约 3.7GB）")
                return "gap"
        for f in pm.get("files") or []:
            data = zf.read(f["path"])
            if len(data) != int(f.get("bytes", -1)):
                tmp.unlink(missing_ok=True)
                raise ValueError(f"增量文件字节不符：{f['path']}")
            if sha256_bytes(data) != f.get("sha256"):
                tmp.unlink(missing_ok=True)
                raise ValueError(f"增量文件 sha256 不符：{f['path']}")
            target = _resolve_member(root, f["path"])
            rel = str(target.relative_to(root.resolve())).replace(os.sep, "/")
            _replace_file(root, rel, data, stamp)
            count += 1
    tmp.unlink(missing_ok=True)
    _prune_backups(root, keep=5)
    state.update({"seg": month, "seg_file": name, "seg_entries": count,
                  "seg_applied_at_bjt": now_bjt().strftime("%Y-%m-%dT%H:%M:%S+08:00")})
    save_json(state_path, state)
    _log(root, f"100%段增量已到 {month}（{count} 个文件）")
    return "updated"


def _run_cycle_body(root: Path, cfg: dict, quiet: bool = False,
                    verbose: bool = False) -> str:
    say = verbose or not quiet
    state_path = root / STATE_NAME
    state = load_json(state_path)
    base = str(cfg.get("server") or "").strip()
    token = str(cfg.get("token") or "").strip()
    if not base or not token:
        _log(root, "配置不完整：update_client.json 缺 server 或 token")
        return "no_config"
    try:
        man = fetch_manifest(base, token)
        results = {}
        results["daily"] = _apply_daily(root, base, token, man, state, state_path, say)
        results["month"] = _apply_month_packs(root, base, token, man, state, state_path, say)
        results["seg"] = _apply_seg_pack(root, base, token, man, state, state_path, say)
        labels = {"daily": "日更", "month": "主库月包", "seg": "100%段"}
        _log(root, "本轮结果：" + "，".join(f"{labels.get(k, k)}={v}"
                                            for k, v in results.items()),
             also_print=say)
        if "gap" in results.values():
            return "gap"
        if "failed" in results.values():
            return "failed"
        if "updated" in results.values():
            return "updated"
        return "current"
    except AuthBad as exc:
        global _auth_printed
        if not _auth_printed:
            _auth_printed = True
            print(f"[需处理] {exc}", flush=True)
        _log(root, f"[需处理] {exc}", also_print=False)
        return "auth"
    except NoPackage as exc:
        _log(root, str(exc), also_print=say)
        return "no_package"
    except Offline as exc:
        _log(root, str(exc), also_print=say)
        return "offline"
    except (ValueError, zipfile.BadZipFile, PermissionError, OSError) as exc:
        _log(root, f"[失败] 更新未应用，保留旧数据：{type(exc).__name__}: {exc}")
        return "failed"


def _acquire_lock(path: Path):
    """互斥锁：--loop 用 update_loop.lock 防重复常驻，每轮更新用 update.lock 防并发写。
    句柄要一直被引用，否则锁会被 GC 释放。"""
    try:
        fh = path.open("w")
    except OSError:
        return None
    try:
        try:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except ImportError:
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        return fh
    except OSError:
        fh.close()
        return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", action="store_true", help="常驻，按时间窗口重试")
    ap.add_argument("--once", action="store_true", help="只查一次")
    ap.add_argument("--config", default=str(DEFAULT_CFG))
    ap.add_argument("--root", default="", help="查询包根目录（默认取脚本向上两层）")
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args()

    cfg = load_json(Path(a.config))
    root = Path(a.root).resolve() if a.root else Path(cfg.get("root") or QUERY_ROOT).resolve()
    if not root.is_dir():
        print(f"[FAIL] 根目录不存在：{root}", file=sys.stderr)
        return 2
    quiet = bool(cfg.get("quiet")) and not a.verbose
    if a.once or not a.loop:
        st = run_cycle(root, cfg, verbose=True)
        return 0 if st in ("updated", "current", "busy") else 1

    lock = _acquire_lock(root / "update_loop.lock")
    if lock is None:
        print("已有另一个常驻更新器在运行，本次退出。", flush=True)
        return 0
    _log(root, "更新器启动：启动即查；工作日 19:00-22:59 每 30 分钟，其余每 3 小时")
    last_ts = 0.0
    while True:
        try:
            now = now_bjt()
            if last_ts == 0.0 or due(now, last_ts):
                run_cycle(root, cfg, quiet=quiet)
                last_ts = time.time()
        except Exception as exc:  # noqa: BLE001  任何异常都不能让更新器退出
            try:
                _log(root, f"[异常] {type(exc).__name__}: {exc}")
            except Exception:  # noqa: BLE001
                pass
            last_ts = time.time()
        time.sleep(60)


if __name__ == "__main__":
    raise SystemExit(main())
