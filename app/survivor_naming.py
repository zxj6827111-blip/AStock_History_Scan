"""261216-v2 口径：旧版归档（261213 及以前）读取时的等价换算。

命名换算（261213-v1 起生效，261216-v2 沿用同一套 ABCD 命名）：
  旧 D 非生存者 → A 非生存者；旧 A 生存者 → B 生存者；C 不变；
  旧 B 强确认 → D 强确认；旧 A-other → B-other；
  B8/B7/B5/B3 → D8/D7/D5/D3；
  S2_B→S2_D、S3_B8→S3_D8、D_V1→A_V1、D_V2→A_V2、S3_D_rebound→S3_A_rebound。

261216-v2 相对 261213-v1 只改规则不改命名（非下跌市主力信号 S3_D8→735_First），
旧版报告/配置在 v1 命名之上仅补版本号与字段默认值，不做二次改名。

本模块只用于**读取历史归档/旧配置**时把旧命名换算成新命名，不改磁盘上的旧证据。
新生成的报告与配置直接使用新命名（methodology_version=261216-v2），不做二次换算。

注意：本文件在 `survivor_report_v1/scripts/sr_naming.py` 与
`bazi_month_relation_tengod_dev_v1/app/survivor_naming.py` 各有一份，内容保持一致
（客户机只带 tengod 仓库与 survivor_report_v1/reports，不带外层 scripts）。
"""
from __future__ import annotations

import copy
import re

METHODOLOGY = "261216-v2"
V1_NAMING = "261213-v1"   # 命名已是新 ABCD，仅规则是 v1（读取时只升版本号）

GROUP_MAP = {"A": "B", "B": "D", "C": "C", "D": "A", "A-other": "B-other"}
TIER_MAP = {"B8": "D8", "B7": "D7", "B5": "D5", "B3": "D3"}

_ROW_FIELD_MAP = {
    "b_tier": "d_tier",
    "b_tier_action": "d_tier_action",
    "d_v1_state": "a_v1_state",
    "d_v1_trigger_date": "a_v1_trigger_date",
    "d_v1_trigger_close": "a_v1_trigger_close",
    "d_v1_buy_ref": "a_v1_buy_ref",
    "d_v1_pnl": "a_v1_pnl",
    "d_v1_stop": "a_v1_stop",
    "d_v1_target": "a_v1_target",
    "d_v2_signal": "a_v2_signal",
}

_COUNT_MAP = {
    "B8": "D8", "B7": "D7", "B5": "D5", "B3": "D3",
    "B8_no_chase": "D8_no_chase", "B8_cross_chase": "D8_cross_chase",
    "B_watch": "D_watch", "D_V1": "A_V1", "D_V2": "A_V2",
    "A": "B", "B": "D", "A-other": "B-other", "C": "C", "D": "A",
}

_RC_KEY_MAP = {
    "b8_stats": "d8_stats",
    "d_v1_stats": "a_v1_stats",
    "d_v2_stats": "a_v2_stats",
    "d_s3_rebound": "a_s3_rebound",
}

# 旧文本整词/短语换算（一次正则替换完成，避免顺序级联）
_TEXT_TOKEN_MAP = {
    "S3_D_rebound": "S3_A_rebound",
    "S3_B8": "S3_D8",
    "S2_B": "S2_D",
    "D_V1": "A_V1",
    "D_V2": "A_V2",
    "A-other": "B-other",
    "B 观察带": "D 观察带",
    "B观察带": "D观察带",
    "D 非生存者": "A 非生存者",
    "D非生存者": "A非生存者",
    "A 生存者": "B 生存者",
    "A生存者": "B生存者",
    "B 强确认": "D 强确认",
    "B强确认": "D强确认",
    "D 块": "A 块",
    "D 去重": "A 去重",
    "D 反转": "A 反转",
    "D 组": "A 组",
    "D组": "A组",
    "B 组": "D 组",
    "B组": "D组",
    "A 组": "B 组",
    "A组": "B组",
    "B 分层": "D 分层",
    "B分层": "D分层",
}
_TEXT_RE = re.compile(
    "|".join(re.escape(k) for k in sorted(_TEXT_TOKEN_MAP, key=len, reverse=True))
    + r"|(?<![A-Za-z0-9_])B([8753])(?![A-Za-z0-9_])"
)
_GROUP_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_/-])([ABCD])(?![A-Za-z0-9_-])")
_DISPLAY_TOKEN = {"A": "B", "B": "D", "C": "C", "D": "A"}


def _sub_text(m: re.Match) -> str:
    tok = m.group(0)
    if tok in _TEXT_TOKEN_MAP:
        return _TEXT_TOKEN_MAP[tok]
    return "D" + m.group(1)


def map_text(s):
    if not isinstance(s, str) or not s:
        return s
    return _TEXT_RE.sub(_sub_text, s)


def map_group(g):
    return GROUP_MAP.get(g, g)


def map_tier(t):
    return TIER_MAP.get(t, t)


