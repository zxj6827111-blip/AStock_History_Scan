"""底部红柱双回踩纯规则实现（2026-12-23 试行版第一至第三章）。

所有函数只依赖传入的序列，不读写磁盘/网络；便于逐条边界单测。
价格：调用方传入的 open/high/low/close 必须是复权价（本模块不关心复权方式，
只要同一股票同一口径即可）；成交量：原始手数。
"""
from __future__ import annotations

import bisect
from dataclasses import dataclass, field

import numpy as np

from . import config as C

EPS = 1e-9


def _rel_eps(x) -> float:
    return max(EPS, abs(float(x)) * 1e-9)


def _ge(a: float, b: float) -> bool:
    """a >= b（带浮点容差）。"""
    return float(a) >= float(b) - _rel_eps(b)


def _gt(a: float, b: float) -> bool:
    """a > b（带浮点容差）。"""
    return float(a) > float(b) + _rel_eps(b)


def _lt(a: float, b: float) -> bool:
    return float(a) < float(b) - _rel_eps(b)


def _le(a: float, b: float) -> bool:
    return float(a) <= float(b) + _rel_eps(b)


def ema(values: np.ndarray, n: int) -> np.ndarray:
    """标准 EMA：首值以第一根收盘价（或序列首值）为种子。
    EMA_t = EMA_{t-1} * (n-1)/(n+1) + x_t * 2/(n+1)。"""
    vals = np.asarray(values, dtype=float)
    out = np.empty_like(vals)
    if vals.size == 0:
        return out
    alpha = 2.0 / (n + 1.0)
    out[0] = vals[0]
    for i in range(1, vals.size):
        out[i] = out[i - 1] + alpha * (vals[i] - out[i - 1])
    return out


def compute_macd(closes: np.ndarray, fast: int = C.MACD_FAST,
                 slow: int = C.MACD_SLOW, signal: int = C.MACD_SIGNAL):
    """DIF = EMA12 - EMA26；DEA = EMA9(DIF)；柱值 = 2 * (DIF - DEA)。"""
    closes = np.asarray(closes, dtype=float)
    dif = ema(closes, fast) - ema(closes, slow)
    dea = ema(dif, signal)
    hist = 2.0 * (dif - dea)
    return dif, dea, hist


@dataclass
class StockSeries:
    """单只股票按自身交易日排序的序列（含预计算 MACD/连续 60 日检查）。"""
    code: str
    dates: list[str]
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray
    adj_factor: np.ndarray
    dif: np.ndarray = field(default=None)
    dea: np.ndarray = field(default=None)
    hist: np.ndarray = field(default=None)
    cal_pos: np.ndarray = field(default=None)
    cont60: np.ndarray = field(default=None)
    date_to_idx: dict = field(default_factory=dict)
    anchor: float = 1.0          # 最新交易日复权因子（内部价格为后复权 hfq；展示时除以 anchor）

    @property
    def last_date(self) -> str:
        return self.dates[-1] if self.dates else ""

    def idx(self, date: str):
        return self.date_to_idx.get(date)

    def anchor_at(self, date: str) -> float:
        """某交易日的前复权展示锚点（该股截至该日最后一根K线的复权因子）。"""
        i = self.date_to_idx.get(date)
        if i is None:
            i = bisect.bisect_right(self.dates, date) - 1
        if i is None or i < 0:
            return float(self.anchor or 1.0)
        try:
            v = float(self.adj_factor[i])
        except (TypeError, ValueError, IndexError):
            return float(self.anchor or 1.0)
        return v if v > 0 else float(self.anchor or 1.0)

    def compute(self) -> "StockSeries":
        self.dif, self.dea, self.hist = compute_macd(self.close)
        return self


