/* ==========================================================================
   共享问答内核（工作台 / 客服坐席 / 车主端共用）
   --------------------------------------------------------------------------
   三个端调用的是同一个 ``/v1/chat/query``，差别只在**渲染**：
   - 售后工作台：全量信息（效力声明 + 关系链 + 引用 + 处置卡）
   - 客服坐席：话术友好 + 引用可核对 + deep link
   - 车主端：卡片式 + 少术语 + 隐藏内部关系链细节

   所以把"提问 → 解析 → 渲染"抽到这里，页面只做展示层差异。
   ========================================================================== */

const QA = (() => {
  const { apiPost, esc, toast, fmtNum } = VNOKH;

  /**
   * 发起提问。
   * @param {object} opts
   * @param {string} opts.query
   * @param {object|null} opts.variant  构型六元组
   * @param {string} opts.sessionId
   * @param {string} opts.channel
   * @returns {Promise<object>} 后端 ChatQueryOut
   */
  async function ask({ query, variant, sessionId, channel, pinnedVersions }) {
    const body = { query, session_id: sessionId, channel };
    if (variant) body.variant_hint = variant;
    if (pinnedVersions && Object.keys(pinnedVersions).length) {
      body.pinned_versions = pinnedVersions;
    }
    return apiPost("/v1/chat/query", body);
  }

  /* ---------------- 渲染片段 ---------------- */

  /** 效力声明条 —— 效力层级 / 推断声明 / 免责声明。 */
  function authorityBar(res) {
    const parts = [];
    if (res.authority_statement) {
      parts.push(
        `<div><span class="lbl">依据效力</span><span>${esc(res.authority_statement)}</span></div>`
      );
    }
    if (res.inference_statement) {
      parts.push(
        `<div><span class="lbl">含推断</span><span>${esc(res.inference_statement)}</span></div>`
      );
    }
    if (res.disclaimer) {
      parts.push(
        `<div><span class="lbl">声明</span><span>${esc(res.disclaimer)}</span></div>`
      );
    }
    if (!parts.length) return "";
    return `<div class="authority-bar">${parts.join("")}</div>`;
  }

  /** 处置卡（危险中断）—— FR-8。 */
  function dispositionCard(card) {
    if (!card) return "";
    const steps = (card.steps || []).map((s) => `<li>${esc(s)}</li>`).join("");
    return `
      <div class="disposition-card">
        <h3>⚠ ${esc(card.title || "现场处置卡")}</h3>
        <ol>${steps}</ol>
        ${card.warning ? `<div class="warn">${esc(card.warning)}</div>` : ""}
      </div>`;
  }

  /** 关系链 —— 多跳推理路径。 */
  function relationChain(chain) {
    if (!chain || !chain.length) return "";
    const items = chain
      .map(
        (c) =>
          `<div class="chain-step">${esc(c)}</div>`
      )
      .join('<span class="chain-arrow">→</span>');
    return `
      <div class="block">
        <h3>关系链 <span class="hint" title="多跳推理路径（G-RAG-3），最多 3 跳。">?</span></h3>
        <div class="chain">${items}</div>
      </div>`;
  }

  /** 澄清选项（4001 构型未锁定时的反问）。 */
  function clarification(opts) {
    if (!opts || !opts.length) return "";
    const buttons = opts
      .map((o) => `<button data-clarify="${esc(o)}">${esc(o)}</button>`)
      .join("");
    return `
      <div class="block">
        <h3>需要确认</h3>
        <div class="clarify-list">${buttons}</div>
      </div>`;
  }

  /**
   * 答案正文 + 内联引用角标。
   * 引用角标编号与右侧抽屉一一对应（点击角标高亮对应引用）。
   */
  function answerText(res) {
    const text = res.answer || "";
    // 后端不会在正文里插角标 —— 这里按引用顺序在句子末追加
    if (!res.citations || !res.citations.length) {
      return esc(text);
    }
    const n = res.citations.length;
    return esc(text) + ` <span class="cite-ref" data-cite="1" title="见引用 1">[1..${n}]</span>`;
  }

  /** 右侧引用抽屉条目。 */
  function citationList(res) {
    const cites = res.citations || [];
    if (!cites.length) {
      return '<p class="placeholder">本次回答没有可核验的引用。</p>';
    }
    return cites
      .map(
        (c, i) => `
        <div class="citation" id="cite-${i + 1}" data-index="${i}">
          <div class="c-head">
            <span class="cite-ref" style="cursor:default">${i + 1}</span>
            <span>${esc(c.doc_id)} v${esc(c.version)}</span>
            ${c.authority_rank ? `<span class="badge">${esc(c.authority_rank)}</span>` : ""}
            <span class="mono" style="margin-left:auto">${esc(c.chunk_uid)}</span>
          </div>
          <div class="c-quote">${esc(c.quote)}</div>
          ${
            c.authority_rank
              ? `<div class="c-authority">效力等级：${esc(c.authority_rank)}</div>`
              : ""
          }
          <button class="link-btn c-expand" data-expand="${i}">展开原文与元数据</button>
          <div class="c-full hidden" data-full="${i}"></div>
        </div>`
      )
      .join("");
  }

  /** 展开引用原文（调 /v1/graph/chunk）。 */
  async function expandCitation(index, res, target) {
    const c = (res.citations || [])[index];
    if (!c) return;
    target.classList.remove("hidden");
    target.innerHTML = '<span class="spinner"></span> 加载中…';
    try {
      const chunk = await VNOKH.apiGet(
        `/v1/graph/chunk?chunk_uid=${encodeURIComponent(c.chunk_uid)}`
      );
      target.innerHTML = `
        <pre class="code" style="margin-top:7px;white-space:pre-wrap">${esc(chunk.text)}</pre>
        <div class="c-authority">
          文档 ${esc(chunk.doc_id)} v${esc(chunk.version)}
          ${chunk.authority_rank ? ` · 效力 ${esc(chunk.authority_rank)}` : ""}
        </div>`;
    } catch (e) {
      target.innerHTML = `<div style="color:var(--danger);font-size:12px">无法加载原文：${esc(e.message)}</div>`;
    }
  }

  /** 错误码提示（拒答 / 越权 / 危险中断）。 */
  function errorNotice(res) {
    if (!res.error_code) return "";
    const text = VNOKH.errorText(res.error_code);
    const cls =
      res.error_code === "5003" ? "danger" : res.error_code === "4031" ? "warn" : "info";
    return `<div class="notice ${cls}"><strong>${esc(res.error_code)}</strong> — ${esc(text || "本次请求未能给出答案。")}</div>`;
  }

  /** 降级提示。 */
  function degradedNotice(res) {
    if (!res.degraded) return "";
    return `<div class="degraded-banner">⚠ 服务降级：${esc(res.degrade_reason || "未知原因")} —— 结果可能不完整。</div>`;
  }

  /** deep link 按钮（车控 / 实时车况）。 */
  function deepLink(res) {
    if (!res.deep_link) return "";
    return `<div class="btn-row" style="margin-top:12px">
      <a class="btn small primary" href="${esc(res.deep_link)}">打开车况 / 车控</a>
      <span style="font-size:11px;color:var(--fg-dim)">仅跳转至既有车控页面，本系统不直接控制车辆</span>
    </div>`;
  }

  /** 完整答案卡（工作台 / 客服端用）。 */
  function renderAnswer(res, opts = {}) {
    const meta = [];
    if (res.variant) {
      const v = res.variant;
      meta.push(
        `<span>构型 ${esc(v.brand)} ${esc(v.model)} ${esc(v.model_year)} ${esc(v.variant)} ${esc(v.powertrain)} ${esc(v.market)}</span>`
      );
    }
    meta.push(`<span>引用 ${(res.citations || []).length} 条</span>`);
    if (res.error_code) meta.push(`<span class="badge danger">${esc(res.error_code)}</span>`);

    return `
      ${degradedNotice(res)}
      ${errorNotice(res)}
      ${dispositionCard(res.disposition_card)}
      <div class="answer-card">
        <div class="a-meta">${meta.join("<span>·</span>")}</div>
        <div class="a-text">${answerText(res)}</div>
        ${authorityBar(res)}
        ${opts.showChain === false ? "" : relationChain(res.relation_chain)}
        ${clarification(res.clarification_options)}
        ${deepLink(res)}
      </div>`;
  }

  /**
   * 复制答案 —— **强制带走尾注**（PRD 第 12 章）。
   *
   * 为什么强制：
   * 答案一旦被复制出去，就脱离了"当前构型 + 当前效力 + 当前免责"这个语境。
   * 一句"紧固扭矩 120 N·m"脱离构型就是**危险的通用结论** ——
   * 2021 款和 2023 款的扭矩不一样。尾注由后端生成（``copy_footer``），
   * 前端只负责拼接，不自己拼 —— 各端各拼一遍必然口径漂移。
   *
   * 后端没给尾注时（例如无构型、无效力声明的简单问答），
   * 退化为只复制正文，并提示一句 —— 而不是复制一个"看起来完整"
   * 但其实缺语境的答案。
   *
   * @returns {Promise<boolean>} 是否复制成功
   */
  async function copyAnswer(res, extraNote) {
    const text = res.answer || "";
    if (!text) {
      toast("没有可复制的答案", true);
      return false;
    }
    const footer = res.copy_footer || "";
    const parts = [text];
    if (footer) parts.push(footer);
    if (extraNote) parts.push(extraNote);
    else if (!footer) {
      parts.push("\n— 未锁定构型，答案适用范围未确认");
    }
    const payload = parts.join("\n");
    try {
      await navigator.clipboard.writeText(payload);
      toast(footer ? "已复制（已带构型/效力/免责尾注）" : "已复制");
      return true;
    } catch (e) {
      toast("复制失败 —— 请手动选择文本", true);
      return false;
    }
  }

  /** 事件委托：点击引用角标 / 展开按钮 / 澄清选项。 */
  function bindAnswerEvents(root, res, onClarify) {
    root.querySelectorAll(".cite-ref[data-cite]").forEach((el) => {
      el.addEventListener("click", () => {
        const idx = parseInt(el.getAttribute("data-cite"), 10) - 1;
        const target = document.querySelector(`#cite-${idx + 1}`);
        if (target) {
          target.scrollIntoView({ behavior: "smooth", block: "center" });
          target.style.borderLeftColor = "var(--accent)";
          setTimeout(() => { target.style.borderLeftColor = ""; }, 1400);
        }
      });
    });

    root.querySelectorAll("[data-expand]").forEach((el) => {
      el.addEventListener("click", async () => {
        const idx = parseInt(el.getAttribute("data-expand"), 10);
        const holder = root.querySelector(`[data-full="${idx}"]`);
        if (!holder) return;
        if (!holder.classList.contains("hidden")) {
          holder.classList.add("hidden");
          el.textContent = "展开原文与元数据";
          return;
        }
        el.textContent = "收起";
        await expandCitation(idx, res, holder);
      });
    });

    root.querySelectorAll("[data-clarify]").forEach((el) => {
      el.addEventListener("click", () => {
        const q = el.getAttribute("data-clarify");
        if (onClarify) onClarify(q);
      });
    });
  }

  return {
    ask, renderAnswer, citationList, authorityBar, dispositionCard,
    relationChain, clarification, errorNotice, degradedNotice, deepLink,
    bindAnswerEvents, expandCitation, copyAnswer,
  };
})();
