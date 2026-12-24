"""应用内常驻：每天 19:05 起最多 4 次尝试，把 NAS 当日数据刷进"当月层"。

背景（2026-10-29 起）：NAS 夜间链改为 17:00 开跑，约 18:10 齐（对方估算 55–70 分钟，
最晚重试顺延到 19:00）。本任务因此从 19:05 起尝试：
    19:05 / 19:40 / 20:20 / 21:00
成功判据 = 拉取门禁目标日相比上次前进（数据真的更新了）；四档都没等到就当天收工。

边界：
- 调用 scripts/pull_nas_daily.py 与 scripts/build_live_slice.py（两者都有门禁与哈希校验）；
  建库成功后再调 slot88_full_market_v1/scripts/sync_live_60m.py 刷新当月 60 分钟线
  （100%段「本月线」用；失败只记日志，不影响日线）
- 不碰正式库、不碰月度调度器、不碰 NAS 写路径
- 线程 daemon=True，任何异常只进日志，不影响查询服务
- 状态/日志：<app>/data/live_daily_state.json、<app>/data/live_daily.log
- 周末不跑；节假日跑也只会因"目标日未前进"计一次失败，无害
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

# 模拟盘（雪球组合）引擎：可选模块——easytrader 缺失/任何原因 import 失败都不影响本文件主链
try:
    from paper_trade import engine as paper_engine
except Exception:  # noqa: BLE001
    paper_engine = None
try:
    from paper_trade.lock import acquire as _lock_acquire
except Exception:  # noqa: BLE001
    _lock_acquire = None

BJT = timezone(timedelta(hours=8))
AM_SLOTS = ((11, 40), (11, 55), (12, 15), (12, 40))
INTRA_SLOTS = ((10, 5), (10, 35), (11, 5), (13, 35), (14, 5), (14, 35), (15, 5), (15, 12))
INTRA_END = (15, 25)
SLOTS = ((19, 5), (19, 40), (20, 20), (21, 0))
MIN_AM_RETRY_GAP = timedelta(minutes=12)
MIN_RETRY_GAP = timedelta(minutes=20)
_state_lock = threading.Lock()
# flock 的句柄必须一直被引用：局部变量被垃圾回收时文件会关闭，锁随即释放（2026-10-29 踩过）
_lock_handles: list = []


def _now() -> datetime:
    return datetime.now(BJT)


def _load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(path: Path, state: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def _log(path: Path, line: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(f"[{_now().strftime('%F %T')}] {line}\n")
    except OSError:
        pass


def next_action(state: dict, now: datetime):
    """纯函数：返回 'run' / 'wait'。便于单测，不碰 IO。

    state: {date, attempts, done, last_attempt_at}
    """
    today = now.strftime("%F")
    if state.get("date") != today:
        return "run" if _past_first_slot(now) else "wait"
    if state.get("done"):
        return "wait"
    attempts = int(state.get("attempts") or 0)
    if attempts >= len(SLOTS):
        return "wait"
    slot_h, slot_m = SLOTS[attempts]
    slot_dt = now.replace(hour=slot_h, minute=slot_m, second=0, microsecond=0)
    if now < slot_dt:
        return "wait"
    last = state.get("last_attempt_at") or ""
    if last:
        try:
            last_dt = datetime.fromisoformat(last)
            if now - last_dt < MIN_RETRY_GAP:
                return "wait"
        except ValueError:
            pass
    return "run"


def _past_first_slot(now: datetime) -> bool:
    h, m = SLOTS[0]
    return now >= now.replace(hour=h, minute=m, second=0, microsecond=0)


def _past_first_am_slot(now: datetime) -> bool:
    h, m = AM_SLOTS[0]
    return now >= now.replace(hour=h, minute=m, second=0, microsecond=0)


def next_am_action(state: dict, now: datetime) -> str:
    """纯函数：午盘半日更新（11:40 起至晚间首档前）返回 'run' / 'wait'。"""
    if _past_first_slot(now):
        return "wait"
    today = now.strftime("%F")
    if state.get("date") != today:
        return "run" if _past_first_am_slot(now) else "wait"
    if state.get("am_done") or state.get("done"):
        return "wait"
    attempts = int(state.get("am_attempts") or 0)
    if attempts >= len(AM_SLOTS):
        return "wait"
    slot_h, slot_m = AM_SLOTS[attempts]
    slot_dt = now.replace(hour=slot_h, minute=slot_m, second=0, microsecond=0)
    if now < slot_dt:
        return "wait"
    last = state.get("am_last_attempt_at") or ""
    if last:
        try:
            last_dt = datetime.fromisoformat(last)
            if now - last_dt < MIN_AM_RETRY_GAP:
                return "wait"
        except ValueError:
            pass
    return "run"


def next_intra_action(state: dict, now: datetime) -> str:
    """纯函数：盘中 30 分钟档（10:05…15:05）返回 'run' / 'wait'。"""
    if _past_first_slot(now):
        return "wait"
    if now >= now.replace(hour=INTRA_END[0], minute=INTRA_END[1], second=0, microsecond=0):
        return "wait"
    done = set(state.get("intra_slots_done") or [])
    due = []
    for h, m in INTRA_SLOTS:
        slot = f"{h:02d}:{m:02d}"
        if now >= now.replace(hour=h, minute=m, second=0, microsecond=0) and slot not in done:
            due.append(slot)
    if not due:
        return "wait"
    last = state.get("intra_last_attempt_at") or ""
    if last:
        try:
            if now - datetime.fromisoformat(last) < timedelta(minutes=5):
                return "wait"
        except ValueError:
            pass
    return "run"


def _scripts_dir(root: Path) -> Path:
    """拉取/建库脚本在项目根（dev_v1 的上一级）的 scripts/ 下；
    兼容有人把脚本放 dev_v1/scripts 的情况。"""
    for cand in (root.parent / "scripts", root / "scripts"):
        if (cand / "pull_nas_daily.py").is_file():
            return cand
    return root.parent / "scripts"


_py_cache: str = ""


def _python_for_pull(log_path: Path | None = None) -> str:
    """选一个装了 paramiko 的解释器跑拉取（服务进程的 uv-python 可能没有）。

    2026-12-14：uv 3.11 + 持久 PYTHONPATH 优先探测；探测失败不再永久缓存
    （缓存失败值会让依赖装好后也无法自愈）。
    """
    global _py_cache
    if _py_cache:
        return _py_cache
    cands = [sys.executable, TW_VENV_PYTHON, TW_UV_PYTHON, "/opt/homebrew/bin/python3",
             "/opt/homebrew/bin/python3.14", "/opt/homebrew/bin/python3.13",
             "/usr/local/bin/python3", "/usr/bin/python3"]
    base_env = os.environ.copy()
    env_variants = [base_env]
    for site in (TW_DEFAULT_PYTHONPATH, TW_LEGACY_PYTHONPATH):
        if os.path.isdir(site):
            env_variants.append({**base_env, "PYTHONPATH": site})
    for penv in env_variants:
        for c in cands:
            if not c or not os.path.exists(c):
                continue
            try:
                r = subprocess.run([c, "-c", "import paramiko"],
                                   capture_output=True, timeout=15, env=penv)
                if r.returncode == 0:
                    _py_cache = c
                    return c
            except (OSError, subprocess.TimeoutExpired):
                continue
    if log_path is not None:
        _log(log_path, f"未找到能 import paramiko 的 Python（试了 {len(cands)} 个"
                       f"×{len(env_variants)} 组环境），本次拉取将失败；"
                       f"依赖自愈：python3 scripts/ensure_chain_deps.py")
    return sys.executable


def _mirror_dir(root: Path) -> Path:
    """拉取原件目录：项目根下的 source_mirror_live/（兼容 dev_v1 下的情况）。"""
    for cand in (root.parent / "source_mirror_live", root / "source_mirror_live"):
        if cand.is_dir():
            return cand
    return root.parent / "source_mirror_live"


def today_watch_actions(done: bool, target: str, prev_target: str, disabled: bool) -> list[str]:
    """纯函数：日更成功后是否需要刷新交易日表、生成名单、计分。"""
    if disabled or not done or not target or target == prev_target:
        return []
    return ["sessions", "generate", "score"]


TW_UV_PYTHON = "/Users/zhangxingjin/.local/share/uv/python/cpython-3.11-macos-aarch64-none/bin/python3"
# 持久 venv（2026-12-14 迁出 ~/.cache；ensure_chain_deps.py 负责自愈）
TW_VENV_PYTHON = "/Users/zhangxingjin/.local/share/stock-analyzer/quality-py311/bin/python3"
# 2026-12-14：依赖从 ~/.cache（会被系统清理）迁到 ~/.local/share（持久）；
# 旧路径保留为后备探测，避免历史工具链与未更新机器立刻断掉。
TW_DEFAULT_PYTHONPATH = ("/Users/zhangxingjin/.local/share/stock-analyzer/"
                         "quality-py311/lib/python3.11/site-packages")
TW_LEGACY_PYTHONPATH = ("/Users/zhangxingjin/.cache/stock-analyzer/"
                        "quality-py311-20261012/lib/python3.11/site-packages")
_tw_py_cache: str = ""
_deps_checked_date: str = ""


def _ensure_chain_deps(root: Path, log_path: Path) -> bool:
    """每天首档前探测并自愈依赖（幂等）；成功返回 True。失败只记日志不阻断退出。"""
    global _deps_checked_date
    today = _now().strftime("%F")
    if _deps_checked_date == today:
        return True
    script = root.parent / "scripts" / "ensure_chain_deps.py"
    try:
        r = subprocess.run([sys.executable, str(script)],
                           capture_output=True, text=True, timeout=700)
        info = {}
        try:
            info = json.loads((r.stdout or "").strip().splitlines()[-1])
        except (ValueError, IndexError):
            pass
        if info.get("ok"):
            _deps_checked_date = today
            if info.get("installed"):
                _log(log_path, f"依赖自愈：已重装缺失包（{info.get('missing')} → 齐全）")
            return True
        _log(log_path, f"依赖自愈失败：missing={info.get('missing')} "
                       f"err={str(info.get('error') or '')[-300:]}")
        return False
    except Exception as exc:  # noqa: BLE001
        _log(log_path, f"依赖自愈异常：{type(exc).__name__}: {exc}")
        return False


def _today_watch_env() -> dict:
    """子进程环境：PYTHONPATH 没设时补上启动脚本的默认值（F3）。"""
    env = os.environ.copy()
    if not env.get("PYTHONPATH"):
        env["PYTHONPATH"] = TW_DEFAULT_PYTHONPATH
    return env


def _python_for_today_watch(cands: list[str] | None = None, env: dict | None = None) -> str:
    """选一个装了 numpy/pandas/duckdb/pyarrow 的解释器跑今日关注脚本。

    8737 若不用启动器启动（如 `cd app && python3 server.py`），sys.executable 可能缺包；
    逐个探测 sys.executable 与 uv 3.11，都不行时返回空串，由调用方写明确日志。

    2026-12-14 修复：探测失败**不再永久缓存**——依赖被清理后即使装上也无法自愈。
    现在每次都尝试探测两个 PYTHONPATH（持久优先、旧缓存后备），只有成功才缓存。
    """
    global _tw_py_cache
    if _tw_py_cache:
        return _tw_py_cache
    probe_env = _today_watch_env() if env is None else env
    base_env = os.environ.copy()
    env_variants = [probe_env]
    if env is None:
        for site in (TW_DEFAULT_PYTHONPATH, TW_LEGACY_PYTHONPATH):
            if os.path.isdir(site):
                env_variants.append({**base_env, "PYTHONPATH": site})
    candidates = ([sys.executable, TW_VENV_PYTHON, TW_UV_PYTHON]
                  if cands is None else list(cands))
    for penv in env_variants:
        for c in candidates:
            if not c or not os.path.exists(c):
                continue
            try:
                r = subprocess.run([c, "-c", "import numpy, pandas, duckdb, pyarrow"],
                                   capture_output=True, timeout=30, env=penv)
                if r.returncode == 0:
                    if cands is None:
                        _tw_py_cache = c
                    return c
            except (OSError, subprocess.TimeoutExpired):
                continue
    return ""


def _today_watch_dir(root: Path) -> Path:
    return Path(os.environ.get("BAZI_TODAY_DIR", str(root.parent / "today_watch_v1")))


def _run_today_watch(root: Path, target: str, log_path: Path) -> dict:
    """日更成功后刷新交易日表→生成名单→计分；失败只进日志与状态，不影响日更成功判定。"""
    state_path = root / "data" / "today_watch_state.json"
    state = _load_state(state_path) or {}
    prev = state.get("last_target") or ""
    disabled = os.environ.get("BAZI_TODAY_WATCH", "1") == "0"
    actions = today_watch_actions(True, target, prev, disabled)
    state.update({"date": _now().strftime("%F"), "target": target,
                  "disabled": disabled, "attempted_at": _now().isoformat()})
    if not actions:
        state["skipped"] = "disabled" if disabled else "no_action"
        _save_state(state_path, state)
        _log(log_path, f"今日关注：跳过（{state['skipped']}）")
        return state

    today_dir = _today_watch_dir(root)
    py = _python_for_today_watch()
    if not py:
        state["python"] = {"found": False}
        state["skipped"] = "no_python"
        for name in actions:
            state[name] = {"ok": False, "rc": None, "tail": "skipped: no usable python"}
        state["done"] = False
        state["last_target"] = target
        _save_state(state_path, state)
        _log(log_path, "今日关注：未找到可用的 Python 解释器"
                       "（需要 numpy/pandas/duckdb/pyarrow），跳过 sessions/generate/score")
        return state
    state["python"] = {"found": True, "path": py}
    env = _today_watch_env()

    steps = [
        ("sessions", today_dir / "scripts" / "tw11_sessions.py", []),
        ("generate", today_dir / "scripts" / "tw51_generate.py", ["--asof", target]),
        ("score", today_dir / "scripts" / "tw52_score.py", []),
    ]
    all_ok = True
    stop_chain = False
    for name, script, args in steps:
        if stop_chain:
            state[name] = {"ok": False, "rc": None, "tail": "skipped: previous step failed"}
            all_ok = False
            _log(log_path, f"今日关注 {name}：跳过（sessions 失败）")
            continue
        if not script.is_file():
            state[name] = {"ok": False, "rc": None, "tail": "script missing"}
            all_ok = False
            stop_chain = name == "sessions"
            _log(log_path, f"今日关注 {name}：脚本不存在 {script}")
            continue
        try:
            r = subprocess.run([py, str(script), *args], cwd=str(today_dir), env=env,
                               capture_output=True, text=True, timeout=600)
            tail = ((r.stdout or "") + (r.stderr or "")).strip()[-500:]
            ok = r.returncode == 0
            state[name] = {"ok": ok, "rc": r.returncode, "tail": tail}
            if not ok:
                all_ok = False
                stop_chain = name == "sessions"
            _log(log_path, f"今日关注 {name} rc={r.returncode} tail={tail[-200:]}")
        except subprocess.TimeoutExpired:
            state[name] = {"ok": False, "rc": None, "tail": "timeout 600s"}
            all_ok = False
            stop_chain = name == "sessions"
            _log(log_path, f"今日关注 {name}：超时 600s")
        except Exception as exc:  # noqa: BLE001
            state[name] = {"ok": False, "rc": None, "tail": f"{type(exc).__name__}: {exc}"}
            all_ok = False
            stop_chain = name == "sessions"
            _log(log_path, f"今日关注 {name} 异常：{type(exc).__name__}: {exc}")
    state["done"] = all_ok
    state["last_target"] = target
    _save_state(state_path, state)
    return state


def _run_sync_live_60m(root: Path, py: str, log_path: Path) -> None:
    """把 NAS 当日 60 分钟线刷成本地 parquet（100%段「本月线」读它）。

    只影响 60m 文件；失败只进日志，绝不改日更成功判定：日线已经落库，
    60m 缺一天不能让整次日更判失败，下一档/明天会自愈。
    """
    script = root.parent / "slot88_full_market_v1" / "scripts" / "sync_live_60m.py"
    if not script.is_file():
        _log(log_path, f"60分钟线：脚本不存在 {script}，跳过")
        return
    for attempt in (1, 2):
        try:
            r = subprocess.run([py, str(script), "--days", "120"],
                               capture_output=True, text=True, timeout=600)
        except subprocess.TimeoutExpired:
            _log(log_path, "60分钟线同步：超时 600s")
            return
        except Exception as exc:  # noqa: BLE001
            _log(log_path, f"60分钟线同步异常：{type(exc).__name__}: {exc}")
            return
        tail = ((r.stdout or "") + (r.stderr or "")).strip()[-300:]
        _log(log_path, f"60分钟线同步 attempt {attempt} rc={r.returncode} {tail}")
        if r.returncode == 0:
            return
        time.sleep(3)


def _run_sync_live_30m(root: Path, py: str, log_path: Path) -> dict:
    """刷 NAS 30 分钟线到本地 parquet，返回 parquet meta（失败返回空 dict）。"""
    script = root.parent / "slot88_full_market_v1" / "scripts" / "sync_live_30m.py"
    if not script.is_file():
        _log(log_path, f"30分钟线：脚本不存在 {script}，跳过")
        return {}
    for attempt in (1, 2):
        try:
            r = subprocess.run([py, str(script), "--days", "30"],
                               capture_output=True, text=True, timeout=600)
        except subprocess.TimeoutExpired:
            _log(log_path, "30分钟线同步：超时 600s")
            return {}
        except Exception as exc:  # noqa: BLE001
            _log(log_path, f"30分钟线同步异常：{type(exc).__name__}: {exc}")
            return {}
        tail = ((r.stdout or "") + (r.stderr or "")).strip()[-300:]
        _log(log_path, f"30分钟线同步 attempt {attempt} rc={r.returncode} {tail}")
        if r.returncode == 0:
            meta_path = root.parent / "slot88_full_market_v1" / "data" / "live_30m_meta.json"
            try:
                return json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return {}
        time.sleep(3)
    return {}


def survivor_report_actions(disabled: bool, script_exists: bool) -> bool:
    """纯函数：切片重建成功后是否要生成生存者报告。便于单测，不碰 IO。"""
    return (not disabled) and script_exists


def _survivor_dir(root: Path) -> Path:
    """生存者报告模块目录（BAZI_SURVIVOR_DIR 可覆盖，与 BAZI_TODAY_DIR 同理）。"""
    return Path(os.environ.get("BAZI_SURVIVOR_DIR",
                               str(root.parent / "survivor_report_v1")))


def _feishu_push_enabled() -> bool:
    """飞书推送独立开关：BAZI_SURVIVOR_FEISHU=0 时完全不入队不发送。"""
    return os.environ.get("BAZI_SURVIVOR_FEISHU", "1") != "0"


def _dp_feishu_enabled() -> bool:
    """双回踩通知独立开关（BAZI_DP_FEISHU=0）：试运行期只算不发，不影响原 MACD&MTM。"""
    return os.environ.get("BAZI_DP_FEISHU", "1") != "0"


def _feishu_push_script(root: Path) -> Path:
    return _survivor_dir(root) / "scripts" / "sr_feishu_push.py"


def _parse_last_json(text: str) -> dict:
    """取 stdout 最后一个非空 JSON 行（生成器协议：成功/skipped 都有稳定字段）。"""
    for line in reversed((text or "").strip().splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            return obj if isinstance(obj, dict) else {}
        except ValueError:
            continue
    return {}


def _feishu_enqueue(root: Path, log_path: Path, args: list) -> dict:
    """向飞书推送收件箱入队一个事件，返回可判定的回执（不联网、秒回）。

    ok=True 仅代表「事件已确认写入收件箱」（enqueued=True）或主动禁用（disabled=True）；
    子进程非零、输出非 JSON、ok=false、skipped（配置缺失）都视为入队失败，供上层
    独立记录/重试，不再静默当作完成。
    """
    if not _feishu_push_enabled():
        _log(log_path, "飞书推送：已主动禁用（BAZI_SURVIVOR_FEISHU=0）")
        return {"ok": True, "enqueued": False, "disabled": True,
                "mode": "disabled", "event_id": "", "error": ""}
    script = _feishu_push_script(root)
    if not script.is_file():
        msg = f"脚本缺失 {script}"
        _log(log_path, f"飞书推送：{msg}，跳过")
        return {"ok": False, "enqueued": False, "disabled": False,
                "mode": "missing_script", "event_id": "", "error": msg}
    # 推送器只用标准库，不需要 duckdb；找不到今日关注解释器时用当前解释器兜底
    py = _python_for_today_watch() or sys.executable
    try:
        r = subprocess.run([py, str(script), *args, "--enqueue-only"],
                           cwd=str(script.parent), capture_output=True, text=True,
                           timeout=15, env=_today_watch_env())
        tail = ((r.stdout or "") + (r.stderr or "")).strip()[-400:]
        _log(log_path, f"飞书推送入队 rc={r.returncode} {tail[-200:]}")
        info = _parse_last_json(r.stdout)
        if r.returncode == 0 and info.get("ok") and info.get("mode") == "enqueue":
            if info.get("skipped"):
                return {"ok": False, "enqueued": False, "disabled": False,
                        "mode": "enqueue", "event_id": "",
                        "error": str(info.get("skipped"))[:300]}
            return {"ok": True, "enqueued": True, "disabled": False,
                    "mode": "enqueue", "event_id": str(info.get("event_id") or ""),
                    "error": ""}
        if r.returncode == 0 and info.get("ok") and info.get("mode") == "disabled":
            return {"ok": True, "enqueued": False, "disabled": True,
                    "mode": "disabled", "event_id": "", "error": ""}
        err = (str(info.get("error") or info.get("skipped") or "")
               or (f"入队子进程 rc={r.returncode}" + (f" {tail[-160:]}" if tail else "")))
        return {"ok": False, "enqueued": False, "disabled": False,
                "mode": str(info.get("mode") or "error"), "event_id": "",
                "error": err[:300]}
    except subprocess.TimeoutExpired:
        msg = "飞书入队超时 15s"
        _log(log_path, f"飞书推送入队异常：{msg}")
        return {"ok": False, "enqueued": False, "disabled": False,
                "mode": "timeout", "event_id": "", "error": msg}
    except Exception as exc:  # noqa: BLE001
        msg = f"{type(exc).__name__}: {exc}"
        _log(log_path, f"飞书推送入队异常：{msg}")
        return {"ok": False, "enqueued": False, "disabled": False,
                "mode": "exception", "event_id": "", "error": msg[:300]}


_feishu_drain_busy = False


def _feishu_drain(root: Path, log_path: Path) -> None:
    """后台 drain：消费收件箱、按顺序补发 pending（独立线程，绝不阻塞日更循环）。"""
    global _feishu_drain_busy
    if not _feishu_push_enabled():
        return
    script = _feishu_push_script(root)
    if not script.is_file():
        return
    if _feishu_drain_busy:
        return
    _feishu_drain_busy = True

    def _run():
        global _feishu_drain_busy
        try:
            py = _python_for_today_watch() or sys.executable
            r = subprocess.run([py, str(script), "--drain"],
                               cwd=str(script.parent), capture_output=True, text=True,
                               timeout=120, env=_today_watch_env())
            tail = ((r.stdout or "") + (r.stderr or "")).strip()[-200:]
            _log(log_path, f"飞书推送drain rc={r.returncode} {tail}")
        except Exception as exc:  # noqa: BLE001
            _log(log_path, f"飞书推送drain异常：{type(exc).__name__}: {exc}")
        finally:
            _feishu_drain_busy = False

    threading.Thread(target=_run, name="feishu-push-drain", daemon=True).start()


def _feishu_failure(root: Path, log_path: Path, trigger: str, error: str) -> None:
    """报告生成失败：入队红色故障卡并触发补发检查。"""
    _feishu_enqueue(root, log_path, ["--failure", "--trigger", trigger or "",
                                     "--error", error])
    _feishu_drain(root, log_path)


def _run_survivor_report(root: Path, log_path: Path, trigger: str = "") -> None:
    """切片重建成功后生成生存者半小时报告（失败只进日志，绝不影响数据更新判定）。

    - 生成器自身按切片 built_at 幂等：同 asof 不重写报告
    - 产物：<survivor_dir>/reports/survivor_*.md/json + latest.md/json（网页读它）
    - 会话标签由切片 meta 自带：盘中 30m 档=INTRADAY、午盘=AM、晚间全量=PM/EOD
    - 解释器需要 duckdb（读 nas_source.duckdb 桥接历史），复用 _python_for_today_watch 探测
    - BAZI_SURVIVOR_REPORT=0 可禁用；BAZI_SURVIVOR_FEISHU=0 可单独禁用飞书推送
    - 生成成功/失败后都会入队飞书事件（2026-11-20）：入队纯本地秒回，
      发送在后台 drain 线程，绝不拖延打包
    """
    sdir = _survivor_dir(root)
    script = sdir / "scripts" / "sr_gen_report.py"
    disabled = os.environ.get("BAZI_SURVIVOR_REPORT", "1") == "0"
    if not survivor_report_actions(disabled, script.is_file()):
        reason = "disabled" if disabled else f"脚本缺失 {script}"
        _log(log_path, f"生存者报告：跳过（{reason}）")
        if not disabled:
            # 显式禁用不告警；脚本缺失属结构性故障，按计划发红色故障卡
            try:
                _feishu_failure(root, log_path, trigger, reason)
            except Exception as exc:  # noqa: BLE001
                _log(log_path, f"飞书推送路径异常（不影响主流程）：{type(exc).__name__}: {exc}")
        return
    py = _python_for_today_watch()
    if not py:
        reason = "未找到含 duckdb 的 Python 解释器"
        _log(log_path, f"生存者报告：{reason}，跳过")
        try:
            _feishu_failure(root, log_path, trigger, reason)
        except Exception as exc:  # noqa: BLE001
            _log(log_path, f"飞书推送路径异常（不影响主流程）：{type(exc).__name__}: {exc}")
        return
    gen_failed = False
    info = {}
    tail = ""
    try:
        r = subprocess.run([py, str(script)], cwd=str(sdir), env=_today_watch_env(),
                           capture_output=True, text=True, timeout=300)
        tail = ((r.stdout or "") + (r.stderr or "")).strip()[-400:]
        _log(log_path, f"生存者报告 rc={r.returncode} {tail[-300:]}")
        gen_failed = r.returncode != 0
        if not gen_failed:
            info = _parse_last_json(r.stdout)
        elif not tail:
            tail = f"rc={r.returncode}"
    except subprocess.TimeoutExpired:
        tail = "生成器超时 300s"
        _log(log_path, f"生存者报告：{tail}")
        gen_failed = True
    except Exception as exc:  # noqa: BLE001
        tail = f"{type(exc).__name__}: {exc}"
        _log(log_path, f"生存者报告异常：{tail}")
        gen_failed = True
    # 模拟盘定稿：PM/EOD 归档落档后固化次日计划（读 info["json"] 指向的归档，
    # 不读 latest.json）。失败只告警，不影响数据更新/报告/打包主链。
    if paper_engine is not None and trigger == "PM" and not gen_failed:
        try:
            paper_res = paper_engine.finalize_from_report(info)
            _log(log_path, f"模拟盘定稿：{paper_res.get('status')} "
                           f"{paper_res.get('plan_id') or ''}")
        except Exception as exc:  # noqa: BLE001
            _log(log_path, f"模拟盘定稿异常（不影响主流程）：{type(exc).__name__}: {exc}")
    # 模拟盘盘中观察：INTRADAY 档（合成日线）只生成观察记录，不生成订单
    # （261216-v2 §7.3 + 执行修正版 #4：09:30–14:00 雷达期只观察；14:30 提前建仓属独立执行分支）
    if paper_engine is not None and trigger == "INTRADAY" and not gen_failed:
        try:
            probe_res = paper_engine.finalize_intraday(info)
            _log(log_path, f"模拟盘盘中试探：{probe_res.get('status')} "
                           f"{probe_res.get('plan_id') or ''}")
        except Exception as exc:  # noqa: BLE001
            _log(log_path, f"模拟盘盘中试探异常（不影响主流程）：{type(exc).__name__}: {exc}")
    # 飞书推送独立兜底：推送路径任何问题都不影响主流程（打包照常进行）
    try:
        if gen_failed:
            _feishu_failure(root, log_path, trigger, tail or "生成失败")
        elif info.get("skipped"):
            # 幂等跳过：不重复推送，只补发历史 pending（含上次发送失败的报告）
            _feishu_drain(root, log_path)
        elif info.get("json"):
            _feishu_enqueue(root, log_path,
                            ["--report", str(info["json"]), "--trigger", trigger,
                             "--built-at", str(info.get("built_at") or "")])
            _feishu_drain(root, log_path)
        else:
            _log(log_path, "飞书推送：生成器输出无报告路径，跳过入队")
    except Exception as exc:  # noqa: BLE001
        _log(log_path, f"飞书推送路径异常（不影响主流程）：{type(exc).__name__}: {exc}")


def _feishu_result_norm(res) -> dict:
    """兼容 None/布尔/旧替身返回值，统一成入队回执 dict。"""
    if isinstance(res, dict):
        out = {"ok": bool(res.get("ok", False)),
               "enqueued": bool(res.get("enqueued", False)),
               "disabled": bool(res.get("disabled", False)),
               "mode": str(res.get("mode") or ""),
               "event_id": str(res.get("event_id") or ""),
               "error": str(res.get("error") or "")}
        return out
    if res is None:  # 旧测试的 MagicMock 无返回值：按入队成功兼容
        return {"ok": True, "enqueued": True, "disabled": False,
                "mode": "enqueue", "event_id": "", "error": ""}
    if res is False:
        return {"ok": False, "enqueued": False, "disabled": False,
                "mode": "error", "event_id": "", "error": "入队返回失败"}
    return {"ok": bool(res), "enqueued": bool(res), "disabled": False,
            "mode": "enqueue" if res else "error", "event_id": "",
            "error": "" if res else "入队返回失败"}


def _dp_expected_event_id(failure: bool, date_str: str) -> str:
    d = str(date_str or "")[:10]
    return (f"failure:double_pullback:{d}" if failure
            else f"report:double_pullback:{d}")


def _feishu_dp_enqueue(root: Path, log_path: Path, args: list,
                       expected_event_id: str) -> dict:
    """严格核对双回踩入队回执：event_id 必须非空且精确等于目标事件键。

    缺号/空串/错号都视为入队失败（保留计算结果按同一事件键重试），绝不自动填入预期值。
    """
    expected = str(expected_event_id or "")
    if not expected:
        return {"ok": False, "enqueued": False, "disabled": False,
                "mode": "receipt_missing", "event_id": "",
                "error": "缺少期望的飞书事件编号，拒绝判定入队成功"}
    try:
        res = _feishu_result_norm(_feishu_enqueue(root, log_path, args))
    except Exception as exc:  # noqa: BLE001
        msg = f"{type(exc).__name__}: {exc}"
        _log(log_path, f"底部红柱双回踩飞书入队异常：{msg}")
        return {"ok": False, "enqueued": False, "disabled": False,
                "mode": "exception", "event_id": "", "error": msg[:300]}
    if res.get("ok") and res.get("enqueued"):
        eid = str(res.get("event_id") or "")
        if not eid:
            return {"ok": False, "enqueued": False, "disabled": False,
                    "mode": "receipt_missing", "event_id": "",
                    "error": f"入队回执缺少 event_id（期望 {expected}）"}
        if eid != expected:
            return {"ok": False, "enqueued": False, "disabled": False,
                    "mode": "receipt_mismatch", "event_id": eid,
                    "error": (f"入队回执 event_id 不符：{eid} != {expected}")}
        res["event_id"] = eid
        _feishu_drain(root, log_path)
        return res
    if res.get("ok") and not res.get("enqueued") and not res.get("disabled"):
        # 返回 ok=true 却既未入队也未禁用，同样不能当作完成
        return {"ok": False, "enqueued": False, "disabled": False,
                "mode": "receipt_incomplete", "event_id": "",
                "error": "入队回执未确认 enqueued"}
    return res


def _valid_iso_date(s) -> bool:
    s = str(s or "")
    if len(s) != 10:
        return False
    try:
        return datetime.strptime(s, "%Y-%m-%d").strftime("%Y-%m-%d") == s
    except ValueError:
        return False


DP_REPORT_REVISION = "20261223-r2"
DP_INDICATOR_ID = "double_pullback"


def _dp_report_file_ok(path_str: str, date_str: str) -> bool:
    """已落盘报告是否属于目标交易日且为当前修订版正常日终报告。"""
    if not path_str or not _valid_iso_date(date_str):
        return False
    p = Path(path_str)
    if not p.is_file():
        return False
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(obj, dict):
        return False
    raw_date = obj.get("asof_date")
    return (isinstance(raw_date, str) and raw_date == date_str
            and str(obj.get("status") or "") == "ok"
            and str(obj.get("report_revision") or "") == DP_REPORT_REVISION
            and str(obj.get("indicator_id") or "") == DP_INDICATOR_ID)


def _dp_validate_generated(info: dict, target: str) -> tuple[bool, str, str]:
    """核对生成器输出与目标交易日/报告文件日期一致，返回 (ok, report_date, error)。"""
    rp_raw = str((info or {}).get("report_json") or "")
    if not rp_raw:
        return False, "", "生成器返回成功但缺少 report_json"
    rp = Path(rp_raw)
    if not rp.is_file():
        return False, "", f"报告文件不存在：{rp}"
    try:
        rep = json.loads(rp.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return False, "", f"报告无法解析：{type(exc).__name__}: {exc}"
    if not isinstance(rep, dict):
        return False, "", "报告 JSON 不是对象"
    raw_json_date = rep.get("asof_date")
    if not isinstance(raw_json_date, str) or not _valid_iso_date(raw_json_date):
        return False, "", f"报告 asof_date 非法：{rep.get('asof_date')!r}"
    json_date = raw_json_date
    if str(rep.get("status") or "") != "ok":
        return False, "", f"报告 status={rep.get('status')!r} 非 ok"
    if str(rep.get("report_revision") or "") != DP_REPORT_REVISION:
        return False, "", (f"报告缺少当前修订标记（report_revision="
                           f"{rep.get('report_revision')!r}，期望 {DP_REPORT_REVISION}）")
    if str(rep.get("indicator_id") or "") != DP_INDICATOR_ID:
        return False, "", (f"报告指标身份不符（indicator_id="
                           f"{rep.get('indicator_id')!r}，期望 {DP_INDICATOR_ID}）")
    # 生成器输出必须同时带有完整合法的 built_at / asof_date（不允许缺省或截断前缀）
    built_raw = info.get("built_at")
    asof_raw = info.get("asof_date")
    if not isinstance(built_raw, str) or not _valid_iso_date(built_raw):
        return False, "", f"生成器缺少或非法 built_at：{built_raw!r}"
    if not isinstance(asof_raw, str) or not _valid_iso_date(asof_raw):
        return False, "", f"生成器缺少或非法 asof_date：{asof_raw!r}"
    gen_status = str(info.get("status") or "")
    if gen_status not in ("ok", "skipped"):
        return False, "", f"生成器 status={info.get('status')!r} 非 ok/skipped"
    built_date = built_raw
    asof_info = asof_raw
    if not (json_date == built_date == asof_info):
        return False, "", (f"生成结果日期不一致：报告 {json_date}、"
                           f"built_at {built_date}、asof {asof_info}")
    rep_date = json_date
    if target:
        if not _valid_iso_date(target):
            return False, "", f"目标交易日非法：{target!r}"
        if rep_date != target:
            return False, "", (f"生成器返回 {rep_date} 报告，与目标交易日 {target} 不一致，"
                               "已拒绝入队")
    return True, rep_date, ""


def _run_double_pullback_report(root: Path, log_path: Path, target: str = "",
                                trigger: str = "PM") -> dict:
    """日终数据就绪后生成底部红柱双回踩日报（独立于原生存者报告/模拟盘/打包）。

    - 仅在 PM（日终）调用；独立开关 BAZI_DOUBLE_PULLBACK=0
    - 脚本：<仓库根>/tools/run_double_pullback.py --asof <target> --update-data
    - 返回值：gen_ok=计算完成；enqueued=报告事件已写入飞书收件箱；
      feishu_disabled=主动禁用；feishu_error=入队失败原因。计算成功但入队失败
      时 gen_ok=True、enqueued=False，由调度按后续档位只补入队，不重算。
    - 生成/入队失败均入队故障卡，不阻塞原报告、模拟盘与客户机打包。
    """
    if trigger != "PM":
        return {"ok": True, "gen_ok": True, "status": "non_pm", "retryable": False,
                "enqueued": True, "feishu_disabled": False, "feishu_error": "",
                "event_id": "", "report_json": "", "error": "", "info": {}}
    disabled = os.environ.get("BAZI_DOUBLE_PULLBACK", "1") == "0"
    if disabled:
        _log(log_path, "底部红柱双回踩：跳过（disabled）")
        return {"ok": True, "gen_ok": True, "status": "disabled", "retryable": False,
                "enqueued": True, "feishu_disabled": False, "feishu_error": "",
                "event_id": "", "report_json": "", "error": "", "info": {}}
    script = root / "tools" / "run_double_pullback.py"
    if not script.is_file():
        _log(log_path, f"底部红柱双回踩：脚本缺失 {script}，跳过")
        return {"ok": False, "gen_ok": False, "status": "missing_script",
                "retryable": False, "enqueued": False, "feishu_disabled": False,
                "feishu_error": "", "event_id": "", "report_json": "",
                "error": f"脚本缺失 {script}", "info": {}}
    py = _python_for_today_watch()
    if not py:
        _log(log_path, "底部红柱双回踩：未找到含 duckdb 的 Python 解释器，跳过")
        return {"ok": False, "gen_ok": False, "status": "no_python",
                "retryable": True, "enqueued": False, "feishu_disabled": False,
                "feishu_error": "", "event_id": "", "report_json": "",
                "error": "未找到含 duckdb 的 Python 解释器", "info": {}}
    target_date = target if _valid_iso_date(target) else ""
    asof = target or "latest"
    date_arg = target_date or _now().strftime("%F")
    gen_failed = False
    info = {}
    tail = ""
    report_date = ""
    try:
        r = subprocess.run(
            [py, str(script), "--asof", asof, "--update-data"],
            cwd=str(root), env=_today_watch_env(),
            capture_output=True, text=True, timeout=900)
        tail = ((r.stdout or "") + (r.stderr or "")).strip()[-400:]
        _log(log_path, f"底部红柱双回踩 rc={r.returncode} {tail[-300:]}")
        info = _parse_last_json(r.stdout)
        if r.returncode != 0 or not info.get("ok"):
            gen_failed = True
            if not tail:
                tail = str(info.get("error") or f"rc={r.returncode}")
            elif info.get("error"):
                tail = str(info.get("error"))
    except subprocess.TimeoutExpired:
        tail = "生成器超时 900s"
        _log(log_path, f"底部红柱双回踩：{tail}")
        gen_failed = True
    except Exception as exc:  # noqa: BLE001
        tail = f"{type(exc).__name__}: {exc}"
        _log(log_path, f"底部红柱双回踩异常：{tail}")
        gen_failed = True
    if not gen_failed:
        vok, report_date, verr = _dp_validate_generated(info, target_date)
        if not vok:
            gen_failed = True
            tail = verr
            _log(log_path, f"底部红柱双回踩生成结果校验失败：{verr}")
    fres = {"ok": True, "enqueued": False, "disabled": False,
            "mode": "skipped", "event_id": "", "error": ""}
    failure_event_id = ""
    report_event_id = ""
    dp_feishu_on = _dp_feishu_enabled()
    if not dp_feishu_on:
        _log(log_path, "底部红柱双回踩飞书通知：已停用（BAZI_DP_FEISHU=0），仅生成报告")
        fres = {"ok": True, "enqueued": False, "disabled": True,
                "mode": "disabled", "event_id": "", "error": ""}
    if not gen_failed:
        report_event_id = _dp_expected_event_id(False, report_date)
        if dp_feishu_on:
            fres = _feishu_dp_enqueue(
                root, log_path,
                ["--indicator", "double_pullback",
                 "--report", str(info["report_json"]),
                 "--trigger", trigger,
                 "--built-at", report_date],
                report_event_id)
    elif dp_feishu_on:
        fail_date = target_date or date_arg
        failure_event_id = _dp_expected_event_id(True, fail_date)
        fres = _feishu_dp_enqueue(
            root, log_path,
            ["--indicator", "double_pullback", "--failure",
             "--trigger", trigger,
             "--built-at", fail_date,
             "--error", _sanitize_dp_error(tail or "生成失败")],
            failure_event_id)
    gen_ok = not gen_failed
    enqueued = bool(gen_ok and fres.get("enqueued"))
    feishu_disabled = bool(fres.get("disabled"))
    feishu_ok = bool(fres.get("ok"))
    feishu_error = "" if feishu_ok else str(fres.get("error") or "飞书入队失败")[:300]
    if gen_ok:
        error = "" if (feishu_ok or feishu_disabled) else feishu_error
    else:
        error = tail or str(info.get("error") or "生成失败")
    result = {
        "ok": bool(gen_ok),
        "gen_ok": bool(gen_ok),
        "status": str(info.get("status") or ("failed" if gen_failed else "ok")),
        "retryable": bool(gen_failed or not feishu_ok),
        "error": error,
        "gen_error": tail if gen_failed else "",
        "feishu_error": feishu_error,
        "feishu_ok": bool(feishu_ok),
        "feishu_disabled": feishu_disabled,
        "enqueued": enqueued,
        "event_id": str(fres.get("event_id") or "") if enqueued else "",
        "failure_event_id": (str(fres.get("event_id") or "")
                             if (gen_failed and fres.get("enqueued")) else ""),
        "report_json": str(info.get("report_json") or ""),
        "info": info,
    }
    return result


def _sanitize_dp_error(text: str) -> str:
    s = str(text or "")
    return s[:400]


DP_INTRADAY_CHECKPOINTS = ("10:00", "10:30", "11:00", "11:30",
                            "13:30", "14:00", "14:30", "15:00")
_dpi_attempt_cache: dict = {}


def _dp_intraday_enabled() -> bool:
    return (os.environ.get("BAZI_DOUBLE_PULLBACK", "1") != "0"
            and os.environ.get("BAZI_DP_INTRADAY", "1") != "0")


def _dp_intraday_feishu_enabled() -> bool:
    if os.environ.get("BAZI_SURVIVOR_FEISHU", "1") == "0":
        return False
    if os.environ.get("BAZI_DP_FEISHU", "1") == "0":
        return False
    return os.environ.get("BAZI_DP_INTRADAY_FEISHU", "0") == "1"


def _dp_intraday_base(root: Path) -> Path:
    env = os.environ.get("BAZI_DP_INTRADAY_DIR")
    if env:
        return Path(env)
    return root.parent / "survivor_report_v1" / "indicators" / "double_pullback" / "intraday"


def _dp_intraday_notify_path(root: Path) -> Path:
    return _dp_intraday_base(root) / "data" / "notify_state.json"


def _dp_intraday_notify_load(root: Path) -> dict:
    p = _dp_intraday_notify_path(root)
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def _dp_intraday_notify_save(root: Path, obj: dict) -> None:
    p = _dp_intraday_notify_path(root)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1) + "\n",
                       encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        pass


def _run_dp_intraday_cli(root: Path, log_path: Path, args: list) -> dict:
    script = root / "tools" / "run_double_pullback_intraday.py"
    if not script.is_file():
        return {"ok": False, "status": "missing_script",
                "error": f"脚本缺失 {script}"}
    py = _python_for_today_watch() or sys.executable
    try:
        r = subprocess.run([py, str(script), *args], cwd=str(root),
                           env=_today_watch_env(), capture_output=True, text=True,
                           timeout=300)
        tail = ((r.stdout or "") + (r.stderr or "")).strip()[-400:]
        _log(log_path, f"双回踩30分钟 {' '.join(args[:3])} rc={r.returncode} {tail[-260:]}")
        info = _parse_last_json(r.stdout)
        if r.returncode != 0 or not info.get("ok"):
            return {"ok": False, "status": str(info.get("status") or "failed"),
                    "error": str(info.get("error") or tail or f"rc={r.returncode}"),
                    "info": info}
        return info
    except subprocess.TimeoutExpired:
        _log(log_path, "双回踩30分钟子进程超时 300s")
        return {"ok": False, "status": "timeout", "error": "超时 300s"}
    except Exception as exc:  # noqa: BLE001
        _log(log_path, f"双回踩30分钟子进程异常：{type(exc).__name__}: {exc}")
        return {"ok": False, "status": "exception",
                "error": f"{type(exc).__name__}: {exc}"}


def _dp_intraday_enqueue_one(root: Path, log_path: Path, notify: dict,
                             date_str: str, slot: str, report_json: str,
                             trigger: str) -> None:
    if not _dp_intraday_feishu_enabled() or not report_json:
        return
    key = f"{date_str}:{slot}"
    ent = notify.get(key) if isinstance(notify.get(key), dict) else {}
    if ent.get("status") in ("enqueued", "skipped"):
        return
    eid = f"report:double_pullback_intraday:{date_str}:{slot}"
    try:
        res = _feishu_enqueue(
            root, log_path,
            ["--indicator", "double_pullback_intraday",
             "--report", report_json,
             "--slot", slot,
             "--trigger", trigger,
             "--built-at", date_str])
        res = _feishu_result_norm(res)
    except Exception as exc:  # noqa: BLE001
        res = {"ok": False, "enqueued": False, "disabled": False,
               "mode": "exception", "event_id": "", "error": f"{type(exc).__name__}: {exc}"}
    ok = bool(res.get("ok") and res.get("enqueued") and res.get("event_id") == eid)
    notify[key] = {
        "event_id": eid, "status": "enqueued" if ok else "error",
        "error": "" if ok else str(res.get("error") or "回执缺少或不匹配 event_id")[:300],
        "at": _now().isoformat(),
    }
    if ok:
        _feishu_drain(root, log_path)


def _maybe_run_dp_intraday(root: Path, log_path: Path, now: datetime) -> None:
    """盘中 30 分钟监控：盘前报告 + 按 live_30m_meta 推进缺失的时点快照。

    独立于原报告/模拟盘/打包，任何失败只记日志并在后续循环重试；开关
    BAZI_DOUBLE_PULLBACK=0 或 BAZI_DP_INTRADAY=0 可禁用。
    """
    try:
        if not _dp_intraday_enabled():
            return
        if now.weekday() >= 5:
            return
        hm = now.strftime("%H:%M")
        if hm < "09:00" or hm > "15:25":
            return
        date_str = now.strftime("%F")
        base = _dp_intraday_base(root)
        reports = base / "reports"
        pre_json = reports / f"premarket_{date_str}.json"
        notify = _dp_intraday_notify_load(root)
        # 1) 盘前报告（缺失时生成；失败最多每 60 秒重试一次）
        if not pre_json.is_file():
            key = f"pre:{date_str}"
            last = float(_dpi_attempt_cache.get(key) or 0)
            if time.time() - last >= 60:
                _dpi_attempt_cache[key] = time.time()
                res = _run_dp_intraday_cli(root, log_path, ["--premarket", "--date", date_str])
                if res.get("ok"):
                    pre_json = reports / f"premarket_{date_str}.json"
                    _dp_intraday_enqueue_one(root, log_path, notify, date_str, "PRE",
                                             str(res.get("report_json") or pre_json),
                                             "PREMARKET")
                    _dp_intraday_notify_save(root, notify)
                else:
                    _log(log_path, f"双回踩30分钟盘前未生成：{res.get('error')}")
                    return
            else:
                return
        # 盘前通知补发（若已生成但上次入队失败）
        if pre_json.is_file():
            _dp_intraday_enqueue_one(root, log_path, notify, date_str, "PRE",
                                     str(pre_json), "PREMARKET")
            _dp_intraday_notify_save(root, notify)
        # 2) 盘中快照：以 live_30m_meta 最新已完成柱为准，补齐缺失时点
        meta = _load_state(root.parent / "slot88_full_market_v1" / "data"
                           / "live_30m_meta.json")
        if str(meta.get("asof") or "") != date_str:
            return
        at = str(meta.get("asof_time") or "")[:5]
        if at not in DP_INTRADAY_CHECKPOINTS:
            # 取不晚于最新柱的最后一个检查时点
            cands = [t for t in DP_INTRADAY_CHECKPOINTS if t <= at]
            if not cands:
                return
            at = cands[-1]
        for tm in DP_INTRADAY_CHECKPOINTS:
            if tm > at:
                break
            slot = tm.replace(":", "")
            snap_json = reports / f"snapshot_{date_str}_{slot}.json"
            if not snap_json.is_file():
                key = f"snap:{date_str}:{slot}"
                last = float(_dpi_attempt_cache.get(key) or 0)
                if time.time() - last < 60:
                    return
                _dpi_attempt_cache[key] = time.time()
                res = _run_dp_intraday_cli(root, log_path,
                                           ["--snapshot", tm, "--date", date_str])
                if not res.get("ok"):
                    _log(log_path, f"双回踩30分钟快照 {tm} 未生成：{res.get('error')}")
                    return
                snap_json = reports / f"snapshot_{date_str}_{slot}.json"
                _dp_intraday_enqueue_one(root, log_path, notify, date_str, slot,
                                         str(res.get("report_json") or snap_json),
                                         "INTRADAY")
                _dp_intraday_notify_save(root, notify)
            else:
                _dp_intraday_enqueue_one(root, log_path, notify, date_str, slot,
                                         str(snap_json), "INTRADAY")
                _dp_intraday_notify_save(root, notify)
    except Exception as exc:  # noqa: BLE001
        _log(log_path, f"双回踩30分钟监控异常（不影响主流程）：{type(exc).__name__}: {exc}")


def _paper_tick_before_package(root: Path, log_path: Path, market_as_of=None) -> None:
    """打包前跑一次模拟盘 tick：本档的执行/持仓快照/收盘净值与报告同包下发。

    tick 自带分钟防重，主循环稍后再调只会 idle；失败只记日志，绝不拦包。
    market_as_of 来自行情管道，页面据此区分行情截止与快照刷新时间。
    """
    if paper_engine is None:
        return
    try:
        paper_engine.tick(_now())
        # 本地账本：每档报告后立刻按本档最新切片重估，页面就能看到最新盈亏
        paper_engine.snapshot_now("slot", market_as_of=market_as_of)
    except Exception as exc:  # noqa: BLE001
        _log(log_path, f"模拟盘 tick（打包前）异常（不影响主流程）："
                       f"{type(exc).__name__}: {exc}")


def _run_package(root: Path, log_path: Path, intra: bool = False) -> None:
    """日更成功后打客户机更新包（scripts/build_update_package.py）。

    失败只进日志，绝不改日更成功判定：数据已经落库，包下一档/明天重打即可，
    而且包总是包含整月切片，晚一天也是自愈的。
    """
    script = _scripts_dir(root) / "build_update_package.py"
    if not script.is_file():
        _log(log_path, f"更新包：脚本不存在 {script}，跳过")
        return
    for attempt in (1, 2):
        try:
            cmd = [sys.executable, str(script)]
            if intra:
                cmd.append("--intraday")
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            tail = ((r.stdout or "") + (r.stderr or "")).strip()[-400:]
            _log(log_path, f"更新包 attempt {attempt}: rc={r.returncode} {tail}")
            if r.returncode == 0:
                return
        except subprocess.TimeoutExpired:
            _log(log_path, f"更新包 attempt {attempt}: 超时 600s")
        except Exception as exc:  # noqa: BLE001
            _log(log_path, f"更新包 attempt {attempt} 异常：{type(exc).__name__}: {exc}")
        time.sleep(3)


DP_SLOTS = SLOTS  # 18:05... 实际 19:05 / 19:40 / 20:20 / 21:00，与主链同档独立重试


def next_dp_action(state: dict, now: datetime) -> str:
    """双回踩独立重试判定（纯函数）。

    需要重试：计算未完成（可重试），或计算已完成但报告事件尚未确认入队且通知未禁用；
    计算+入队均完成（发送由飞书持久队列负责）后不再重试，重启同样幂等。
    """
    if state.get("date") != now.strftime("%F"):
        return "wait"
    if not state.get("done"):
        return "wait"
    target = str(state.get("dp_target") or "")
    if not target:
        return "wait"
    if state.get("dp_done") and (state.get("dp_enqueued") or state.get("dp_feishu_disabled")):
        return "wait"
    if not state.get("dp_done") and not state.get("dp_retryable", True):
        return "wait"
    attempts = int(state.get("dp_attempts") or 0)
    if attempts >= len(DP_SLOTS):
        return "wait"
    slot_h, slot_m = DP_SLOTS[attempts]
    slot_dt = now.replace(hour=slot_h, minute=slot_m, second=0, microsecond=0)
    if now < slot_dt:
        return "wait"
    last = state.get("dp_last_attempt_at") or ""
    if last:
        try:
            if now - datetime.fromisoformat(last) < MIN_RETRY_GAP:
                return "wait"
        except ValueError:
            pass
    return "run"


def _apply_dp_result(state: dict, target: str, res: dict) -> dict:
    """把一次计算/入队结果拆成独立持久状态：dp_done / dp_enqueued / dp_sent。

    入队成功必须带非空且精确匹配目标交易日的事件编号；缺失/错号不标记完成并保留重试。
    """
    res = res or {}
    gen_ok = bool(res.get("gen_ok", res.get("ok")))
    retryable = bool(res.get("retryable", True))
    if "enqueued" in res:
        enqueued = bool(res.get("enqueued"))
    else:
        enqueued = bool(gen_ok and res.get("ok"))
    feishu_disabled = bool(res.get("feishu_disabled"))
    tgt = str(target or state.get("dp_target") or "")
    state["dp_target"] = tgt
    state["dp_done"] = gen_ok
    state["dp_retryable"] = bool(retryable)
    state["dp_enqueued"] = bool(gen_ok and enqueued)
    state["dp_feishu_disabled"] = bool(gen_ok and feishu_disabled)
    if gen_ok:
        rp = str(res.get("report_json") or state.get("dp_report_json") or "")
        if rp:
            state["dp_report_json"] = rp
        if state["dp_enqueued"]:
            expected = _dp_expected_event_id(False, tgt)
            eid = str(res.get("event_id") or "")
            if not eid or eid != expected:
                state["dp_enqueued"] = False
                state["dp_retryable"] = True
                state["dp_event_id"] = ""
                state["dp_sent"] = False
                state["dp_send_status"] = ""
                state["dp_send_error"] = ""
                state["dp_last_error"] = (
                    f"入队回执 event_id 无效：{eid or '缺失'}（期望 {expected}）")[:300]
            else:
                state["dp_event_id"] = eid
                state["dp_sent"] = False
                state["dp_send_status"] = ""
                state["dp_send_error"] = ""
        else:
            state["dp_event_id"] = ""
            state["dp_sent"] = False
            state["dp_send_status"] = ""
            state["dp_send_error"] = ""
        state["dp_failure_event_id"] = str(res.get("failure_event_id") or "")
        if state["dp_enqueued"] or state["dp_feishu_disabled"]:
            state["dp_last_error"] = ""
        elif not str(state.get("dp_last_error") or "").startswith("入队回执"):
            state["dp_last_error"] = str(
                res.get("feishu_error") or res.get("error") or "飞书入队失败")[:300]
    else:
        state["dp_enqueued"] = False
        state["dp_feishu_disabled"] = False
        state["dp_sent"] = False
        state["dp_send_status"] = ""
        state["dp_event_id"] = ""
        state["dp_last_error"] = str(
            res.get("gen_error") or res.get("error") or "生成失败")[:300]
        state["dp_failure_event_id"] = str(res.get("failure_event_id") or "")
    return state


def _dp_enqueue_existing(root: Path, log_path: Path, target: str,
                         report_json: str) -> dict:
    """计算已完成但入队失败后的补发：只对同一报告/交易日补入队，不重算。"""
    date_str = str(target or _now().strftime("%F"))[:10]
    expected = _dp_expected_event_id(False, date_str)
    if not _dp_feishu_enabled():
        return {"ok": True, "gen_ok": True, "status": "ok", "retryable": False,
                "error": "", "feishu_ok": True, "feishu_error": "",
                "feishu_disabled": True, "enqueued": False, "event_id": "",
                "report_json": report_json,
                "info": {"built_at": date_str, "asof_date": date_str}}
    if not _dp_report_file_ok(report_json, date_str):
        err = f"待补入队报告与目标交易日 {date_str} 不一致或无法读取：{report_json}"
        return {"ok": True, "gen_ok": True, "status": "ok", "retryable": True,
                "error": err, "feishu_ok": False, "feishu_error": err,
                "feishu_disabled": False, "enqueued": False, "event_id": "",
                "report_json": report_json,
                "info": {"built_at": date_str, "asof_date": date_str}}
    fres = _feishu_dp_enqueue(
        root, log_path,
        ["--indicator", "double_pullback",
         "--report", report_json,
         "--trigger", "PM",
         "--built-at", date_str],
        expected)
    enqueued = bool(fres.get("enqueued"))
    feishu_disabled = bool(fres.get("disabled"))
    feishu_ok = bool(fres.get("ok"))
    err = "" if feishu_ok else str(fres.get("error") or "飞书入队失败")[:300]
    return {"ok": True, "gen_ok": True, "status": "ok",
            "retryable": bool(not feishu_ok),
            "error": "" if (feishu_ok or feishu_disabled) else err,
            "feishu_ok": feishu_ok, "feishu_error": err,
            "feishu_disabled": feishu_disabled,
            "enqueued": enqueued,
            "event_id": str(fres.get("event_id") or "") if enqueued else "",
            "report_json": report_json,
            "info": {"built_at": date_str, "asof_date": date_str}}


def _run_dp_retry(root: Path, state: dict, state_path: Path) -> dict:
    """主链已完成后，独立重试双回踩指标；成功后重打当日更新包（只重打不重复推送）。

    - 计算未成功：重跑计算；成功后重打当日包并尝试入队。
    - 仅入队失败（dp_done=True, dp_enqueued=False）：只补入队同一报告，
      不重算、不重复发卡、不再重打包。
    """
    log_path = root / "data" / "live_daily.log"
    target = str(state.get("dp_target") or state.get("last_target") or "")
    state["dp_attempts"] = int(state.get("dp_attempts") or 0) + 1
    state["dp_last_attempt_at"] = _now().isoformat()
    rp = str(state.get("dp_report_json") or "")
    enqueue_only = bool(
        state.get("dp_done") and not state.get("dp_enqueued")
        and not state.get("dp_feishu_disabled")
        and _dp_report_file_ok(rp, target)
    )
    if enqueue_only:
        res = _dp_enqueue_existing(root, log_path, target, rp)
        _apply_dp_result(state, target, res)
    else:
        res = _run_double_pullback_report(root, log_path, target, "PM")
        gen_ok = bool(res.get("gen_ok", res.get("ok")))
        _apply_dp_result(state, target, res)
        if gen_ok:
            # 指标恢复后重建当日包，把新的当日报告纳入；package builder 自身幂等
            _run_package(root, log_path)
    _save_state(state_path, state)
    return state


def _refresh_dp_sent(root: Path, state: dict, state_path: Path) -> dict:
    """把飞书持久队列中的发送结果回写到 dp_sent/dp_send_status（不改入队状态）。"""
    eid = str(state.get("dp_event_id") or "")
    if not eid or state.get("dp_sent"):
        return state
    p = _survivor_dir(root) / "data" / "feishu_push_state.json"
    st = _load_state(p)
    events = st.get("events") if isinstance(st, dict) else None
    ev = events.get(eid) if isinstance(events, dict) else None
    status = str(ev.get("status") or "") if isinstance(ev, dict) else "missing"
    if status == "sent":
        state["dp_sent"] = True
        state["dp_send_status"] = "sent"
        state["dp_send_error"] = ""
        _save_state(state_path, state)
    elif status and state.get("dp_send_status") != status:
        state["dp_send_status"] = status
        state["dp_send_error"] = (str(ev.get("last_error") or "")[:200]
                                  if isinstance(ev, dict) else "")
        _save_state(state_path, state)
    return state


def _run_once(root: Path, state: dict, state_path: Path) -> dict:
    log_path = root / "data" / "live_daily.log"
    py = _python_for_pull(log_path)
    scripts = _scripts_dir(root)
    pull = scripts / "pull_nas_daily.py"
    build = scripts / "build_live_slice.py"
    state = dict(state)
    state["attempts"] = int(state.get("attempts") or 0) + 1
    state["last_attempt_at"] = _now().isoformat()
    _log(log_path, f"attempt {state['attempts']}/{len(SLOTS)} 开始：{pull.name} + {build.name}")
    try:
        r1 = subprocess.run([py, str(pull)], capture_output=True, text=True, timeout=900)
        if r1.returncode != 0:
            _log(log_path, f"pull rc={r1.returncode} err={r1.stderr.strip()[-400:]}")
        else:
            r2 = subprocess.run([py, str(build)], capture_output=True, text=True, timeout=900)
            if r2.returncode != 0:
                _log(log_path, f"build rc={r2.returncode} err={r2.stderr.strip()[-400:]}")
            else:
                man = _load_state(_mirror_dir(root) / "fetch_manifest.json")
                target = man.get("target_trade_date") or ""
                prev = state.get("last_target") or ""
                _log(log_path, f"pull+build OK target={target} prev={prev} "
                               f"gate={man.get('gate')}")
                if target and target != prev:
                    state["done"] = True
                    state["last_target"] = target
                    _log(log_path, f"成功：当月层已更新到 {target}")
                    _run_today_watch(root, target, log_path)
                else:
                    _log(log_path, "目标日未前进（可能节假日或 NAS 尚未产出），留待下一档")
                # 包由整月切片生成，同一天重复打会自动跳过（幂等）；放这里是让
                # 重启后即使当天已 done 也能补出缺失的包。
                # 顺序：先刷 60m、再出报告、最后打包——包里有 live_60m.parquet 和
                # 生存者报告，顺序反了就会把旧文件打进去（2026-11-20 报告随包下发）。
                _run_sync_live_60m(root, py, log_path)
                _run_survivor_report(root, log_path, "PM")
                if target and target != prev:
                    state["dp_target"] = target
                    same_dp = bool(state.get("dp_last_target_run") == target)
                    state["dp_attempts"] = (int(state.get("dp_attempts") or 0) + 1
                                            if same_dp else 1)
                    state["dp_last_target_run"] = target
                    state["dp_last_attempt_at"] = _now().isoformat()
                    state["dp_sent"] = False
                    state["dp_send_status"] = ""
                    dp_res = _run_double_pullback_report(root, log_path, target, "PM")
                    _apply_dp_result(state, target, dp_res)
                _paper_tick_before_package(root, log_path,
                                           market_as_of=f"{target} 15:00" if target else None)
                _run_package(root, log_path)
    except subprocess.TimeoutExpired:
        _log(log_path, "子进程超时（900s）")
    except Exception as exc:  # noqa: BLE001
        _log(log_path, f"异常：{type(exc).__name__}: {exc}")
    _save_state(state_path, state)
    return state


def _run_am_once(root: Path, state: dict, state_path: Path) -> dict:
    """午盘半日更新：先从 NAS 同步 60m，再用 2026.zip + 当日 60m(h=1,2) 合成 AM 切片并打包。

    注意：午盘不跑 _run_today_watch，避免用半日价格污染今日关注前瞻台账。
    """
    log_path = root / "data" / "live_daily.log"
    py = _python_for_pull(log_path)
    scripts = _scripts_dir(root)
    build = scripts / "build_live_slice.py"
    state = dict(state)
    state["am_attempts"] = int(state.get("am_attempts") or 0) + 1
    state["am_last_attempt_at"] = _now().isoformat()
    _log(log_path, f"AM attempt {state['am_attempts']}/{len(AM_SLOTS)} 开始："
                   f"sync_live_60m.py + {build.name} --overlay-live60")
    try:
        _run_sync_live_60m(root, py, log_path)
        # 11:30 收盘的 30 分钟柱在午盘档同步（供 11:30 监控快照与午后数据连续）
        try:
            _run_sync_live_30m(root, py, log_path)
        except Exception as exc:  # noqa: BLE001
            _log(log_path, f"午盘30m同步异常（不影响 AM 主链）：{type(exc).__name__}: {exc}")
        r2 = subprocess.run([py, str(build), "--overlay-live60"],
                            capture_output=True, text=True, timeout=900)
        if r2.returncode != 0:
            _log(log_path, f"AM build rc={r2.returncode} err={r2.stderr.strip()[-400:]}")
        else:
            out_info = {}
            try:
                out_info = json.loads(r2.stdout.strip() or "{}")
            except ValueError:
                pass
            target = str(out_info.get("latest") or "")
            state["am_done"] = True
            if target:
                state["am_last_target"] = target
            _log(log_path, f"成功：午盘当月层已更新到 {target} (AM)")
            # 先出报告再打包：包里有生存者报告，顺序反了就会打进上一档的旧报告
            _run_survivor_report(root, log_path, "AM")
            _paper_tick_before_package(root, log_path,
                                       market_as_of=f"{target} 11:30" if target else None)
            _run_package(root, log_path)
    except subprocess.TimeoutExpired:
        _log(log_path, "AM 子进程超时（900s）")
    except Exception as exc:  # noqa: BLE001
        _log(log_path, f"AM 异常：{type(exc).__name__}: {exc}")
    _save_state(state_path, state)
    return state


def _run_intra_once(root: Path, state: dict, state_path: Path) -> dict:
    """盘中 30 分钟更新：同步 30m → 合成当日临时日K → 出包。

    - 最新 30m 柱未前进时只记档、不重建不出包（避免每档改 sha 让客户重下）
    - 不跑 today_watch
    """
    log_path = root / "data" / "live_daily.log"
    py = _python_for_pull(log_path)
    scripts = _scripts_dir(root)
    build = scripts / "build_live_slice.py"
    state = dict(state)
    now = _now()
    done = list(state.get("intra_slots_done") or [])
    for h, m in INTRA_SLOTS:
        slot = f"{h:02d}:{m:02d}"
        if now >= now.replace(hour=h, minute=m, second=0, microsecond=0) and slot not in done:
            done.append(slot)
    state["intra_slots_done"] = done
    state["intra_last_attempt_at"] = now.isoformat()
    try:
        meta30 = _run_sync_live_30m(root, py, log_path)
        asof_time = str(meta30.get("asof_time") or "")
        if not asof_time:
            _log(log_path, "盘中30m：同步未拿到 asof_time，跳过建库")
            _save_state(state_path, state)
            return state
        if str(meta30.get("asof") or "") != now.strftime("%F"):
            _log(log_path, f"盘中30m：最新数据日 {meta30.get('asof')} 不是今天（休市），跳过建库")
            _save_state(state_path, state)
            return state
        if asof_time == (state.get("intra_last_bar") or ""):
            _log(log_path, f"盘中30m：最新柱仍为 {asof_time}，不重建")
            _save_state(state_path, state)
            return state
        r2 = subprocess.run([py, str(build), "--overlay-live30"],
                            capture_output=True, text=True, timeout=900)
        if r2.returncode != 0:
            _log(log_path, f"盘中30m build rc={r2.returncode} err={r2.stderr.strip()[-400:]}")
        else:
            out_info = {}
            try:
                out_info = json.loads(r2.stdout.strip() or "{}")
            except ValueError:
                pass
            target = str(out_info.get("latest") or "")
            state["intra_last_bar"] = asof_time
            state["intra_last_target"] = target
            _log(log_path, f"盘中30m：当月层已更新到 {target} {asof_time} (INTRADAY)")
            # 先出报告再打包：包里带当天各档报告，顺序反了就会打进上一档的旧报告
            _run_survivor_report(root, log_path, "INTRADAY")
            quote_date = str(meta30.get("asof") or target or "")
            _paper_tick_before_package(
                root, log_path,
                market_as_of=f"{quote_date} {asof_time}" if quote_date else None)
            _run_package(root, log_path, intra=True)
    except subprocess.TimeoutExpired:
        _log(log_path, "盘中30m 子进程超时（900s）")
    except Exception as exc:  # noqa: BLE001
        _log(log_path, f"盘中30m 异常：{type(exc).__name__}: {exc}")
    _save_state(state_path, state)
    return state


def _acquire_lock(lock_path: Path, log_path: Path) -> bool:
    """非阻塞抢日更锁；抢到就长期持有句柄（句柄被 GC 时锁会自动释放，2026-10-29 踩过）。"""
    fh = lock_path.open("a+")
    if _lock_acquire is None or not _lock_acquire(fh):
        fh.close()
        # 写进日志文件，避免失败只停留在启动终端里（2026-10-29 踩过：只看到"没起来"查不到原因）
        _log(log_path, "本档跳过：日更锁被其它实例占用或锁不可用")
        return False
    _lock_handles.append(fh)
    return True


def _publisher_role(root: Path) -> bool:
    """发布端 = 有 exports/update_pkgs/latest.json（客户机永远不会有，更新器不覆盖 exports/）。"""
    env = os.environ.get("BAZI_ROLE", "").strip().lower()
    if env == "publisher":
        return True
    if env == "client":
        return False
    return (root.parent / "exports" / "update_pkgs" / "latest.json").is_file()


def start(root: Path) -> dict:
    """由 server.py 调用：起 daemon 线程（幂等，多次调用只起一个）。

    锁改到每档运行前才抢（原来在启动时抢一次，抢不到就永久让位）：
    占锁的那个常驻进程一旦被杀/随会话消失，待命实例会在下一档自动接管，
    不需要重启页面服务。2026-11-04 就是靠启动时那一次抢锁定了"孤儿守护占锁、
    页面服务永不重试"，结果当天四档全废。
    """
    if os.environ.get("BAZI_DISABLE_JOBS") == "1":
        return {"started": False, "reason": "BAZI_DISABLE_JOBS=1"}
    state_path = root / "data" / "live_daily_state.json"
    log_path = root / "data" / "live_daily.log"
    lock_path = root / "data" / "live_daily.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    owned = False
    if not _publisher_role(root):
        _log(log_path, "非发布端角色（无 exports/update_pkgs/latest.json），"
                       "日线/盘中流水线不启动；数据由更新器拉取")
        return {"started": True, "role": "client", "slots": [],
                "am_slots": [], "intra_slots": []}

    def loop():
        nonlocal owned
        last_feishu_drain = 0.0
        state = _load_state(state_path)
        dp_defaults = (
            ("dp_done", False), ("dp_target", ""), ("dp_attempts", 0),
            ("dp_last_attempt_at", ""), ("dp_last_error", ""),
            ("dp_last_target_run", ""), ("dp_enqueued", False),
            ("dp_feishu_disabled", False), ("dp_sent", False),
            ("dp_send_status", ""), ("dp_send_error", ""),
            ("dp_report_json", ""), ("dp_event_id", ""),
            ("dp_failure_event_id", ""), ("dp_retryable", True),
        )
        if state.get("date") != _now().strftime("%F"):
            state = {"date": _now().strftime("%F"), "attempts": 0, "done": False,
                     "last_target": state.get("last_target") or "",
                     "am_attempts": 0, "am_done": False,
                     "am_last_target": state.get("am_last_target") or "",
                     "intra_slots_done": [], "intra_last_bar": "",
                     **dict(dp_defaults)}
            _save_state(state_path, state)
        else:
            # 同日重启兼容旧状态（无 dp_* 字段）：补齐字段但不自动补跑当日指标/推送
            for k, v in dp_defaults:
                state.setdefault(k, v)
        _log(log_path, f"日更线程启动（盘中30m {[f'{h:02d}:{m:02d}' for h, m in INTRA_SLOTS]} / "
                       f"午盘 {[f'{h:02d}:{m:02d}' for h, m in AM_SLOTS]} / "
                       f"晚间 19:05/19:40/20:20/21:00；上次目标 "
                       f"{state.get('last_target') or '—'}）")
        while True:
            try:
                now = _now()
                today = now.strftime("%F")
                with _state_lock:
                    cur = _load_state(state_path) or state
                    if cur.get("date") != today:
                        cur = {"date": today, "attempts": 0, "done": False,
                               "last_target": cur.get("last_target") or "",
                               "am_attempts": 0, "am_done": False,
                               "am_last_target": cur.get("am_last_target") or "",
                               "intra_slots_done": [], "intra_last_bar": "",
                               **dict(dp_defaults)}
                        _save_state(state_path, cur)
                    else:
                        for k, v in dp_defaults:
                            cur.setdefault(k, v)
                    if now.weekday() < 5:
                        # 每天首档前自愈依赖（幂等；失败只记日志，不阻断流程）
                        _ensure_chain_deps(root, log_path)
                        if next_intra_action(cur, now) == "run":
                            if owned or _acquire_lock(lock_path, log_path):
                                owned = True
                                cur = _run_intra_once(root, cur, state_path)
                        elif next_am_action(cur, now) == "run":
                            if owned or _acquire_lock(lock_path, log_path):
                                owned = True
                                cur = _run_am_once(root, cur, state_path)
                        elif next_action(cur, now) == "run":
                            if owned or _acquire_lock(lock_path, log_path):
                                owned = True
                                cur = _run_once(root, cur, state_path)
                        elif next_dp_action(cur, now) == "run":
                            if owned or _acquire_lock(lock_path, log_path):
                                owned = True
                                cur = _run_dp_retry(root, cur, state_path)
                    # 发送结果回写（仅在入队成功后读持久队列状态；不影响重试判定）
                    if cur.get("dp_event_id") and cur.get("dp_enqueued") and not cur.get("dp_sent"):
                        cur = _refresh_dp_sent(root, cur, state_path)
                # 模拟盘：独立状态/独立锁；只读交易日内历（不绑 weekday），tick 内部
                # 按分钟防重（09:35 执行 / 30 分钟回读 / 15:12 收盘快照）
                # 底部红柱双回踩 30 分钟监控（独立；盘前 + 已完成的 8 个时点）
                if now.weekday() < 5:
                    _maybe_run_dp_intraday(root, log_path, now)
                if paper_engine is not None:
                    try:
                        paper_engine.tick(now)
                    except Exception as exc:  # noqa: BLE001
                        _log(log_path, f"模拟盘 tick 异常（不影响主流程）："
                                       f"{type(exc).__name__}: {exc}")
                # 飞书 pending 补发：每 5 分钟一次（含非交易时段，覆盖断网恢复）
                if time.time() - last_feishu_drain >= 300:
                    last_feishu_drain = time.time()
                    _feishu_drain(root, log_path)
            except Exception:  # noqa: BLE001
                time.sleep(30)
            time.sleep(20)

    def guarded():
        try:
            loop()
        except Exception as exc:  # noqa: BLE001
            _log(log_path, f"日更线程异常退出：{type(exc).__name__}: {exc}")

    t = threading.Thread(target=guarded, name="daily-live-refresh", daemon=True)
    t.start()
    return {"started": True,
            "am_slots": [f"{h:02d}:{m:02d}" for h, m in AM_SLOTS],
            "slots": [f"{h:02d}:{m:02d}" for h, m in SLOTS]}


if __name__ == "__main__":
    _root = Path(__file__).resolve().parents[1]
    _state_path = _root / "data" / "live_daily_state.json"
    _cur = _load_state(_state_path)
    if "--intra-now" in sys.argv:
        _res = _run_intra_once(_root, _cur, _state_path)
        print(json.dumps(_res, ensure_ascii=False, indent=2))
    elif "--am-now" in sys.argv:
        _res = _run_am_once(_root, _cur, _state_path)
        print(json.dumps(_res, ensure_ascii=False, indent=2))
    elif "--pm-now" in sys.argv:
        _res = _run_once(_root, _cur, _state_path)
        print(json.dumps(_res, ensure_ascii=False, indent=2))
    else:
        print("用法: python3 daily_live_job.py [--intra-now | --am-now | --pm-now]", file=sys.stderr)
        raise SystemExit(2)