def map_counts(counts):
    if not isinstance(counts, dict):
        return counts
    out = {}
    for k, v in counts.items():
        out[_COUNT_MAP.get(k, k)] = v
    return out


def _map_row(r):
    if not isinstance(r, dict):
        return r
    out = {}
    for k, v in r.items():
        nk = _ROW_FIELD_MAP.get(k, k)
        if k == "group":
            out[nk] = map_group(v)
        elif k in ("b_tier", "d_tier"):
            out[nk] = map_tier(v)
        elif k == "advice":
            out[nk] = map_text(v)
        else:
            out[nk] = v
    return out


def _map_path_text(s):
    if not isinstance(s, str):
        return s
    s = map_text(s)
    return _GROUP_TOKEN_RE.sub(lambda m: _DISPLAY_TOKEN[m.group(1)], s)


def _map_edge(c):
    if not isinstance(c, dict):
        return c
    out = dict(c)
    for k in ("from", "to"):
        if isinstance(out.get(k), str) and out[k] in GROUP_MAP:
            out[k] = GROUP_MAP[out[k]]
    return out


def _map_tier_edge(c):
    if not isinstance(c, dict):
        return c
    out = dict(c)
    for k in ("from", "to"):
        if isinstance(out.get(k), str) and out[k] in TIER_MAP:
            out[k] = TIER_MAP[out[k]]
    return out


def _map_group_attrs(d):
    out = dict(d)
    for k in list(out.keys()):
        if (k.endswith("_group") or k == "first_group") and isinstance(out[k], str):
            out[k] = map_group(out[k])
    return out


def _map_path_item(p):
    if not isinstance(p, dict):
        return p
    out = _map_group_attrs(p)
    if isinstance(out.get("events"), list):
        out["events"] = [_map_edge(e) for e in out["events"]]
    if "path" in out:
        out["path"] = _map_path_text(out["path"])
    if "read" in out:
        out["read"] = map_text(out["read"])
    return out


def _map_daily_summary(ds):
    out = dict(ds)
    for k in ("first_counts", "close_counts", "intraday_delta"):
        if isinstance(out.get(k), dict):
            out[k] = map_counts(out[k])
    prev = out.get("previous_day")
    if isinstance(prev, dict):
        p = dict(prev)
        if isinstance(p.get("counts"), dict):
            p["counts"] = map_counts(p["counts"])
        if isinstance(p.get("count_delta"), dict):
            p["count_delta"] = map_counts(p["count_delta"])
        if isinstance(p.get("group_changes"), list):
            p["group_changes"] = [_map_edge(c) for c in p["group_changes"]]
        if isinstance(p.get("tier_changes"), list):
            p["tier_changes"] = [_map_tier_edge(c) for c in p["tier_changes"]]
        out["previous_day"] = p
    if isinstance(out.get("timeline"), list):
        tl = []
        for pt in out["timeline"]:
            if not isinstance(pt, dict):
                tl.append(pt)
                continue
            q = dict(pt)
            if isinstance(q.get("counts"), dict):
                q["counts"] = map_counts(q["counts"])
            if isinstance(q.get("changes"), list):
                q["changes"] = [_map_edge(c) for c in q["changes"]]
            tl.append(q)
        out["timeline"] = tl
    for key in ("stock_paths", "b_failures", "d_failures", "survivor_failures"):
        if isinstance(out.get(key), list):
            out[key] = [_map_path_item(p) for p in out[key]]
    if isinstance(out.get("b_review"), list):
        rv = []
        for b in out["b_review"]:
            if not isinstance(b, dict):
                rv.append(b)
                continue
            q = _map_group_attrs(b)
            if "first_b_time" in q:
                q["first_d_time"] = q.pop("first_b_time")
            if "b_slot_count" in q:
                q["d_slot_count"] = q.pop("b_slot_count")
            rv.append(q)
        out["d_review"] = rv
        out.pop("b_review", None)
    if "b_failures" in out:
        out["d_failures"] = out.pop("b_failures")
    ns = out.get("next_stage")
    if isinstance(ns, dict):
        n = dict(ns)
        if "b_rule" in n:
            n["d_rule"] = map_text(n.pop("b_rule"))
        for k in ("action", "title"):
            if isinstance(n.get(k), str):
                n[k] = map_text(n[k])
        out["next_stage"] = n
    if isinstance(out.get("input_warnings"), list):
        out["input_warnings"] = [map_text(w) for w in out["input_warnings"]]
    return out


def _map_any_text(v):
    if isinstance(v, str):
        return map_text(v)
    if isinstance(v, list):
        return [_map_any_text(x) for x in v]
    if isinstance(v, dict):
        return {k: _map_any_text(x) for k, x in v.items()}
    return v


def _map_research_constants(rc):
    if not isinstance(rc, dict):
        return rc
    out = {}
    for k, v in rc.items():
        nk = _RC_KEY_MAP.get(k, k)
        out[nk] = _map_any_text(v)
    return out


