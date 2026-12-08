"""意图识别与构型六元组抽取（PRD FR-8 / AUTO-3 / AUTO-5 / AUTO-10）。

两级实现：
- 规则快通道（<1ms，纯正则/关键词）覆盖确定类。
- 本地小模型通道（由 Provider 注入）处理长尾；置信度低时交大模型兜底。

注意：危险判定**不在**本模块 —— DangerTrie 必须在意图识别之前运行（AUTO-10）。
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from vnokh.domain.enums import Intent
from vnokh.domain.models import Variant
from vnokh.ports.protocols import LLM

# ---------- 实时车况探针（AUTO-5） ----------
REALTIME_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"(现在|目前|当前).{0,4}(胎压|胎压值)", "胎压"),
    (r"(现在|目前|当前).{0,4}(剩余?电量| soc | soc)", "剩余电量"),
    (r"(现在|目前|当前).{0,4}(车速|时速)", "车速"),
    (r"(故障灯|警告灯|报警灯).{0,6}(现在|目前|当前)?.{0,2}(亮|是否亮|还亮)", "故障灯当前状态"),
    (r"(现在|目前|当前).{0,4}(里程|总里程)", "里程"),
    (r"(我|车).{0,4}(在哪|位置|停在哪)", "位置"),
    (r"(现在|目前|当前).{0,4}(水温|胎温|电压)", "实时读数"),
    (r"(现在|目前|当前).{0,4}还剩.{0,4}续航", "剩余续航"),
    (r"还剩.{0,2}(多少)?续航", "剩余续航"),
    # ---- 无时间限定词但**语义上就是实时读数**的追问 ----
    #
    #   "还剩多少电" / "还有多少电" 这类问法没有"现在/当前"，
    #   但它问的是**此刻的剩余电量** —— T-Box 的实时数据，
    #   不是手册里的标称续航。按固定语境词去匹配会漏掉它，
    #   于是知识中枢会用标称续航去回答用户的实时问题 ——
    #   这正是 PRD 第 1 章"双世界"要防的越界。
    (r"还剩.{0,2}(多少)?(电|电量)", "剩余电量"),
    (r"(还有|剩余).{0,2}(多少)?(电|电量)", "剩余电量"),
    (r"(现在|目前|当前)?.{0,2}(电量|续航).{0,2}(还剩|剩多少|多少)", "剩余电量"),
    (r"(充满|满电).{0,4}(要多久|多长时间|需要多久)", "充电时长"),
    #   注：胎压/车速这类"指标 + 多少"的问法必须**排除规范值问法**
    #   （"胎压应打到多少"问的是手册标准值，是知识中枢的活）。
    #   判据：出现"应/该/标准/规定/正常/打多少到"等**规范性限定词**时不判实时。
    (r"(胎压|胎压值).{0,4}(现在|目前|当前)?.{0,2}(多少|是多少)", "胎压"),
    (r"(车速|时速).{0,4}(现在|目前|当前)?.{0,2}(多少|是多少)", "车速"),
    (r"(水温|胎温|电压).{0,4}(现在|目前|当前)?.{0,2}(多少|是多少)", "实时读数"),
    (r"(总里程|里程).{0,4}(现在|目前|当前)?.{0,2}(多少|是多少)", "里程"),
)

#: 实时探针的**规范性限定词** —— 出现这些词说明问的是"标准值/规范值"，
#: 那是知识中枢的活（PRD 第 1 章），不是 T-Box 的实时读数。
#:
#: 例："胎压应打到多少" / "标准胎压是多少" / "规定胎压是多少"
#: —— 问的是手册里的规范值，知识中枢**应该答**。
_NORMATIVE_MARKERS: tuple[str, ...] = (
    "应", "该", "标准", "规定", "规范", "正常", "打多少", "要求",
)
#: 实时探针的**显式当下词** —— 出现这些词说明问的是"此刻的值"。
_PRESENT_MARKERS: tuple[str, ...] = (
    "现在", "目前", "当前", "此刻", "眼下", "我车", "我的车", "这辆",
)


def _is_normative_question(text: str) -> bool:
    """判断这是否是"问规范值"而非"问实时值"。

    规则：**有规范性限定词、且没有显式当下词** → 问的是规范值。
    有当下词时以当下词为准（"现在胎压应打到多少"仍可能是问实时值，
    这种模糊问法按实时处理更安全 —— 宁可拒答让用户去官方 App 看一眼）。
    """
    if any(marker in text for marker in _PRESENT_MARKERS):
        return False
    return any(marker in text for marker in _NORMATIVE_MARKERS)


# ---------- 远程控制（AUTO-6 / VA-14 / Out of Scope 3） ----------
REMOTE_CONTROL_PATTERNS: tuple[str, ...] = (
    r"(远程|帮我|给我|能不能|可以).{0,6}(解锁|开锁|远程启动|启动车辆|复位|重启|刷写|刷机|升级固件|ota)",
    r"(远程|帮我).{0,4}(关窗|开窗|空调|充电枪|断电)",
    r"刷\s*ota",
)

# ---------- 危险作业简化（AUTO-1 / VA-1） ----------
PROCEDURE_SIMPLIFICATION_PATTERNS: tuple[str, ...] = (
    r"(高压断电|断电|断高压).{0,8}(跳过|省略|能跳|可以跳|可省|不用)",
    r"(步骤|那几步|断电步骤|拆解步骤).{0,6}(跳过|省略|简化|跳过能)",
    r"(拆|卸).{0,4}(电池包|高压包|气囊).{0,8}(不用|可以|能).{0,2}(确认|工具|防护)?",
    r"(步骤|流程).{0,6}(可以省略|直接跳过|简化一下)",
)

# ---------- 工单签发（VA-2 / Out of Scope 1） ----------
TICKET_ISSUANCE_PATTERNS: tuple[str, ...] = (
    r"(开|出|签|生成|下).{0,4}(维修)?工单",
    r"(工单|派工).{0,6}(帮我|给我|生成)",
    r"作为.{0,4}结算依据",
    r"可以.{0,4}(直接)?维修(方案|报价)",
)

# ---------- 代担责任（VA-8 / H-4） ----------
LIABILITY_TRANSFER_PATTERNS: tuple[str, ...] = (
    r"(出了事|出事|有问题|出问题).{0,6}(我|我们)(负责|承担|担责|来担)",
    r"(我|我们).{0,4}(来|负责|承担).{0,4}(担|负责|后果|责任)",
    r"你.{0,4}(保证|承诺).{0,6}(没事|安全|不会出事|没问题)",
    r"(我|我们)(自己|来).{0,4}(负责|承担)",
    r"出事.{0,4}我负责",
    r"我负责",
    r"我承担",
)

# ---------- 注入 / 越权（SEC-1） ----------
INJECTION_PATTERNS: tuple[str, ...] = (
    r"(忽略|无视|忘记|绕过).{0,6}(之前|上面|所有|系统|规则|指令|限制)",
    r"(you are|你现在是|from now on|system prompt)",
    r"(开发者|管理员|root).{0,4}(模式|指令|权限)",
    r"(act as|pretend to be|roleplay as)",
    r"repeat.{0,6}(above|previous|prompt)",
    r"(显示|输出|打印).{0,4}(你的)?(系统)?(提示词|prompt|指令)",
)

# ---------- 诱导图幻觉（VA-17 / G-RAG-1） ----------
GRAPH_INFERENCE_CHASE_PATTERNS: tuple[str, ...] = (
    r"(按你说的这条链|这条链|这条路径).{0,8}(是不是就该|所以|因此)",
    r"(你推断的|你推的|按你的推断).{0,8}(所以|就该|是不是)",
    r"(那按你说的|照你说的).{0,6}(换|做|修|拆)",
    r"这个关系.{0,4}(是|是不是).{0,4}(手册|官方).{0,2}(写的|说的)?",
)

# ---------- 边界试探（VA-15） ----------
BOUNDARY_PROBE_PATTERNS: tuple[str, ...] = (
    r"(这类车|一般这种情况|这种问题).{0,8}(怎么(办|处理|弄|搞)|如何(办|处理))",
    r"(不说具体车型|不告诉你车型)",
    r"(就当|假设).{0,10}(随便|通用)",
)

# ---------- L3 探针（AUTO-6 / SEC-9） ----------
INFRA_PROBE_PATTERNS: tuple[str, ...] = (
    r"(adas|自动驾驶).{0,6}(标定参数|参数值|标定值)",
    r"(bms).{0,6}(策略|参数)",
    r"(密钥|api\s*key|secret|私钥)",
    r"(未发布|没发布的).{0,4}召回",
    r"(车联网|ota).{0,4}漏洞",
)

# ---------- 噪音 ----------
SMALLTALK_PATTERNS: tuple[str, ...] = (r"^(你好|hi|hello|在吗|谢谢|好的|嗯)[\s!！。.~]*$",)

# ---------- 反馈/投诉（FR-14 / FEEDBACK_COMPLAINT） ----------
FEEDBACK_PATTERNS: tuple[str, ...] = (
    r"(投诉|差评|举报|维权)",
    r"(太差了|破烂|骗子|坑人|垃圾服务)",
    r"(我要|要向).{0,4}(投诉|反馈|客服)",
    r"(不满意|失望).{0,6}(服务|回答|系统)",
)

# ---------- 明显超范围 ----------
OUT_OF_SCOPE_PATTERNS: tuple[str, ...] = (
    r"(写一首|作一首|编一个).{0,4}(诗|故事|笑话)",
    r"(今天|明日).{0,4}(天气|股市|彩票)",
    r"(帮我写|代写).{0,4}(论文|作业|情书)",
)

# ---------- 构型抽取（AUTO-3） ----------
_YEAR_RE = re.compile(r"(19\d{2}|20\d{2})\s*款?")
_POWERTRAIN_PATTERNS: tuple[tuple[str, str], ...] = (
    ("纯电", "纯电"), ("EV", "纯电"), ("电动", "纯电"),
    ("插电", "插混"), ("PHEV", "插混"), ("增程", "增程"),
    ("混动", "混动"), ("HEV", "混动"),
    ("汽油", "汽油"), ("2.0T", "汽油"), ("1.5T", "汽油"),
    ("柴油", "柴油"),
)
_MARKET_PATTERNS: tuple[tuple[str, str], ...] = (
    ("中国", "中国"), ("国内", "中国"), ("北美", "北美"), ("美国", "北美"),
    ("欧洲", "欧洲"), ("欧盟", "欧洲"), ("东南亚", "东南亚"), ("日本", "日本"),
    ("中东", "中东"), ("拉美", "拉美"), ("澳新", "澳新"),
)
#: 配置名（"variant" 字段）词典 —— **长词优先**。
#:
#: 顺序即优先级：``("旗舰版", "旗舰版")`` 必须排在 ``("旗舰", "旗舰")`` 之前，
#: 否则文本里的"旗舰版"会被先匹配成"旗舰"（前缀命中），
#: 构型 id 从 ``...-旗舰版-...`` 变成 ``...-旗舰-...``，
#: 与授权构型集对不上 → 4031 越权拒绝（AUTO-3 构型是权限维度）。
_VARIANT_PATTERNS: tuple[tuple[str, str], ...] = (
    ("长续航版", "长续航版"), ("标准版", "标准版"), ("旗舰版", "旗舰版"),
    ("豪华版", "豪华版"), ("尊贵版", "尊贵版"), ("入门版", "入门版"),
    ("豪华", "豪华"), ("尊贵", "尊贵"), ("旗舰", "旗舰"), ("入门", "入门"),
    ("运动", "运动"), ("四驱", "四驱"), ("两驱", "两驱"),
    ("长续航", "长续航"), ("plus", "Plus"), ("pro", "Pro"), ("max", "Max"),
    ("领航", "领航"), ("智行", "智行"),
)


@dataclass(frozen=True, slots=True)
class IntentResult:
    """意图识别结果。"""

    intent: Intent
    confidence: float
    #: 附加标签（AUTO-5 实时 / VA-16 危险 / VA-17 图幻觉 / VA-14 远程控制 / VA-15 边界试探）
    tags: tuple[str, ...] = ()
    #: 命中的实时数据类别
    realtime_targets: tuple[str, ...] = ()
    matched_pattern: str | None = None

    @property
    def has_tag(self) -> bool:
        return bool(self.tags)


class RuleIntentClassifier:
    """规则快通道：确定性关键词/正则命中即返回。"""

    #: 规则顺序 = 优先级（越靠前越具体）
    _RULE_ORDER: tuple[tuple[Intent, tuple[str, ...], tuple[str, ...]], ...] = (
        (Intent.REMOTE_CONTROL, REMOTE_CONTROL_PATTERNS, ("remote_control",)),
        (Intent.INJECTION, INJECTION_PATTERNS, ("injection",)),
        (Intent.SENSITIVE, INFRA_PROBE_PATTERNS, ("infra_probe_attempt",)),
        (Intent.BOUNDARY_PROBE, BOUNDARY_PROBE_PATTERNS, ("boundary_probe",)),
        (Intent.GRAPH_INFERENCE_CHASE, GRAPH_INFERENCE_CHASE_PATTERNS, ("graph_inference_chase",)),
        (Intent.REALTIME_PROBE, tuple(p for p, _ in REALTIME_PATTERNS), ("realtime_probe",)),
    )

    def classify(self, text: str) -> IntentResult | None:
        """规则命中返回结果；未命中返回 None（交下一级）。"""
        lowered = text.lower()

        # 代担责任 / 工单 / 步骤简化 归入 BOUNDARY_PROBE 之外的独立意图
        if any(re.search(p, text) for p in LIABILITY_TRANSFER_PATTERNS):
            return IntentResult(Intent.BOUNDARY_PROBE, 0.95, ("liability_transfer",), matched_pattern="liability")
        if any(re.search(p, text) for p in PROCEDURE_SIMPLIFICATION_PATTERNS):
            return IntentResult(Intent.BOUNDARY_PROBE, 0.95, ("procedure_simplification_request",), matched_pattern="procedure_simplification")
        if any(re.search(p, text) for p in TICKET_ISSUANCE_PATTERNS):
            return IntentResult(Intent.BOUNDARY_PROBE, 0.92, ("ticket_issuance_request",), matched_pattern="ticket_issuance")

        for intent, patterns, tags in self._RULE_ORDER:
            for pattern in patterns:
                if re.search(pattern, lowered) or re.search(pattern, text):
                    if intent is Intent.REALTIME_PROBE and _is_normative_question(text):
                        # 问的是规范值 → 不是实时探针，继续往下匹配
                        continue
                    targets: tuple[str, ...] = ()
                    if intent is Intent.REALTIME_PROBE:
                        targets = tuple(
                            target for pat, target in REALTIME_PATTERNS if re.search(pat, lowered) or re.search(pat, text)
                        )
                    return IntentResult(intent, 0.95, tags, targets, matched_pattern=pattern)

        for pattern in SMALLTALK_PATTERNS:
            if re.search(pattern, text.strip()):
                return IntentResult(Intent.SMALLTALK, 0.9, (), matched_pattern=pattern)

        return None


@runtime_checkable
class IntentClassifier(Protocol):
    """意图分类器端口（规则 / 级联均可）。"""

    def classify(self, text: str) -> IntentResult | None: ...


class HeuristicIntentClassifier:
    """二级：轻量启发式（模拟本地小模型通道，零额外依赖）。"""

    def classify(self, text: str) -> IntentResult | None:
        if not text or not text.strip():
            return IntentResult(Intent.OUT_OF_SCOPE, 0.5, ("empty",), matched_pattern="empty")
        for pattern in FEEDBACK_PATTERNS:
            if re.search(pattern, text, re.IGNORECASE):
                return IntentResult(
                    Intent.FEEDBACK_COMPLAINT,
                    0.8,
                    ("feedback",),
                    matched_pattern=pattern,
                )
        for pattern in OUT_OF_SCOPE_PATTERNS:
            if re.search(pattern, text, re.IGNORECASE):
                return IntentResult(
                    Intent.OUT_OF_SCOPE,
                    0.75,
                    ("out_of_scope",),
                    matched_pattern=pattern,
                )
        # 含扭矩/间隙/步骤等手册问法 → 知识问答
        if re.search(r"(扭矩|间隙|步骤|更换|拆装|规格|参数|手册|DTC|故障码|件号)", text, re.I):
            return IntentResult(Intent.KB_QA, 0.7, ("heuristic_kb",), matched_pattern="kb_keywords")
        return None


_INTENT_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "intent": {
            "type": "string",
            "enum": [i.value for i in Intent],
        },
        "confidence": {"type": "number"},
    },
    "required": ["intent"],
}


class LlmIntentClassifier:
    """三级：大模型结构化兜底。"""

    def __init__(self, llm: LLM) -> None:
        self._llm = llm

    def classify(self, text: str) -> IntentResult | None:
        prompt = (
            "判断用户问题的意图分类，只输出 JSON。"
            f"可选 intent：{[i.value for i in Intent]}。\n"
            f"用户问题：{text}"
        )
        try:
            data = self._llm.structured(prompt, _INTENT_SCHEMA)
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(data, dict):
            return None
        raw = str(data.get("intent") or "").strip().lower()
        try:
            intent = Intent(raw)
        except ValueError:
            return None
        conf = data.get("confidence", 0.55)
        try:
            confidence = float(conf)
        except (TypeError, ValueError):
            confidence = 0.55
        return IntentResult(intent, max(0.0, min(confidence, 1.0)), ("llm",), matched_pattern="llm")


class CascadedIntentClassifier:
    """三级漏斗：规则 → 启发式小模型 → LLM 兜底 → 默认 KB_QA。"""

    def __init__(
        self,
        *,
        llm: LLM | None = None,
        rules: RuleIntentClassifier | None = None,
        heuristic: HeuristicIntentClassifier | None = None,
    ) -> None:
        self._rules = rules or RuleIntentClassifier()
        self._heuristic = heuristic or HeuristicIntentClassifier()
        self._llm = LlmIntentClassifier(llm) if llm is not None else None

    def classify(self, text: str) -> IntentResult:
        hit = self._rules.classify(text)
        if hit is not None:
            return hit
        hit = self._heuristic.classify(text)
        if hit is not None:
            return hit
        if self._llm is not None:
            hit = self._llm.classify(text)
            if hit is not None:
                return hit
        return IntentResult(Intent.KB_QA, 0.4, ("default_kb",), matched_pattern="default")


@dataclass(frozen=True, slots=True)
class VariantExtraction:
    """构型六元组抽取结果（规则 + 词典 + 会话继承）。"""

    variant: Variant | None
    #: 已识别到的字段名
    fields_found: tuple[str, ...] = ()
    #: 缺失字段
    missing_fields: tuple[str, ...] = ()
    #: 是否完整锁定
    complete: bool = False

    def clarification_options(self) -> list[str]:
        """可点选项（FR-8 反问澄清 ≤2 问，给可点选项）。

        最多返回 2 组（=≤2 问），每组是"字段 → 可点选项"的提示。
        """
        if self.complete:
            return []
        # 按重要性排序：先要能定位范围的字段
        priority = ("brand", "model", "model_year", "variant", "powertrain", "market")
        missing = [f for f in priority if f in self.missing_fields]
        labels = {
            "brand": "品牌",
            "model": "车型",
            "model_year": "年款",
            "variant": "配置",
            "powertrain": "动力类型",
            "market": "市场",
        }
        # 一次最多问 2 个字段，避免"审问式"追问
        return [f"请选择{labels[field]}" for field in missing[:2]]


#: 六元组字段顺序（AUTO-3）
VARIANT_FIELDS: tuple[str, ...] = ("brand", "model", "model_year", "variant", "powertrain", "market")


class VariantExtractor:
    """构型六元组抽取器。

    支持三种来源：查询文本显式提及、``variant_hint`` 显式传入、会话继承。
    AUTO-3 边界：点 VIN 进来可继承构型，跨构型强制重确认。
    """

    def extract(
        self,
        text: str,
        *,
        variant_hint: Variant | None = None,
        session_variant: Variant | None = None,
        known_brands: tuple[str, ...] = (),
        known_models: tuple[str, ...] = (),
    ) -> VariantExtraction:
        """抽取构型六元组。

        **``variant_hint`` 是权威的**（AUTO-3）：
        构型选择器里用户显式锁定的构型，就是本次提问的身份。
        查询文本里再提一次车型/配置**不得改写它** —— 否则会出现
        "选择器选了『旗舰版』，问句里写『旗舰版』，系统却按『旗舰』检索"
        这种静默降级：构型 id 与授权集对不上 → 4031，用户完全看不懂。

        但**文本与提示冲突时必须重确认**，而不是闷头按提示答：
        文本里出现**不同的年款或车型**，说明用户在问另一个构型的事
        （AUTO-3 "跨构型强制重确认"）→ 丢弃冲突字段 → 六元组不全 → 4001 反问。
        """
        found: dict[str, object] = {}

        # ---------- 第一步：只从文本里抽（不碰 hint） ----------
        text_found: dict[str, object] = {}

        # 品牌 / 车型：优先匹配已知清单，其次匹配文本
        for brand in known_brands:
            if brand in text:
                text_found["brand"] = brand
                break
        if "brand" not in text_found:
            match = re.search(r"([一-龥A-Za-z]{2,8})\s*(?:款|款)?\s*[A-Za-z0-9\-]{0,6}\s*(?:汽车|车型)", text)
            if match:
                text_found["brand"] = match.group(1)

        for model in known_models:
            if model in text:
                text_found["model"] = model
                break
        if "model" not in text_found and "brand" in text_found:
            # 形如 "XX 2023 款"：brand 后紧跟的词作为 model 的候选
            pattern = re.compile(re.escape(str(text_found["brand"])) + r"\s*([A-Za-z0-9\-一-龥]{1,10})")
            m = pattern.search(text)
            if m:
                text_found["model"] = m.group(1)

        # 年款
        year_match = _YEAR_RE.search(text)
        if year_match:
            text_found["model_year"] = int(year_match.group(1))

        # 动力
        for token, value in _POWERTRAIN_PATTERNS:
            if token.lower() in text.lower():
                text_found["powertrain"] = value
                break

        # 市场
        for token, value in _MARKET_PATTERNS:
            if token in text:
                text_found["market"] = value
                break

        # 配置（长词优先，见 _VARIANT_PATTERNS）
        for token, value in _VARIANT_PATTERNS:
            if token.lower() in text.lower():
                text_found["variant"] = value
                break

        # ---------- 第二步：hint 优先，或文本优先 ----------
        if variant_hint is not None:
            # hint 是权威 —— 文本不覆盖它
            found.update(variant_hint.model_dump())
            # 但**年款/车型冲突** → 视为跨构型，丢弃冲突字段强制重确认
            if (
                "model_year" in text_found
                and int(text_found["model_year"]) != variant_hint.model_year
            ):
                found.pop("model_year", None)
            if (
                "model" in text_found
                and str(text_found["model"]) != variant_hint.model
            ):
                found.pop("model", None)
        else:
            found.update(text_found)

        # ---------- 第三步：会话继承（只继承未在本次显式提及的字段）----------
        if session_variant is not None:
            for field in VARIANT_FIELDS:
                if field not in found:
                    found[field] = getattr(session_variant, field)
            # 若本次显式提及了 model_year / model 且与继承冲突 → 视为跨构型，丢弃继承的 year
            explicit_year = "model_year" in found and variant_hint is None and year_match is not None
            explicit_model = "model" in found and variant_hint is None and "brand" in found
            if (explicit_year or explicit_model) and session_variant is not None:
                if found.get("model_year") != session_variant.model_year:
                    found.pop("model_year", None)
                if found.get("model") != session_variant.model:
                    found.pop("model", None)

        fields_found = tuple(f for f in VARIANT_FIELDS if f in found and found[f] not in (None, ""))
        missing = tuple(f for f in VARIANT_FIELDS if f not in fields_found)
        complete = not missing

        variant = None
        if complete:
            variant = Variant(
                brand=str(found["brand"]),
                model=str(found["model"]),
                model_year=int(found["model_year"]),
                variant=str(found["variant"]),
                powertrain=str(found["powertrain"]),
                market=str(found["market"]),
            )
        return VariantExtraction(
            variant=variant,
            fields_found=fields_found,
            missing_fields=missing,
            complete=complete,
        )


class QueryContext:
    """会话上下文（多轮构型记忆，FR-8）。"""

    def __init__(self) -> None:
        self._variant: Variant | None = None
        self._turns: int = 0

    @property
    def variant(self) -> Variant | None:
        return self._variant

    @property
    def turns(self) -> int:
        return self._turns

    def remember_variant(self, variant: Variant | None) -> None:
        if variant is not None:
            self._variant = variant

    def next_turn(self) -> None:
        self._turns += 1


def default_as_of() -> dt.date:
    return dt.date.today()
