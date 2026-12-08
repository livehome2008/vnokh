/* ==========================================================================
   售后工程师工作台（FR-9）
   --------------------------------------------------------------------------
   面向授权技师 / 工程师：可见 L2 受限内容，需要完整的
   效力声明、关系链、原文引用与处置依据。
   ========================================================================== */

(() => {
  const { $, apiGet, toast, esc, clear, fmtTime } = VNOKH;

  let variantLocked = true;
  let lastResult = null;
  let pinnedVersions = {};

  const answerArea = $("#answer-area");
  const drawer = $("#citation-drawer");

  /* ---------------- 构型 ---------------- */

  function updateVariantState() {
    const filled = VNOKH.variantFilled(VNOKH.readVariant("v-"));
    const btn = $("#variant-toggle");
    if (variantLocked && filled) {
      btn.textContent = "构型已锁定";
      btn.classList.remove("danger");
      btn.classList.add("primary");
      $("#variant-state").textContent =
        "构型已锁定 —— 提问将直接按此构型检索。";
    } else {
      btn.textContent = "锁定构型";
      btn.classList.remove("primary");
      btn.classList.add("danger");
      $("#variant-state").textContent =
        "构型未锁定 —— 系统会反问确认车型年款（错误码 4001）。";
    }
  }

  function currentVariant() {
    if (!variantLocked) return null;
    const v = VNOKH.readVariant("v-");
    return VNOKH.variantFilled(v) ? v : null;
  }

  /* ---------------- 提问 ---------------- */

  async function ask(queryOverride) {
    const query = (queryOverride || $("#query-input").value || "").trim();
    if (!query) {
      toast("请输入问题", true);
      return;
    }
    const btn = $("#ask-btn");
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner"></span> 检索中…';

    try {
      const res = await QA.ask({
        query,
        variant: currentVariant(),
        sessionId: $("#session-id").value.trim() || "sess-demo-1",
        channel: $("#channel").value,
        pinnedVersions,
      });
      lastResult = res;
      render(res);
      appendHistory(query, res);
    } catch (e) {
      toast("提问失败：" + e.message, true);
    } finally {
      btn.disabled = false;
      btn.textContent = "提问";
    }
  }

  function render(res) {
    clear(answerArea);
    answerArea.innerHTML = QA.renderAnswer(res, { showChain: true });
    QA.bindAnswerEvents(answerArea, res, (q) => {
      $("#query-input").value = q;
      ask(q);
    });

    clear(drawer);
    drawer.innerHTML = QA.citationList(res);
    QA.bindAnswerEvents(drawer, res);
    $("#citation-count").textContent = (res.citations || []).length;
  }

  /* ---------------- 历史 ---------------- */

  const history = [];

  function appendHistory(query, res) {
    history.unshift({ query, time: new Date().toISOString(), ok: !res.error_code });
    const box = $("#history-list");
    if (!box) return;
    box.innerHTML = history
      .slice(0, 20)
      .map(
        (h, i) => `<div class="history-item" data-h="${i}">
          ${esc(h.query)}<br>
          <span style="font-size:11px;color:var(--fg-dim)">${esc(fmtTime(h.time))}
          ${h.ok ? "" : " · <span style='color:var(--danger)'>被拒答</span>"}</span>
        </div>`
      )
      .join("");
    box.querySelectorAll(".history-item").forEach((el) => {
      el.addEventListener("click", () => {
        $("#query-input").value = history[parseInt(el.getAttribute("data-h"), 10)].query;
      });
    });
  }

  /* ---------------- 绑定 ---------------- */

  function bind() {
    VNOKH.bindActor("actor-input", () => location.reload());

    $("#ask-btn").addEventListener("click", () => ask());
    $("#query-input").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) ask();
    });

    // 复制答案 —— 强制带走构型/效力/免责尾注（PRD 第 12 章）
    const copyBtn = $("#copy-answer-btn");
    if (copyBtn) {
      copyBtn.addEventListener("click", async () => {
        if (!lastResult) {
          toast("还没有答案可复制", true);
          return;
        }
        await QA.copyAnswer(lastResult);
      });
    }

    const exportBtn = $("#export-answer-btn");
    if (exportBtn) {
      exportBtn.addEventListener("click", async () => {
        if (!lastResult || !lastResult.answer) {
          toast("还没有答案可导出", true);
          return;
        }
        try {
          const body = await VNOKH.apiPost("/v1/export/request", {
            answer: lastResult.answer,
            copy_footer: lastResult.copy_footer || "",
            answer_sec_level: lastResult.answer_sec_level || 0,
            session_id: $("#session-id").value.trim() || "sess-demo-1",
          });
          if (body.status === "approved" && body.payload) {
            await navigator.clipboard.writeText(body.payload);
            toast("已导出到剪贴板（无需审批）");
          } else {
            toast(`已提交导出审批 ${body.export_id}，请管理员在后台批准`);
          }
        } catch (e) {
          toast("导出申请失败：" + e.message, true);
        }
      });
    }

    const pinBtn = $("#pin-version-btn");
    if (pinBtn) {
      pinBtn.addEventListener("click", () => {
        if (!lastResult || !(lastResult.citations || []).length) {
          toast("当前答案没有可锚定的引用版本", true);
          return;
        }
        pinnedVersions = {};
        (lastResult.citations || []).forEach((c) => {
          pinnedVersions[c.doc_id] = c.version;
        });
        toast(
          "已锚定 " +
            Object.keys(pinnedVersions).length +
            " 个文档版本（下次提问将优先这些版本）"
        );
      });
    }

    $("#variant-toggle").addEventListener("click", () => {
      variantLocked = !variantLocked;
      updateVariantState();
    });

    $("#variant-clear").addEventListener("click", () => {
      variantLocked = false;
      VNOKH.bindCascadeVariant("v-", {}).then(updateVariantState);
      updateVariantState();
    });

    $("#example-btn").addEventListener("click", () => {
      $("#query-input").value =
        "X5 旗舰版前制动盘异响，拆检发现盘面有沟槽，维修手册规定的更换扭矩是多少？";
      ask();
    });

    document.querySelectorAll("[data-preset]").forEach((b) => {
      b.addEventListener("click", () => {
        $("#query-input").value = b.getAttribute("data-preset");
        ask();
      });
    });

    ["Brand", "Model", "Year", "Variant", "Powertrain", "Market"].forEach((k) => {
      const n = $("#v-" + k);
      if (n) n.addEventListener("input", updateVariantState);
    });

    updateVariantState();
    VNOKH.bindCascadeVariant("v-", {
      brand: "星河",
      model: "X5",
      year: "2022",
      variant: "旗舰版",
      powertrain: "纯电",
      market: "CN",
    }).then(updateVariantState);
  }

  bind();
})();
