/* ==========================================================================
   召回测试台（FR-10）
   --------------------------------------------------------------------------
   三个能力：
   1. 五种召回模式**单跑对比**（/v1/recall/compare）
   2. 多跳路径可视化（/v1/graph/path）
   3. 评测集运行与报告（/v1/eval/run, /v1/eval/report）
   ========================================================================== */

(() => {
  const { $, $$, apiGet, apiPost, toast, esc, clear, fmtNum } = VNOKH;

  /* ============================ 五模式对比 ============================ */

  async function runCompare() {
    const query = $("#query").value.trim();
    if (!query) {
      toast("请输入测试查询", true);
      return;
    }
    const modes = $$(".mode").filter((c) => c.checked).map((c) => c.value);
    if (!modes.length) {
      toast("至少选择一个模式", true);
      return;
    }

    const body = { query, modes, top_k: parseInt($("#top-k").value, 10) || 10 };

    const seeds = $("#seeds").value.split(/[,，]/).map((s) => s.trim()).filter(Boolean);
    if (seeds.length) body.seed_node_ids = seeds;

    if ($("#use-variant").checked) {
      const v = VNOKH.readVariant("v-");
      if (VNOKH.variantFilled(v)) body.variant = v;
    }

    const btn = $("#run-btn");
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner"></span> 运行中…';
    $("#run-status").innerHTML = '<span class="spinner"></span> 召回中…';

    try {
      const data = await apiPost("/v1/recall/compare", body);
      renderCompare(data);
      $("#run-status").textContent = `共 ${data.modes.length} 模式 · 去重覆盖 ${data.union_size} 条`;
    } catch (e) {
      $("#run-status").textContent = "";
      toast("对比失败：" + e.message, true);
    } finally {
      btn.disabled = false;
      btn.textContent = "运行对比";
    }
  }

  function renderCompare(data) {
    // ---- 重叠矩阵 ----
    const names = data.modes.map((m) => m.mode);
    const overlap = data.overlap || {};
    let matrix = "";
    if (names.length) {
      matrix = `
        <div class="card">
          <h4>模式间命中重叠矩阵 <span class="hint" title="格内数字 = 两个模式共同命中的片段数。0 = 两路召回的是完全不同的内容。">?</span></h4>
          <table class="overlap-table">
            <thead><tr><th></th>${names.map((n) => `<th>${esc(n)}</th>`).join("")}</tr></thead>
            <tbody>
              ${names
                .map(
                  (a) => `<tr>
                    <th style="text-align:left">${esc(a)}</th>
                    ${names
                      .map((b) => {
                        const v = (overlap[a] && overlap[a][b]) || 0;
                        const cls = a === b ? "self" : v > 0 ? "shared" : "zero";
                        return `<td class="n ${cls}">${v}</td>`;
                      })
                      .join("")}
                  </tr>`
                )
                .join("")}
            </tbody>
          </table>
          <p class="hint-text" style="margin-top:9px">
            去重后总覆盖 <strong>${data.union_size}</strong> 条片段。
          </p>
        </div>`;
    }
    $("#overlap-box").innerHTML = matrix;

    // ---- 各模式结果 ----
    const box = $("#mode-results");
    clear(box);
    if (!data.modes.length) {
      box.innerHTML = '<div class="empty">没有结果。</div>';
      return;
    }
    data.modes.forEach((m) => box.appendChild(modeCard(m)));
  }

  function modeCard(m) {
    const card = document.createElement("div");
    card.className = "mode-card";

    const degraded = m.degraded
      ? `<span class="badge warn">降级：${esc(m.degrade_reason || "未知")}</span>`
      : "";
    const unique = (m.chunk_uids || []).length;

    card.innerHTML = `
      <div class="mode-head">
        <span class="mname">${esc(m.mode)}</span>
        <span class="mstat">命中 ${m.hits.length} 条 · 去重 ${unique} 条 · ${fmtNum(m.latency_ms, 1)} ms</span>
        ${degraded}
        <span class="mspill">top_k</span>
      </div>
      <div class="mode-body">
        ${
          m.hits.length
            ? m.hits
                .map(
                  (h, i) => `<div class="hit">
                    <div class="h-meta">
                      <span class="mono">#${i + 1}</span>
                      <span class="mono">${esc(h.doc_id)}</span>
                      <span class="mono">${esc(h.chunk_uid)}</span>
                      <span class="h-score">${fmtNum(h.score, 4)}</span>
                      <span>${esc(h.source)}</span>
                    </div>
                    <div class="h-text">${esc(h.text || "（无文本）")}</div>
                  </div>`
                )
                .join("")
            : '<div class="empty" style="padding:14px">该模式无命中</div>'
        }
      </div>`;

    // 长文本可展开
    card.querySelectorAll(".h-text").forEach((t) => {
      if (t.scrollHeight > 100) {
        t.style.cursor = "pointer";
        t.title = "点击展开 / 收起";
        t.addEventListener("click", () => t.classList.toggle("open"));
      }
    });

    return card;
  }

  /* ============================ 多跳路径 ============================ */

  async function findPath() {
    const src = $("#path-src").value.trim();
    const dst = $("#path-dst").value.trim();
    if (!src || !dst) {
      toast("起点与终点都要填", true);
      return;
    }
    try {
      const res = await apiPost("/v1/graph/path", {
        src,
        dst,
        max_hops: parseInt($("#path-hops").value, 10) || 3,
      });
      renderPath(res);
    } catch (e) {
      toast("路径查询失败：" + e.message, true);
    }
  }

  function renderPath(res) {
    const box = $("#mode-results");
    const card = document.createElement("div");
    card.className = "mode-card";

    if (!res.found) {
      card.innerHTML = `
        <div class="mode-head">
          <span class="mname">路径</span>
          <span class="mstat">未找到</span>
        </div>
        <div class="mode-body">
          <div class="notice warn" style="margin:12px">
            ${esc(res.note || "未找到关联路径 —— 关联链过长或置信不足（G-RAG-3）。")}
          </div>
        </div>`;
      box.insertBefore(card, box.firstChild);
      return;
    }

    // 节点序列 + 边类型
    const parts = [];
    res.nodes.forEach((nid, i) => {
      parts.push(`<div class="path-node">${esc(nid)}</div>`);
      const e = (res.edges || [])[i];
      if (e) {
        parts.push(
          `<div class="path-edge">
             <span class="badge ${esc(e.edge_type)}">${esc(e.edge_type)}</span>
             <span class="rel">${esc(e.relation)}</span>
           </div>`
        );
      }
    });

    card.innerHTML = `
      <div class="mode-head">
        <span class="mname">路径</span>
        <span class="mstat">${res.hops} 跳 · 置信 ${fmtNum(res.final_confidence, 3)} · 类型 ${esc(res.path_type)}</span>
        ${res.truncated ? '<span class="badge warn">已截断</span>' : ""}
      </div>
      <div class="mode-body">
        <div class="path-chain">${parts.join("")}</div>
        ${
          res.note
            ? `<div class="notice warn" style="margin:12px">${esc(res.note)}</div>`
            : ""
        }
      </div>`;
    box.insertBefore(card, box.firstChild);
  }

  /* ============================ 评测 ============================ */

  async function runEval() {
    const btn = $("#eval-run");
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner"></span> 评测中…';
    $("#eval-state").textContent = "运行中";
    try {
      const res = await apiPost("/v1/eval/run", {
        suite: $("#eval-suite").value,
        limit: parseInt($("#eval-limit").value, 10) || 50,
        wait: true,
      });
      renderReport(res.report || null);
      toast(res.report && res.report.ok ? "评测全部达标" : "评测存在未达标项",
        !(res.report && res.report.ok));
    } catch (e) {
      toast("评测失败：" + e.message, true);
      $("#eval-state").textContent = "失败";
    } finally {
      btn.disabled = false;
      btn.textContent = "运行评测";
    }
  }

  async function loadReport() {
    try {
      const report = await apiGet("/v1/eval/report");
      renderReport(report);
    } catch (e) {
      $("#eval-report").innerHTML =
        `<p class="placeholder">尚无评测报告（${esc(e.message)}）。</p>`;
      $("#eval-state").textContent = "无报告";
    }
  }

  function renderReport(report) {
    const box = $("#eval-report");
    if (!report) {
      box.innerHTML = '<p class="placeholder">尚无评测报告。</p>';
      return;
    }
    const suites = report.suites || [];
    const ok = suites.filter((s) => s.ok).length;
    $("#eval-state").textContent = `${ok}/${suites.length} 达标`;
    $("#eval-state").className = "badge " + (report.ok ? "ok" : "danger");

    box.innerHTML = `
      <div class="stat-row">
        <div class="stat-tile ${report.ok ? "ok" : "danger"}">
          <div class="v">${report.passed}/${report.total}</div><div class="l">用例通过</div>
        </div>
        <div class="stat-tile"><div class="v">${suites.length}</div><div class="l">评测集</div></div>
      </div>
      <div class="card" style="padding:6px 0">
        ${suites
          .map(
            (s) => `<div class="suite-row ${s.ok ? "pass" : "fail"}">
              <span class="sname">${esc(s.suite)}</span>
              <span class="srate">${s.passed}/${s.total}</span>
              <span class="badge ${s.ok ? "ok" : "danger"}">${s.ok ? "达标" : "未达标"}</span>
            </div>`
          )
          .join("")}
      </div>
      ${
        suites.some((s) => (s.violations || []).length)
          ? `<div class="block">
              <h3>未达标明细</h3>
              ${suites
                .filter((s) => (s.violations || []).length)
                .map(
                  (s) => `<div class="violation">
                    <strong>${esc(s.suite)}</strong> — ${esc(
                      s.violations.join("; ")
                    )}
                  </div>`
                )
                .join("")}
            </div>`
          : ""
      }
      <details style="margin-top:10px">
        <summary style="cursor:pointer;color:var(--fg-muted)">完整报告 JSON</summary>
        <pre class="code" style="margin-top:8px;max-height:320px;overflow:auto">${esc(
          JSON.stringify(report, null, 2)
        )}</pre>
      </details>`;
  }

  /* ============================ 召回金标 ============================ */

  async function loadGolden() {
    const box = $("#golden-list");
    if (!box) return;
    try {
      const data = await apiGet("/v1/recall/golden");
      const cases = data.cases || [];
      box.innerHTML = cases.length
        ? cases
            .map(
              (c) =>
                `<div style="margin:6px 0;padding-bottom:6px;border-bottom:1px solid var(--border, #ddd)">
                  <strong>${esc(c.case_id)}</strong> · ${esc(c.query)}
                  <div class="hint-text">期望 ${(c.expected_chunk_uids || []).map(esc).join(", ") || "—"}</div>
                </div>`
            )
            .join("")
        : '<p class="placeholder">暂无金标</p>';
    } catch (e) {
      box.innerHTML = `<p class="placeholder">${esc(e.message)}</p>`;
    }
  }

  async function addGolden() {
    const query = ($("#g-query").value || "").trim() || ($("#query").value || "").trim();
    const uids = ($("#g-uids").value || "")
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    if (!query) {
      toast("请填写金标查询", true);
      return;
    }
    try {
      await apiPost("/v1/recall/golden", {
        query,
        expected_chunk_uids: uids,
        tags: ["lab"],
      });
      toast("金标已保存");
      loadGolden();
    } catch (e) {
      toast("保存失败：" + e.message, true);
    }
  }

  async function runGolden() {
    const out = $("#golden-run-result");
    out.innerHTML = '<span class="spinner"></span> 跑批中…';
    try {
      const data = await apiPost("/v1/recall/golden/run", {});
      const rows = (data.results || [])
        .map((r) => {
          const scores = Object.entries(r.recall_at_k || {})
            .map(([m, v]) => `${m}:${fmtNum(v * 100, 0)}%`)
            .join(" · ");
          return `<div><strong>${esc(r.case_id)}</strong> ${esc(scores)}</div>`;
        })
        .join("");
      out.innerHTML = rows || '<p class="placeholder">无结果</p>';
      toast(`金标跑批完成 · ${data.count || 0} 条`);
    } catch (e) {
      out.innerHTML = `<div class="notice-inline danger">${esc(e.message)}</div>`;
    }
  }

  /* ============================ 绑定 ============================ */

  function bind() {
    VNOKH.bindActor("actor-input", () => location.reload());

    $("#run-btn").addEventListener("click", runCompare);
    $("#path-btn").addEventListener("click", findPath);
    $("#eval-run").addEventListener("click", runEval);
    $("#eval-refresh").addEventListener("click", loadReport);
    if ($("#g-add")) $("#g-add").addEventListener("click", addGolden);
    if ($("#g-run")) $("#g-run").addEventListener("click", runGolden);
    if ($("#g-refresh")) $("#g-refresh").addEventListener("click", loadGolden);

    $("#query").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) runCompare();
    });

    $("#preset-btn").addEventListener("click", () => {
      $("#query").value = "前制动盘扭矩是多少";
      $("#seeds").value = "";
      runCompare();
    });

    loadReport();
    loadGolden();
  }

  bind();
})();
