/* ==========================================================================
   4S 技师平板（FR-9 / 第 12 章 / VA-13）
   --------------------------------------------------------------------------
   - 弱网模式：channel=tablet_weak（服务端可据此跳过非必要阶段）
   - 拍照提问：只接收外部 OCR 文本（本仓不内置 OCR）
   - 离线缓存：localStorage 保存最近问答，弱网/断网可回看
   ========================================================================== */

(() => {
  const { $, apiPost, toast, esc, clear } = VNOKH;
  const CACHE_KEY = "vnokh.tech.offline";
  let lastResult = null;

  function currentVariant() {
    const v = VNOKH.readVariant("t-");
    return VNOKH.variantFilled(v) ? v : null;
  }

  function channel() {
    return $("#weak-net").checked ? "tablet_weak" : "tablet";
  }

  function loadCache() {
    try {
      return JSON.parse(localStorage.getItem(CACHE_KEY) || "[]");
    } catch {
      return [];
    }
  }

  function saveCache(entry) {
    const list = loadCache();
    list.unshift(entry);
    localStorage.setItem(CACHE_KEY, JSON.stringify(list.slice(0, 30)));
  }

  function renderCache() {
    const box = $("#offline-list");
    const list = loadCache();
    if (!list.length) {
      box.innerHTML = '<p class="placeholder">还没有离线缓存。</p>';
      return;
    }
    box.innerHTML = list
      .map(
        (e) => `<div class="cache-item">
          <div class="q">${esc(e.query)}</div>
          <div>${esc((e.answer || "").replace(/[\u200b\u200c]/g, "").slice(0, 180))}</div>
          <div class="q">${esc(e.time || "")}${e.weak ? " · 弱网" : ""}</div>
        </div>`
      )
      .join("");
  }

  async function ask() {
    const query = ($("#query").value || "").trim();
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
        sessionId: "tech-sess-1",
        channel: channel(),
      });
      lastResult = res;
      clear($("#answer-area"));
      $("#answer-area").innerHTML = QA.renderAnswer(res, { showChain: true });
      QA.bindAnswerEvents($("#answer-area"), res);
      saveCache({
        query,
        answer: res.answer,
        copy_footer: res.copy_footer || "",
        time: new Date().toISOString(),
        weak: $("#weak-net").checked,
        sec: res.answer_sec_level || 0,
      });
    } catch (e) {
      // 弱网/离线：尽量回看缓存
      const cached = loadCache().find((c) => c.query === query);
      if (cached) {
        $("#answer-area").innerHTML = `<div class="notice warn">网络失败，展示离线缓存</div>
          <div class="answer-card"><div class="a-text">${esc(cached.answer)}</div></div>`;
        toast("已回退到离线缓存");
      } else {
        toast("提问失败：" + e.message, true);
      }
    } finally {
      btn.disabled = false;
      btn.textContent = "提问";
    }
  }

  async function submitOcr() {
    const text = ($("#ocr-text").value || "").trim();
    try {
      const res = await apiPost("/v1/ocr/ingest", {
        text,
        source: "tablet_photo",
        brand: $("#t-Brand").value || null,
        model: $("#t-Model").value || null,
        model_year: parseInt($("#t-Year").value, 10) || null,
      });
      $("#ocr-notice").textContent = res.notice || "OCR 已接收";
      if (res.text) {
        $("#query").value = `铭牌/照片识别：${res.text}\n请据此给出检修建议。`;
      }
      const hints = res.variant_hints || {};
      if (hints.model_year) $("#t-Year").value = hints.model_year;
      if (hints.brand) $("#t-Brand").value = hints.brand;
      if (hints.model) $("#t-Model").value = hints.model;
      toast("OCR 文本已就绪，可直接提问");
    } catch (e) {
      toast(e.message || "OCR 提交失败", true);
    }
  }

  async function requestExport() {
    if (!lastResult || !lastResult.answer) {
      toast("还没有答案可导出", true);
      return;
    }
    try {
      const body = await apiPost("/v1/export/request", {
        answer: lastResult.answer,
        copy_footer: lastResult.copy_footer || "",
        answer_sec_level: lastResult.answer_sec_level || 0,
        session_id: "tech-sess-1",
      });
      if (body.status === "approved" && body.payload) {
        await navigator.clipboard.writeText(body.payload);
        toast("L0/L1 已直接导出到剪贴板");
      } else {
        toast(`已提交导出审批：${body.export_id}（待管理员批准）`);
      }
    } catch (e) {
      toast("导出申请失败：" + e.message, true);
    }
  }

  function bind() {
    VNOKH.bindActor("actor-input", () => location.reload());
    VNOKH.bindCascadeVariant("t-", {
      brand: "星河",
      model: "X5",
      year: "2022",
      variant: "旗舰版",
      powertrain: "纯电",
      market: "CN",
    });
    $("#weak-net").addEventListener("change", () => {
      $("#weak-hint").textContent = $("#weak-net").checked
        ? "弱网模式：channel=tablet_weak，优先短答与离线缓存"
        : "正常链路；弱网跳过改写、缩短答案";
    });
    $("#ask-btn").addEventListener("click", ask);
    $("#ocr-btn").addEventListener("click", submitOcr);
    $("#copy-btn").addEventListener("click", () => {
      if (!lastResult) return toast("还没有答案", true);
      QA.copyAnswer(lastResult);
    });
    $("#export-btn").addEventListener("click", requestExport);
    $("#cache-btn").addEventListener("click", () => {
      $("#offline-box").classList.toggle("hidden");
      renderCache();
    });
    $("#photo-hint-btn").addEventListener("click", () => {
      toast("请用外部 OCR 识别铭牌/仪表后，把文本贴进上方框");
    });
    $("#photo-input").addEventListener("change", () => {
      toast("图片已选 —— 请先外部 OCR，再把文本贴进来", true);
    });
  }

  bind();
})();
