/* ==========================================================================
   运营看板（G-9 / PRD 11.1）
   --------------------------------------------------------------------------
   数据来源全部是**已有的**后端端点：
   - /healthz   —— provider 形态、图谱规模、图缓存统计
   - /metrics   —— Prometheus 原始输出（看板直接解析，不做二次加工）
   - /v1/traces —— 链路追踪 Span 树

   图表是**纯 CSS 横条** —— 零依赖，且够用：
   运营看板要看的是"比例与缺口"，不是趋势曲线。
   ========================================================================== */

(() => {
  const { $, apiGet, toast, esc, fmtNum, fmtTime } = VNOKH;

  /* ============================ 指标解析 ============================ */

  /**
   * 解析 Prometheus 文本格式。
   * 只取本看板关心的指标 —— 指标清单是有限集合，不做通用解析器。
   */
  function parseMetrics(text) {
    const out = {};   // name -> {labels, value}
    for (const line of text.split("\n")) {
      const t = line.trim();
      if (!t || t.startsWith("#")) continue;
      const m = t.match(/^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{([^}]*)\})?\s+(.+)$/);
      if (!m) continue;
      const [, name, labelStr, valueStr] = m;
      const value = parseFloat(valueStr);
      if (Number.isNaN(value)) continue;
      const labels = {};
      if (labelStr) {
        labelStr.split(",").forEach((pair) => {
          const idx = pair.indexOf("=");
          if (idx < 0) return;
          labels[pair.slice(0, idx).trim()] = pair
            .slice(idx + 1)
            .trim()
            .replace(/^"|"$/g, "");
        });
      }
      const key = Object.keys(labels).length
        ? `${name}{${Object.keys(labels).sort().map((k) => `${k}="${labels[k]}"`).join(",")}}`
        : name;
      out[key] = { name, labels, value };
    }
    return out;
  }

  /** 求某指标名下所有样本之和。 */
  function sumBy(metrics, name, labelFilter) {
    let total = 0;
    for (const entry of Object.values(metrics)) {
      if (entry.name !== name) continue;
      if (labelFilter && !labelFilter(entry.labels)) continue;
      total += entry.value;
    }
    return total;
  }

  /* ============================ 渲染 ============================ */

  function renderTiles(h, m) {
    const cache = h.graph_cache || {};
    const queries = sumBy(m, "vnokh_query_total");
    const errors = sumBy(m, "vnokh_query_error_total");
    const refusals = sumBy(m, "vnokh_refusal_total");
    const danger = sumBy(m, "vnokh_danger_interrupt_total");
    const gateway = sumBy(m, "vnokh_gateway_block_total");
    const llmCalls = sumBy(m, "vnokh_llm_call_total");
    const cost = sumBy(m, "vnokh_llm_cost_cny");
    const permDenied = sumBy(m, "vnokh_permission_denied_total");
    const poison = sumBy(m, "vnokh_poison_blocked_total");

    const answered = Math.max(queries + errors - errors, 0);
    const totalReq = queries + errors;
    const adoptRate = totalReq > 0 ? ((totalReq - refusals) / totalReq) * 100 : null;
    const refuseRate = totalReq > 0 ? (refusals / totalReq) * 100 : null;

    const tiles = [
      {
        t: "问答请求",
        v: totalReq,
        s: `成功 ${queries} · 错误 ${errors}`,
        cls: "",
      },
      {
        t: "采纳度",
        v: adoptRate === null ? "—" : fmtNum(adoptRate, 1) + "%",
        s: "未拒答占比",
        cls: adoptRate === null ? "" : adoptRate >= 90 ? "ok" : adoptRate >= 70 ? "warn" : "danger",
      },
      {
        t: "拒答率",
        v: refuseRate === null ? "—" : fmtNum(refuseRate, 1) + "%",
        s: `${refusals} 次拒答`,
        cls: refuseRate === null ? "" : refuseRate <= 10 ? "ok" : refuseRate <= 30 ? "warn" : "danger",
      },
      {
        t: "图缓存命中",
        v: cache.hit_rate === undefined ? "—" : fmtNum(cache.hit_rate * 100, 1) + "%",
        s: `${cache.hits ?? 0} 命中 / ${cache.misses ?? 0} 未命中`,
        cls: (cache.hit_rate ?? 0) >= 0.5 ? "ok" : (cache.hit_rate ?? 0) >= 0.2 ? "warn" : "danger",
      },
      {
        t: "图谱规模",
        v: h.nodes ?? "—",
        s: `${h.edges ?? "—"} 条边`,
        cls: "accent",
      },
      {
        t: "危险中断",
        v: danger,
        s: "即时危险拦截",
        cls: danger > 0 ? "danger" : "ok",
      },
      {
        t: "出口拦截",
        v: gateway,
        s: "硬网关拦截",
        cls: gateway > 0 ? "warn" : "ok",
      },
      {
        t: "权限拒绝",
        v: permDenied,
        s: "越权拦截",
        cls: permDenied > 0 ? "warn" : "ok",
      },
      {
        t: "投毒拦截",
        v: poison,
        s: "SEC-2 闸",
        cls: poison > 0 ? "warn" : "ok",
      },
      {
        t: "LLM 调用",
        v: llmCalls,
        s: `成本 ${fmtNum(cost, 4)} CNY`,
        cls: "",
      },
    ];

    $("#db-tiles").innerHTML = tiles
      .map(
        (t) => `<div class="db-tile ${t.cls}">
          <div class="t">${esc(t.t)}</div>
          <div class="v">${esc(String(t.v))}</div>
          <div class="s">${esc(t.s)}</div>
        </div>`
      )
      .join("");
  }

  /** 水平条形图。 */
  function renderBars(target, rows, opts = {}) {
    const box = $(target);
    if (!rows.length || rows.every((r) => !r.value)) {
      box.innerHTML = '<div class="chart-empty">暂无数据</div>';
      return;
    }
    const max = Math.max(...rows.map((r) => r.value), 1);
    box.innerHTML = rows
      .map(
        (r) => `<div class="bar-row">
          <span class="bl" title="${esc(r.label)}">${esc(r.label)}</span>
          <span class="bt"><span class="bf ${r.cls || ""}" style="width:${(r.value / max) * 100}%"></span></span>
          <span class="bv">${opts.pct ? fmtNum(r.value, 1) + "%" : fmtNum(r.value, 0)}</span>
        </div>`
      )
      .join("");
  }

  function renderCharts(h, m) {
    // ---- 采纳度 / 拒答 ----
    const queries = sumBy(m, "vnokh_query_total");
    const errors = sumBy(m, "vnokh_query_error_total");
    const refusals = sumBy(m, "vnokh_refusal_total");
    const total = queries + errors;
    renderBars(
      "#chart-adoption",
      [
        { label: "成功应答", value: queries, cls: "ok" },
        { label: "拒答", value: refusals, cls: "warn" },
        { label: "错误", value: errors, cls: "danger" },
      ]
    );

    // ---- 缓存命中 ----
    const cache = h.graph_cache || {};
    renderBars("#chart-cache", [
      { label: "命中", value: cache.hits || 0, cls: "ok" },
      { label: "未命中", value: cache.misses || 0, cls: "warn" },
      { label: "失效广播", value: cache.broadcasts || 0, cls: "" },
      { label: "错误", value: cache.errors || 0, cls: "danger" },
    ]);

    // ---- 边分型占比 ----
    const edgeTotal = sumBy(m, "vnokh_graph_edge_type_ratio");
    if (edgeTotal > 0) {
      const rows = [];
      for (const entry of Object.values(m)) {
        if (entry.name !== "vnokh_graph_edge_type_ratio") continue;
        const t = entry.labels.type || entry.labels.edge_type || "";
        if (!t) continue;
        rows.push({
          label: t,
          value: (entry.value / edgeTotal) * 100,
          cls: t,
        });
      }
      renderBars("#chart-edges", rows, { pct: true });
    } else {
      // 没有该指标时退回到图谱健康信息
      const g = h.graph || {};
      const rows = [];
      if (g.edge_types) {
        for (const [k, v] of Object.entries(g.edge_types)) {
          rows.push({ label: k, value: v, cls: k });
        }
      }
      renderBars(
        "#chart-edges",
        rows,
        { pct: true }
      );
    }

    // ---- 成本 ----
    const cost = sumBy(m, "vnokh_llm_cost_cny");
    const budget = sumBy(m, "vnokh_daily_budget_cny");
    const ratio = sumBy(m, "vnokh_budget_usage_ratio");
    renderBars("#chart-cost", [
      { label: "已花费", value: cost },
      { label: "预算额度", value: budget },
      { label: "使用率 %", value: ratio * 100 },
    ]);
  }

  /* ============================ Trace ============================ */

  async function loadTraces() {
    const box = $("#trace-list");
    try {
      const data = await apiGet("/v1/traces?limit=20");
      if (!data.enabled) {
        box.innerHTML = '<div class="chart-empty">链路追踪未启用。</div>';
        $("#trace-count").textContent = "";
        return;
      }
      const traces = data.traces || [];
      $("#trace-count").textContent = `${traces.length} 条 trace`;
      if (!traces.length) {
        box.innerHTML = '<div class="chart-empty">暂无 trace —— 发一次问答请求后再看。</div>';
        return;
      }
      box.innerHTML = traces
        .map((t) => {
          const root = t.root || {};
          return `<div class="trace-item" data-tid="${esc(t.trace_id)}">
            <div class="trace-head">
              <span class="tid">${esc(t.trace_id)}</span>
              <span>${esc(t.user_id || "—")}</span>
              <span class="tdur">${fmtNum(root.duration_ms || 0, 1)} ms</span>
            </div>
            <div class="trace-body"></div>
          </div>`;
        })
        .join("");

      box.querySelectorAll(".trace-item").forEach((item) => {
        const head = item.querySelector(".trace-head");
        head.addEventListener("click", async () => {
          const open = item.classList.toggle("open");
          if (!open) return;
          const body = item.querySelector(".trace-body");
          if (body.dataset.loaded) return;
          body.innerHTML = '<span class="spinner"></span> 加载中…';
          try {
            const d = await apiGet(`/v1/traces/${encodeURIComponent(item.dataset.tid)}`);
            body.innerHTML = renderSpans(d.trace ? d.trace.root : null);
            body.dataset.loaded = "1";
          } catch (e) {
            body.innerHTML = `<div style="color:var(--danger)">${esc(e.message)}</div>`;
          }
        });
      });
    } catch (e) {
      box.innerHTML = `<div class="notice danger">${esc(e.message)}</div>`;
    }
  }

  function renderSpans(span) {
    if (!span) return '<div class="chart-empty">无 span 数据</div>';
    const rows = [];
    const walk = (s, depth) => {
      rows.push(
        `<div class="span-row" style="padding-left:${depth * 16}px">
          <span class="sname">${esc(s.name)}</span>
          ${s.error ? `<span class="serr">${esc(s.error)}</span>` : ""}
          <span class="sattr">${esc(
            Object.entries(s.attributes || {})
              .map(([k, v]) => `${k}=${v}`)
              .join(" ")
          )}</span>
          <span class="sdur">${fmtNum(s.duration_ms || 0, 1)} ms</span>
        </div>`
      );
      (s.children || []).forEach((c) => walk(c, depth + 1));
    };
    walk(span, 0);
    return rows.join("");
  }

  /* ============================ 刷新 ============================ */

  async function refresh() {
    try {
      const [h, metricsText] = await Promise.all([
        apiGet("/healthz"),
        fetch("/metrics").then((r) => r.text()),
      ]);
      const m = parseMetrics(metricsText);
      renderTiles(h, m);
      renderCharts(h, m);
      $("#raw-metrics").textContent = metricsText;
    } catch (e) {
      toast("看板刷新失败：" + e.message, true);
    }
  }

  function bind() {
    VNOKH.bindActor("actor-input", () => location.reload());
    $("#refresh-btn").addEventListener("click", () => {
      refresh();
      loadTraces();
    });
    $("#trace-refresh").addEventListener("click", loadTraces);
    refresh();
    loadTraces();
  }

  bind();
})();
