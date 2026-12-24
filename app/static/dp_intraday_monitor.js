/* 生存者日报 · 底部红柱双回踩 30分钟监控（只读 API）
 * 盘前区间/量上限 + 盘中 8 时点 A/D/B/C/待核/E 观察意见；不提前成交、不改变持仓。
 */
"use strict";
(function () {
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const S = { dates: [], date: "", slot: "", report: null, slots: [], seq: 0, searchSeq: 0 };

  const GRADE_ORDER = { A: 0, D: 1, B: 2, C: 3, "待核": 4, E: 5 };
  const GRADE_ADVICE = { E: "当日排除", D: "风险预警", A: "重点跟踪", B: "等待确认", C: "继续观察", "待核": "数据待核" };
  const SLOT_LABELS = { PRE: "盘前", "1000": "10:00", "1030": "10:30", "1100": "11:00",
    "1130": "11:30", "1330": "13:30", "1400": "14:00", "1430": "14:30", "1500": "15:00" };

  function num(v, nd = 2) {
    if (v === null || v === undefined || v === "") return "—";
    const n = Number(v); return Number.isFinite(n) ? n.toLocaleString("zh-CN", { minimumFractionDigits: nd, maximumFractionDigits: nd }) : "—";
  }
  function price(v) {
    if (v === null || v === undefined || v === "") return "—";
    const n = Number(v); return Number.isFinite(n) ? n.toFixed(2) : "—";
  }
  function vol(v) {
    if (v === null || v === undefined || v === "") return "—";
    const n = Number(v); return Number.isFinite(n) ? n.toLocaleString("zh-CN", { minimumFractionDigits: 1, maximumFractionDigits: 1 }) : "—";
  }
  function pct(v, nd = 2) {
    if (v === null || v === undefined || v === "") return "—";
    const n = Number(v); return Number.isFinite(n) ? (n * 100).toFixed(nd) + "%" : "—";
  }
  function showStatus(msg, kind) {
    const el = $("ia-status");
    if (!el) return;
    el.textContent = msg || "";
    el.className = "sv-status" + (msg ? " show " + (kind || "") : "");
  }
  async function fetchJson(url) {
    const res = await fetch(url, { cache: "no-store", headers: { Accept: "application/json" } });
    let body = null;
    try { body = await res.json(); } catch (_) {}
    if (!res.ok) throw new Error((body && (body.error || body.detail)) || `HTTP ${res.status}`);
    return body;
  }
  function setUrlParams(indicator, date, slot) {
    try {
      const q = new URLSearchParams(location.search);
      if (indicator === "double_pullback_intraday") q.set("indicator", "double_pullback_intraday");
      else q.delete("indicator");
      if (indicator === "double_pullback_intraday" && date) q.set("date", date);
      else q.delete("date");
      if (indicator === "double_pullback_intraday" && slot) q.set("slot", slot);
      else q.delete("slot");
      q.delete("hhmm"); q.delete("session");
      const qs = q.toString();
      history.replaceState(null, "", location.pathname + (qs ? "?" + qs : ""));
    } catch (_) {}
  }
  function slotText(slot) {
    if (slot === "PRE") return "盘前";
    if (SLOT_LABELS[slot]) return SLOT_LABELS[slot];
    return String(slot || "—");
  }
  function slotFromRaw(raw) {
    const s = String(raw || "").trim().toUpperCase();
    if (!s) return "";
    if (s === "PRE") return "PRE";
    const c = s.replace(":", "");
    return SLOT_LABELS[c] ? c : "";
  }

  function applyTab(showIa) {
    const legacy = $("legacy-root"), dp = $("dp-root"), ia = $("ia-root");
    if (showIa) {
      window.__survivorIndicator = "double_pullback_intraday";
      if (legacy) legacy.classList.add("dp-hidden");
      if (dp) dp.classList.add("dp-hidden");
      if (ia) ia.classList.remove("dp-hidden");
    } else if (ia) {
      ia.classList.add("dp-hidden");
      window.__survivorIndicator = null;
    }
    document.querySelectorAll(".sv-indicator-bar [data-indicator]").forEach((b) => {
      b.setAttribute("aria-selected", b.dataset.indicator === (showIa ? "double_pullback_intraday" : window.__survivorIndicator || "macd_mtm") ? "true" : "false");
    });
  }

  async function loadDates() {
    try {
      const out = await fetchJson("/api/survivor/dates?indicator=double_pullback_intraday");
      S.dates = (out && out.dates) || [];
    } catch (_) {
      // 保留上次有效列表
    }
    const sel = $("ia-date-sel");
    if (!sel) return;
    const cur = S.date || (S.dates[0] && S.dates[0].date) || "";
    if (cur && !S.dates.some((d) => d.date === cur)) S.dates.unshift({ date: cur, slots: 1 });
    if (!S.dates.length) { sel.innerHTML = '<option value="">暂无报告</option>'; return; }
    sel.innerHTML = S.dates.map((d) => `<option value="${esc(d.date)}"${d.date === cur ? " selected" : ""}>${esc(d.date)}</option>`).join("");
    sel.value = cur;
  }

  async function loadSlots(date, preferSlot) {
    let slots = [];
    try {
      const out = await fetchJson(`/api/survivor/slots?indicator=double_pullback_intraday&date=${encodeURIComponent(date)}`);
      slots = (out && out.slots) || [];
    } catch (_) { slots = []; }
    S.slots = slots;
    const sel = $("ia-slot-sel");
    if (!sel) return;
    if (!slots.length) { sel.innerHTML = '<option value="">暂无时点</option>'; return; }
    const pref = slotFromRaw(preferSlot || S.slot);
    const chosen = slots.some((x) => x.slot === pref) ? pref : slots[slots.length - 1].slot;
    sel.innerHTML = slots.map((x) => `<option value="${esc(x.slot)}"${x.slot === chosen ? " selected" : ""}>${esc(slotText(x.slot))}</option>`).join("");
    sel.value = chosen;
  }

  function gradeBadge(row) {
    const g = row.grade || "—";
    return `<span class="dp-badge ${g === "A" ? "main" : g === "D" ? "bad" : g === "E" ? "" : "obs"}">${esc(g)}</span>`;
  }
  function issueText(r) {
    return (r.risk_reasons || []).concat(r.missing_items || []).join("；") || "—";
  }
  function preTable(rows, showExcluded) {
    if (!rows.length) return '<div class="dp-empty">无</div>';
    const head = "<tr><th>代码</th><th>简称</th><th>行业</th><th>B预警日</th><th>收盘区间（元）</th><th>量上限（手）</th><th>L2（元）</th><th>剩余日数</th></tr>";
    const body = rows.map((r) => `<tr>
      <td>${esc(r.code)}</td><td>${esc(r.name || "")}</td><td>${esc(r.industry || "—")}</td>
      <td>${esc(r.warning_date || "")}</td>
      <td>${price(r.price_lower)} 至 ${price(r.price_upper)}</td>
      <td style="text-align:right">${vol(r.volume_cap_hands)}</td>
      <td>${price(r.l2)}</td><td style="text-align:right">${r.remaining_days ?? "—"}</td></tr>`).join("");
    return `<table class="sv-table" style="width:100%;font-size:12px"><thead>${head}</thead><tbody>${body}</tbody></table>`;
  }
  function snapTable(rows) {
    if (!rows.length) return '<div class="dp-empty">无</div>';
    const head = "<tr><th>等级</th><th>变化</th><th>代码</th><th>简称</th><th>行业</th><th>收盘</th><th>收盘区间</th><th>累计量（手）</th><th>量上限（手）</th><th>预计全天（手）</th><th>风险/缺项</th><th>下次检查</th></tr>";
    const body = rows.map((r) => `<tr>
      <td>${gradeBadge(r)}</td><td>${esc(r.grade_change || "—")}</td>
      <td>${esc(r.code)}</td><td>${esc(r.name || "")}</td><td>${esc(r.industry || "—")}</td>
      <td style="text-align:right">${price(r.close)}</td>
      <td>${price(r.price_lower)} 至 ${price(r.price_upper)}</td>
      <td style="text-align:right">${vol(r.cum_volume_hands)}</td>
      <td style="text-align:right">${vol(r.volume_cap_hands)}</td>
      <td style="text-align:right">${vol(r.estimated_full_day_volume_hands)}</td>
      <td>${esc(issueText(r))}</td><td>${esc(r.next_check || "—")}</td></tr>`).join("");
    return `<table class="sv-table" style="width:100%;font-size:12px"><thead>${head}</thead><tbody>${body}</tbody></table>`;
  }
  function renderPre(report) {
    const c = report.counts || {};
    setText("ia-m-total", String(c.candidates ?? 0));
    setText("ia-m-monitorable", String(c.monitorable ?? 0));
    setText("ia-m-A", "—"); setText("ia-m-D", "—"); setText("ia-m-B", "—");
    setText("ia-m-C", "—"); setText("ia-m-pending", String(c.data_pending ?? 0));
    setText("ia-m-E", "—"); setText("ia-m-changes", "—");
    const mon = (report.rows || []).filter((r) => r.monitorable);
    setText("ia-c-monitorable", String(mon.length));
    setText("ia-c-total", String((report.rows || []).length));
    const pre = $("ia-list-pre"); if (pre) pre.innerHTML = preTable(mon, false);
    const snap = $("ia-list-snap");
    if (snap) snap.innerHTML = `<div class="dp-empty">盘前尚未生成盘中快照；10:00 起每半小时更新。</div>`;
    const all = $("ia-list-all");
    if (all) {
      const rows = report.rows || [];
      all.innerHTML = `<div class="dp-basis">昨日有效未触发预警共 ${rows.length} 只；无可行收盘价 ${c.no_feasible_price ?? 0} 只，量上限不为正 ${c.no_volume_cap ?? 0} 只，数据待核 ${c.data_pending ?? 0} 只。</div>` + preTable(rows, true);
    }
  }
  function renderSnap(report) {
    const c = report.counts || {};
    setText("ia-m-total", String(c.total ?? 0));
    setText("ia-m-monitorable", String(c.monitorable ?? 0));
    setText("ia-m-A", String(c.A ?? 0)); setText("ia-m-D", String(c.D ?? 0));
    setText("ia-m-B", String(c.B ?? 0)); setText("ia-m-C", String(c.C ?? 0));
    setText("ia-m-pending", String(c.pending ?? 0)); setText("ia-m-E", String(c.E ?? 0));
    setText("ia-m-changes", String(c.grade_changes ?? 0));
    setText("ia-c-monitorable", String(c.monitorable ?? 0));
    setText("ia-c-total", String(c.total ?? 0));
    const rows = report.rows || [];
    const sorted = rows.slice().sort((a, b) => {
      const ga = GRADE_ORDER[a.grade] ?? 9, gb = GRADE_ORDER[b.grade] ?? 9;
      return ga - gb || (b.remaining_days || 0) - (a.remaining_days || 0) || String(a.code).localeCompare(String(b.code));
    });
    const active = sorted.filter((r) => ["A", "D", "B", "C", "待核"].includes(r.grade));
    const pre = $("ia-list-pre"); if (pre) pre.innerHTML = snapTable(active);
    const snap = $("ia-list-snap");
    if (snap) {
      const ch = (report.grade_changes || []).length;
      snap.innerHTML = `<div class="dp-basis">时点 ${esc(report.asof_time || "")} · 监控 ${c.total ?? 0} 只（可继续监控 ${c.monitorable ?? 0} 只）· 等级变化 ${ch} 只。${report.industry_breadth ? "" : ""}</div>`;
    }
    const all = $("ia-list-all"); if (all) all.innerHTML = snapTable(sorted);
  }
  function setText(id, v) { const el = $(id); if (el) el.textContent = v; }

  function render(report) {
    report = report || {};
    S.report = report;
    const isPre = report.schema === "double_pullback_intraday_premarket_v1";
    const date = report.asof_date || "";
    const slot = isPre ? "PRE" : String(report.asof_time || "").replace(":", "");
    setText("ia-fact-date", date || "—");
    setText("ia-fact-time", isPre ? "盘前" : (report.asof_time || "—"));
    setText("ia-fact-generated", report.generated_at_bjt || "—");
    setText("ia-fact-rules", report.rules_version || "—");
    const chip = $("ia-status-chip");
    if (chip) { chip.textContent = isPre ? "盘前 · 已生成" : `${report.asof_time || ""} · 已生成`; chip.className = "sv-chip info"; }
    if (isPre) renderPre(report); else renderSnap(report);
    const md = $("ia-md-link");
    if (md) {
      const name = isPre ? `premarket_${date}.md` : `snapshot_${date}_${slot}.md`;
      md.href = `/api/survivor/export?indicator=double_pullback_intraday&name=${encodeURIComponent(name)}`;
    }
    const selD = $("ia-date-sel"); if (selD && date) selD.value = date;
    const selS = $("ia-slot-sel"); if (selS && S.slots.some((x) => x.slot === slot)) selS.value = slot;
    const sub = $("ia-subtitle");
    if (sub) sub.textContent = isPre
      ? `基于 ${report.source_daily_date || "—"} 收盘的日线观察名单，盘前反推 ${date} 的价格区间与全天量上限。`
      : `${date} ${report.asof_time || ""} 盘中观察意见：先 E 后 D，再 A/B/C；仅调整观察顺序，不提前成交。`;
    const notes = $("ia-notes");
    if (notes) {
      const extra = (report.notes || []).map((x) => `<p>${esc(x)}</p>`).join("");
      notes.innerHTML = extra + `<p><b>数据来源</b>：日线底座（dp_source.duckdb）+ 实时 30 分钟线（live_30m.parquet）+ Tushare stock_basic 行业分组（盘前冻结）。</p>
        <p><b>免责声明</b>：本页为研究模拟口径，仅做盘前/盘中观察意见；不包含模拟买卖、资金轮转、收益回测与自动下单，不构成投资建议。</p>`;
    }
  }

  async function loadReport(date, slot, seqCheck) {
    if (!date || !slot) return;
    const seq = ++S.seq;
    showStatus(`正在读取 ${date} ${slotText(slot)} …`, "");
    try {
      const rep = await fetchJson(`/api/survivor/slot?indicator=double_pullback_intraday&date=${encodeURIComponent(date)}&slot=${encodeURIComponent(slot)}`);
      if (seq !== S.seq) return;
      S.date = rep.asof_date || date;
      S.slot = slot;
      render(rep);
      setUrlParams("double_pullback_intraday", S.date, S.slot);
      showStatus("", "");
    } catch (e) {
      if (seq !== S.seq) return;
      const sd = $("ia-date-sel"), ss = $("ia-slot-sel");
      if (sd) sd.value = S.date || "";
      if (ss) ss.value = S.slot || "";
      showStatus(`${date} ${slotText(slot)} 读取失败：` + (e && e.message ? e.message : e), "err");
    }
  }

  async function loadLatest() {
    const seq = ++S.seq;
    showStatus("正在读取最新监控报告…", "");
    try {
      const rep = await fetchJson("/api/survivor/latest?indicator=double_pullback_intraday");
      if (seq !== S.seq) return;
      const date = rep.asof_date || "";
      const slot = rep.slot || (rep.schema === "double_pullback_intraday_premarket_v1" ? "PRE" : String(rep.asof_time || "").replace(":", ""));
      S.date = date; S.slot = slot;
      await loadDates();
      await loadSlots(date, slot);
      render(rep);
      setUrlParams("double_pullback_intraday", date, slot);
      showStatus("", "");
    } catch (e) {
      if (seq !== S.seq) return;
      showStatus("读取最新监控报告失败：" + (e && e.message ? e.message : e), "err");
    }
  }

  async function activate(opts) {
    opts = opts || {};
    applyTab(true);
    if (!S.dates.length) await loadDates();
    let date = opts.date || S.date || (S.dates[0] && S.dates[0].date) || "";
    if (!date) { showStatus("暂无30分钟监控报告；盘前/盘中生成后可见。", ""); return; }
    await loadSlots(date, opts.slot || "");
    const slot = (S.slots.find((x) => x.slot === (slotFromRaw(opts.slot || S.slot))) || S.slots[S.slots.length - 1] || {}).slot;
    if (!slot) { showStatus(`${date} 暂无监控时点`, ""); return; }
    await loadReport(date, slot);
  }

  function clearSearch() {
    S.searchSeq += 1;
    const out = $("ia-search-out"); if (out) out.innerHTML = "";
  }
  function renderSearch(out) {
    const el = $("ia-search-out"); if (!el) return;
    if (!out) { el.innerHTML = ""; return; }
    if (out.match) {
      const r = out.match;
      const grid = [
        ["状态", `${r.grade || "—"} ${r.grade_label || ""}${r.grade_change ? "（变化 " + r.grade_change + "）" : ""}`],
        ["建议", r.advice || "—"], ["行业", r.industry || "—"],
        ["B 预警日 / 剩余日数", `${r.warning_date || "—"} / ${r.remaining_days ?? "—"}`],
        ["L2 / 前收", `${price(r.l2)} / ${price(r.prev_close)}`],
        ["收盘区间", `${price(r.price_lower)} 至 ${price(r.price_upper)}`],
        ["收盘 / 最低 / 最高", `${price(r.close)} / ${price(r.low)} / ${price(r.high)}`],
        ["本根量 / 累计量（手）", `${vol(r.bar_volume_hands)} / ${vol(r.cum_volume_hands)}`],
        ["量上限 / 剩余可用（手）", `${vol(r.volume_cap_hands)} / ${vol(r.remaining_volume_hands)}`],
        ["预计全天（手）/ 口径", `${vol(r.estimated_full_day_volume_hands)} / ${r.estimate_status || "—"}${r.estimate_reason ? "（" + r.estimate_reason + "）" : ""}`],
        ["分时均价 / VWAP≥", `${price(r.vwap)} / ${r.vwap_ok ? "是" : "否"}`],
        ["30分 MACD 柱/前值", `${r.macd30_hist ?? "—"} / ${r.macd30_prev_hist ?? "—"}（改善 ${r.macd30_hist_up ? "是" : "否"}）`],
        ["暂算日线柱值", `${r.provisional_daily_hist ?? "—"}${r.provisional_daily_gone ? "（已消失）" : ""}`],
        ["价格结构", r.price_structure_up === null || r.price_structure_up === undefined ? "—" : (r.price_structure_up ? "同步抬高" : "未同步抬高")],
        ["相对昨收涨跌 / 沪深300差", `${pct(r.relative_strength_pct)} / ${r.relative_strength_diff_pp ?? "—"}${r.relative_strength_note ? "（" + r.relative_strength_note + "）" : ""}`],
        ["行业上涨占比 / 变化", `${pct(r.industry_up_ratio, 1)} / ${pct(r.industry_up_ratio_change, 1)}（同业 ${r.industry_peers ?? "—"} 只）`],
        ["风险原因", (r.risk_reasons || []).join("；") || "—"],
        ["未满足条件", (r.missing_items || []).join("；") || "—"],
        ["下次检查", r.next_check || "—"],
        ["排除原因", r.premarket_exclude_reason || "—"],
      ];
      el.innerHTML = `<div class="dp-item" style="overflow:visible"><div style="padding:10px 12px;display:flex;gap:10px;align-items:center;flex-wrap:wrap">
        <span class="dp-code">${esc(r.code)}</span><span class="dp-name">${esc(r.name || "")}</span>
        <span class="dp-badge ${r.grade === "A" ? "main" : r.grade === "D" ? "bad" : "obs"}">${esc(r.grade || "—")}</span>
        <span style="color:var(--text-muted);font-size:11.5px">${esc(out.date || "")} ${esc(slotText(out.slot || ""))}</span></div>
        <div class="dp-item-body"><div class="dp-detail-grid">${grid.map(([k, v]) => `<div><span style="color:var(--text-muted)">${esc(k)}</span> <b>${esc(v)}</b></div>`).join("")}</div></div></div>`;
      return;
    }
    const ms = out.matches || [];
    if (!ms.length) {
      el.innerHTML = `<div class="dp-empty">未找到股票「${esc(out.query || "")}」在 ${esc(out.date || "")} ${esc(slotText(out.slot || ""))} 的监控记录。</div>`;
      return;
    }
    el.innerHTML = `<div class="dp-empty">匹配到 ${ms.length} 只，点击查看：` +
      ms.map((m) => `<button type="button" class="sv-btn" style="margin:4px 4px 0 0;height:28px;padding:0 9px;font-size:12px" data-ia-pick="${esc(m.code)}">${esc(m.code)} ${esc(m.name || "")}${m.grade ? " · " + esc(m.grade) : ""}</button>`).join("") + "</div>";
    el.querySelectorAll("[data-ia-pick]").forEach((b) => b.addEventListener("click", () => {
      const inp = $("ia-search-input"); if (inp) inp.value = b.dataset.iaPick;
      searchStock();
    }));
  }
  async function searchStock() {
    const inp = $("ia-search-input");
    const q = (inp && inp.value || "").trim();
    if (!q) { renderSearch(null); return; }
    const date = S.date || (S.report && S.report.asof_date) || "";
    const slot = S.slot || "";
    const seq = ++S.searchSeq;
    try {
      const out = await fetchJson(`/api/survivor/stock?indicator=double_pullback_intraday&date=${encodeURIComponent(date)}&slot=${encodeURIComponent(slot)}&code=${encodeURIComponent(q)}`);
      if (seq !== S.searchSeq) return;
      renderSearch(out);
    } catch (e) {
      if (seq !== S.searchSeq) return;
      const el = $("ia-search-out");
      if (el) el.innerHTML = `<div class="dp-empty">查询失败：${esc((e && e.message) || e)}</div>`;
    }
  }

  function init() {
    const root = $("ia-root");
    if (!root) return;
    document.querySelectorAll(".sv-indicator-bar [data-indicator]").forEach((b) => {
      b.addEventListener("click", () => {
        const ind = b.dataset.indicator;
        if (ind === "double_pullback_intraday") activate({});
        else {
          // 交由 double_pullback.js 切换原指标；这里只隐藏 30 分钟面板
          const ia = $("ia-root");
          if (ia) ia.classList.add("dp-hidden");
          document.querySelectorAll(".sv-indicator-bar [data-indicator]").forEach((x) => {
            x.setAttribute("aria-selected", x.dataset.indicator === ind ? "true" : "false");
          });
        }
      });
    });
    const selD = $("ia-date-sel");
    if (selD) selD.addEventListener("change", async () => {
      const d = selD.value;
      if (!d) return;
      await loadSlots(d, "");
      const sl = (S.slots[S.slots.length - 1] || {}).slot;
      if (sl) await loadReport(d, sl);
    });
    const selS = $("ia-slot-sel");
    if (selS) selS.addEventListener("change", () => { if (S.date && selS.value) loadReport(S.date, selS.value); });
    const lb = $("ia-latest-btn"); if (lb) lb.addEventListener("click", loadLatest);
    const sb = $("ia-search-btn"); if (sb) sb.addEventListener("click", searchStock);
    const si = $("ia-search-input");
    if (si) si.addEventListener("keydown", (ev) => { if (ev.key === "Enter") { ev.preventDefault(); searchStock(); } });
    const q = new URLSearchParams(location.search);
    const ind = (q.get("indicator") || "").toLowerCase();
    if (ind === "double_pullback_intraday") {
      activate({ date: q.get("date") || "", slot: q.get("slot") || "" });
    } else {
      const ia = $("ia-root"); if (ia) ia.classList.add("dp-hidden");
    }
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
