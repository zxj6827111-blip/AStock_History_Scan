#!/usr/bin/env python3
"""底部红柱双回踩：全市场数据底座构建/增量刷新/健康检查。

用法（在 tengod 仓库根目录，用含 duckdb/pandas 的解释器）：
  python tools/dp_build_store.py --rebuild
  python tools/dp_build_store.py --update
  python tools/dp_build_store.py --health --date 2026-12-22
  python tools/dp_build_store.py --health --date latest
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
APP = REPO / "app"
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

from double_pullback import config as C  # noqa: E402
from double_pullback import store as S  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rebuild", action="store_true", help="全量重建数据底座")
    ap.add_argument("--update", action="store_true", help="增量刷新到最新交易日")
    ap.add_argument("--health", action="store_true", help="只做数据健康检查")
    ap.add_argument("--date", default="latest", help="健康检查日期 或 latest")
    ap.add_argument("--no-network", action="store_true", help="不调用 Tushare（只用本地缓存）")
    a = ap.parse_args(argv)
    if not (a.rebuild or a.update or a.health):
        ap.print_help()
        return 2
    if a.rebuild:
        out = S.build_full(use_network=not a.no_network)
        print(json.dumps({"ok": True, "mode": "rebuild", **out}, ensure_ascii=False))
        return 0
    if a.update:
        out = S.update_incremental(use_network=not a.no_network)
        print(json.dumps({"ok": True, "mode": "update", **out}, ensure_ascii=False))
        return 0
    con = S.connect(True)
    try:
        date = a.date
        if date == "latest":
            date = S.latest_trade_date(con)
        health = S.data_health(con, date)
        print(json.dumps({"ok": health["ok"], "mode": "health", **health}, ensure_ascii=False))
        return 0 if health["ok"] else 1
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())
