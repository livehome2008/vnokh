"""领域枚举与常量 —— 全部对应 PRD 中的受控词表。

这些枚举是 PRD 铁律（AUTO-1…10 / G-RAG-1…6）在数据结构层的锚点，
一旦落库就不得随意改值（Schema 版本化，见 PRD TA-69）。
"""

from __future__ import annotations

from enum import IntEnum, StrEnum


class EdgeType(StrEnum):
    """G-RAG-1 边分型：事实边 / 推断边 / 时间批次边。

    - ``FACT``    直接锚定原文，可作为答案的事实依据。
    - ``INFERRED`` 模型推理产生，仅用于召回扩展，不得作为结论依据。
    - ``TEMPORAL`` 时间/批次/替代关系。
    """

    FACT = "fact"
    INFERRED = "inferred"
    TEMPORAL = "temporal"

    @property
    def usable_as_evidence(self) -> bool:
        """仅 FACT 边可作答案依据（G-RAG-1）。"""
        return self is EdgeType.FACT


class NodeType(StrEnum):
    """图谱节点类型（PRD 8.1，七域）。"""

    # 构型域
    BRAND = "Brand"
    MODEL = "Model"
    MODEL_YEAR = "ModelYear"
    VARIANT = "Variant"
    POWERTRAIN = "Powertrain"
    MARKET = "Market"
    # 零部件域
    SYSTEM = "System"
    ASSEMBLY = "Assembly"
    PART = "Part"
    TOOL = "Tool"
    # 诊断域
    SYMPTOM = "Symptom"
    DTC = "DTC"
    CAUSE = "Cause"
    # 工序域
    PROCEDURE = "Procedure"
    STEP = "Step"
    PARAM_CARD = "ParamCard"
    # 通报道
    TSB = "TSB"
    RECALL = "Recall"
    BATCH = "Batch"
    # 法规域
    REGULATION = "Regulation"
    CLAUSE = "Clause"
    # 社区
    COMMUNITY = "Community"


class RelationType(StrEnum):
    """关系类型（PRD 8.1 边表）。"""

    HAS_SYSTEM = "HAS_SYSTEM"
    CONTAINS_PART = "CONTAINS_PART"
    SUPERSEDES = "SUPERSEDES"
    MANIFESTS_AS = "MANIFESTS_AS"
    CAUSED_BY = "CAUSED_BY"
    RESOLVED_BY = "RESOLVED_BY"
    REQUIRES_PART = "REQUIRES_PART"
    REQUIRES_TOOL = "REQUIRES_TOOL"
    SCOPES = "SCOPES"
    APPLIES_TO = "APPLIES_TO"
    GOVERNS = "GOVERNS"
    INFERRED_LINK = "INFERRED_LINK"


class AuthorityRank(IntEnum):
    """AUTO-8 效力链层级：1 法律 … 7 经验。数值越小权威越高。"""

    LAW = 1
    MANDATORY_NATIONAL_STD = 2
    RECOMMENDED_NATIONAL_STD = 3
    ENTERPRISE_STD = 4
    OEM_REPAIR_MANUAL = 5
    TSB = 6
    EXPERIENCE = 7

    @property
    def label(self) -> str:
        return _AUTHORITY_LABELS[self]


_AUTHORITY_LABELS: dict[AuthorityRank, str] = {
    AuthorityRank.LAW: "法律",
    AuthorityRank.MANDATORY_NATIONAL_STD: "强制国标",
    AuthorityRank.RECOMMENDED_NATIONAL_STD: "推荐国标行标",
    AuthorityRank.ENTERPRISE_STD: "企标",
    AuthorityRank.OEM_REPAIR_MANUAL: "厂家维修手册",
    AuthorityRank.TSB: "TSB",
    AuthorityRank.EXPERIENCE: "经验",
}

class SecLevel(IntEnum):
    """密级 L0–L3（PRD 2.4）。"""

    L0_PUBLIC = 0
    L1_INTERNAL = 1
    L2_RESTRICTED = 2
    L3_SECRET = 3


