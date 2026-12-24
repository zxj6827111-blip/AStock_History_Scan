/* 生存者日报 · 底部红柱双回踩指标页（只读 /api/survivor/*?indicator=double_pullback）
 *
 * 与 survivor.js 并存：顶部指标标签切换 #legacy-root（MACD & MTM）与 #dp-root（双回踩）。
 * 本文件不重算任何指标；所有名单、分组、密度、诊断全部来自已生成的日报 JSON 与诊断 JSON。
 */
"use strict";

(function () {
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  const S = {
    indicator: "macd_mtm",
    date: "",
    dates: [],
    report: null,
    loading: false,
    seq: 0,
    searchSeq: 0,
    datesSeq: 0,
  };

  const STAGE_LABEL = {
    passed: "条件全部通过（待引擎状态判定）",
    warning: "今日新增 B 预警",
    observing: "持续观察中",
    first_rq: "首次 RQ",
    first_rq_main: "首次 RQ · 主组",
    first_rq_control: "首次 RQ · 对照组",
    first_rq_pending: "首次 RQ · 待分组",
    invalid: "今日失效",
    expired: "今日过期",
    dedupe_skip: "19 日去重跳过",
    prior_high_filtered: "前高剔除",
    st: "ST / 风险警示（不触发，计入分母）",
    no_quote: "当日无报价（停牌等，计入分母）",
    insufficient_quotes: "有效报价不足 120 日",
    not_continuous_60: "最近 60 日未连续有报价",
    bottom_fail: "底部位置条件未通过",
    macd_fail: "MACD 红柱条件未通过",
    structure_fail: "两次回踩峰谷结构未通过",
    conditions_fail: "回踩细节条件未通过",
  };

  const FAIL_LABEL = {
    no_quote: "当日无报价",
    st: "ST 风险警示",
    valid_quotes_lt_120: "有效报价不足 120 日",
    not_continuous_60: "最近 60 日未连续有报价",
    l0_offset: "L0 不在 d 前第 14–19 日",
    l0_near_60d_low: "L0 高于 60 日最低价 1.05 倍",
    bottom_drop_lt_15pct: "见底前跌幅不足 15%",
    red_bars_out_of_range: "连续红柱不在 10–20 根",
    turn_not_underwater: "转红当天 DIF/DEA 未同时低于 0",
    dea_not_higher_than_10d: "d 日 DEA 未高于 10 日前",
    no_two_pullbacks: "未找到两次独立回踩（单段不足 3%）",
    low_not_rising: "L0 < L1 < L2 低点抬高不成立",
    warning_low_below_l2: "预警日最低价低于 L2",
    "warning_close_below_1.01_l2": "预警日收盘不足 L2 的 1.01 倍",
    l2_not_before_d: "L2 未早于预警日",
    retrace_not_shallower: "第二次回撤未严格小于第一次",
    vol_shrink_1_fail: "第一轮回踩均量 > 上攻均量 80%",
    vol_shrink_2_fail: "第二轮回踩均量 > 上攻均量 80%",
    volume_missing_segment: "回踩/上攻段缺成交量",
    hist_min_not_positive: "回踩段红柱最小值非正",
    hist_min_not_higher: "第二段红柱谷底未严格高于第一段",
    prior_high_unavailable: "此前 15 日最高价不可用",
    close_above_prior_high: "收盘超过此前 15 日最高价",
    dedupe_skip: "距上次 B 预警不足 20 个交易日（19 日去重）",
    active_observation_exists: "已有观察记录，禁止覆盖",
    missing_quote: "当日缺报价",
    became_st: "转为 ST",
    red_bar_gone: "MACD 红柱消失",
    close_below_l2: "收盘跌破 L2",
    not_triggered_by_d5: "到 d+5 仍未触发首次 RQ",
    group_data_missing: "五日密度数据缺失，暂停分组",
  };

  const INVALID_LABEL = {
    missing_quote: "缺报价",
    became_st: "转为 ST",
    red_bar_gone: "MACD 红柱消失",
    close_below_l2: "收盘跌破 L2",
    close_above_prior_high: "收盘超过此前 15 日最高价",
  };

  const TERMINAL_STAGES = ["first_rq", "first_rq_main", "first_rq_control",
    "first_rq_pending", "invalid", "expired", "prior_high_filtered", "filtered"];
  const CLOSED_CATEGORIES = ["invalid", "expired", "filtered_prior_high"];

  function rowTerminal(r, category) {
    const st = String((r && r.status) || "");
    return CLOSED_CATEGORIES.includes(category) || TERMINAL_STAGES.includes(st)
      || !!(r && (r.invalidation_reason || r.expiry_date));
  }
  function isRqRow(r, category) {
    const st = String((r && r.status) || "");
    return ["first_rq_main", "first_rq_control", "first_rq_pending"].includes(category)
      || ["first_rq", "first_rq_main", "first_rq_control", "first_rq_pending"].includes(st);
  }
  function remainingLabel(r, category) {
    if (isRqRow(r, category)) {
      return (r && r.judgment_date) ? `判定 ${r.judgment_date}` : "已结束";
    }
    if (rowTerminal(r, category)) return "已结束";
    if (r && r.remaining_days != null) return `剩 ${r.remaining_days} 日`;
    return (r && r.judgment_date) || "—";
  }

  function num(v, nd = 2) {
    if (v === null || v === undefined || v === "") return "—";
    const n = Number(v);
    return Number.isFinite(n) ? n.toFixed(nd) : "—";
  }
  function pct(v, nd = 1) {
    if (v === null || v === undefined || v === "") return "—";
    const n = Number(v);
    return Number.isFinite(n) ? (n * 100).toFixed(nd) + "%" : "—";
  }
  function price(v) {
    if (v === null || v === undefined || v === "") return "—";
    const n = Number(v);
    return Number.isFinite(n) ? n.toFixed(2) : "—";
  }
  function ratio(v) {
    if (v === null || v === undefined || v === "") return "—";
    const n = Number(v);
    return Number.isFinite(n) ? (n * 100).toFixed(1) + "%" : "—";
  }
  function histVal(v) {
    if (v === null || v === undefined || v === "") return "—";
    const n = Number(v);
    return Number.isFinite(n) ? n.toFixed(4) : "—";
  }
  function failLabel(code) { return FAIL_LABEL[code] || code; }

  function showStatus(msg, kind) {
    const el = $("dp-status");
    if (!el) return;
    el.textContent = msg || "";
    el.className = "sv-status" + (msg ? " show " + (kind || "") : "");
  }

  async function fetchJson(url) {
    const res = await fetch(url, { cache: "no-store", headers: { Accept: "application/json" } });
    let body = null;
    try { body = await res.json(); } catch (_) {}
    if (!res.ok) {
      const msg = (body && body.error) || `HTTP ${res.status}`;
      throw new Error(msg);
    }
    return body;
  }

  function setUrlParams(indicator, date) {
    try {
      const q = new URLSearchParams(location.search);
      if (indicator === "double_pullback") q.set("indicator", "double_pullback");
      else q.delete("indicator");
      if (indicator === "double_pullback" && date) q.set("date", date);
      else q.delete("date");
      q.delete("hhmm");
      q.delete("session");
      const qs = q.toString();
      history.replaceState(null, "", location.pathname + (qs ? "?" + qs : ""));
    } catch (_) {}
  }

  function applyVisibility() {
    const dp = S.indicator === "double_pullback";
    window.__survivorIndicator = S.indicator;
    const legacy = $("legacy-root");
    const root = $("dp-root");
    if (legacy) legacy.classList.toggle("dp-hidden", dp);
    if (root) root.classList.toggle("dp-hidden", !dp);
    document.querySelectorAll(".sv-indicator-bar [data-indicator]").forEach((b) => {
      b.setAttribute("aria-selected", b.dataset.indicator === S.indicator ? "true" : "false");
    });
    const note = $("ind-switch-note");
    if (note) {
      note.textContent = dp
        ? "当前查看：底部红柱双回踩（全市场日终；规则版本 2026-12-23 试行版）"
        : "当前查看：MACD & MTM（原生存者日报；保留原有页面、模拟盘与推送）";
    }
  }

  function showDatesHint(failed) {
    const sel = $("dp-date-sel");
    if (!sel) return;
    let hint = $("dp-dates-hint");
    if (!hint) {
      hint = document.createElement("span");
      hint.id = "dp-dates-hint";
      hint.style.cssText = "margin-left:8px;font-size:12px;color:#ff9b9b;white-space:nowrap";
      sel.parentNode.insertBefore(hint, sel.nextSibling);
    }
    if (!failed) { hint.innerHTML = ""; return; }
    hint.innerHTML = '日期列表刷新失败（已保留上次列表） ' +
      '<button type="button" id="dp-dates-retry" class="sv-btn" style="height:24px;padding:0 8px;font-size:11px">重试</button>';
    const btn = $("dp-dates-retry");
    if (btn) btn.addEventListener("click", () => { loadDates(); });
  }

  async function loadDates() {
    const seq = ++S.datesSeq;
    let failed = false;
    try {
      const out = await fetchJson("/api/survivor/dates?indicator=double_pullback");
      if (seq !== S.datesSeq) return true;
      S.dates = (out && out.dates) || [];
    } catch (_) {
      if (seq !== S.datesSeq) return false;
      failed = true;
      // 刷新失败保留上次有效列表，绝不整表清空
    }
    // 当前已成功加载的日报日期始终保留在可选列表中（即使此前没有任何缓存）
    const curDate = S.date || (S.report && S.report.asof_date) || "";
    let dates = (S.dates || []).slice();
    if (curDate && !dates.some((d) => d.date === curDate)) {
      dates.unshift({ date: curDate, slots: 1 });
    }
    if (dates.length) S.dates = dates;
    const sel = $("dp-date-sel");
    if (sel) {
      if (!dates.length) {
        sel.innerHTML = '<option value="">暂无报告</option>';
        sel.value = "";
      } else {
        const cur = curDate || dates[0].date;
        sel.innerHTML = dates.map((d) =>
          `<option value="${esc(d.date)}"${d.date === cur ? " selected" : ""}>${esc(d.date)}</option>`
        ).join("");
        sel.value = cur;
      }
    }
    showDatesHint(failed);
    return !failed;
  }

  function clearSearchResult() {
    S.searchSeq += 1;
    const out = $("dp-search-out");
    if (out) out.innerHTML = "";
  }

  async function loadLatest() {
    const seq = ++S.seq;
    clearSearchResult();
    S.loading = true;
    showStatus("正在读取双回踩日报…", "");
    try {
      const rep = await fetchJson("/api/survivor/latest?indicator=double_pullback");
      if (seq !== S.seq) return;
      S.report = rep;
      S.date = rep.asof_date || "";
      render(rep);
      await loadDates();
      setUrlParams("double_pullback", S.date);
      showStatus("", "");
    } catch (e) {
      if (seq !== S.seq) return;
      showStatus("双回踩日报读取失败：" + (e && e.message ? e.message : e) + "（首次生成前可能暂无数据）", "err");
      renderEmptyError(e);
    } finally {
      if (seq === S.seq) S.loading = false;
    }
  }

  async function loadDate(date) {
    if (!date) return;
    const seq = ++S.seq;
    clearSearchResult();
    S.loading = true;
    showStatus(`正在读取 ${date} 的双回踩日报…`, "");
    try {
      const rep = await fetchJson(`/api/survivor/slot?indicator=double_pullback&date=${encodeURIComponent(date)}`);
      if (seq !== S.seq) return;
      S.report = rep;
      S.date = rep.asof_date || date;
      render(rep);
      await loadDates();
      setUrlParams("double_pullback", S.date);
      showStatus("", "");
    } catch (e) {
      if (seq !== S.seq) return;
      // 失败时回退选择框到上一个有效日期，保持选择框/报告/查询/地址一致
      const sel = $("dp-date-sel");
      if (sel) sel.value = S.date || (S.report && S.report.asof_date) || "";
      showStatus(`${date} 的双回踩日报读取失败：` + (e && e.message ? e.message : e), "err");
    } finally {
      if (seq === S.seq) S.loading = false;
    }
  }

  function renderEmptyError(e) {
    ["dp-list-main", "dp-list-control", "dp-list-warn", "dp-list-obs", "dp-list-closed"].forEach((id) => {
      const el = $(id);
      if (el) el.innerHTML = `<div class="dp-empty">${esc(String((e && e.message) || "暂无数据"))}</div>`;
    });
  }

  function kv(label, value) {
    return `<div><span style="color:var(--text-muted)">${esc(label)}</span> <b>${esc(value)}</b></div>`;
  }

  function stageBadge(category, group) {
    if (category === "first_rq_main" || group === "main") return '<span class="dp-badge main">主组</span>';
    if (category === "first_rq_control" || group === "control") return '<span class="dp-badge control">对照组</span>';
    if (category === "first_rq_pending") return '<span class="dp-badge control">待分组</span>';
    if (category === "new_warning" || category === "warning") return '<span class="dp-badge obs">新增预警</span>';
    if (category === "observing") return '<span class="dp-badge obs">观察中</span>';
    if (category === "invalid") return '<span class="dp-badge bad">失效</span>';
    if (category === "expired") return '<span class="dp-badge bad">过期</span>';
    if (category === "filtered_prior_high") return '<span class="dp-badge">前高剔除</span>';
    return '<span class="dp-badge">' + esc(category || "—") + "</span>";
  }

  function detailHtml(r) {
    const ended = rowTerminal(r, r.category);
    const inv = r.invalidation_reason ? `<div class="dp-basis">失效原因：<b>${esc(INVALID_LABEL[r.invalidation_reason] || r.invalidation_reason)}</b>（${esc(r.invalidation_date || "—")}）</div>` : "";
    const rq = r.rq || {};
    const rqLine = (r.judgment_date)
      ? `<div class="dp-basis">首次 RQ：<b>${esc(r.judgment_date)}</b>；收盘 <b>${price(rq.close)}</b>；
         MA5 <b>${price(rq.ma5)}</b>，MA20×1.02 <b>${price(rq.ma20_floor)}</b>；
         3 日均量 <b>${num(rq.vol3, 1)}</b> ≤ 前 10 日均量 <b>${num(rq.vol10, 1)}</b>
         ${rq.density != null ? `；五日密度 <b>${pct(rq.density, 4)}</b>（${rq.new_warning_count_5d || 0}/${rq.denominator || 0}，阈值 ${rq.threshold_count || "—"} 只）→ ${rq.group === "main" ? "主组" : "对照组"}` : ""}</div>`
      : "";
    return `<div class="dp-detail-grid">
      ${kv("L0（底部低点）", `${price(r.l0)}（${r.l0_date || "—"}，d 前第 ${r.l0_offset ?? "—"} 日）`)}
      ${kv("第一峰 H1 → 第一谷 L1", `${price(r.h1)}（${r.h1_date || "—"}）→ ${price(r.l1)}（${r.l1_date || "—"}）`)}
      ${kv("第二峰 H2 → 第二谷 L2", `${price(r.h2)}（${r.h2_date || "—"}）→ ${price(r.l2)}（${r.l2_date || "—"}）`)}
      ${kv("两次回撤", `${pct(r.retrace1)} → ${pct(r.retrace2)}（第二次严格更浅）`)}
      ${kv("两段回踩均量比", `${ratio(r.vol_ratio1)} / ${ratio(r.vol_ratio2)}（均 ≤ 80%）`)}
      ${kv("两段红柱谷底", `${histVal(r.hist_min1)} → ${histVal(r.hist_min2)}（第二次严格更高）`)}
      ${kv("连续红柱 / 转红日", `${r.red_streak ?? "—"} 根 / ${r.turn_red_date || "—"}`)}
      ${kv("预警日收盘 / 最低", `${price(r.close_warning)} / ${price(r.low_warning)}`)}
      ${kv("此前 15 日最高价", price(r.prior15_high))}
      ${kv("预警日 / 剩余观察天数", `${r.warning_date || "—"} / ${ended ? "已结束" : (r.remaining_days ?? "—")}`)}
      ${kv("已检查收盘次数", r.checks_done ?? "—")}
    </div>
    <div class="dp-basis">触发依据：${esc(r.basis || "—")}</div>${rqLine}${inv}`;
  }

  function itemHtml(r, category) {
    const rem = remainingLabel(r, category);
    return `<details class="dp-item">
      <summary>
        <span class="dp-stock"><span class="dp-code">${esc(r.code || "")}</span><span class="dp-name">${esc(r.name || "")}</span></span>
        <span class="dp-kv">状态<b>${stageBadge(category, r.group)}</b></span>
        <span class="dp-kv">B 预警日<b>${esc(r.warning_date || "—")}</b></span>
        <span class="dp-kv">观察<b>${esc(rem)}</b></span>
        <span class="dp-kv">回撤 1/2<b>${pct(r.retrace1)} / ${pct(r.retrace2)}</b></span>
        <span class="dp-kv">量比 1/2<b>${ratio(r.vol_ratio1)} / ${ratio(r.vol_ratio2)}</b></span>
      </summary>
      <div class="dp-item-body">${detailHtml(r)}</div>
    </details>`;
  }

  function renderList(listId, countId, rows, emptyText, category) {
    const list = $(listId);
    const cnt = $(countId);
    const arr = rows || [];
    if (cnt) cnt.textContent = String(arr.length);
    if (!list) return;
    if (!arr.length) {
      list.innerHTML = `<div class="dp-empty">${esc(emptyText)}</div>`;
      return;
    }
    list.innerHTML = arr.map((r) => itemHtml(r, category)).join("");
  }

  function renderNotes(rep) {
    const el = $("dp-notes");
    if (!el) return;
    const v = rep.version_info || {};
    el.innerHTML = `
      <p><b>规则口径</b>：${esc(v.rules_doc || "底部红柱双回踩策略与执行方案 2026-12-23 试行版")}；
      规则版本 <b>${esc(rep.rules_version || v.rules_version || "—")}</b>。</p>
      <p><b>价格与量</b>：展示价 = 原始价 × 复权因子 ÷ 报告日复权因子（前复权），跨日判定内部用后复权价；成交量用原始手数。底部 L0、连续红柱 10–20 根、
      两次独立回踩（各跌 ≥3%、中间反弹 ≥3%）、低点抬高、回撤变浅、两次缩量 ≤80%、红柱谷底严格抬高、
      19 日去重、前高剔除后不顺延重选。</p>
      <p><b>观察与分组</b>：d 到 d+5 共六次收盘，先查失效再查首次 RQ（MA20×1.02 ≤ 收盘 ≤ MA5；
      近 3 日均量 ≤ 前 10 日均量）；首次 RQ 按判定日及此前四个交易日新增 B 数 ÷ 判定日在市 A 股数判断，
      密度 ≥1% 入主组，否则对照组，锁定后不换组。</p>
      <p><b>数据来源</b>：${esc(rep.data_source_note || "原始日线包 + Tushare 复权因子/ST/证券名单/交易日历。")}</p>
      <p><b>免责声明</b>：本页为首版研究模拟口径，仅覆盖预警、观察、首次 RQ 与分组；不包含模拟买卖、资金轮转、收益回测与自动下单，不构成投资建议。</p>`;
  }

  function render(rep) {
    rep = rep || {};
    const c = rep.counts || {};
    const d = rep.density || {};
    const g = rep.groups || {};
    const main = g.first_rq_main || [];
    const control = g.first_rq_control || [];
    const pending = g.first_rq_pending || [];
    const warn = g.new_warnings || [];
    const obs = g.observing || [];
    const inv = g.invalid_today || [];
    const exp = g.expired_today || [];
    const filtered = g.filtered_today || [];

    const chip = $("dp-status-chip");
    if (chip) {
      chip.textContent = rep.status === "ok" ? "日终 · 已生成" : (rep.status || "状态未知");
      chip.className = "sv-chip " + (rep.status === "ok" ? "info" : "warn");
    }
    const set = (id, v) => { const el = $(id); if (el) el.textContent = v; };
    set("dp-fact-asof", rep.asof_date || "—");
    set("dp-fact-generated", rep.generated_at_bjt || "—");
    set("dp-fact-universe", rep.universe_count != null ? Number(rep.universe_count).toLocaleString("zh-CN") : "—");
    set("dp-fact-rules", rep.rules_version || "—");
    set("dp-m-universe", rep.universe_count != null ? Number(rep.universe_count).toLocaleString("zh-CN") : "—");
    set("dp-m-warnings", String(c.new_warnings_today ?? 0));
    set("dp-m-observing", String(c.observing ?? 0));
    set("dp-m-rq", String(c.first_rq_total ?? 0));
    set("dp-m-rq-detail", `主组 ${c.first_rq_main ?? 0} / 对照组 ${c.first_rq_control ?? 0}` + (c.first_rq_pending ? ` / 待分组 ${c.first_rq_pending}` : ""));
    set("dp-d-count", d.ok ? `${d.new_warnings_5d ?? 0} 只` : "—");
    set("dp-d-density", d.ok ? pct(d.density, 4) : "数据不足");
    set("dp-d-denom", d.ok ? `${Number(d.denominator || 0).toLocaleString("zh-CN")} 只` : "—");
    set("dp-d-threshold", d.threshold_count != null ? String(d.threshold_count) : "—");
    set("dp-d-window", d.window && d.window.length ? `窗口：${d.window.join("、")}` : "");
    const md = $("dp-md-link");
    if (md) md.href = `/api/survivor/export?indicator=double_pullback&name=${encodeURIComponent(`double_pullback_${rep.asof_date || "latest"}.md`)}`;
    const sel = $("dp-date-sel");
    if (sel && rep.asof_date) sel.value = rep.asof_date;

    renderList("dp-list-main", "dp-c-main", main, "今日无首次 RQ · 主组", "first_rq_main");
    renderList("dp-list-control", "dp-c-control", control, "今日无首次 RQ · 对照组", "first_rq_control");
    renderList("dp-list-warn", "dp-c-warn", warn, "今日全市场无新增 B 预警（零命中仍按日生成）", "new_warning");
    renderList("dp-list-obs", "dp-c-obs", obs, "当前没有持续观察中的股票", "observing");
    const closed = []
      .concat(inv.map((r) => Object.assign({}, r, { _cat: "invalid" })))
      .concat(exp.map((r) => Object.assign({}, r, { _cat: "expired" })))
      .concat((filtered || []).map((r) => Object.assign({}, r, { _cat: "filtered_prior_high" })));
    const closedList = $("dp-list-closed");
    const closedCnt = $("dp-c-closed");
    if (closedCnt) closedCnt.textContent = String(closed.length);
    if (closedList) {
      if (!closed.length) closedList.innerHTML = '<div class="dp-empty">今日无失效、过期或前高剔除</div>';
      else closedList.innerHTML = closed.map((r) => itemHtml(r, r._cat)).join("");
    }
    const notes = filtered.length && !(inv.length + exp.length)
      ? `；其中前高剔除 ${filtered.length} 只（不计入新增预警/密度）` : "";
    if (closedCnt) closedCnt.textContent = String(closed.length);
    const sub = $("dp-subtitle");
    if (sub && rep.asof_date) {
      sub.textContent = `${rep.asof_date} 日终 · 沪深北全部在市 A 股；首版只到 B 预警、观察、首次 RQ 与分组${notes}。`;
    }
    renderNotes(rep);
    // 若诊断中有待分组列表，直接展示在主/对照之后（避免漏掉）
    if (pending.length) {
      const list = $("dp-list-main");
      if (list) {
        const extra = document.createElement("div");
        extra.innerHTML = `<h4 style="margin:10px 0 6px;font-size:12.5px;color:var(--text-sub)">首次 RQ · 待分组（缺数据暂停）</h4>` +
          pending.map((r) => itemHtml(r, "first_rq_pending")).join("");
        list.appendChild(extra);
      }
    }
  }

  function failChips(failed, stage) {
    if (!failed || !failed.length) {
      const passStages = ["passed", "warning", "observing", "first_rq", "first_rq_main",
        "first_rq_control", "first_rq_pending"];
      if (passStages.includes(stage || "")) {
        return `<span style="color:var(--stock-down);font-size:12px">${stage === "warning" ? "B 预警条件全部通过" : "B 预警条件全部通过（当前观察状态见上）"}</span>`;
      }
      return '<span style="color:var(--text-muted);font-size:12px">—</span>';
    }
    return `<div class="dp-fail-list">${failed.map((f) => `<span class="dp-fail">${esc(failLabel(f))}</span>`).join("")}</div>`;
  }

  function renderDiag(rec) {
    const m = rec.metrics || {};
    const lc = rec.last_check || {};
    const stage = rec.stage || "";
    const group = rec.group;
    const title = STAGE_LABEL[stage] || stage || "—";
    const inv = rec.invalidation_reason
      ? `<div class="dp-basis">失效原因：<b>${esc(INVALID_LABEL[rec.invalidation_reason] || failLabel(rec.invalidation_reason))}</b>${rec.invalidation_date ? `（${esc(rec.invalidation_date)}）` : ""}</div>` : "";
    const obsLine = (stage === "observing" || stage === "invalid" || stage === "expired" || stage === "first_rq_main" || stage === "first_rq_control" || stage === "first_rq_pending")
      ? `<div class="dp-basis">观察期最近检查${rec.last_checked ? `（${esc(rec.last_checked)}，第 ${rec.checks_done ?? "—"} 次）` : ""}：
          ${lc.close != null ? `收盘 <b>${price(lc.close)}</b> vs L2 <b>${price(m.l2)}</b>；` : ""}
          ${lc.ma5 != null ? `MA5 <b>${price(lc.ma5)}</b>，MA20×1.02 <b>${price(lc.ma20_floor)}</b>；` : ""}
          ${lc.vol3 != null ? `3 日均量 <b>${num(lc.vol3, 1)}</b> / 前 10 日均量 <b>${num(lc.vol10, 1)}</b>` : ""}
          ${(lc.close == null && lc.ma5 == null && lc.vol3 == null) ? "无有效报价/红柱已消失" : ""}</div>`
      : "";
    const rq = rec.rq || {};
    const rqLine = (rq.density != null)
      ? `<div class="dp-basis">首次 RQ 分组：${esc(rec.judgment_date || "")}，五日密度 <b>${pct(rq.density, 4)}</b>（${rq.new_warning_count_5d ?? "—"}/${rq.denominator ?? "—"}，阈值 ${rq.threshold_count ?? "—"} 只）→ <b>${rq.group === "main" ? "主组" : "对照组"}</b></div>` : "";
    const terminal = ["invalid", "expired", "first_rq", "first_rq_main", "first_rq_control",
      "first_rq_pending", "prior_high_filtered"].includes(stage) || !!rec.invalidation_reason;
    const detail = `<div class="dp-basis">状态：<b>${esc(title)}</b>${group ? `（${group === "main" ? "主组" : "对照组"}）` : ""}
      ${rec.warning_date ? `；B 预警日 ${esc(rec.warning_date)}` : ""}${rec.judgment_date ? `；首次 RQ ${esc(rec.judgment_date)}` : ""}
      ${!terminal && rec.remaining_days != null ? `；剩余观察 ${rec.remaining_days} 日` : ""}</div>
      ${failChips(rec.failed, stage)}${obsLine}${rqLine}${inv}
      <div class="dp-detail-grid" style="margin-top:8px">
        ${kv("L0 / 日期 / 偏移", `${price(m.l0)} / ${m.l0_date || "—"} / ${m.l0_offset ?? "—"}`)}
        ${kv("60 日最低 / 见底前高", `${price(m.low60_min)} / ${price(m.high_before_l0)}`)}
        ${kv("连续红柱 / 转红日", `${m.red_streak ?? "—"} / ${m.turn_red_date || "—"}`)}
        ${kv("转红 DIF/DEA", `${num(m.turn_dif, 4)} / ${num(m.turn_dea, 4)}`)}
        ${kv("H1 → L1", `${price(m.h1)}（${m.h1_date || "—"}）→ ${price(m.l1)}（${m.l1_date || "—"}）`)}
        ${kv("H2 → L2", `${price(m.h2)}（${m.h2_date || "—"}）→ ${price(m.l2)}（${m.l2_date || "—"}）`)}
        ${kv("两次回撤", `${pct(m.retrace1)} → ${pct(m.retrace2)}`)}
        ${kv("两段量比", `${ratio(m.vol_ratio1)} / ${ratio(m.vol_ratio2)}`)}
        ${kv("红柱谷底 1→2", `${histVal(m.hist_min1)} → ${histVal(m.hist_min2)}`)}
        ${kv("此前 15 日高 / 预警日收盘", `${price(m.prior15_high)} / ${price(m.close ?? m.close_warning)}`)}
      </div>
      ${rec.basis ? `<div class="dp-basis">触发依据：${esc(rec.basis)}</div>` : ""}`;
    return detail;
  }

  function renderSearchOut(out) {
    const el = $("dp-search-out");
    if (!el) return;
    if (!out) { el.innerHTML = ""; return; }
    if (out.match) {
      const r = out.match;
      el.innerHTML = `<div class="dp-item" style="overflow:visible">
        <div style="padding:10px 12px;display:flex;align-items:center;gap:10px;flex-wrap:wrap">
          <span class="dp-code">${esc(r.code || "")}</span><span class="dp-name">${esc(r.name || "")}</span>
          <span class="dp-badge">${esc(STAGE_LABEL[r.stage] || r.stage || "—")}</span>
          <span style="color:var(--text-muted);font-size:11.5px">${esc(out.date || "")}</span>
        </div>
        <div class="dp-item-body">${renderDiag(r)}</div></div>`;
      return;
    }
    const ms = out.matches || [];
    if (!ms.length) {
      el.innerHTML = `<div class="dp-empty">未找到股票「${esc(out.query || "")}」在 ${esc(out.date || "")} 的诊断记录。可尝试 6 位代码（如 000001）或完整名称。</div>`;
      return;
    }
    el.innerHTML = `<div class="dp-empty">匹配到 ${ms.length} 只，点击查看：` +
      ms.map((m) => `<button type="button" class="sv-btn" style="margin:4px 4px 0 0;height:28px;padding:0 9px;font-size:12px" data-dp-pick="${esc(m.code)}">${esc(m.code)} ${esc(m.name || "")}</button>`).join("") + "</div>";
    el.querySelectorAll("[data-dp-pick]").forEach((b) => {
      b.addEventListener("click", () => {
        const inp = $("dp-search-input");
        if (inp) inp.value = b.dataset.dpPick;
        searchStock();
      });
    });
  }

  async function searchStock() {
    const inp = $("dp-search-input");
    const query = (inp && inp.value || "").trim();
    if (!query) { renderSearchOut(null); return; }
    const date = S.date || (S.report && S.report.asof_date) || "";
    const seq = ++S.searchSeq;
    const queryDate = date;
    showStatus("正在查询个股诊断…", "");
    try {
      const out = await fetchJson(`/api/survivor/stock?indicator=double_pullback&date=${encodeURIComponent(date)}&code=${encodeURIComponent(query)}`);
      // 拦截过期响应：日期/指标切换或新查询发出后，旧结果一律丢弃
      if (seq !== S.searchSeq || queryDate !== (S.date || (S.report && S.report.asof_date) || "")
          || S.indicator !== "double_pullback") return;
      renderSearchOut(out);
      showStatus("", "");
    } catch (e) {
      if (seq !== S.searchSeq || S.indicator !== "double_pullback"
          || queryDate !== (S.date || (S.report && S.report.asof_date) || "")) return;
      const el = $("dp-search-out");
      if (el) el.innerHTML = `<div class="dp-empty">查询失败：${esc((e && e.message) || e)}</div>`;
      showStatus("个股诊断查询失败", "err");
    }
  }

  async function activate(indicator, opts) {
    opts = opts || {};
    S.indicator = indicator;
    // 切换指标即清空旧搜索结果并作废在途响应，避免把上一指标/日期的诊断留在页面
    clearSearchResult();
    S.seq += 1;
    applyVisibility();
    const q = new URLSearchParams(location.search);
    if (indicator === "double_pullback") {
      if (opts.date) { S.date = opts.date; }
      if (!S.dates.length) await loadDates();
      if (opts.date) await loadDate(opts.date);
      else if (!S.report && q.get("date")) await loadDate(q.get("date"));
      else await loadLatest();
    } else {
      setUrlParams("macd_mtm", "");
    }
  }

  function init() {
    const root = $("dp-root");
    if (!root) return;
    document.querySelectorAll(".sv-indicator-bar [data-indicator]").forEach((b) => {
      b.addEventListener("click", () => {
        const ind = b.dataset.indicator;
        if (ind === "double_pullback_intraday") return;  // 由 dp_intraday_monitor.js 接管
        if (ind === "double_pullback") activate("double_pullback", {});
        else activate("macd_mtm", {});
      });
    });
    const sel = $("dp-date-sel");
    if (sel) sel.addEventListener("change", () => loadDate(sel.value));
    const btn = $("dp-latest-btn");
    if (btn) btn.addEventListener("click", () => loadLatest());
    const sbtn = $("dp-search-btn");
    if (sbtn) sbtn.addEventListener("click", searchStock);
    const sinp = $("dp-search-input");
    if (sinp) sinp.addEventListener("keydown", (ev) => { if (ev.key === "Enter") { ev.preventDefault(); searchStock(); } });

    const q = new URLSearchParams(location.search);
    const ind = (q.get("indicator") || "").toLowerCase();
    if (ind === "double_pullback") {
      activate("double_pullback", { date: q.get("date") || "" });
    } else {
      S.indicator = "macd_mtm";
      applyVisibility();
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
