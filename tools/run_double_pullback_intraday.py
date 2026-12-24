#!/usr/bin/env python3
"""底部红柱双回踩 · 30 分钟监控：盘前/盘中快照/回放/卡片预览入口。

输出最后一行 JSON（调度/测试按最后非空 JSON 行解析）。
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

from double_pullback import intraday as I  # noqa: E402
from double_pullback import intraday_engine as E  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="", help="目标交易日 YYYY-MM-DD（默认今天）")
    ap.add_argument("--premarket", action="store_true", help="生成盘前观察名单/区间/量上限")
    ap.add_argument("--snapshot", default="", help="生成指定时点盘中快照（10:00/1000 等）")
    ap.add_argument("--backfill", action="store_true", help="盘前 + 全部 8 个时点快照")
    ap.add_argument("--force", action="store_true", help="覆盖已存在产物")
    ap.add_argument("--dry-run-card", action="store_true", help="预览飞书卡片 JSON，不写入")
    ap.add_argument("--slot", default=I.PRE_SLOT, help="预览卡片时点：PRE 或 HH:MM/HHMM")
    a = ap.parse_args(argv)

    date = a.date or I.iso_now()[:10]
    if a.dry_run_card:
        from double_pullback import intraday_feishu as F
        tm = I.slot_time(I.slot_code(a.slot))
        p = (E.premarket_path(date) if tm == I.PRE_SLOT
             else E.snapshot_path(date, tm))
        rep = E._read_json(p)
        if not rep:
            print(json.dumps({"ok": False, "error": f"产物不存在：{p}"}, ensure_ascii=False))
            return 2
        payload = F.build_premarket_card(rep, "") if tm == I.PRE_SLOT else F.build_snapshot_card(rep, "")
        print(json.dumps({"ok": True, "payload": payload}, ensure_ascii=False))
        return 0

    if a.backfill:
        pre = E.build_premarket(date, force=a.force)
        if not pre.get("ok"):
            print(json.dumps(pre, ensure_ascii=False))
            return 2 if pre.get("status") == "incomplete" else 1
        results = []
        for tm in I.CHECKPOINT_TIMES:
            r = E.build_snapshot(date, tm, force=a.force)
            results.append(r)
            if not r.get("ok"):
                print(json.dumps({"ok": False, "premarket": pre,
                                  "failed_time": tm, "result": r}, ensure_ascii=False))
                return 1
        print(json.dumps({"ok": True, "status": "ok", "asof_date": date,
                          "premarket": pre, "snapshots": results}, ensure_ascii=False))
        return 0
    if a.snapshot:
        r = E.build_snapshot(date, a.snapshot, force=a.force)
        print(json.dumps(r, ensure_ascii=False))
        return 0 if r.get("ok") else (2 if r.get("status") == "incomplete" else 1)
    if a.premarket:
        r = E.build_premarket(date, force=a.force)
        print(json.dumps(r, ensure_ascii=False))
        return 0 if r.get("ok") else (2 if r.get("status") == "incomplete" else 1)
    print(json.dumps({"ok": False, "error": "需要 --premarket / --snapshot / --backfill / --dry-run-card"},
                     ensure_ascii=False))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