def build_series(code: str, rows: list[dict], cal_index: dict[str, int]) -> StockSeries:
    """rows：按日期升序的原始日线（键 code/date/open/high/low/close/volume/adj_factor）。"""
    rows = sorted(rows, key=lambda r: r["date"])
    dates = [str(r["date"]) for r in rows]

    def _col(key: str) -> np.ndarray:
        return np.array([float(r[key]) if r.get(key) is not None else np.nan
                         for r in rows], dtype=float)

    adj = np.array([
        float(r["adj_factor"]) if r.get("adj_factor") not in (None, "") else np.nan
        for r in rows
    ], dtype=float)
    if adj.size and (np.any(~np.isfinite(adj)) or np.any(adj <= 0)):
        # 复权因子缺失/非法必须显式失败，不能默认补 1.0 当成完整数据
        raise ValueError(f"{code} 存在缺失或非法复权因子，拒绝计算")
    # 内部统一用后复权（hfq = 原始价 × 复权因子）：与未来前复权锚点无关，
    # 跨日观察保存的 L2 不随新除权换算而失真；展示时再除以 anchor 换算为前复权。
    base = float(adj[-1]) if adj.size and adj[-1] > 0 else 1.0
    op = _col("open") * adj
    hi = _col("high") * adj
    lo = _col("low") * adj
    cl = _col("close") * adj
    vol = _col("volume")
    cal_pos = np.array([cal_index.get(d, -10**9) for d in dates], dtype=np.int64)
    # 连续 60 个交易日均有报价：自身索引 i 与 i-59 的市场日历位置差恰为 59
    n = len(dates)
    cont60 = np.zeros(n, dtype=bool)
    for i in range(59, n):
        if cal_pos[i] >= 0 and cal_pos[i] - cal_pos[i - 59] == 59:
            cont60[i] = True
    s = StockSeries(code=code, dates=dates, open=op, high=hi, low=lo, close=cl,
                    volume=vol, adj_factor=adj, cal_pos=cal_pos, cont60=cont60,
                    date_to_idx={d: i for i, d in enumerate(dates)}, anchor=base)
    return s.compute()


def _macd_streak_ok(s: StockSeries, i: int) -> dict:
    """检查连续正柱 10~20 根、转红当天 DIF/DEA 双负、DEA 高于 10 日前。"""
    out = {"streak": 0, "streak_start": None}
    if i < 0 or s.hist is None or i >= len(s.hist):
        return out
    j = i
    while j >= 0 and s.hist[j] > 0:
        j -= 1
    streak = i - j
    out["streak"] = streak
    out["streak_start"] = j + 1 if streak > 0 else None
    return out