def normalize_report(rep):
    """旧命名报告（261213/261203/更早）→ 新命名副本；新命名报告原样返回。

    261213-v1 报告已是新 ABCD 命名，只升版本号到 261216-v2，绝不再次改名。
    """
    if not isinstance(rep, dict):
        return rep
    if rep.get("methodology_version") == METHODOLOGY:
        return rep
    if rep.get("methodology_version") == V1_NAMING:
        out = copy.deepcopy(rep)
        out["methodology_version"] = METHODOLOGY
        return out
    out = copy.deepcopy(rep)
    if isinstance(out.get("rows"), list):
        out["rows"] = [_map_row(r) for r in out["rows"]]
    if isinstance(out.get("counts"), dict):
        c = map_counts(out["counts"])
        if "B" not in c:
            c["B"] = (c.get("C") or 0) + (c.get("D") or 0) + (c.get("B-other") or 0)
        out["counts"] = c
    if isinstance(out.get("s1_holdings"), list):
        out["s1_holdings"] = [_map_group_attrs(h) for h in out["s1_holdings"]]
    if isinstance(out.get("top_movers"), dict):
        tm = out["top_movers"]
        out["top_movers"] = {k: ([_map_row(r) for r in v] if isinstance(v, list) else v)
                             for k, v in tm.items()}
    if isinstance(out.get("b_watch"), list):
        out["d_watch"] = [_map_row(r) for r in out["b_watch"]]
        out.pop("b_watch", None)
    if "b_tier_note" in out:
        out["d_tier_note"] = map_text(out.pop("b_tier_note"))
    for old_key, new_key in (("d_v1", "a_v1"), ("d_v2", "a_v2"),
                             ("d_note_v1", "a_note_v1"), ("d_note_v2", "a_note_v2")):
        if old_key in out:
            val = out.pop(old_key)
            if isinstance(val, list):
                val = [_map_row(r) for r in val]
            elif isinstance(val, str):
                val = map_text(val)
            out[new_key] = val
    seg = out.get("current_segment")
    if isinstance(seg, dict):
        s = dict(seg)
        if "b_rule" in s:
            s["d_rule"] = map_text(s.pop("b_rule"))
        if isinstance(s.get("action"), str):
            s["action"] = map_text(s["action"])
        out["current_segment"] = s
    if isinstance(out.get("research_constants"), dict):
        out["research_constants"] = _map_research_constants(out["research_constants"])
    for key in ("sell_schedule", "d_note", "a_note", "risk_note", "staging_note",
                "data_source_note", "footer", "index_filter", "baseline"):
        if key in out:
            out[key] = _map_any_text(out[key])
    if isinstance(out.get("diff_prev"), dict):
        out["diff_prev"] = _map_any_text(out["diff_prev"])
    if isinstance(out.get("daily_summary"), dict):
        out["daily_summary"] = _map_daily_summary(out["daily_summary"])
    out["methodology_version"] = METHODOLOGY
    out["_legacy_naming_normalized"] = True
    return out


def normalize_config(cfg):
    """把旧命名月度配置（month_*.json）换算为新命名副本；新配置原样返回。"""
    if not isinstance(cfg, dict):
        return cfg
    if cfg.get("methodology_version") == METHODOLOGY:
        return cfg
    if cfg.get("methodology_version") == V1_NAMING:
        out = copy.deepcopy(cfg)
        out["methodology_version"] = METHODOLOGY
        return out
    out = copy.deepcopy(cfg)
    thr = out.get("thresholds")
    if isinstance(thr, dict):
        tiers = thr.get("mtm_tier_thresholds")
        if isinstance(tiers, dict):
            nt = {}
            for k, v in tiers.items():
                nk = TIER_MAP.get(k, k)
                nt[nk] = v
            thr["mtm_tier_thresholds"] = nt
        if "mtm_b_threshold" in thr:
            thr["mtm_d_threshold"] = thr.pop("mtm_b_threshold")
    segs = out.get("segments")
    if isinstance(segs, list):
        ns = []
        for seg in segs:
            if isinstance(seg, dict):
                s = dict(seg)
                for k in ("action", "b_rule", "d_rule", "conditions_note"):
                    if isinstance(s.get(k), str):
                        s[k] = map_text(s[k])
                if "b_rule" in s:
                    s["d_rule"] = map_text(s.pop("b_rule"))
                ns.append(s)
            else:
                ns.append(seg)
        out["segments"] = ns
    if isinstance(out.get("research_constants"), dict):
        out["research_constants"] = _map_research_constants(out["research_constants"])
    if isinstance(out.get("strategies"), dict):
        strat = {}
        for k, v in out["strategies"].items():
            if isinstance(v, dict):
                q = dict(v)
                if isinstance(q.get("_note"), str):
                    q["_note"] = map_text(q["_note"])
                strat[k] = q
            else:
                strat[k] = v
        out["strategies"] = strat
    for key in ("index_filter", "sell_schedule", "d_note", "risk_note",
                "staging_note", "data_source_note", "footer", "meta", "_note"):
        if key in out:
            out[key] = _map_any_text(out[key])
    out["methodology_version"] = METHODOLOGY
    return out