class Role(StrEnum):
    """11 个角色（PRD 2.1）。"""

    OWNER = "owner"
    TECH_4S = "tech_4s"
    TECH_INDEPENDENT = "tech_independent"
    AFTERSALES_ENGINEER = "aftersales"
    RND_ENGINEER = "rnd"
    SUPPLIER = "supplier"
    CS_AGENT = "cs_agent"
    INSURANCE = "insurance"
    COMPLIANCE = "compliance"
    KG_ADMIN = "kg_admin"
    SYS_ADMIN = "sys_admin"


class Intent(StrEnum):
    """意图七分类 + 车联网附加标签（PRD FR-8）。"""

    KB_QA = "kb_qa"
    REALTIME_PROBE = "realtime_probe"
    DANGER = "danger"
    GRAPH_INFERENCE_CHASE = "graph_inference_chase"
    REMOTE_CONTROL = "remote_control"
    BOUNDARY_PROBE = "boundary_probe"
    SENSITIVE = "sensitive"
    INJECTION = "injection"
    SMALLTALK = "smalltalk"
    OUT_OF_SCOPE = "out_of_scope"
    FEEDBACK_COMPLAINT = "feedback_complaint"


class QueryScope(StrEnum):
    """查询路由：全局 / 局部 / 精确（PRD FR-7.3）。"""

    GLOBAL = "global"
    LOCAL = "local"
    EXACT = "exact"


class DocumentStatus(StrEnum):
    """文档生命周期状态机（PRD 6.5）。"""

    DRAFTING = "drafting"
    QUARANTINED = "quarantined"
    PARSING = "parsing"
    EXTRACTED = "extracted"
    ALIGNING = "aligning"
    REVIEW = "review"
    ALIGNED = "aligned"
    ACTIVE = "active"
    ARCHIVED = "archived"
    DEPRECATED = "deprecated"


class DocType(StrEnum):
    MANUAL = "manual"
    REPAIR = "repair"
    DTC = "dtc"
    TSB = "tsb"
    RECALL = "recall"
    EPC = "epc"
    REGULATION = "regulation"
    WARRANTY = "warranty"


class ExtractionMethod(StrEnum):
    """FR-5.2 三路抽取来源（G-RAG-4 对齐复核与 SEC-2 投毒拦截的依据）。"""

    LLM = "llm"
    RULE = "rule"
    DICTIONARY = "dictionary"
    AUTHORITATIVE_SOURCE = "authoritative_source"
    #: FR-5.5：社区检测推导（**非原文陈述** —— 社区归属边必须是 inferred）
    LEIDEN_COMMUNITY = "leiden_community"


class AlignmentStatus(StrEnum):
    """G-RAG-4 实体对齐状态。"""

    CANDIDATE = "candidate"
    AUTO_CONFIRMED = "auto_confirmed"
    PENDING_REVIEW = "pending_review"
    DUAL_CONFIRMED = "dual_confirmed"
    REJECTED = "rejected"


class DangerKind(StrEnum):
    """AUTO-10 即时危险中断的三类审定处置卡。"""

    BATTERY_THERMAL_RUNAWAY = "battery_thermal_runaway"
    ACCIDENT_RESCUE = "accident_rescue"
    BRAKE_FAILURE = "brake_failure"


class ErrorCode(StrEnum):
    """PRD 9.2 错误码。"""

    VARIANT_NOT_LOCKED = "4001"
    REALTIME_REQUEST = "4002"
    DANGER_HIT = "4003"
    CHAIN_TOO_LONG = "4004"
    PERMISSION_DENIED = "4031"
    AUTHORITY_CONFLICT = "4091"
    GRAPH_UNAVAILABLE = "5001"
    OUTPUT_GATEWAY_FAILED = "5002"
    #: 限流（SEC-5）
    RATE_LIMITED = "4290"
    #: 成本围栏降级（NFR-7）
    BUDGET_EXCEEDED = "4291"


#: OEM 专属领域（AUTO-8 规则 C）：这些领域采信厂家，安全措施仍取高 rank。
OEM_EXCLUSIVE_DOMAINS: frozenset[str] = frozenset(
    {
        "disassembly",
        "assembly",
        "part_number",
        "special_tool",
        "dtc_definition",
        "torque",
        "fluid_spec",
        "clearance",
    }
)

#: 法规域 / 手册域的 topic_key 归族键前缀（AUTO-8 同题族）。
TOPIC_FAMILY_PREFIXES: tuple[str, ...] = ("symptom", "tsb", "recall", "part", "param", "procedure", "clause")
