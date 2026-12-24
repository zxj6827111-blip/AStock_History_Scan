"""Tushare 官方数据补充源（只读、按需增量）。

只用标准库 urllib，不引入 tushare SDK。令牌从环境变量 TUSHARE_TOKEN 或本机
授权令牌文件读取；令牌绝不写日志、不进仓库。接口权限与字段按 2026-12 实测：
stock_basic / namechange / trade_cal / stock_st / adj_factor / suspend_d 均可用。
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import config as C

API_URL = "https://api.tushare.pro"
_LAST_CALL = 0.0
_MIN_INTERVAL = 0.08  # 简单节流，避免触发接口频控


class TushareError(RuntimeError):
    pass


def _token() -> str:
    tok = os.environ.get("TUSHARE_TOKEN", "").strip()
    if tok:
        return tok
    for p in C.TUSHARE_TOKEN_FILE_CANDIDATES:
        path = Path(os.environ.get("TUSHARE_TOKEN_FILE", p))
        if path.is_file():
            tok = path.read_text(encoding="utf-8").strip()
            if tok:
                return tok
    raise TushareError("未找到 Tushare 令牌（TUSHARE_TOKEN 或本机令牌文件）")


def call(api_name: str, params: dict, fields: str = "",
         timeout: float = 30.0, retries: int = 3) -> list[dict]:
    """调用 Tushare pro，返回 list[dict]；失败抛 TushareError（不含令牌）。"""
    global _LAST_CALL
    payload = json.dumps({"api_name": api_name, "token": _token(),
                          "params": params, "fields": fields}).encode("utf-8")
    last_err = ""
    for attempt in range(retries):
        wait = _MIN_INTERVAL - (time.time() - _LAST_CALL)
        if wait > 0:
            time.sleep(wait)
        req = urllib.request.Request(API_URL, data=payload,
                                     headers={"Content-Type": "application/json"})
        try:
            _LAST_CALL = time.time()
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                obj = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            last_err = f"{type(exc).__name__}"
            time.sleep(0.6 * (attempt + 1))
            continue
        if obj.get("code") != 0:
            last_err = str(obj.get("msg") or "接口返回错误")[:160]
            # 权限/参数类错误不重试
            if "权" in last_err or "token" in last_err.lower():
                break
            time.sleep(0.6 * (attempt + 1))
            continue
        data = obj.get("data") or {}
        cols = data.get("fields") or []
        items = data.get("items") or []
        return [dict(zip(cols, row)) for row in items]
    raise TushareError(f"{api_name} 调用失败：{last_err}")


def fetch_trade_cal(start_date: str, end_date: str) -> list[dict]:
    """SSE 交易日历（YYYYMMDD），返回按日期升序的 dict 列表。"""
    out: list[dict] = []
    y0, y1 = int(start_date[:4]), int(end_date[:4])
    for y in range(y0, y1 + 1):
        s = max(start_date, f"{y}0101")
        e = min(end_date, f"{y}1231")
        rows = call("trade_cal", {"exchange": "SSE", "start_date": s,
                                  "end_date": e},
                    "exchange,cal_date,is_open,pretrade_date")
        out.extend(rows)
    out.sort(key=lambda r: str(r.get("cal_date") or ""))
    return out


def fetch_stock_basic() -> list[dict]:
    rows: list[dict] = []
    for status in ("L", "D", "P"):
        rows.extend(call("stock_basic", {"list_status": status},
                         "ts_code,symbol,name,area,industry,market,"
                         "list_date,delist_date,list_status"))
    return rows


def fetch_namechange(start_date: str, end_date: str) -> list[dict]:
    return call("namechange", {"start_date": start_date, "end_date": end_date},
                "ts_code,name,start_date,end_date,ann_date,change_reason")


def fetch_stock_st(trade_date: str) -> list[dict]:
    return call("stock_st", {"trade_date": trade_date},
                "ts_code,name,trade_date,type,type_name")


def fetch_suspend_d(trade_date: str) -> list[dict]:
    return call("suspend_d", {"trade_date": trade_date},
                "ts_code,trade_date,suspend_type")


def fetch_adj_factor(trade_date: str) -> list[dict]:
    return call("adj_factor", {"trade_date": trade_date},
                "ts_code,trade_date,adj_factor")
