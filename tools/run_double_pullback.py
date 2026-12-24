#!/usr/bin/env python3
"""底部红柱双回踩：日终计算入口（调度/手工/回放共用）。

用法（在 tengod 仓库根，用含 duckdb/pandas 的解释器）：
  python tools/run_double_pullback.py --asof latest
  python tools/run_double_pullback.py --asof 2026-12-22
  python tools/run_double_pullback.py --asof 2026-12-22 --replay-from 2026-01-02 --rebuild
  python tools/run_double_pullback.py --diagnose 000001.SZ --date 2026-12-22
  python tools/run_double_pullback.py --dry-run-card --asof 2026-12-22

输出最后一行是 JSON（调度侧按最后非空 JSON 行解析）。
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
from double_pullback import engine as E  # noqa: E402
from double_pullback import feishu as F  # noqa: E402
from double_pullback import store as S  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--asof", default="latest", help="判定日 YYYY-MM-DD 或 latest")
    ap.add_argument("--replay-from", default="", help="从指定交易日重放（含）")
    ap.add_argument("--rebuild", action="store_true", help="忽略旧状态重建回放")
    ap.add_argument("--diagnose", default="", help="查询单只股票诊断")
    ap.add_argument("--date", default="", help="诊断日期（默认最新）")
    ap.add_argument("--dry-run-card", action="store_true", help="预览飞书卡片 JSON，不写入")
    ap.add_argument("--update-data", action="store_true", help="先增量刷新数据底座")
    a = ap.parse_args(argv)

    if a.update_data:
        asof_arg = None if a.asof in ("", "latest") else a.asof[:10]
        year = int(asof_arg[:4]) if asof_arg and asof_arg[:4].isdigit() else None
        out = S.update_incremental(use_network=True, year=year, asof=asof_arg)
        print(json.dumps({"update_data": out}, ensure_ascii=False))

    if a.diagnose:
        res = E.diagnose_stock(a.diagnose, a.date or None)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    asof = None if a.asof in ("", "latest") else a.asof

    if a.dry_run_card:
        from double_pullback import report as R
        lj = C.latest_json_path()
        if asof:
            p = C.report_path(asof)
        else:
            p = lj
        if not p.is_file():
            print(json.dumps({"ok": False, "error": f"报告不存在 {p}"}, ensure_ascii=False))
            return 2
        rep = json.loads(p.read_text(encoding="utf-8"))
        payload, color = F.build_report_card(rep, "")
        print(json.dumps({"ok": True, "color": color, "payload": payload},
                         ensure_ascii=False))
        return 0

    out = E.run(asof=asof, replay_from=a.replay_from or None,
                rebuild=bool(a.rebuild))
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out.get("ok") else (2 if out.get("status") == "incomplete" else 1)


if __name__ == "__main__":
    raise SystemExit(main())
