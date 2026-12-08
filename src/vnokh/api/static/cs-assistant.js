/* ==========================================================================
   客服坐席助手（FR-9 / FR-8）
   --------------------------------------------------------------------------
   坐席的诉求与工程师不同：
   - 要**能直接念/复制**的话术（不是知识条目）；
   - 要能**逐条核对**依据（防止坐席自己加料说错）；
   - 实时车况**不硬答** —— 只给跳转链接（API-8）；
   - 反馈要能回流（API-9）。
   ========================================================================== */

(() => {
  const { $, $$, apiGet, apiPost, toast, esc, clear } = VNOKH;

  let lastResult = null;

  /* ============================ 客户构型 ============================ */

  /** 坐席手上的客户车辆构型（六元组）。 */
  function currentVariant() {
    if (!$("#cs-lock").checked) return null;
    const v = VNOKH.readVariant("cs-");
    return VNOKH.variantFilled(v) ? v : null;
  }

  function updateVariantState() {
    const v = VNOKH.readVariant("cs-");
    const filled = VNOKH.variantFilled(v);
    const state = $("#cs-variant-state");
    if (!$("#cs-lock").checked) {
      state.textContent =
        "构型未锁定 —— 系统会反问确认车型年款（错误码 4001）。";
      state.style.color = "var(--warn)";
      return;
    }
    if (!filled) {
      state.textContent = "构型字段不完整 —— 请补齐后再提问。";
      state.style.color = "var(--warn)";
      return;
    }
    state.textContent =
      `构型已锁定：${v.brand} ${v.model} ${v.model_year} ${v.variant} ${v.powertrain} ${v.market}`;
    state.style.color = "var(--ok)";
  }

  /* ============================ 生成话术 ============================ */

  async function ask() {
    const query = $("#query").value.trim();
    if (!query) {
      toast("请输入客户问题", true);
      return;
    }
    const btn = $("#ask-btn");
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner"></span> 生成中…';

    try {
      const res = await QA.ask({
        query,
        // 坐席**先确认客户车辆** —— 构型是权限维度，
        // 不给构型后端只能反问（4001），拿不到任何答案。
        variant: currentVariant(),
        sessionId: $("#session-id").value.trim() || "cs-sess-001",
        channel: "wechat",
      });
      lastResult = res;
      render(res);
    } catch (e) {
      toast("生成失败：" + e.message, true);
    } finally {
      btn.disabled = false;
      btn.textContent = "生成话术";
    }
  }

  function render(res) {
    const area = $("#answer-area");
    clear(area);

    // ---- 坐席提示：构型未锁定 / 越权等 ----
    if (res.error_code === "4001") {
      area.appendChild(note(
        "需要先确认车型",
        "客户的问题没有绑定具体车型。请先确认品牌、车型、年款、版本、动力与市场，再重新提问 —— " +
        "同一个问题在不同年款上的答案可能完全不同。左上角「客户车辆构型」填好后即可提问。"
      ));
    } else if (res.error_code === "4031") {
      area.appendChild(note(
        "超出坐席可见范围",
        "该内容涉及坐席权限之外的技术资料。请转交售后工程师处理，不要凭经验补答。"
      ));
    } else if (res.error_code === "5003") {
      area.appendChild(note(
        "已中断检索",
        "识别到危险场景，系统已终止检索与生成。直接按处置卡引导客户，不要继续追问技术细节。"
      ));
    }

    // ---- 处置卡 ----
    if (res.disposition_card) {
      const c = res.disposition_card;
      const steps = (c.steps || []).map((s) => `<li>${esc(s)}</li>`).join("");
      area.appendChild(
        note(
          "⚠ " + (c.title || "处置卡"),
          `<ol style="margin:8px 0 0;padding-left:20px">${steps}</ol>
           ${c.warning ? `<div style="margin-top:9px;color:#ffb3ae">${esc(c.warning)}</div>` : ""}`,
          true
        )
      );
    }

    // ---- 答案 ----
    if (res.answer && res.error_code !== "5003") {
      area.appendChild(
        note(
          "参考答案",
          `<div style="font-size:14px;line-height:1.75;white-space:pre-wrap">${esc(
            VNOKH.stripChunkMarkers(res.answer)
          )}</div>` +
          (res.authority_statement
            ? `<div style="margin-top:9px;font-size:12px;color:var(--fg-dim)">依据效力：${esc(
                res.authority_statement
              )}</div>`
            : "") +
          (res.inference_statement
            ? `<div style="margin-top:5px;font-size:12px;color:var(--warn)">⚠ 含推断内容：${esc(
                res.inference_statement
              )}</div>`
            : "")
        )
      );
    }

    // ---- 澄清选项 ----
    if ((res.clarification_options || []).length) {
      area.appendChild(
        note(
          "需要向客户确认",
          res.clarification_options
            .map(
              (o) =>
                `<button class="btn small" data-clarify="${esc(o)}" style="margin:3px 4px 3px 0">${esc(o)}</button>`
            )
            .join("")
        )
      );
      area.querySelectorAll("[data-clarify]").forEach((b) => {
        b.addEventListener("click", () => {
          $("#query").value = b.getAttribute("data-clarify");
          ask();
        });
      });
    }

    // ---- 可复制话术 ----
    const script = buildScript(res);
    $("#script-text").textContent = script;
    $("#script-area").classList.remove("hidden");

    // ---- 来源核对 ----
    renderCitations(res);
  }

  function note(title, body, danger) {
    const div = document.createElement("div");
    div.className = "cs-note" + (danger ? " danger" : "");
    if (danger) div.style.borderLeftColor = "var(--danger)";
    div.innerHTML = `<span class="who">${esc(title)}</span>${body}`;
    return div;
  }

  /** 组织成"可以直接念"的话术。 */
  function buildScript(res) {
    const lines = [];
    if (res.disposition_card) {
      const c = res.disposition_card;
      lines.push(c.title || "处置建议");
      (c.steps || []).forEach((s, i) => lines.push(`${i + 1}. ${s}`));
      if (c.warning) lines.push(`注意：${c.warning}`);
      return lines.join("\n");
    }
    if (res.answer) lines.push(VNOKH.stripChunkMarkers(res.answer));
    if (res.clarification_options && res.clarification_options.length) {
      lines.push("");
      lines.push("（需要向客户确认）" + res.clarification_options.join(" / "));
    }
    if (res.disclaimer) {
      lines.push("");
      lines.push(res.disclaimer);
    }
    return lines.join("\n") || "（本次没有可用的回答）";
  }

  function renderCitations(res) {
    const box = $("#citation-drawer");
    const cites = res.citations || [];
    $("#citation-count").textContent = cites.length;
    if (!cites.length) {
      box.innerHTML = '<p class="placeholder">本次回答没有可核验的引用 —— 坐席不要自行补充技术细节。</p>';
      return;
    }
    box.innerHTML = cites
      .map(
        (c, i) => `<div class="cs-cite">
          <div class="cc-head">
            <span class="cite-ref" style="cursor:default">${i + 1}</span>
            <span>${esc(c.doc_id)} v${esc(c.version)}</span>
            ${c.authority_rank ? `<span class="badge">${esc(c.authority_rank)}</span>` : ""}
            <span class="mono">${esc(c.chunk_uid)}</span>
          </div>
          <div class="cc-quote">${esc(c.quote)}</div>
          <div class="cc-actions">
            <button class="link-btn" data-expand="${i}">展开原文</button>
            <button class="link-btn" data-copy="${i}">复制引文</button>
          </div>
          <div class="c-full hidden" data-full="${i}"></div>
        </div>`
      )
      .join("");

    box.querySelectorAll("[data-expand]").forEach((el) => {
      el.addEventListener("click", async () => {
        const idx = parseInt(el.getAttribute("data-expand"), 10);
        const holder = box.querySelector(`[data-full="${idx}"]`);
        if (!holder.classList.contains("hidden")) {
          holder.classList.add("hidden");
          el.textContent = "展开原文";
          return;
        }
        el.textContent = "收起";
        await QA.expandCitation(idx, res, holder);
      });
    });

    box.querySelectorAll("[data-copy]").forEach((el) => {
      el.addEventListener("click", () => {
        const c = cites[parseInt(el.getAttribute("data-copy"), 10)];
        navigator.clipboard
          .writeText(`【${c.doc_id} v${c.version}】${c.quote}`)
          .then(() => toast("引文已复制"))
          .catch(() => toast("复制失败 —— 请手动选择文本", true));
      });
    });
  }

  /* ============================ 实时车况路由 ============================ */

  async function routeRealtime() {
    const targets = $("#rt-targets").value.split(/[,，]/).map((s) => s.trim()).filter(Boolean);
    const out = $("#rt-result");
    try {
      const res = await apiPost("/v1/realtime/route", { channel: "app", targets });
      out.innerHTML = `
        <div class="rt-card">
          <a href="${esc(res.deep_link)}" target="_blank" rel="noopener">打开车况页面</a>
          <div class="rt-notice">${esc(res.notice)}</div>
        </div>`;
    } catch (e) {
      out.innerHTML = `<div class="notice danger" style="font-size:12px">${esc(e.message)}</div>`;
    }
  }

  /* ============================ 反馈回流 ============================ */

  async function sendFeedback(rating) {
    const out = $("#fb-result");
    try {
      const res = await apiPost("/v1/feedback", {
        session_id: $("#session-id").value.trim(),
        query: $("#query").value.trim(),
        answer: lastResult ? lastResult.answer : "",
        rating,
        comment: $("#fb-comment").value.trim(),
        safety_related: $("#fb-safety").checked,
      });
      const cls = res.priority === "P0" ? "p0" : res.priority === "P2" ? "p2" : "p3";
      out.innerHTML = `<div class="fb-result ${cls}">
        工单 ${esc(res.ticket_id)} · 优先级 <strong>${esc(res.priority)}</strong>
        · SLA ${res.sla_hours} 小时<br>${esc(res.message)}
      </div>`;
      toast("反馈已登记：" + res.ticket_id);
    } catch (e) {
      out.innerHTML = `<div class="notice danger" style="font-size:12px">${esc(e.message)}</div>`;
    }
  }

  /* ============================ 绑定 ============================ */

  function bind() {
    VNOKH.bindActor("actor-input", () => location.reload());

    $("#ask-btn").addEventListener("click", ask);
    $("#query").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) ask();
    });

    // 构型字段变化 → 实时更新锁定状态
    $("#cs-lock").addEventListener("change", updateVariantState);
    ["Brand", "Model", "Year", "Variant", "Powertrain", "Market"].forEach((k) => {
      const n = $("#cs-" + k);
      if (n) n.addEventListener("input", updateVariantState);
    });

    $("#copy-btn").addEventListener("click", () => {
      if (!lastResult || !lastResult.answer) {
        toast("还没有生成话术", true);
        return;
      }
      // 第 12 章：复制必须带走后端生成的构型/效力/免责尾注，
      // 不能只复制话术正文（脱离构型就是危险的通用结论）。
      const script = $("#script-text").textContent || "";
      QA.copyAnswer(
        { ...lastResult, answer: script || lastResult.answer },
      );
    });

    $("#rt-btn").addEventListener("click", routeRealtime);
    $("#fb-up").addEventListener("click", () => sendFeedback(1));
    $("#fb-down").addEventListener("click", () => sendFeedback(-1));

    document.querySelectorAll("[data-preset]").forEach((b) => {
      b.addEventListener("click", () => {
        $("#query").value = b.getAttribute("data-preset");
        ask();
      });
    });

    updateVariantState();
  }

  bind();
})();