def evaluate_b(s: StockSeries, date: str, st_codes: set[str] | None = None,
               cal_index: dict[str, int] | None = None) -> dict:
    """评估某股票在 date 是否满足 B 预警的**全部策略条件**（不含去重/前高剔除）。

    返回 dict：
      passed: bool — 策略条件全部通过（尚未做前高剔除与去重）
      failed: list[str] — 未通过条件代码（按检查顺序，尽量给出所有可判定项）
      metrics: dict — 供报告/UI 展示的中间值
      prior_high_break: bool — 收盘是否超过此前 15 日最高价
    """
    st_codes = st_codes or set()
    res: dict = {"code": s.code, "date": date, "passed": False,
                 "failed": [], "metrics": {}, "prior_high_break": False,
                 "exact": {}}
    failed: list[str] = res["failed"]
    m: dict = res["metrics"]

    i = s.idx(date)
    if i is None:
        failed.append("no_quote")
        return res
    m["bar_index"] = i
    m["close"] = round(float(s.close[i]), 4)
    m["low"] = round(float(s.low[i]), 4)
    m["high"] = round(float(s.high[i]), 4)
    if s.code in st_codes:
        failed.append("st")
        return res
    if i + 1 < C.MIN_VALID_QUOTES:
        failed.append("valid_quotes_lt_120")
        m["valid_quotes"] = i + 1
        return res
    m["valid_quotes"] = i + 1
    if not bool(s.cont60[i]):
        failed.append("not_continuous_60")
        return res

    # ---- 底部 L0 ----
    lo20 = s.low[i - 19:i + 1]
    l0 = float(np.min(lo20))
    # 同价取最近一次
    match = np.where(np.abs(lo20 - l0) <= _rel_eps(l0))[0]
    l0_pos = int(match[-1]) if match.size else int(np.argmin(lo20))
    l0_idx = i - 19 + l0_pos
    offset = i - l0_idx
    m.update({"l0": round(l0, 4), "l0_date": s.dates[l0_idx],
              "l0_offset": int(offset)})
    bottom_ok = True
    if not (C.BOTTOM_OFFSET_MIN <= offset <= C.BOTTOM_OFFSET_MAX):
        failed.append("l0_offset")
        bottom_ok = False
    lo60 = s.low[i - 59:i + 1]
    min60 = float(np.min(lo60))
    m["low60_min"] = round(min60, 4)
    ratio_ok = _le(l0, C.BOTTOM_NEAR_RATIO * min60)
    if not ratio_ok:
        failed.append("l0_near_60d_low")
        bottom_ok = False
    if l0_idx - 1 >= i - 59:
        high_before = float(np.max(s.high[i - 59:l0_idx]))
        m["high_before_l0"] = round(high_before, 4)
        drop_ok = high_before > 0 and _ge((high_before - l0) / high_before,
                                          C.BOTTOM_DROP_MIN)
        if not drop_ok:
            failed.append("bottom_drop_lt_15pct")
            bottom_ok = False
    else:
        failed.append("bottom_drop_lt_15pct")
        bottom_ok = False

    # ---- MACD 红柱 ----
    st = _macd_streak_ok(s, i)
    streak = st["streak"]
    t0 = st["streak_start"]
    m["red_streak"] = int(streak)
    macd_ok = True
    if not (C.RED_BARS_MIN <= streak <= C.RED_BARS_MAX):
        failed.append("red_bars_out_of_range")
        macd_ok = False
    if t0 is None:
        failed.append("turn_not_underwater")
        macd_ok = False
    else:
        m["turn_red_date"] = s.dates[t0]
        m["turn_dif"] = round(float(s.dif[t0]), 6)
        m["turn_dea"] = round(float(s.dea[t0]), 6)
        if not (s.dif[t0] < 0 and s.dea[t0] < 0):
            failed.append("turn_not_underwater")
            macd_ok = False
    if i >= 10:
        m["dif"] = round(float(s.dif[i]), 6)
        m["dea"] = round(float(s.dea[i]), 6)
        m["dea_10d_ago"] = round(float(s.dea[i - 10]), 6)
        if not _gt(s.dea[i], s.dea[i - 10]):
            failed.append("dea_not_higher_than_10d")
            macd_ok = False
    else:
        failed.append("dea_not_higher_than_10d")
        macd_ok = False
    if t0 is None or not bottom_ok or i < 10:
        # 后续峰谷依赖有效转红起点与 L0，无法继续判定
        return res

    # ---- 峰谷：L0 之后、最近 15 日连续红柱区间 ----
    scan_start = max(t0, i - (C.REBOUND_WINDOW - 1), l0_idx + 1)
    # 峰：最高价高于前日且不低于次日（峰必须在 d 之前，次日有数据）
    peaks = []
    for k in range(max(scan_start, 1), i):
        if s.high[k] > s.high[k - 1] and s.high[k] >= s.high[k + 1]:
            peaks.append(k)
    m["peak_dates_all"] = [s.dates[k] for k in peaks]
    pair = None
    if len(peaks) >= 2:
        # 最近一对连续峰，向前找“有效峰谷”：两段回撤各 >=3% 且中间反弹 >=3%
        for q in range(len(peaks) - 1, 0, -1):
            p2 = peaks[q]
            p1 = peaks[q - 1]
            if p2 > i - 2:  # 第二峰后至少要有预警前一日作为 L2 区间
                continue
            # L2：第二峰后至预警前一日最低价（同价取最近一次）
            lo2 = s.low[p2 + 1:i]
            l2_idx = p2 + 1 + _latest_argmin(lo2)
            l2 = float(s.low[l2_idx])
            # L1：两峰间最低价
            lo1 = s.low[p1 + 1:p2]
            if lo1.size == 0:
                continue
            l1_idx = p1 + 1 + _latest_argmin(lo1)
            l1 = float(s.low[l1_idx])
            h1 = float(s.high[p1])
            h2 = float(s.high[p2])
            if not _ge((h1 - l1) / h1, C.SWING_MIN):
                continue
            if not _ge((h2 - l1) / l1, C.SWING_MIN):
                continue
            if not _ge((h2 - l2) / h2, C.SWING_MIN):
                continue
            pair = (p1, p2, l1_idx, l2_idx, h1, h2, l1, l2)
            break
    if pair is None:
        failed.append("no_two_pullbacks")
        return res
    p1, p2, l1_idx, l2_idx, h1, h2, l1, l2 = pair
    # 内部判定必须用未取整的精确价（展示 metrics 才取整）
    res["exact"].update({"l0": l0, "l1": l1, "l2": l2, "h1": h1, "h2": h2})
    m.update({
        "h1": round(h1, 4), "h1_date": s.dates[p1],
        "h2": round(h2, 4), "h2_date": s.dates[p2],
        "l1": round(l1, 4), "l1_date": s.dates[l1_idx],
        "l2": round(l2, 4), "l2_date": s.dates[l2_idx],
    })
    # 低点抬高
    if not (_lt(l0, l1) and _lt(l1, l2)):
        failed.append("low_not_rising")
    # 预警日：最低价不低于 L2；收盘至少为 L2 的 1.01 倍
    if not _ge(s.low[i], l2):
        failed.append("warning_low_below_l2")
    if not _ge(s.close[i], l2 * (1.0 + C.CLOSE_ABOVE_L2_MIN)):
        failed.append("warning_close_below_1.01_l2")
    if l2_idx >= i:
        failed.append("l2_not_before_d")
    # 回撤变浅（严格小于）
    ret1 = 1.0 - l1 / h1
    ret2 = 1.0 - l2 / h2
    m["retrace1"] = round(ret1, 6)
    m["retrace2"] = round(ret2, 6)
    if not _lt(ret2, ret1):
        failed.append("retrace_not_shallower")
    # 两次缩量：分段 [L0+1..p1] 上攻、[p1+1..l1] 回踩；[l1+1..p2] 上攻、[p2+1..l2] 回踩
    seg_ok = True
    if l0_idx + 1 <= p1 and p1 + 1 <= l1_idx:
        adv1 = s.volume[l0_idx + 1:p1 + 1]
        pb1 = s.volume[p1 + 1:l1_idx + 1]
    else:
        adv1 = pb1 = np.array([])
    if l1_idx + 1 <= p2 and p2 + 1 <= l2_idx:
        adv2 = s.volume[l1_idx + 1:p2 + 1]
        pb2 = s.volume[p2 + 1:l2_idx + 1]
    else:
        adv2 = pb2 = np.array([])
    if (adv1.size == 0 or pb1.size == 0 or adv2.size == 0 or pb2.size == 0
            or np.any(~np.isfinite(adv1)) or np.any(~np.isfinite(pb1))
            or np.any(~np.isfinite(adv2)) or np.any(~np.isfinite(pb2))
            or np.any(adv1 <= 0) or np.any(pb1 <= 0)
            or np.any(adv2 <= 0) or np.any(pb2 <= 0)):
        failed.append("volume_missing_segment")
        seg_ok = False
    else:
        a1, b1 = float(np.mean(adv1)), float(np.mean(pb1))
        a2, b2 = float(np.mean(adv2)), float(np.mean(pb2))
        m["adv_vol1"] = round(a1, 3)
        m["pb_vol1"] = round(b1, 3)
        m["vol_ratio1"] = round(b1 / a1, 6)
        m["adv_vol2"] = round(a2, 3)
        m["pb_vol2"] = round(b2, 3)
        m["vol_ratio2"] = round(b2 / a2, 6)
        if not _le(b1, a1 * C.VOL_SHRINK_MAX):
            failed.append("vol_shrink_1_fail")
            seg_ok = False
        if not _le(b2, a2 * C.VOL_SHRINK_MAX):
            failed.append("vol_shrink_2_fail")
            seg_ok = False
    # 红柱谷底：两段回踩期间的最小值，均为正且第二段严格更高
    hmin1 = float(np.min(s.hist[p1 + 1:l1_idx + 1]))
    hmin2 = float(np.min(s.hist[p2 + 1:l2_idx + 1]))
    m["hist_min1"] = round(hmin1, 6)
    m["hist_min2"] = round(hmin2, 6)
    if not (hmin1 > 0 and hmin2 > 0):
        failed.append("hist_min_not_positive")
    elif not _gt(hmin2, hmin1):
        failed.append("hist_min_not_higher")
    # 此前 15 日最高价（不含 d）与前高剔除标记
    if i >= C.PRIOR_HIGH_DAYS:
        prev15_high = float(np.max(s.high[i - C.PRIOR_HIGH_DAYS:i]))
        m["prior15_high"] = round(prev15_high, 4)
        res["prior_high_break"] = bool(s.close[i] > prev15_high + _rel_eps(prev15_high))
    else:
        failed.append("prior_high_unavailable")
    m["passed_macd"] = macd_ok
    res["passed"] = not failed
    return res


