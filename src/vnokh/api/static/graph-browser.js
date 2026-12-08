/* ==========================================================================
   图谱浏览器（FR-7.5）
   --------------------------------------------------------------------------
   纯 SVG 力导向布局（弹簧模型），零第三方图库。

   为什么自己写而不是用 d3/cytoscape：
   - 本项目强调零依赖可离线部署（见 README）；
   - 力导向只是"把图摊开"，不需要 d3 的数据绑定体系。

   渲染分三层：
     #layer-edges  —— 边（分型着色 + 箭头 + 类型标签）
     #layer-nodes  —— 节点（类型配色 + 密级描边 + 名称标签）
     #viewport     —— 缩放/平移的变换组
   ========================================================================== */

(() => {
  const { $, $$, apiGet, apiPost, toast, esc, clear, fmtTime, fmtNum } = VNOKH;

  const SVG_NS = "http://www.w3.org/2000/svg";

  /* ============================ 状态 ============================ */

  const state = {
    /** @type {Map<string, {id,type,name,label,sec,x,y,vx,vy,fixed,props,alignment_status}>} */
    nodes: new Map(),
    /** @type {Map<string, object>} */
    edges: new Map(),
    selectedEdge: null,
    selectedNode: null,
    communities: [],
    collapsed: new Set(),
    collapsedMode: false,
    transform: { k: 1, x: 0, y: 0 },
    simulation: null,
    log: [],
  };

  const EDGE_TYPES = ["fact", "inferred", "temporal"];

  /* ============================ DOM ============================ */

  const canvas = $("#canvas");
  const viewport = $("#viewport");
  const layerEdges = $("#layer-edges");
  const layerNodes = $("#layer-nodes");
  const statusEl = $("#status");
  const emptyHint = $("#empty-hint");

  /* ============================ 力导向布局 ============================ */

  /**
   * 弹簧-斥力模型。
   * - 斥力：所有节点对之间 O(n²) 反比排斥；
   * - 弹簧：每条边把两端拉近（事实边弹簧更强 → 事实结构更聚拢）；
   * - 向心力：防止孤立节点飞出画布。
   */
  function simulate(steps = 1) {
    const nodes = Array.from(state.nodes.values());
    const n = nodes.length;
    if (!n) return;

    const edges = Array.from(state.edges.values());
    const W = canvas.clientWidth || 900;
    const H = canvas.clientHeight || 600;

    // 度数 —— 高连通的节点半径更大
    const degree = new Map();
    for (const e of edges) {
      degree.set(e.src_node, (degree.get(e.src_node) || 0) + 1);
      degree.set(e.dst_node, (degree.get(e.dst_node) || 0) + 1);
    }

    const K = Math.sqrt((W * H) / Math.max(n, 1)) * 0.55;

    for (let step = 0; step < steps; step++) {
      // ---- 斥力 ----
      for (let i = 0; i < n; i++) {
        const a = nodes[i];
        a.vx = 0; a.vy = 0;
        for (let j = i + 1; j < n; j++) {
          const b = nodes[j];
          let dx = b.x - a.x;
          let dy = b.y - a.y;
          let d2 = dx * dx + dy * dy;
          if (d2 < 1) { dx = (Math.random() - 0.5) * 2; dy = (Math.random() - 0.5) * 2; d2 = 4; }
          const d = Math.sqrt(d2);
          const rep = (K * K) / d;
          const fx = (dx / d) * rep;
          const fy = (dy / d) * rep;
          a.vx -= fx; a.vy -= fy;
          b.vx += fx; b.vy += fy;
        }
      }

      // ---- 弹簧 ----
      for (const e of edges) {
        const a = state.nodes.get(e.src_node);
        const b = state.nodes.get(e.dst_node);
        if (!a || !b) continue;
        const dx = b.x - a.x;
        const dy = b.y - a.y;
        const d = Math.max(Math.hypot(dx, dy), 0.01);
        // fact 边更强地把结构"收紧"
        const strength = e.edge_type === "fact" ? 0.09 : e.edge_type === "temporal" ? 0.035 : 0.05;
        const f = (d - K) * strength;
        const fx = (dx / d) * f;
        const fy = (dy / d) * f;
        a.vx += fx; a.vy += fy;
        b.vx -= fx; b.vy -= fy;
      }

      // ---- 向心力 + 积分 ----
      const cx = W / 2;
      const cy = H / 2;
      for (const node of nodes) {
        if (node.fixed) { node.vx = 0; node.vy = 0; continue; }
        // 孤立节点更强地拉回中心，避免飞出视野
        const deg = degree.get(node.id) || 0;
        const pull = deg === 0 ? 0.06 : 0.012;
        node.vx += (cx - node.x) * pull;
        node.vy += (cy - node.y) * pull;

        node.vx *= 0.82; // 阻尼
        node.vy *= 0.82;
        node.x += node.vx;
        node.y += node.vy;

        const r = nodeRadius(node, degree);
        node.x = Math.max(r, Math.min(W - r, node.x));
        node.y = Math.max(r, Math.min(H - r, node.y));
      }
    }
  }

  function nodeRadius(node, degree) {
    const deg = degree ? degree.get(node.id) || 0 : 0;
    return 8 + Math.min(deg, 8) * 1.6;
  }

  function runSimulation() {
    if (state.simulation) cancelAnimationFrame(state.simulation);
    let ticks = 0;
    const maxTicks = 260;
    const step = () => {
      const alpha = 1 - ticks / maxTicks;
      simulate(1 + Math.floor(alpha * 3));
      render();
      ticks++;
      if (ticks < maxTicks && alpha > 0.02) {
        state.simulation = requestAnimationFrame(step);
      } else {
        state.simulation = null;
      }
    };
    state.simulation = requestAnimationFrame(step);
  }

  /* ============================ 渲染 ============================ */

  function activeEdgeTypes() {
    return $$(".edge-type").filter((c) => c.checked).map((c) => c.value);
  }

  function render() {
    const showLabels = $("#show-labels").checked;
    const types = activeEdgeTypes();

    // ---- 节点半径需要先算度数 ----
    const degree = new Map();
    for (const e of state.edges.values()) {
      degree.set(e.src_node, (degree.get(e.src_node) || 0) + 1);
      degree.set(e.dst_node, (degree.get(e.dst_node) || 0) + 1);
    }

    clear(layerEdges);
    clear(layerNodes);

    // ---- 边 ----
    for (const e of state.edges.values()) {
      if (!types.includes(e.edge_type)) continue;
      const a = state.nodes.get(e.src_node);
      const b = state.nodes.get(e.dst_node);
      if (!a || !b) continue;
      if (state.collapsedMode && isCollapsed(e)) continue;

      const g = document.createElementNS(SVG_NS, "g");
      g.setAttribute("class", `edge ${e.edge_type}`);
      if (state.selectedEdge && state.selectedEdge.edge_id === e.edge_id) {
        g.classList.add("selected");
      }

      const path = document.createElementNS(SVG_NS, "path");
      path.setAttribute(
        "d",
        `M ${a.x} ${a.y} Q ${(a.x + b.x) / 2 + 14} ${(a.y + b.y) / 2 - 14} ${b.x} ${b.y}`
      );
      path.setAttribute("marker-end", `url(#arrow-${e.edge_type})`);
      g.appendChild(path);

      if (showLabels) {
        const t = document.createElementNS(SVG_NS, "text");
        t.textContent = e.relation;
        t.setAttribute("x", (a.x + b.x) / 2 + 7);
        t.setAttribute("y", (a.y + b.y) / 2 - 7);
        g.appendChild(t);
      }

      g.addEventListener("click", (ev) => {
        ev.stopPropagation();
        selectEdge(e);
      });
      layerEdges.appendChild(g);
    }

    // ---- 节点 ----
    for (const node of state.nodes.values()) {
      const g = document.createElementNS(SVG_NS, "g");
      g.setAttribute("class", "node");
      g.setAttribute("data-type", node.type);
      g.setAttribute("transform", `translate(${node.x}, ${node.y})`);
      if (state.selectedNode && state.selectedNode === node.id) {
        g.classList.add("selected");
      }
      if (state.collapsedMode && isCollapsedMember(node.id)) {
        g.classList.add("dim");
      }

      const c = document.createElementNS(SVG_NS, "circle");
      c.setAttribute("r", nodeRadius(node, degree));
      c.setAttribute("data-sec", node.sec);
      g.appendChild(c);

      if (showLabels) {
        const t = document.createElementNS(SVG_NS, "text");
        t.textContent = truncate(node.name, 14);
        t.setAttribute("y", nodeRadius(node, degree) + 12);
        g.appendChild(t);
      }

      g.addEventListener("click", (ev) => {
        ev.stopPropagation();
        selectNode(node.id);
      });
      // 拖拽
      g.addEventListener("mousedown", (ev) => startDrag(ev, node, g));
      layerNodes.appendChild(g);
    }

    applyTransform();
    updateStatus();
  }

  function truncate(s, n) {
    const str = String(s || "");
    return str.length > n ? str.slice(0, n - 1) + "…" : str;
  }

  function isCollapsed(e) {
    return state.collapsedMode && (
      state.collapsed.has(e.src_node) || state.collapsed.has(e.dst_node)
    );
  }

  function isCollapsedMember(nodeId) {
    return state.collapsedMode && state.collapsed.has(nodeId);
  }

  function applyTransform() {
    const t = state.transform;
    viewport.setAttribute("transform", `translate(${t.x}, ${t.y}) scale(${t.k})`);
  }

  function updateStatus() {
    const types = activeEdgeTypes();
    const visibleEdges = Array.from(state.edges.values()).filter(
      (e) => types.includes(e.edge_type)
    ).length;
    statusEl.textContent =
      `${state.nodes.size} 节点 · ${visibleEdges}/${state.edges.size} 边`;
    emptyHint.classList.toggle("hidden", state.nodes.size > 0);
  }

  /* ============================ 缩放 / 平移 ============================ */

  canvas.addEventListener("wheel", (ev) => {
    ev.preventDefault();
    const t = state.transform;
    const factor = ev.deltaY < 0 ? 1.12 : 1 / 1.12;
    const newK = Math.max(0.15, Math.min(4, t.k * factor));
    // 以鼠标位置为锚点缩放
    const rect = canvas.getBoundingClientRect();
    const mx = ev.clientX - rect.left;
    const my = ev.clientY - rect.top;
    t.x = mx - (mx - t.x) * (newK / t.k);
    t.y = my - (my - t.y) * (newK / t.k);
    t.k = newK;
    applyTransform();
  }, { passive: false });

  let panState = null;

  canvas.addEventListener("mousedown", (ev) => {
    if (ev.target.closest(".node") || ev.target.closest(".edge")) return;
    panState = { x: ev.clientX, y: ev.clientY, tx: state.transform.x, ty: state.transform.y };
    canvas.classList.add("panning");
  });

  window.addEventListener("mousemove", (ev) => {
    if (!panState) return;
    state.transform.x = panState.tx + (ev.clientX - panState.x);
    state.transform.y = panState.ty + (ev.clientY - panState.y);
    applyTransform();
  });

  window.addEventListener("mouseup", () => {
    panState = null;
    canvas.classList.remove("panning");
  });

  /* ============================ 节点拖拽 ============================ */

  function startDrag(ev, node, g) {
    ev.preventDefault();
    ev.stopPropagation();
    const startX = ev.clientX;
    const startY = ev.clientY;
    const origX = node.x;
    const origY = node.y;
    const t = state.transform;

    const move = (e) => {
      node.x = origX + (e.clientX - startX) / t.k;
      node.y = origY + (e.clientY - startY) / t.k;
      node.fixed = true; // 拖过就钉住，避免布局把它挪走
      g.setAttribute("transform", `translate(${node.x}, ${node.y})`);
    };
    const up = () => {
      window.removeEventListener("mousemove", move);
      window.removeEventListener("mouseup", up);
      render();
    };
    window.addEventListener("mousemove", move);
    window.addEventListener("mouseup", up);
  }

  function fitView() {
    if (!state.nodes.size) return;
    const pts = Array.from(state.nodes.values());
    const xs = pts.map((p) => p.x);
    const ys = pts.map((p) => p.y);
    const minX = Math.min(...xs), maxX = Math.max(...xs);
    const minY = Math.min(...ys), maxY = Math.max(...ys);
    const W = canvas.clientWidth, H = canvas.clientHeight;
    const pad = 60;
    const k = Math.max(
      0.15,
      Math.min(3, Math.min((W - pad * 2) / Math.max(maxX - minX, 1),
                           (H - pad * 2) / Math.max(maxY - minY, 1)))
    );
    state.transform.k = k;
    state.transform.x = W / 2 - ((minX + maxX) / 2) * k;
    state.transform.y = H / 2 - ((minY + maxY) / 2) * k;
    applyTransform();
  }

  /* ============================ 数据获取 ============================ */

  function log(msg) {
    state.log.unshift({ time: new Date().toISOString(), msg });
    state.log = state.log.slice(0, 60);
    renderLog();
  }

  function renderLog() {
    const box = $("#tab-log");
    if (!state.log.length) {
      box.innerHTML = '<p class="placeholder">查询日志为空。</p>';
      return;
    }
    box.innerHTML = state.log
      .map(
        (l) => `<div class="node-row">
          <span class="mono" style="color:var(--fg-dim);flex-shrink:0">${esc(
            fmtTime(l.time).slice(11)
          )}</span>
          <span class="nname">${esc(l.msg)}</span>
        </div>`
      )
      .join("");
  }

  function currentVariant() {
    const v = VNOKH.readVariant("v-");
    if (!VNOKH.variantFilled(v)) return null;
    return v;
  }

  function currentAsOf() {
    const v = $("#as-of").value;
    return v || null;
  }

  /** 展开某节点的邻域。 */
  async function expandNode(nodeId) {
    const hops = parseInt($("#hops").value, 10);
    const types = activeEdgeTypes();
    const body = { node_id: nodeId, hops };
    if (types.length) body.edge_types = types;
    const asOf = currentAsOf();
    if (asOf) body.as_of = asOf;
    const variant = currentVariant();
    if (variant) body.variant = variant;

    try {
      const data = await apiPost("/v1/graph/neighbors", body);
      log(`展开 ${nodeId}（${hops} 跳）→ ${data.edges.length} 条边`);

      let added = 0;
      for (const e of data.edges) {
        if (!state.edges.has(e.edge_id)) {
          state.edges.set(e.edge_id, e);
          added++;
        }
        // 边两端节点可能尚未加载 —— 用 node_id 建占位节点
        ensureNode(e.src_node);
        ensureNode(e.dst_node);
      }
      if (data.degraded) {
        toast(`邻域降级：${data.degrade_reason || "未知原因"}`, true);
      }
      if (added) {
        placeNewNodes();
        runSimulation();
      } else {
        render();
      }
      return added;
    } catch (e) {
      toast("展开失败：" + e.message, true);
      log(`展开 ${nodeId} 失败：${e.message}`);
      return 0;
    }
  }

  function ensureNode(nodeId) {
    if (!nodeId || state.nodes.has(nodeId)) return;
    // 占位节点 —— 真实属性在点击时通过 /graph/node 补全
    state.nodes.set(nodeId, {
      id: nodeId,
      type: "doc",
      name: nodeId,
      label: null,
      sec: 0,
      props: {},
      alignment_status: "unknown",
      x: 0, y: 0, vx: 0, vy: 0, fixed: false,
      placeholder: true,
    });
  }

  function placeNewNodes() {
    const W = canvas.clientWidth || 900;
    const H = canvas.clientHeight || 600;
    const pts = Array.from(state.nodes.values());
    if (!pts.length) return;
    const cx = W / 2, cy = H / 2;
    let i = 0;
    for (const n of pts) {
      if (!n.placeholder) { i++; continue; }
      const ang = (i / Math.max(pts.length, 1)) * Math.PI * 2;
      const rad = 120 + (i % 5) * 30;
      n.x = cx + Math.cos(ang) * rad;
      n.y = cy + Math.sin(ang) * rad;
      i++;
    }
  }

  /** 检索节点（入口）。 */
  async function searchNodes() {
    const q = $("#search-input").value.trim();
    const box = $("#search-results");
    if (!q) { box.classList.add("hidden"); return; }
    try {
      const data = await apiGet(
        `/v1/graph/nodes?q=${encodeURIComponent(q)}&limit=30`
      );
      if (!data.nodes.length) {
        box.innerHTML = '<div class="row" style="cursor:default;color:var(--fg-dim)">无匹配节点</div>';
        box.classList.remove("hidden");
        return;
      }
      box.innerHTML = data.nodes
        .map(
          (n) => `<div class="row" data-node-id="${esc(n.node_id)}">
            <div>${esc(n.name)}</div>
            <div class="n">${esc(n.node_type)} · ${esc(n.node_id)} · L${n.sec_level}</div>
          </div>`
        )
        .join("");
      box.classList.remove("hidden");
      $$(".row", box).forEach((row) => {
        row.addEventListener("click", () => {
          const id = row.getAttribute("data-node-id");
          box.classList.add("hidden");
          $("#search-input").value = "";
          loadAndExpand(id);
        });
      });
    } catch (e) {
      toast("检索失败：" + e.message, true);
    }
  }

  async function loadAndExpand(nodeId) {
    try {
      const node = await apiGet(`/v1/graph/node?node_id=${encodeURIComponent(nodeId)}`);
      state.nodes.set(nodeId, {
        id: node.node_id,
        type: node.node_type,
        name: node.name,
        label: node.label,
        sec: node.sec_level,
        props: node.props,
        alignment_status: node.alignment_status,
        x: 0, y: 0, vx: 0, vy: 0, fixed: false,
      });
      log(`载入节点 ${node.name}（${node.node_type}）`);
      await expandNode(nodeId);
    } catch (e) {
      toast("节点载入失败：" + e.message, true);
      log(`载入 ${nodeId} 失败：${e.message}`);
    }
  }

  /* ============================ 详情面板 ============================ */

  function selectEdge(e) {
    state.selectedEdge = e;
    const box = $("#tab-edge");
    const prov = e.provenance || {};

    const head = `
      <div class="edge-head">
        ${VNOKH.edgeBadge(e.edge_type)}
        <span class="id">${esc(e.edge_id)}</span>
      </div>
      <dl class="kv">
        <dt>关系</dt><dd>${esc(e.relation)}</dd>
        <dt>起点</dt><dd class="mono">${esc(e.src_node)}</dd>
        <dt>终点</dt><dd class="mono">${esc(e.dst_node)}</dd>
        <dt>置信度</dt><dd>${fmtNum(e.confidence)}</dd>
        <dt>生效</dt><dd>${esc(e.valid_from)}${e.valid_to ? " ~ " + esc(e.valid_to) : " 起（无终止）"}</dd>
      </dl>
      <div class="notice ${e.edge_type === "fact" ? "ok" : "warn"}">
        ${
          e.edge_type === "fact"
            ? "<strong>事实边</strong> —— 原文锚定，可作为答案依据。"
            : e.edge_type === "inferred"
            ? "<strong>推断边</strong> —— 模型推断所得，<strong>不可</strong>作为答案依据。"
            : "<strong>时效边</strong> —— 表达替代 / 版本沿革关系。"
        }
      </div>
      <div class="block">
        <h3>溯源</h3>
        <div class="prov-item ${esc(e.edge_type)}">
          <div class="meta">
            <span>文档 ${esc(prov.src_doc_id)} v${esc(prov.src_version)}</span>
            <span>抽取 ${esc(prov.extraction_method)}</span>
            <span>置信 ${fmtNum(prov.confidence)}</span>
          </div>
          <div class="chunk-uid mono" style="color:var(--fg-dim);font-size:11px;margin-bottom:6px">
            ${esc(prov.chunk_uid)}
          </div>
          <div class="quote" data-chunk="${esc(prov.chunk_uid)}">加载原文片段…</div>
        </div>
      </div>
    `;
    box.innerHTML = head;
    switchTab("edge");
    render();

    // 异步取原文
    if (prov.chunk_uid) loadChunk(prov.chunk_uid, box.querySelector(".quote"));
  }

  async function loadChunk(chunkUid, target) {
    if (!target) return;
    try {
      const c = await apiGet(`/v1/graph/chunk?chunk_uid=${encodeURIComponent(chunkUid)}`);
      target.innerHTML = `<div style="white-space:pre-wrap">${esc(c.text)}</div>
        <div class="meta" style="margin-top:7px">
          <span>${esc(c.doc_id)} v${esc(c.version)}</span>
          ${c.authority_rank ? `<span>效力：${esc(c.authority_rank)}</span>` : ""}
        </div>`;
    } catch (e) {
      target.innerHTML = `<div style="color:var(--danger)">无法加载原文：${esc(e.message)}</div>`;
    }
  }

  async function selectNode(nodeId) {
    state.selectedNode = nodeId;
    const box = $("#tab-node");
    const node = state.nodes.get(nodeId);
    box.innerHTML = `
      <dl class="kv">
        <dt>名称</dt><dd>${esc(node ? node.name : nodeId)}</dd>
        <dt>node_id</dt><dd class="mono">${esc(nodeId)}</dd>
        <dt>类型</dt><dd>${esc(node ? node.type : "—")}</dd>
        <dt>密级</dt><dd>L${esc(node ? node.sec : "?")}</dd>
        <dt>对齐</dt><dd>${esc(node ? node.alignment_status : "—")}</dd>
      </dl>
      <div class="btn-row" style="margin-top:12px">
        <button id="expand-node" class="btn small primary">展开此节点邻域</button>
        <button id="focus-node" class="btn small">聚焦</button>
      </div>
      <div id="node-props" class="block" style="margin-top:14px"></div>
    `;
    switchTab("node");
    render();

    $("#expand-node").addEventListener("click", () => expandNode(nodeId));
    $("#focus-node").addEventListener("click", () => {
      const n = state.nodes.get(nodeId);
      if (!n) return;
      state.transform.k = 2;
      state.transform.x = canvas.clientWidth / 2 - n.x * 2;
      state.transform.y = canvas.clientHeight / 2 - n.y * 2;
      applyTransform();
    });

    // 拉取完整属性
    try {
      const full = await apiGet(`/v1/graph/node?node_id=${encodeURIComponent(nodeId)}`);
      const props = full.props || {};
      const keys = Object.keys(props);
      $("#node-props").innerHTML = keys.length
        ? `<h3>属性</h3><dl class="kv">${keys
            .map(
              (k) =>
                `<dt>${esc(k)}</dt><dd class="mono">${esc(
                  typeof props[k] === "object" ? JSON.stringify(props[k]) : props[k]
                )}</dd>`
            )
            .join("")}</dl>`
        : "<p class='placeholder'>无附加属性。</p>";
    } catch (e) {
      $("#node-props").innerHTML = `<p class="placeholder">属性不可见：${esc(e.message)}</p>`;
    }
  }

  function switchTab(name) {
    $$(".detail-tabs .tab").forEach((t) =>
      t.classList.toggle("active", t.getAttribute("data-tab") === name)
    );
    $$(".detail .tab-body").forEach((b) =>
      b.classList.toggle("hidden", b.id !== `tab-${name}`)
    );
  }

  /* ============================ 社区 ============================ */

  async function refreshCommunities() {
    const box = $("#community-list");
    try {
      const data = await apiGet("/v1/graph/communities");
      state.communities = data.communities || [];
      if (!state.communities.length) {
        box.innerHTML = '<p class="placeholder" style="font-size:12px">尚未检测社区。可在管理后台触发。</p>';
        return;
      }
      box.innerHTML = state.communities
        .map(
          (c) => `<div class="community-item" data-cid="${esc(c.community_id)}">
            <div class="cname">${esc(c.name || c.community_id)}</div>
            <div class="cinfo">${c.size} 成员 · 事实边 ${c.fact_edge_count} · 推断边 ${c.inferred_edge_count}</div>
          </div>`
        )
        .join("");
      $$(".community-item", box).forEach((item) => {
        item.addEventListener("click", () => {
          const cid = item.getAttribute("data-cid");
          const c = state.communities.find((x) => x.community_id === cid);
          if (!c) return;
          // 折叠/展开该社区成员
          if (state.collapsed.has(cid)) {
            state.collapsed.delete(cid);
            c.member_ids.forEach((m) => state.collapsed.delete(m));
          } else {
            state.collapsed.add(cid);
            c.member_ids.forEach((m) => state.collapsed.add(m));
          }
          state.collapsedMode = true;
          $("#collapse-communities").checked = true;
          log(`折叠社区 ${c.name}（${c.size} 成员）`);
          render();
        });
      });
    } catch (e) {
      box.innerHTML = `<p class="placeholder" style="font-size:12px">社区读取失败：${esc(e.message)}</p>`;
    }
  }

  /* ============================ 事件绑定 ============================ */

  function bind() {
    VNOKH.bindActor("actor-input", () => location.reload());

    $$(".detail-tabs .tab").forEach((t) =>
      t.addEventListener("click", () => switchTab(t.getAttribute("data-tab")))
    );

    $("#search-btn").addEventListener("click", searchNodes);
    $("#search-input").addEventListener("keydown", (e) => {
      if (e.key === "Enter") searchNodes();
    });
    document.addEventListener("click", (ev) => {
      if (!ev.target.closest(".search-bar")) {
        $("#search-results").classList.add("hidden");
      }
    });

    $("#hops").addEventListener("change", () => {
      if (state.selectedNode) expandNode(state.selectedNode);
    });

    $$(".edge-type").forEach((c) =>
      c.addEventListener("change", () => render())
    );

    $("#show-labels").addEventListener("change", () => render());

    $("#as-of-clear").addEventListener("click", () => {
      $("#as-of").value = "";
      if (state.selectedNode) expandNode(state.selectedNode);
    });

    $("#variant-apply").addEventListener("click", () => {
      if (!VNOKH.variantFilled(VNOKH.readVariant("v-"))) {
        toast("构型六元组不完整（需品牌/车型/年款/版本/动力/市场）", true);
        return;
      }
      // 构型变了 —— 之前的子图不再适用（AUTO-3）
      clearGraph();
      const v = VNOKH.readVariant("v-");
      log(`切换构型：${v.brand} ${v.model} ${v.model_year} ${v.variant}`);
      toast("构型已切换，图谱已清空 —— 请重新检索节点");
    });

    $("#variant-clear").addEventListener("click", () => {
      ["Brand", "Model", "Year", "Variant", "Powertrain", "Market"].forEach((k) => {
        const n = $("#v-" + k);
        if (n) n.value = "";
      });
      clearGraph();
      toast("构型切片已清空");
    });

    $("#collapse-communities").addEventListener("change", (e) => {
      state.collapsedMode = e.target.checked;
      if (e.target.checked) {
        state.communities.forEach((c) => {
          state.collapsed.add(c.community_id);
          c.member_ids.forEach((m) => state.collapsed.add(m));
        });
      } else {
        state.collapsed.clear();
      }
      render();
    });

    $("#community-refresh").addEventListener("click", refreshCommunities);
    $("#fit-btn").addEventListener("click", fitView);
    $("#relayout-btn").addEventListener("click", () => {
      state.nodes.forEach((n) => { n.fixed = false; });
      placeNewNodes();
      runSimulation();
    });
    $("#clear-btn").addEventListener("click", clearGraph);

    window.addEventListener("resize", () => render());
  }

  function clearGraph() {
    state.nodes.clear();
    state.edges.clear();
    state.selectedEdge = null;
    state.selectedNode = null;
    state.transform = { k: 1, x: 0, y: 0 };
    render();
    $("#tab-edge").innerHTML =
      '<p class="placeholder">点击一条边查看其 provenance（原文片段 + 版本 + 效力）。</p>';
    $("#tab-node").innerHTML = '<p class="placeholder">点击一个节点查看属性。</p>';
  }

  /* ============================ 启动 ============================ */

  bind();
  renderLog();
  refreshCommunities();
})();
