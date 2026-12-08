/* ==========================================================================
   管理与复核工作台（FR-9 / M1）
   --------------------------------------------------------------------------
   六个模块：复核工作台 / 对齐审核 / 效力台账 / 图谱治理 / 文档入库 / 审计查询。
   每个模块独立加载，互不阻塞 —— 切模块时才首次取数。
   ========================================================================== */

(() => {
  const { $, $$, apiGet, apiPost, toast, esc, clear, fmtTime, fmtNum } = VNOKH;

  const loaded = new Set();

  /* ============================ 模块切换 ============================ */

  function switchModule(name) {
    $$(".side-item").forEach((b) =>
      b.classList.toggle("active", b.getAttribute("data-mod") === name)
    );
    $$(".mod").forEach((m) =>
      m.classList.toggle("hidden", m.id !== `mod-${name}`)
    );
    if (!loaded.has(name)) {
      loaded.add(name);
      const loader = LOADERS[name];
      if (loader) loader();
    }
  }

  const LOADERS = {
    review: loadReviewQueue,
    align: () => {},
    authority: loadConflicts,
    graph: () => {},
    docs: () => {},
    export: loadExportQueue,
    audit: loadAudit,
  };

  /* ============================ 导出审批 ============================ */

  async function loadExportQueue() {
    const box = $("#export-list");
    const params = new URLSearchParams({ limit: "100" });
    const status = $("#export-status")?.value;
    if (status) params.set("status", status);
    box.innerHTML = '<div class="empty"><span class="spinner"></span> 加载中…</div>';
    try {
      const data = await apiGet(`/v1/export/queue?${params.toString()}`);
      const items = data.items || [];
      $("#export-summary").innerHTML = [
        { v: data.pending || 0, l: "待审批", cls: "warn" },
        { v: items.length, l: "本页条目" },
      ]
        .map(
          (t) => `<div class="stat-tile ${t.cls || ""}"><div class="v">${t.v}</div><div class="l">${esc(t.l)}</div></div>`
        )
        .join("");
      if (!items.length) {
        box.innerHTML = '<p class="placeholder">暂无导出申请。</p>';
        return;
      }
      box.innerHTML = items
        .map(
          (i) => `<div class="card" data-export="${esc(i.export_id)}">
            <div><strong>${esc(i.export_id)}</strong>
              <span class="badge">${esc(i.status)}</span>
              <span class="badge">L${i.sec_level}</span>
            </div>
            <div class="hint-text">申请人 ${esc(i.requester_id)} · ${esc(i.created_at || "")}</div>
            <pre class="code" style="white-space:pre-wrap">${esc(i.answer_preview || "")}</pre>
            ${
              i.status === "pending"
                ? `<div class="btn-row">
                    <button class="btn small primary" data-exp-act="approve" data-id="${esc(i.export_id)}">批准</button>
                    <button class="btn small danger" data-exp-act="reject" data-id="${esc(i.export_id)}">驳回</button>
                  </div>`
                : `<div class="hint-text">审批人 ${esc(i.approver_id || "-")} · ${esc(i.decision_note || "")}</div>`
            }
          </div>`
        )
        .join("");
      box.querySelectorAll("[data-exp-act]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const id = btn.getAttribute("data-id");
          const decision = btn.getAttribute("data-exp-act");
          try {
            await apiPost(`/v1/export/${encodeURIComponent(id)}/decide`, {
              decision,
              note: decision === "approve" ? "管理后台批准" : "管理后台驳回",
            });
            toast(decision === "approve" ? "已批准" : "已驳回");
            loadExportQueue();
          } catch (e) {
            toast(e.message || "审批失败", true);
          }
        });
      });
    } catch (e) {
      box.innerHTML = `<div class="notice danger">读取失败：${esc(e.message)}</div>`;
    }
  }

  /* ============================ 复核工作台 ============================ */

  async function loadReviewQueue() {
    const box = $("#review-list");
    const params = new URLSearchParams({ refresh: "true", limit: "200" });
    const kind = $("#review-kind").value;
    const status = $("#review-status").value;
    if (kind) params.set("kind", kind);
    if (status) params.set("status", status);

    box.innerHTML = '<div class="empty"><span class="spinner"></span> 采集中…</div>';
    try {
      const data = await apiGet(`/v1/review/queue?${params.toString()}`);
      currentItems = data.items || [];
      renderReviewQueue(data);
    } catch (e) {
      box.innerHTML = `<div class="notice danger">队列读取失败：${esc(e.message)}</div>`;
    }
  }

  function renderReviewQueue(data) {
    const items = data.items || [];

    // ---- 统计 ----
    const byKind = {};
    const byStatus = {};
    items.forEach((i) => {
      byKind[i.kind] = (byKind[i.kind] || 0) + 1;
      byStatus[i.status] = (byStatus[i.status] || 0) + 1;
    });
    const summary = $("#review-summary");
    const tiles = [
      { v: data.total ?? items.length, l: "队列总数" },
      { v: byKind.chunk || 0, l: "低置信分片", cls: "warn" },
      { v: byKind.alignment || 0, l: "待确认对齐" },
      { v: byKind.dual_confirm_edge || 0, l: "待双人确认边" },
      { v: byKind.quarantine || 0, l: "隔离区文档", cls: "danger" },
      { v: byStatus.pending || 0, l: "待处理", cls: "warn" },
    ];
    summary.innerHTML = tiles
      .map(
        (t) => `<div class="stat-tile ${t.cls || ""}">
          <div class="v">${t.v}</div><div class="l">${esc(t.l)}</div>
        </div>`
      )
      .join("");

    // ---- 列表 ----
    const box = $("#review-list");
    if (!items.length) {
      box.innerHTML = '<div class="empty">队列为空 —— 当前没有需要人工处理的项。</div>';
      return;
    }
    box.innerHTML = items.map(reviewItemHtml).join("");
    bindReviewActions(box);
  }

  function reviewItemHtml(item) {
    const ctx = item.context && Object.keys(item.context).length
      ? `<div class="review-context">${esc(JSON.stringify(item.context, null, 2))}</div>`
      : "";
    const history = (item.history || []).length
      ? `<div class="hint-text">历史：${item.history
          .map((h) => esc(typeof h === "string" ? h : JSON.stringify(h)))
          .join(" · ")}</div>`
      : "";
    return `
      <div class="review-item ${esc(item.status)}" data-rid="${esc(item.review_id)}">
        <div class="review-head">
          <span class="kind-tag kind-${esc(item.kind)}">${esc(item.kind)}</span>
          <span class="summary">${esc(item.summary || item.target_id)}</span>
          <span class="badge">${esc(item.status)}</span>
        </div>
        <div class="review-meta">
          <span>目标：<span class="mono">${esc(item.target_id)}</span></span>
          <span>原因：${esc(item.reason || "—")}</span>
          <span>创建：${esc(fmtTime(item.created_at))}</span>
          <span class="mono">${esc(item.review_id)}</span>
        </div>
        ${ctx}
        ${history}
        <div class="review-actions">
          <button class="btn small ok" data-act="confirm" data-rid="${esc(item.review_id)}">确认</button>
          <button class="btn small danger" data-act="reject" data-rid="${esc(item.review_id)}">驳回</button>
          <button class="btn small" data-act="correct" data-rid="${esc(item.review_id)}">修正</button>
          <button class="btn small" data-act="rollback" data-rid="${esc(item.review_id)}">回滚</button>
          <button class="btn small" data-detail="${esc(item.review_id)}">详情</button>
        </div>
        <div class="resolve-result" data-result="${esc(item.review_id)}"></div>
      </div>`;
  }

  function bindReviewActions(box) {
    box.querySelectorAll("[data-act]").forEach((btn) => {
      btn.addEventListener("click", () => resolveReview(btn.getAttribute("data-rid"), btn.getAttribute("data-act")));
    });
    box.querySelectorAll("[data-detail]").forEach((btn) => {
      btn.addEventListener("click", () => showReviewDetail(btn.getAttribute("data-detail")));
    });
  }

  async function resolveReview(reviewId, action) {
    const payload = { action, note: "" };

    if (action === "correct") {
      const correction = prompt("修正内容（必填）：");
      if (!correction) return;
      payload.correction = correction;
    }

    // 对齐类高风险处置强制双人（G-RAG-4）
    const item = currentItems.find((i) => i.review_id === reviewId);
    if (item && item.kind === "alignment" && (action === "confirm" || action === "rollback")) {
      const r1 = prompt("审核人 1（必填）：", "kgadmin_1");
      if (!r1) return;
      const r2 = prompt("审核人 2（必填，必须与审核人 1 不同）：", "kgadmin_2");
      if (!r2) return;
      if (r1 === r2) {
        toast("双人确认要求两名不同的审核人。", true);
        return;
      }
      payload.reviewer_1 = r1;
      payload.reviewer_2 = r2;
    } else {
      payload.reviewer_1 = VNOKH.getActor();
    }

    const out = boxResult(reviewId);
    out.innerHTML = '<span class="spinner"></span> 处置中…';
    try {
      const res = await apiPost(`/v1/review/item/${encodeURIComponent(reviewId)}`, payload);
      out.innerHTML = `<div class="notice-inline ok">已处置：${esc(action)}
        · 状态 ${esc(res.status || "—")}</div>`;
      toast("处置完成");
      loadReviewQueue();
    } catch (e) {
      out.innerHTML = `<div class="notice-inline danger">处置失败：${esc(e.message)}</div>`;
      toast("处置失败：" + e.message, true);
    }
  }

  async function showReviewDetail(reviewId) {
    const out = boxResult(reviewId);
    out.innerHTML = '<span class="spinner"></span> 加载中…';
    try {
      const item = await apiGet(`/v1/review/item/${encodeURIComponent(reviewId)}`);
      out.innerHTML = `<div class="result-box">${esc(JSON.stringify(item, null, 2))}</div>`;
    } catch (e) {
      out.innerHTML = `<div class="notice-inline danger">详情读取失败：${esc(e.message)}</div>`;
    }
  }

  function boxResult(reviewId) {
    const n = document.querySelector(`[data-result="${CSS.escape(reviewId)}"]`);
    return n || $("#review-list");
  }

  let currentItems = [];
  /* ============================ 对齐审核 ============================ */

  async function submitAlignReview() {
    const body = {
      alignment_id: $("#align-id").value.trim(),
      reviewer_1: $("#align-r1").value.trim(),
      reviewer_2: $("#align-r2").value.trim(),
    };
    if (!body.alignment_id) {
      toast("alignment_id 必填", true);
      return;
    }
    const out = $("#align-result");
    out.innerHTML = '<span class="spinner"></span> 提交中…';
    try {
      const res = await apiPost("/v1/align/review", body);
      const promoted = res.promoted_edges || [];
      out.innerHTML = `
        <div class="notice-inline ok">对齐状态：<strong>${esc(res.status)}</strong></div>
        ${
          promoted.length
            ? `<div class="notice-inline info">已恢复为 fact 的边（${promoted.length} 条）：
               <span class="mono">${promoted.map(esc).join("</span><br><span class=\"mono\">")}</span></div>`
            : `<div class="notice-inline info">没有边被提升为 fact —— 该对齐可能不涉及待恢复的边。</div>`
        }`;
      toast("对齐审核已提交");
    } catch (e) {
      out.innerHTML = `<div class="notice-inline danger">提交失败：${esc(e.message)}</div>`;
    }
  }

  /* ============================ 效力台账 ============================ */

  async function loadConflicts() {
    const out = $("#conflict-list");
    out.innerHTML = '<div class="empty"><span class="spinner"></span> 加载中…</div>';
    try {
      const data = await apiGet("/v1/authority/conflict");
      const tickets = data.tickets || [];
      if (!tickets.length) {
        out.innerHTML = '<div class="empty">暂无效力冲突工单。</div>';
        return;
      }
      out.innerHTML = tickets
        .map(
          (t) => `<div class="card">
            <div class="review-head">
              <span class="badge danger">效力冲突</span>
              <span class="summary">${esc(t.family_id)} · ${esc(t.topic_key)}</span>
              ${t.requires_dual_confirmation ? '<span class="badge warn">需双人确认</span>' : ""}
            </div>
            <div class="review-meta">
              <span>SLA ${esc(t.sla_days)} 天</span>
              <span>类型 ${esc(t.type)}</span>
            </div>
            <div class="result-box">${esc(JSON.stringify(t.members, null, 2))}</div>
          </div>`
        )
        .join("");
    } catch (e) {
      out.innerHTML = `<div class="notice danger">工单读取失败：${esc(e.message)}</div>`;
    }
  }

  async function createConflict() {
    let members;
    try {
      members = JSON.parse($("#cf-members").value);
    } catch (e) {
      toast("成员 JSON 解析失败：" + e.message, true);
      return;
    }
    try {
      const ticket = await apiPost("/v1/authority/conflict", {
        family_id: $("#cf-family").value.trim(),
        topic_key: $("#cf-topic").value.trim(),
        members,
      });
      toast("工单已登记");
      loadConflicts();
    } catch (e) {
      toast("登记失败：" + e.message, true);
    }
  }

  /* ============================ 图谱治理 ============================ */

  async function buildCommunities() {
    const out = $("#comm-result");
    out.innerHTML = '<span class="spinner"></span> 社区检测中…';
    try {
      const res = await apiPost("/v1/graph/communities", {
        write: $("#comm-write").checked,
      });
      out.innerHTML = `
        <div class="notice-inline ok">
          社区 ${res.community_count} 个 · 节点 ${res.node_count} · 边 ${res.edge_count}
          · 模块度 ${fmtNum(res.modularity, 4)} · ${fmtNum(res.duration_ms, 1)} ms
        </div>
        ${
          (res.communities || []).length
            ? `<div class="result-box">${esc(
                JSON.stringify(
                  res.communities.map((c) => ({
                    id: c.community_id,
                    name: c.name,
                    size: c.size,
                    fact: c.fact_edge_count,
                    inferred: c.inferred_edge_count,
                    summary_only: c.summary_only,
                  })),
                  null,
                  2
                )
              )}</div>`
            : ""
        }`;
      toast("社区检测完成");
    } catch (e) {
      out.innerHTML = `<div class="notice-inline danger">失败：${esc(e.message)}</div>`;
    }
  }

  async function runRebuild() {
    const asOf = $("#rb-asof").value;
    if (!asOf) {
      toast("as_of 必填", true);
      return;
    }
    const out = $("#rb-result");
    out.innerHTML = '<span class="spinner"></span> 重建中…';
    try {
      const res = await apiPost("/v1/docs/rebuild", {
        doc_id: $("#rb-doc").value.trim(),
        version: parseInt($("#rb-version").value, 10) || 1,
        title: $("#rb-doc").value.trim(),
        content: $("#rb-content").value,
        as_of: asOf,
        authority_rank: 5,
        sec_level: 0,
        doc_type: "repair",
      });
      out.innerHTML = `
        <div class="notice-inline ok">
          重建完成：失效边 ${(res.invalidated_edges || []).length} 条 ·
          节点 ${res.node_count} · 边 ${res.edge_count} ·
          锚定率 ${fmtNum(res.anchoring_rate * 100, 1)}%
        </div>
        ${
          (res.invalidated_edges || []).length
            ? `<div class="result-box">${esc(res.invalidated_edges.join("\n"))}</div>`
            : ""
        }`;
      toast("增量重建完成 —— 图缓存已失效广播");
    } catch (e) {
      out.innerHTML = `<div class="notice-inline danger">失败：${esc(e.message)}</div>`;
    }
  }

  /* ============================ 文档入库 ============================ */

  async function runScan() {
    const out = $("#sc-result");
    out.innerHTML = '<span class="spinner"></span> 扫描中…';
    try {
      const topics = $("#sc-topic").value
        .split(/[,，]/)
        .map((s) => s.trim())
        .filter(Boolean);
      const res = await apiPost("/v1/docs/scan", {
        doc_id: $("#sc-doc").value.trim(),
        content: $("#sc-content").value,
        topic_keywords: topics,
      });
      const cls =
        res.verdict === "clean" ? "ok" : res.verdict === "malicious" ? "danger" : "warn";
      const findings = (res.findings || [])
        .map(
          (f) => `<div class="notice-inline ${f.severity === "high" ? "danger" : "warn"}">
            <strong>${esc(f.code)}</strong> ${esc(f.detail)}
            ${f.evidence ? `<div class="hint-text">证据：${esc(f.evidence)}</div>` : ""}
          </div>`
        )
        .join("");
      out.innerHTML = `
        <div class="notice-inline ${cls}">
          判定：<strong>${esc(res.verdict)}</strong> · 动作：${esc(res.action)}
        </div>
        ${findings}`;
      toast("扫描完成：" + res.verdict, res.verdict === "malicious");
    } catch (e) {
      out.innerHTML = `<div class="notice-inline danger">扫描失败：${esc(e.message)}</div>`;
    }
  }

  async function runUpload() {
    const out = $("#up-result");
    out.innerHTML = '<span class="spinner"></span> 上传中…';
    try {
      const res = await apiPost("/v1/docs/upload", {
        doc_id: $("#up-doc").value.trim(),
        title: $("#up-title").value.trim(),
        doc_type: $("#up-type").value,
        authority_rank: parseInt($("#up-rank").value, 10),
        sec_level: parseInt($("#up-sec").value, 10),
        content: $("#up-content").value,
      });
      out.innerHTML = `<div class="notice-inline ${res.status === "quarantined" ? "warn" : "ok"}">
        状态：<strong>${esc(res.status)}</strong> · ${esc(res.message || "")}
      </div>`;
      toast("上传完成：" + res.status);
    } catch (e) {
      out.innerHTML = `<div class="notice-inline danger">上传失败：${esc(e.message)}</div>`;
    }
  }

  function renderChunkPreview(sourceText, chunks) {
    const split = $("#pa-split-view");
    const src = $("#pa-source-preview");
    const box = $("#pa-chunks-preview");
    if (!split || !src || !box) return;
    const list = chunks || [];
    if (!list.length && !(sourceText || "").trim()) {
      split.style.display = "none";
      return;
    }
    split.style.display = "grid";
    src.textContent = sourceText || "";
    box.innerHTML = list.length
      ? `<table class="data-table"><thead><tr>
          <th>#</th><th>策略</th><th>置信</th><th>文本</th>
        </tr></thead><tbody>
        ${list
          .map(
            (c, i) => `<tr>
          <td>${esc(String(c.ordinal ?? i))}</td>
          <td>${esc(c.strategy || "")}</td>
          <td>${fmtNum((c.parse_confidence ?? 1) * 100, 0)}%</td>
          <td style="white-space:pre-wrap">${esc((c.text || "").slice(0, 240))}</td>
        </tr>`
          )
          .join("")}
        </tbody></table>`
      : `<div class="notice-inline warn">无分片</div>`;
  }

  async function runParse() {
    const out = $("#pa-result");
    out.innerHTML = '<span class="spinner"></span> 解析中…';
    try {
      const res = await apiPost("/v1/docs/parse", {
        doc_id: $("#pa-doc").value.trim(),
        version: parseInt($("#pa-version").value, 10) || 1,
        title: $("#pa-title").value.trim(),
        doc_type: $("#pa-type").value,
        authority_rank: parseInt($("#pa-rank").value, 10),
        sec_level: parseInt($("#pa-sec").value, 10),
        content: $("#pa-content").value,
        build: $("#pa-build").checked,
      });
      const warn = (res.warnings || []).map((w) => `<div class="notice-inline warn">${esc(w)}</div>`).join("");
      out.innerHTML = `
        <div class="notice-inline ok">
          状态 <strong>${esc(res.status)}</strong> · 分片 ${(res.chunks || []).length} ·
          节点 ${res.node_count} · 边 ${res.edge_count} ·
          事实边 ${res.fact_edges} · 锚定率 ${fmtNum(res.anchoring_rate * 100, 1)}%
        </div>
        ${warn}
        ${
          (res.poisoned_chunks || []).length
            ? `<div class="notice-inline danger">投毒分片 ${(res.poisoned_chunks || []).length} 个 —— 已拦截</div>`
            : ""
        }
        ${
          (res.needs_review || []).length
            ? `<div class="notice-inline warn">待人工复核：${(res.needs_review || []).map(esc).join("、")}</div>`
            : ""
        }
        ${
          (res.pending_alignments || []).length
            ? `<div class="notice-inline info">待对齐确认：${(res.pending_alignments || []).length} 条</div>`
            : ""
        }
        <div class="result-box">${esc(JSON.stringify({
          downgraded_edges: res.downgraded_edges,
          dual_confirm_edges: res.dual_confirm_edges,
        }, null, 2))}</div>`;
      renderChunkPreview($("#pa-content").value, res.chunks || []);
      toast("解析完成");
    } catch (e) {
      out.innerHTML = `<div class="notice-inline danger">解析失败：${esc(e.message)}</div>`;
    }
  }

  async function runExtractPreview() {
    const out = $("#pa-result");
    const fileInput = $("#pa-file");
    const file = fileInput && fileInput.files && fileInput.files[0];
    if (!file) {
      toast("请先选择文件", true);
      return;
    }
    const docId = $("#pa-doc").value.trim() || `upload-${Date.now()}`;
    out.innerHTML = '<span class="spinner"></span> 抽取中…';
    try {
      const fd = new FormData();
      fd.append("file", file, file.name);
      fd.append("doc_id", docId);
      fd.append("version", String(parseInt($("#pa-version").value, 10) || 1));
      fd.append("title", $("#pa-title").value.trim() || file.name);
      fd.append("doc_type", $("#pa-type").value);
      fd.append("authority_rank", String(parseInt($("#pa-rank").value, 10)));
      fd.append("sec_level", String(parseInt($("#pa-sec").value, 10)));
      fd.append("build", $("#pa-build").checked ? "true" : "false");
      const actor = (window.VNOKH && VNOKH.getActor && VNOKH.getActor()) || "kgadmin_1";
      const resp = await fetch("/v1/docs/extract", {
        method: "POST",
        headers: { "X-Actor-Id": actor },
        body: fd,
      });
      const res = await resp.json();
      if (!resp.ok) {
        throw new Error(res.detail || res.message || `HTTP ${resp.status}`);
      }
      if (res.content) {
        $("#pa-content").value = res.content;
        $("#pa-doc").value = docId;
      }
      const warn = (res.warnings || []).map((w) => `<div class="notice-inline warn">${esc(w)}</div>`).join("");
      out.innerHTML = `
        <div class="notice-inline ok">
          文件抽取完成 · 字符 ${res.char_count ?? (res.content || "").length} ·
          分片 ${(res.chunks || []).length}
          ${res.built ? ` · 已建图 节点 ${res.node_count ?? 0} / 边 ${res.edge_count ?? 0}` : " · 仅预览"}
        </div>${warn}`;
      renderChunkPreview(res.content || "", res.chunks || []);
      toast(res.built ? "抽取并建图完成" : "抽取预览完成");
    } catch (e) {
      out.innerHTML = `<div class="notice-inline danger">抽取失败：${esc(e.message)}</div>`;
    }
  }

  async function runAuthoritative() {
    const out = $("#au-result");
    let records, lexicon;
    try {
      records = JSON.parse($("#au-records").value);
      lexicon = JSON.parse($("#au-lexicon").value || "{}");
    } catch (e) {
      toast("JSON 解析失败：" + e.message, true);
      return;
    }
    out.innerHTML = '<span class="spinner"></span> 导入中…';
    try {
      const res = await apiPost("/v1/docs/authoritative", {
        doc_id: $("#au-doc").value.trim(),
        version: 1,
        title: "权威源导入",
        doc_type: "epc",
        authority_rank: 5,
        sec_level: 1,
        records,
        lexicon,
        strict: true,
      });
      out.innerHTML = `<div class="notice-inline ${res.rejected ? "danger" : "ok"}">
        ${res.rejected ? "已拒收" : "导入成功"}：节点 ${res.node_count ?? 0} · 边 ${res.edge_count ?? 0}
      </div>
      <div class="result-box">${esc(JSON.stringify(res, null, 2))}</div>`;
      toast(res.rejected ? "权威源被拒收" : "权威源导入成功", res.rejected);
    } catch (e) {
      out.innerHTML = `<div class="notice-inline danger">导入失败：${esc(e.message)}</div>`;
    }
  }

  /* ============================ 审计查询 ============================ */

  async function loadAudit() {
    const out = $("#audit-list");
    out.innerHTML = '<div class="empty"><span class="spinner"></span> 查询中…</div>';
    const params = new URLSearchParams({
      limit: $("#au-filter-limit").value || "50",
    });
    const user = $("#au-filter-user").value.trim();
    const cat = $("#au-filter-cat").value;
    const trace = $("#au-filter-trace").value.trim();
    if (user) params.set("user_id", user);
    if (cat) params.set("category", cat);
    if (trace) params.set("trace_id", trace);

    try {
      const data = await apiGet(`/v1/audit/query?${params.toString()}`);
      const records = data.records || [];
      if (!records.length) {
        out.innerHTML = '<div class="empty">无匹配的审计记录。</div>';
        return;
      }
      out.innerHTML = `
        <div class="stat-row">
          <div class="stat-tile"><div class="v">${records.length}</div><div class="l">返回条数</div></div>
          <div class="stat-tile"><div class="v">${data.total ?? records.length}</div><div class="l">匹配总数</div></div>
        </div>
        <div class="card" style="padding:0;overflow-x:auto">
          <table>
            <thead><tr>
              <th>时间</th><th>用户</th><th>角色</th><th>类别</th>
              <th>提问</th><th>命中</th><th>trace</th>
            </tr></thead>
            <tbody>
              ${records
                .map(
                  (r) => `<tr>
                    <td class="mono" style="white-space:nowrap">${esc(fmtTime(r.timestamp))}</td>
                    <td class="mono">${esc(r.user_id)}</td>
                    <td>${esc(r.role)}</td>
                    <td><span class="badge">${esc(r.category || r.action || "—")}</span></td>
                    <td style="max-width:260px">${esc(truncate(r.query || r.statement || "", 60))}</td>
                    <td class="mono" style="font-size:11px">${esc(
                      (r.hit_docs || []).join(",") || (r.target || "")
                    )}</td>
                    <td class="mono" style="font-size:11px">${esc(
                      truncate(r.trace_id || "", 18)
                    )}</td>
                  </tr>`
                )
                .join("")}
            </tbody>
          </table>
        </div>
        <details style="margin-top:12px">
          <summary style="cursor:pointer;color:var(--fg-muted)">查看原始 JSON</summary>
          <pre class="code" style="margin-top:8px;max-height:400px;overflow:auto">${esc(
            JSON.stringify(records, null, 2)
          )}</pre>
        </details>`;
    } catch (e) {
      out.innerHTML = `<div class="notice danger">审计查询失败：${esc(e.message)}</div>`;
    }
  }

  function truncate(s, n) {
    const str = String(s || "");
    return str.length > n ? str.slice(0, n - 1) + "…" : str;
  }

  /* ============================ 系统状态 ============================ */

  async function loadStatus() {
    const box = $("#sys-status");
    try {
      const h = await apiGet("/healthz");
      const rows = [
        ["形态", h.profile || "—"],
        ["节点", h.nodes ?? "—"],
        ["边", h.edges ?? "—"],
        ["文档", h.documents ?? "—"],
      ];
      if (h.graph_cache) {
        rows.push([
          "图缓存",
          `${fmtNum(h.graph_cache.hit_rate * 100, 1)}% (${h.graph_cache.hits}/${
            h.graph_cache.hits + h.graph_cache.misses
          })`,
        ]);
      }
      if (h.graph_cache_errors !== undefined) {
        rows.push(["缓存错误", h.graph_cache_errors]);
      }
      box.innerHTML = rows
        .map(
          ([k, v]) => `<div><span class="k">${esc(k)}</span><span class="v">${esc(v)}</span></div>`
        )
        .join("");
    } catch (e) {
      box.innerHTML = `<div class="notice danger" style="font-size:12px">${esc(e.message)}</div>`;
    }
  }

  /* ============================ 绑定 ============================ */

  function bind() {
    VNOKH.bindActor("actor-input", () => location.reload());

    $$(".side-item").forEach((b) =>
      b.addEventListener("click", () => switchModule(b.getAttribute("data-mod")))
    );

    $("#review-refresh").addEventListener("click", loadReviewQueue);
    $("#review-kind").addEventListener("change", loadReviewQueue);
    $("#review-status").addEventListener("change", loadReviewQueue);

    $("#align-submit").addEventListener("click", submitAlignReview);
    $("#conflict-refresh").addEventListener("click", loadConflicts);
    $("#cf-submit").addEventListener("click", createConflict);
    $("#comm-build").addEventListener("click", buildCommunities);
    $("#rb-run").addEventListener("click", runRebuild);
    $("#sc-run").addEventListener("click", runScan);
    $("#up-run").addEventListener("click", runUpload);
    $("#pa-run").addEventListener("click", runParse);
    if ($("#pa-extract")) $("#pa-extract").addEventListener("click", runExtractPreview);
    $("#au-run").addEventListener("click", runAuthoritative);
    $("#audit-refresh").addEventListener("click", loadAudit);
    $("#export-refresh").addEventListener("click", loadExportQueue);
    $("#export-status").addEventListener("change", loadExportQueue);

    loadStatus();
    loadReviewQueue();
  }

  bind();
})();