def _latest_argmin(arr: np.ndarray) -> int:
    """返回最小值中最近一次的位置（同价取最近）。"""
    if arr.size == 0:
        return 0
    v = float(np.min(arr))
    idxs = np.where(np.abs(arr - v) <= _rel_eps(v))[0]
    return int(idxs[-1]) if idxs.size else int(np.argmin(arr))


def check_invalidation(s: StockSeries, obs: dict, date: str,
                       st_codes: set[str] | None = None) -> dict:
    """观察期失效检查。返回 {invalid, reason, metrics}。"""
    st_codes = st_codes or set()
    i = s.idx(date)
    if i is None:
        return {"invalid": True, "reason": "missing_quote", "metrics": {}}
    if s.code in st_codes:
        return {"invalid": True, "reason": "became_st", "metrics": {}}
    l2_raw = obs.get("l2_exact")
    if l2_raw is None:
        l2_raw = obs.get("l2")
    if l2_raw is None:
        l2_raw = (obs.get("metrics") or {}).get("l2")
    l2 = float(l2_raw)
    hist = float(s.hist[i]) if s.hist is not None else 0.0
    close = float(s.close[i])
    if not (hist > 0):
        return {"invalid": True, "reason": "red_bar_gone",
                "metrics": {"hist": round(hist, 6)}}
    if close < l2 - _rel_eps(l2):
        return {"invalid": True, "reason": "close_below_l2",
                "metrics": {"close": round(close, 4), "l2": round(l2, 4)}}
    if i >= C.PRIOR_HIGH_DAYS:
        prev15_high = float(np.max(s.high[i - C.PRIOR_HIGH_DAYS:i]))
        if close > prev15_high + _rel_eps(prev15_high):
            return {"invalid": True, "reason": "close_above_prior_high",
                    "metrics": {"close": round(close, 4),
                                "prior15_high": round(prev15_high, 4)}}
    return {"invalid": False, "reason": "", "metrics": {}}


