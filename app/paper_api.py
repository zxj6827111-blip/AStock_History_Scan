"""模拟盘只读 API：读 data/paper_public/ 下的脱敏快照。

快照由 paper_trade 引擎生成（daily_live_job 挂点或 CLI 手动）；本模块只读产物，
不连接雪球、不打开任何业务库、不写任何文件（与 survivor_api 同一模式）。
环境变量 BAZI_PAPER_PUBLIC_DIR 可覆盖快照目录（沙箱验收用）。
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from paper_trade import config as paper_config


class PaperUnavailable(Exception):
    """快照缺失/损坏（503）。"""


class PaperError(Exception):
    """参数错误（400）。"""


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _public_dir() -> Path:
    env = os.environ.get("BAZI_PAPER_PUBLIC_DIR")
    if env:
        d = Path(env)
    else:
        d = paper_config.public_dir()
        # 客户机启用本机账本后，页面必须读本机私有快照；发布端下发的快照只作未启用时的回退。
        try:
            if paper_config.client_paper_enabled():
                local = paper_config.local_public_dir()
                if (local / "latest.json").is_file():
                    d = local
        except Exception:  # noqa: BLE001  配置损坏时回退发布端快照，页面不至于整页 503
            d = paper_config.public_dir()
    if not d.is_dir():
        raise PaperUnavailable("模拟盘快照目录不存在（引擎未启用或未生成）")
    return d


def _read_json(name: str) -> dict:
    p = _public_dir() / name
    if not p.is_file():
        raise PaperUnavailable(f"缺少快照：{name}")
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PaperUnavailable(f"快照无法读取：{name}") from exc


def _maybe_sync_client(force: bool = False) -> None:
    if os.environ.get("BAZI_PAPER_PUBLIC_DIR"):
        return
    try:
        if paper_config.client_paper_enabled():
            from paper_trade import client as paper_client
            paper_client.sync_if_slice_updated(force=force)
    except Exception:  # noqa: BLE001  同步失败时保留旧快照供页面读取
        pass


def latest(force_refresh: bool = False) -> dict:
    _maybe_sync_client(force=force_refresh)
    return _read_json("latest.json")


def summary() -> dict:
    d = latest()
    return {"schema": "paper_summary_v1",
            "generated_at_bjt": d.get("generated_at_bjt"),
            "synced_at": d.get("synced_at"),
            "sync_ok": d.get("sync_ok"),
            "stale": d.get("stale"),
            "summary": d.get("summary"),
            "warnings": d.get("warnings")}


def positions() -> dict:
    d = latest()
    return {"generated_at_bjt": d.get("generated_at_bjt"),
            "synced_at": d.get("synced_at"),
            "stale": d.get("stale"),
            "positions": d.get("positions") or []}


def plans(q: dict) -> dict:
    d = latest()
    detail = None
    date = (q.get("date") or [""])[0]
    if date:
        if not _DATE_RE.match(date):
            raise PaperError("date 参数需 YYYY-MM-DD")
        p = _public_dir() / "plans" / f"{date}.json"
        if p.is_file():
            try:
                detail = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                detail = None
        if detail is None:
            raise PaperUnavailable(f"缺少该日计划快照：{date}.json")
    else:
        try:
            detail = _read_json("plans/latest.json")
        except PaperUnavailable:
            detail = None
    return {"generated_at_bjt": d.get("generated_at_bjt"),
            "plans": d.get("plans_recent") or [],
            "detail": detail}


def trades() -> dict:
    d = latest()
    return {"generated_at_bjt": d.get("generated_at_bjt"),
            "trades": d.get("trades_recent") or []}


def equity() -> dict:
    _maybe_sync_client(force=False)
    p = _public_dir() / "nav.jsonl"
    if not p.is_file():
        raise PaperUnavailable("缺少快照：nav.jsonl")
    rows = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return {"equity": rows}


def dispatch(path: str, q: dict) -> dict:
    force = (q.get("refresh") or [""])[0].strip().lower() in ("1", "true", "yes")
    if path == "/api/paper/latest":
        return latest(force_refresh=force)
    if path == "/api/paper/summary":
        return summary()
    if path == "/api/paper/positions":
        return positions()
    if path == "/api/paper/plans":
        return plans(q)
    if path == "/api/paper/trades":
        return trades()
    if path == "/api/paper/equity":
        return equity()
    raise PaperError("未知的模拟盘接口")
