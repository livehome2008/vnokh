/* ==========================================================================
   车主端（FR-9 / M0-1）
   --------------------------------------------------------------------------
   与工作台的差别，全部体现在**这一层**：
   - 去掉效力声明 / 关系链 / 边类型等技术表述 → 换成"这是怎么来的"；
   - 处置卡变成大号步骤清单；
   - 引用变成可折叠的"原文摘录"，不暴露 chunk_uid / 效力等级；
   - deep link 明确标注"这会跳转到车联网系统，本助手不直接控制车辆"。

   **边界**：车主身份只能看到 L0 公开内容（M0-1），
   服务端会主动过滤掉召回 / TSB —— 前端不隐藏，是服务端不给。
   ========================================================================== */

(() => {
  const { $, $$, apiGet, apiPost, toast, esc, clear } = VNOKH;

  const CAR_KEY = "vnokh.owner.car";

  /* 演示态车辆配置 —— 真实部署由车联网平台推送（VIN → 构型绑定）。 */
  const DEFAULT_CAR = {
    brand: "星河",
    model: "X5",
    model_year: 2022,
    variant: "旗舰版",
    powertrain: "纯电",
    market: "CN",
  };

  /* ============================ 车辆信息 ============================ */

  function getCar() {
    try {
      const raw = localStorage.getItem(CAR_KEY);
      if (raw) return Object.assign({}, DEFAULT_CAR, JSON.parse(raw));
    } catch (e) { /* 存储不可用 → 用默认值 */ }
    return Object.assign({}, DEFAULT_CAR);
  }

  function setCar(car) {
    try {
      localStorage.setItem(CAR_KEY, JSON.stringify(car));
    } catch (e) { /* 忽略 */ }
  }

  function renderCar() {
    const car = getCar();
    $("#car-info").innerHTML = `
      <div><span class="k">车型</span>${esc(car.brand)} ${esc(car.model)}</div>
      <div><span class="k">年款</span>${esc(car.model_year)} 款</div>
      <div><span class="k">版本</span>${esc(car.variant)} · ${esc(car.powertrain)}</div>
      <div style="margin-top:9px">
        <button id="edit-car" class="link-btn">修改车型</button>
      </div>`;
    $("#edit-car").addEventListener("click", editCar);
  }

  function editCar() {
    const car = getCar();
    const brand = prompt("品牌", car.brand);
    if (!brand) return;
    const model = prompt("车型", car.model);
    if (!model) return;
    const year = prompt("年款", String(car.model_year));
    const variant = prompt("版本", car.variant);
    const powertrain = prompt("动力", car.powertrain);
    setCar({
      brand, model,
      model_year: parseInt(year, 10) || car.model_year,
      variant: variant || car.variant,
      powertrain: powertrain || car.powertrain,
      market: car.market,
    });
    renderCar();
    toast("车型已更新");
  }

  /* ============================ 提问 ============================ */

  async function ask(queryOverride) {
    const query = (queryOverride || $("#query").value || "").trim();
    if (!query) {
      toast("请说出你的问题", true);
      return;
    }
    const btn = $("#ask-btn");
    btn.disabled = true;
    btn.textContent = "…";

    try {
      const car = getCar();
      const res = await QA.ask({
        query,
        variant: car,
        sessionId: "owner-" + Date.now(),
        channel: "app",
      });
      renderAnswer(res);
    } catch (e) {
      toast("暂时无法回答：" + e.message, true);
    } finally {
      btn.disabled = false;
      btn.textContent = "问";
    }
  }

  function renderAnswer(res) {
    const area = $("#answer-area");
    clear(area);

    // ---- 处置卡（优先展示 —— 车主最需要的是这个）----
    if (res.disposition_card) {
      const c = res.disposition_card;
      const steps = (c.steps || []).map((s) => `<li>${esc(s)}</li>`).join("");
      area.appendChild(card(
        "danger",
        `<div class="o-title">⚠ 请马上这样做</div>
         <div class="o-body"><strong>${esc(c.title || "现场处置")}</strong></div>
         <ol>${steps}</ol>
         ${c.warning ? `<div class="o-body" style="margin-top:10px;color:#ffb3ae">${esc(c.warning)}</div>` : ""}`
      ));
    }

    // ---- 拒答 / 越权提示（说人话）----
    if (res.error_code === "4031") {
      area.appendChild(card(
        "",
        `<div class="o-title">提示</div>
         <div class="o-body">这个问题涉及内部技术资料，我这边看不到。如果你需要准确的维修方案，
         建议联系售后服务中心，他们能看到更详细的内容。</div>`
      ));
    } else if (res.error_code === "4001") {
      area.appendChild(card(
        "",
        `<div class="o-title">需要再确认一下</div>
         <div class="o-body">我想确认你说的是哪一辆车，方便在下面选一下吗？</div>`
      ));
    } else if (res.error_code) {
      area.appendChild(card(
        "",
        `<div class="o-title">提示</div>
         <div class="o-body">${esc(
           VNOKH.errorText(res.error_code) || "这个问题暂时没有答案。"
         )}</div>`
      ));
    }

    // ---- 正常回答 ----
    if (res.answer && res.error_code !== "5003") {
      area.appendChild(card(
        "",
        `<div class="o-title">回答</div>
         <div class="o-body">${esc(VNOKH.stripChunkMarkers(res.answer))}</div>`
      ));
    }

    // ---- 澄清选项 ----
    if ((res.clarification_options || []).length) {
      const list = res.clarification_options
        .map(
          (o) =>
            `<button class="ochip" data-clarify="${esc(o)}" style="margin:0 6px 6px 0">${esc(o)}</button>`
        )
        .join("");
      area.appendChild(card(
        "",
        `<div class="o-title">请选择</div><div>${list}</div>`
      ));
      area.querySelectorAll("[data-clarify]").forEach((b) => {
        b.addEventListener("click", () => {
          $("#query").value = b.getAttribute("data-clarify");
          ask();
        });
      });
    }

    // ---- 原文摘录（不暴露内部字段）----
    if ((res.citations || []).length) {
      const details = res.citations
        .map(
          (c) => `<details style="margin-top:8px">
            <summary>看看依据（第 ${res.citations.indexOf(c) + 1} 条）</summary>
            <pre>${esc(c.quote)}</pre>
          </details>`
        )
        .join("");
      area.appendChild(
        card(
          "",
          `<div class="o-title">这是怎么来的</div>
           <div style="font-size:14px;color:var(--fg-muted);line-height:1.7">
             回答来自你车主的公开使用资料，共 ${res.citations.length} 处引用。
           </div>
           ${details}`
        )
      );
    }

    // ---- deep link（车控边界）----
    if (res.deep_link) {
      area.appendChild(
        card(
          "",
          `<a class="o-link" href="${esc(res.deep_link)}">在车控页面查看</a>
           <div class="o-link-note">这会跳转到车联网系统。本助手只回答问题，不会直接操作你的车。</div>`
        )
      );
    }

    // ---- 降级 ----
    if (res.degraded) {
      area.appendChild(
        card(
          "",
          `<div class="o-title">提示</div>
           <div class="o-body" style="font-size:14px;color:var(--warn)">
             服务暂时有些不稳定，回答可能不够完整。
           </div>`
        )
      );
    }

    area.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function card(cls, html) {
    const div = document.createElement("div");
    div.className = "ocard" + (cls ? " " + cls : "");
    div.innerHTML = html;
    return div;
  }

  /* ============================ 语音输入 ============================ */

  function setupMic() {
    const btn = $("#mic-btn");
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!SR) {
      btn.style.display = "none";
      return;
    }
    const rec = new SR();
    rec.lang = "zh-CN";
    rec.interimResults = false;
    rec.maxAlternatives = 1;

    rec.onstart = () => btn.classList.add("recording");
    rec.onend = () => btn.classList.remove("recording");
    rec.onerror = () => {
      btn.classList.remove("recording");
      toast("语音识别不可用 —— 请改用键盘输入", true);
    };
    rec.onresult = (ev) => {
      const text = ev.results[0][0].transcript;
      $("#query").value = text;
      ask(text);
    };

    btn.addEventListener("click", () => {
      try {
        rec.start();
      } catch (e) {
        toast("语音识别启动失败：" + e.message, true);
      }
    });
  }

  /* ============================ 身份切换 ============================ */

  function renderIdentity() {
    const cur = VNOKH.getActor();
    $("#actor-list").innerHTML = VNOKH.ACTOR_PRESETS.map(
      (p) =>
        `<button data-actor="${esc(p.value)}" class="${
          p.value === cur ? "current" : ""
        }">${esc(p.label)}</button>`
    ).join("");
    $$("#actor-list button").forEach((b) => {
      b.addEventListener("click", () => {
        VNOKH.setActor(b.getAttribute("data-actor"));
        location.reload();
      });
    });
  }

  /* ============================ 绑定 ============================ */

  function bind() {
    $("#ask-btn").addEventListener("click", () => ask());
    $("#query").addEventListener("keydown", (e) => {
      if (e.key === "Enter") ask();
    });

    $$(".ochip[data-q]").forEach((c) => {
      c.addEventListener("click", () => {
        $("#query").value = c.getAttribute("data-q");
        ask();
      });
    });

    $("#identity-btn").addEventListener("click", () => {
      $("#identity-panel").classList.remove("hidden");
    });
    $("#identity-close").addEventListener("click", () => {
      $("#identity-panel").classList.add("hidden");
    });
    $("#identity-panel").addEventListener("click", (ev) => {
      if (ev.target.id === "identity-panel") {
        $("#identity-panel").classList.add("hidden");
      }
    });

    // 车主默认身份
    if (!localStorage.getItem("vnokh.actor")) VNOKH.setActor("owner_1");

    setupMic();
    renderCar();
    renderIdentity();
    $("#identity-btn").textContent = "车主 · " + VNOKH.getActor();
  }

  bind();
})();