def check_rq(s: StockSeries, date: str) -> dict:
    """首次 RQ 两条：20 日均价*1.02 <= 收盘 <= 5 日均价；近 3 日均量 <= 前 10 日均量。"""
    i = s.idx(date)
    if i is None:
        return {"ok": False, "price_ok": False, "vol_ok": False,
                "metrics": {"reason": "missing_quote"}}
    if i < C.RQ_MA_LONG - 1 or i < C.RQ_VOL_SHORT + C.RQ_VOL_LONG - 1:
        return {"ok": False, "price_ok": False, "vol_ok": False,
                "metrics": {"reason": "insufficient_history"}}
    close = float(s.close[i])
    ma5 = float(np.mean(s.close[i - 4:i + 1]))
    ma20 = float(np.mean(s.close[i - 19:i + 1]))
    price_ok = _ge(close, ma20 * C.RQ_MA20_PREMIUM) and _le(close, ma5)
    vol3 = float(np.mean(s.volume[i - 2:i + 1]))
    vol10 = float(np.mean(s.volume[i - 12:i - 2]))
    vol_ok = vol10 > 0 and _le(vol3, vol10)
    return {"ok": bool(price_ok and vol_ok), "price_ok": bool(price_ok),
            "vol_ok": bool(vol_ok),
            "metrics": {
                "close": round(close, 4),
                "ma5": round(ma5, 4),
                "ma20": round(ma20, 4),
                "ma20_floor": round(ma20 * C.RQ_MA20_PREMIUM, 4),
                "vol3": round(vol3, 3),
                "vol10": round(vol10, 3),
            }}


def density_decision(new_warning_count_5d: int, denominator: int,
                     threshold: float = C.DENSITY_THRESHOLD) -> dict:
    """五日预警密度分组：未取整比例 >= 1% 为主组。"""
    if not denominator or denominator <= 0:
        return {"ok": False, "density": None, "group": None,
                "reason": "denominator_unavailable"}
    density = new_warning_count_5d / float(denominator)
    main = density >= threshold - 1e-12
    return {"ok": True, "density": density,
            "group": "main" if main else "control",
            "threshold_count": int(np.ceil(threshold * denominator - 1e-12)),
            "denominator": int(denominator),
            "new_warning_count_5d": int(new_warning_count_5d)}
