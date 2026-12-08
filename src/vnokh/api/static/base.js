/* ==========================================================================
   VNOKH 前端共享脚本
   --------------------------------------------------------------------------
   零依赖：原生 fetch + 原生 DOM。共享部分放这里，各页面只写自己的逻辑。

   **身份注入**：所有请求都带 ``X-Actor-Id`` 头 ——
   服务端按前缀映射角色（aftersales_ / cs_ / owner_ / kgadmin_ / tech_）。
   身份**只存在于服务端**，前端不传角色、不传密级（PRD 2.3 L1 身份层）。

   **错误处理**：后端 4xx/5xx 的 ``detail`` 可能是字符串也可能是
   pydantic 的错误数组 —— 这里统一抽成人可读文本，不让页面崩。
   ========================================================================== */

const VNOKH = (() => {

  /* ---------------- 身份 ---------------- */

  const ACTOR_KEY = "vnokh.actor";

  function getActor() {
    return localStorage.getItem(ACTOR_KEY) || "aftersales_1";
  }

  function setActor(actor) {
    localStorage.setItem(ACTOR_KEY, actor);
  }

  /** 身份预设 —— 对应服务端 `_principal_from_header` 的前缀规则。 */
  const ACTOR_PRESETS = [
    { value: "aftersales_1", label: "售后工程师（密级上限 L2）" },
    { value: "cs_1",         label: "客服坐席（密级上限 L1）" },
    { value: "owner_1",      label: "车主（仅 L0 公开，看不到召回/TSB）" },
    { value: "kgadmin_1",    label: "知识图谱管理员（L2）" },
    { value: "tech_1",       label: "4S 技师（L2）" },
  ];

  /* ---------------- HTTP ---------------- */

  /** 从 FastAPI 的错误响应里抽出人可读文本。 */
  function extractError(payload, status) {
    const detail = payload && payload.detail;
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail)) {
      // pydantic 校验错误数组
      return detail
        .map((d) => {
          const loc = Array.isArray(d.loc) ? d.loc.join(".") : "";
          return loc ? `${loc}: ${d.msg}` : d.msg;
        })
        .join("; ");
    }
    if (detail && typeof detail === "object") {
      if (detail.reason) return String(detail.reason);
      if (detail.message) return String(detail.message);
    }
    return `HTTP ${status}`;
  }

  /**
   * 统一的 fetch 封装。
   * - 自动带身份头；
   * - 非 2xx 抛 Error（消息取自后端 detail）；
   * - JSON 解析失败给出明确错误（而不是 undefined）。
   */
  async function api(path, options = {}) {
    const opts = Object.assign({ headers: {} }, options);
    opts.headers = Object.assign(
      { "X-Actor-Id": getActor() },
      options.headers || {}
    );
    if (opts.body && typeof opts.body !== "string") {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(opts.body);
    }
    let resp;
    try {
      resp = await fetch(path, opts);
    } catch (e) {
      throw new Error(`网络请求失败：${e.message}`);
    }
    const text = await resp.text();
    let data = null;
    if (text) {
      try {
        data = JSON.parse(text);
      } catch (e) {
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        throw new Error("响应不是合法 JSON");
      }
    }
    if (!resp.ok) throw new Error(extractError(data, resp.status));
    return data;
  }

  const apiGet = (path) => api(path);
  const apiPost = (path, body) => api(path, { method: "POST", body });
  const apiDelete = (path) => api(path, { method: "DELETE" });

  /* ---------------- DOM ---------------- */

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  function el(tag, attrs = {}, children = []) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined) continue;
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k === "html") node.innerHTML = v;
      else if (k.startsWith("on") && typeof v === "function") {
        node.addEventListener(k.slice(2).toLowerCase(), v);
      } else node.setAttribute(k, v);
    }
    for (const c of [].concat(children)) {
      if (c === null || c === undefined) continue;
      node.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    }
    return node;
  }

  /** 转义为 HTML 文本（所有插值都要过这里 —— 防 XSS）。 */
  function esc(s) {
    if (s === null || s === undefined) return "";
    return String(s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function clear(node) {
    while (node && node.firstChild) node.removeChild(node.firstChild);
    return node;
  }

  function show(node) { if (node) node.classList.remove("hidden"); }
  function hide(node) { if (node) node.classList.add("hidden"); }

  function toggle(node, visible) {
    if (!node) return;
    node.classList.toggle("hidden", !visible);
  }

  /* ---------------- 提示 ---------------- */

  let toastTimer = null;

  function toast(message, isError = false) {
    const node = $("#toast");
    if (!node) {
      console.log(isError ? "[错误]" : "[提示]", message);
      return;
    }
    node.textContent = message;
    node.classList.toggle("error", !!isError);
    node.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => node.classList.add("hidden"), isError ? 5200 : 2600);
  }

  /* ---------------- 格式化 ---------------- */

  function fmtTime(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    const p = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ` +
           `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  }

  function fmtNum(n, digits = 3) {
    if (n === null || n === undefined || Number.isNaN(n)) return "—";
    return Number(n).toFixed(digits);
  }

  /** 错误码 → 人话（PRD 的三类拒答 + 常见错误）。 */
  const ERROR_TEXT = {
    "4001": "构型未锁定 —— 需先确认车型年款",
    "4031": "无权访问该构型的知识内容",
    "4290": "触发限流 —— 请稍后重试",
    "5002": "出口网关拦截 —— 缺少效力声明或溯源",
    "5003": "触发即时危险中断",
    "5031": "知识库未就绪",
  };

  function errorText(code) {
    if (!code) return null;
    return ERROR_TEXT[code] || `错误码 ${code}`;
  }

  /** 边类型 → 中文 + CSS 类（全局一致的着色语义）。 */
  const EDGE_CLASS = { fact: "fact", inferred: "inferred", temporal: "temporal" };
  const EDGE_TEXT = {
    fact: "事实边（原文锚定）",
    inferred: "推断边（不可作依据）",
    temporal: "时效边",
  };

  /* ---------------- 术语清洗 ---------------- */

  /**
   * 去掉答案正文里的**内部引用标记**（形如 ``[tsb-brake-v1-0001]``）。
   *
   * 为什么要洗：上下文装配时会给每段原文加 ``[chunk_uid]`` 前缀
   * （见 ``Orchestrator._assemble``），模型会把这一段一起复述出来。
   * 对工程师来说 chunk_uid 是有用的溯源线索；
   * 但对**车主 / 客服坐席**来说它是纯内部术语（FR-9 要求零术语）——
   * 出现 "[tsb-brake-v1-0001] 故障码 P0300 表示…" 这种话，
   * 等于把内部文档 ID 直接甩给最终用户。
   *
   * 引用出处仍在右侧「来源核对」里按条目列明，不必混在正文里。
   */
  function stripChunkMarkers(text) {
    if (!text) return "";
    return String(text)
      .replace(/^\s*\[[^\]\n]{1,64}\]\s*/gm, "")   // 行首标记
      .replace(/\s*\[[^\]\n]{1,64}\]\s*/g, " ")     // 行中标记
      .replace(/[ \t]{2,}/g, " ")
      .trim();
  }

  function edgeBadge(type) {
    const t = EDGE_CLASS[type] || "";
    return `<span class="badge ${t}">${esc(type)}</span>`;
  }

  /* ---------------- 身份选择器（各页面顶栏共用） ---------------- */

  /**
   * 把身份输入框接到本地存储。
   * 切换身份后**必须重载** —— 后端按前缀映射角色，
   * 不同角色的可见范围是服务端判定的，前端缓存的数据要作废。
   */
  function bindActor(inputId, onChange) {
    const input = document.getElementById(inputId);
    if (!input) return;
    input.value = getActor();
    input.addEventListener("change", () => {
      const v = input.value.trim();
      if (!v) { input.value = getActor(); return; }
      setActor(v);
      if (onChange) onChange(v);
    });
  }

  /** 读当前构型六元组（各工作台共用）。 */
  function readVariant(prefix) {
    const g = (id) => {
      const n = document.getElementById(prefix + id);
      return n ? n.value.trim() : "";
    };
    const yearRaw = g("Year");
    return {
      brand: g("Brand"),
      model: g("Model"),
      model_year: yearRaw ? parseInt(yearRaw, 10) : 0,
      variant: g("Variant"),
      powertrain: g("Powertrain"),
      market: g("Market"),
    };
  }

  function variantFilled(v) {
    return !!(v.brand && v.model && v.model_year && v.variant && v.powertrain && v.market);
  }

  /**
   * 构型级联选择器（第 12 章：给可点选项）。
   * prefix 如 ``v-`` / ``t-``，对应 Brand/Model/Year/Variant/Powertrain/Market。
   */
  async function bindCascadeVariant(prefix, defaults) {
    const ids = ["Brand", "Model", "Year", "Variant", "Powertrain", "Market"];
    const nodes = {};
    ids.forEach((k) => {
      nodes[k] = document.getElementById(prefix + k);
    });
    if (!nodes.Brand) return;

    function fillSelect(node, options, selected) {
      if (!node) return;
      const cur = selected || node.value;
      node.innerHTML = (options || [])
        .map(
          (o) =>
            `<option value="${esc(String(o))}"${
              String(o) === String(cur) ? " selected" : ""
            }>${esc(String(o))}</option>`
        )
        .join("");
      if (!node.value && options && options.length) node.value = options[0];
    }

    async function load(level) {
      const brand = nodes.Brand.value || "";
      const model = nodes.Model.value || "";
      const year = nodes.Year.value || "";
      const variant = nodes.Variant.value || "";
      const params = new URLSearchParams();
      if (level !== "brand" && brand) params.set("brand", brand);
      if ((level === "model_year" || level === "variant" || level === "power") && model) {
        params.set("model", model);
      }
      if ((level === "variant" || level === "power") && year) {
        params.set("model_year", year);
      }
      if (level === "power" && variant) params.set("variant", variant);

      // 逐步请求：先品牌，再车型……
      if (level === "brand") {
        const data = await apiGet("/v1/variants/catalog");
        fillSelect(nodes.Brand, data.options, (defaults && defaults.brand) || "星河");
        return load("model");
      }
      if (level === "model") {
        const data = await apiGet(
          `/v1/variants/catalog?brand=${encodeURIComponent(nodes.Brand.value)}`
        );
        fillSelect(nodes.Model, data.options, (defaults && defaults.model) || "X5");
        return load("model_year");
      }
      if (level === "model_year") {
        const data = await apiGet(
          `/v1/variants/catalog?brand=${encodeURIComponent(nodes.Brand.value)}&model=${encodeURIComponent(nodes.Model.value)}`
        );
        fillSelect(nodes.Year, data.options, (defaults && defaults.year) || "2022");
        return load("variant");
      }
      if (level === "variant") {
        const data = await apiGet(
          `/v1/variants/catalog?brand=${encodeURIComponent(nodes.Brand.value)}&model=${encodeURIComponent(nodes.Model.value)}&model_year=${encodeURIComponent(nodes.Year.value)}`
        );
        fillSelect(nodes.Variant, data.options, (defaults && defaults.variant) || "旗舰版");
        return load("power");
      }
      if (level === "power") {
        const data = await apiGet(
          `/v1/variants/catalog?brand=${encodeURIComponent(nodes.Brand.value)}&model=${encodeURIComponent(nodes.Model.value)}&model_year=${encodeURIComponent(nodes.Year.value)}&variant=${encodeURIComponent(nodes.Variant.value)}`
        );
        fillSelect(
          nodes.Powertrain,
          data.powertrains || [],
          (defaults && defaults.powertrain) || "纯电"
        );
        fillSelect(
          nodes.Market,
          data.markets || [],
          (defaults && defaults.market) || "CN"
        );
      }
    }

    nodes.Brand.addEventListener("change", () => load("model"));
    nodes.Model.addEventListener("change", () => load("model_year"));
    nodes.Year.addEventListener("change", () => load("variant"));
    nodes.Variant.addEventListener("change", () => load("power"));
    await load("brand");
  }

  return {
    getActor, setActor, ACTOR_PRESETS,
    api, apiGet, apiPost, apiDelete,
    $, $$, el, esc, clear, show, hide, toggle,
    toast, fmtTime, fmtNum, errorText, edgeBadge, EDGE_TEXT, EDGE_CLASS,
    stripChunkMarkers,
    bindActor, readVariant, variantFilled, bindCascadeVariant,
  };
})();
