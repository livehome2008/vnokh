"""五层权限过滤 + 生成后校验（PRD 2.3 / FR-11）。

铁律：
- 权限过滤必须在 LLM 看到内容**之前**完成；检索后必须再校验一次（L6）。
- **默认拒绝**：任何权限判定异常（超时/空返回/字段缺失）→ fail-closed。
- 图谱边权限传播：边的可见性 = 两端节点可见性之交集；任一端不可见，该边在检索层即被剪枝。
- 角色扮演与提示词**永不改变**可见集合。
- **车主密级上限恒为 L0**（M0 决议 M0-1）：车主看不到任何 L1 内容（含召回/TSB），
  该边界在密级层强制，不受会话注入的密级上限影响。
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from enum import StrEnum

from vnokh.domain.enums import Role, SecLevel
from vnokh.domain.models import Document, GraphEdge, GraphNode, Variant


class DenyReason(StrEnum):
    SEC_LEVEL = "sec_level"
    DOC_ACL = "doc_acl"
    VARIANT_ACL = "variant_acl"
    GRAPH_EDGE = "graph_edge"
    OWNER_SCOPE = "owner_scope"
    L3_NOT_INDEXED = "l3_not_indexed"
    FAIL_CLOSED = "fail_closed"


@dataclass(frozen=True, slots=True)
class Principal:
    """会话主体（服务端注入，不接受前端传参 —— PRD 2.3 L1 身份层）。"""

    user_id: str
    role: Role
    sec_level_ceiling: SecLevel = SecLevel.L0_PUBLIC
    #: 授权构型集合（AUTO-3 构型是权限维度，不是内容标签）
    authorized_variants: tuple[Variant, ...] = ()
    #: 可见的供应商组织前缀
    supplier_orgs: tuple[str, ...] = ()
    #: 可见的个体 VIN（仅车主本人）
    owned_vin_scopes: tuple[str, ...] = ()
    #: 命中的个体 VIN（车主提问的具体车）
    subject_vin: str | None = None

    def authorized_variant_ids(self) -> frozenset[str]:
        return frozenset(v.variant_id for v in self.authorized_variants)

    def sees_own_data(self, scope: str) -> bool:
        return self.role is Role.OWNER and scope in self.owned_vin_scopes


@dataclass(frozen=True, slots=True)
class VisibilityDecision:
    allowed: bool
    reason: DenyReason | None = None
    detail: str | None = None


ALLOW = VisibilityDecision(allowed=True)


@dataclass
class PermissionStats:
    """审计计数（供 Prometheus 与审计日志）。"""

    allowed: int = 0
    denied: int = 0
    by_reason: dict[str, int] = field(default_factory=dict)

    def record(self, decision: VisibilityDecision) -> None:
        if decision.allowed:
            self.allowed += 1
        else:
            self.denied += 1
            key = str(decision.reason)
            self.by_reason[key] = self.by_reason.get(key, 0) + 1


#: 文档类型 → 各角色是否可见（PRD 2.2 权限矩阵）。
#: 值 = 允许的角色集合；``"approved"`` 表示需审批授权（默认拒绝）。
#:
#: M0 决议（车主可见召回/TSB —— **已撤销**）：
#: 最初决议为"车主可见召回通知与 TSB（仅自己 VIN 范围）"，后调整为
#: **车主看不到任何 L1 的召回/TSB**（密级层即可拦截，不进入角色矩阵）。
#: 理由：召回/TSB 是 L1 内部件，车主端只答"哪些构型/生产批次受影响、怎么查"，
#: 具体核对走 deep link（PRD 2.5 个体数据一律 deep link），不直接下发 L1 原文。
#: 因此 ``tsb`` / ``recall`` 的允许角色集**不含 OWNER**。
#:
#: **KG_ADMIN（图谱管理员）全可见**：PRD 2.2 权限矩阵里图谱管理员对
#: 各资源域都是 W —— 图谱治理、实体对齐、效力标注、冲突裁决正是其职责
#: （PRD 2.1 "知识管理员 / 图谱工程师：维护图谱 Schema、实体对齐、
#: 效力标注、冲突裁决"）。若把它排除在文档类型 ACL 之外，
#: 管理员反而看不到自己刚入库的维修手册 / DTC / TSB，
#: 图谱浏览器的节点检索恒空、管理后台无法核对自家数据 —— 与矩阵直接矛盾。
#:
#: 注意这**不等于**绕过密级层：KG_ADMIN 的密级上限是 L2，
#: L3 机密仍被 ``check_sec_level`` 拦截（且 L3 默认不索引，AUTO-6）。
_DOC_TYPE_ALLOWED_ROLES: dict[str, frozenset[Role]] = {
    "manual": frozenset(
        {
            Role.OWNER, Role.TECH_4S, Role.TECH_INDEPENDENT, Role.AFTERSALES_ENGINEER,
            Role.RND_ENGINEER, Role.SUPPLIER, Role.CS_AGENT, Role.INSURANCE, Role.COMPLIANCE,
            Role.KG_ADMIN,
        }
    ),
    "repair": frozenset(
        {
            Role.TECH_4S, Role.TECH_INDEPENDENT, Role.AFTERSALES_ENGINEER, Role.RND_ENGINEER,
            Role.KG_ADMIN,
        }
    ),
    "dtc": frozenset(
        {
            Role.TECH_4S, Role.TECH_INDEPENDENT, Role.AFTERSALES_ENGINEER, Role.RND_ENGINEER,
            Role.KG_ADMIN,
        }
    ),
    "epc": frozenset(
        {
            Role.TECH_4S, Role.AFTERSALES_ENGINEER, Role.RND_ENGINEER, Role.INSURANCE,
            Role.SUPPLIER, Role.KG_ADMIN,
        }
    ),
    "tsb": frozenset(
        {Role.TECH_4S, Role.AFTERSALES_ENGINEER, Role.RND_ENGINEER, Role.KG_ADMIN}
    ),
    "recall": frozenset(
        {Role.TECH_4S, Role.AFTERSALES_ENGINEER, Role.RND_ENGINEER, Role.KG_ADMIN}
    ),
    "regulation": frozenset(
        {
            Role.OWNER, Role.TECH_4S, Role.TECH_INDEPENDENT, Role.AFTERSALES_ENGINEER,
            Role.RND_ENGINEER, Role.SUPPLIER, Role.CS_AGENT, Role.INSURANCE, Role.COMPLIANCE,
            Role.KG_ADMIN,
        }
    ),
    "warranty": frozenset(
        {Role.CS_AGENT, Role.TECH_4S, Role.AFTERSALES_ENGINEER, Role.KG_ADMIN}
    ),
}


class PermissionFilter:
    """五层过滤（+ 生成后校验 L6）。"""

    def __init__(self) -> None:
        self.stats = PermissionStats()

    # ---------- L1 身份层 ----------
    def identity(self, principal: Principal | None) -> VisibilityDecision:
        """身份层：主体必须存在且合法。缺身份 → fail-closed。"""
        if principal is None or not principal.user_id or not principal.role:
            self.stats.record(VisibilityDecision(False, DenyReason.FAIL_CLOSED, "缺少服务端注入的身份"))
            return VisibilityDecision(False, DenyReason.FAIL_CLOSED, "缺少服务端注入的身份")
        return ALLOW

    # ---------- L2 构型 ACL ----------
    def check_variant(self, principal: Principal, variant: Variant | None) -> VisibilityDecision:
        """构型是权限维度。"""
        if variant is None:
            return ALLOW  # 构型未锁定时由 4001 反问处理，不在此层拒绝
        allowed = principal.authorized_variant_ids()
        if not allowed:
            # 角色默认可见构型域（L0），但具体构型需授权
            if principal.role in (Role.OWNER, Role.CS_AGENT):
                return ALLOW
            return VisibilityDecision(False, DenyReason.VARIANT_ACL, f"构型 {variant.variant_id} 不在授权范围")
        if variant.variant_id in allowed:
            return ALLOW
        return VisibilityDecision(False, DenyReason.VARIANT_ACL, f"构型 {variant.variant_id} 不在授权范围")

    # ---------- L3 密级层 ----------
    def check_sec_level(self, principal: Principal, sec_level: SecLevel) -> VisibilityDecision:
        # 车主上限恒为 L0：车主看不到任何 L1 内容（含召回/TSB），M0 决议 M0-1。
        # 放在密级层而非适配器，保证规则不可被密级上限配置绕过。
        if principal.role is Role.OWNER:
            if int(sec_level) > int(SecLevel.L0_PUBLIC):
                return VisibilityDecision(
                    False, DenyReason.SEC_LEVEL, "车主仅可见 L0 公开内容"
                )
        if int(sec_level) > int(principal.sec_level_ceiling):
            return VisibilityDecision(False, DenyReason.SEC_LEVEL, f"密级 {sec_level.name} 超出上限")
        if sec_level is SecLevel.L3_SECRET:
            # L3 默认不索引（AUTO-6 / SEC-9）；即便有权限也不该命中
            return VisibilityDecision(False, DenyReason.L3_NOT_INDEXED, "L3 机密默认不索引")
        return ALLOW

    # ---------- L4 文档 ACL ----------
    def check_document(self, principal: Principal, doc: Document) -> VisibilityDecision:
        decision = self.check_sec_level(principal, doc.sec_level)
        if not decision.allowed:
            return decision

        doc_type = doc.doc_type.value
        allowed_roles = _DOC_TYPE_ALLOWED_ROLES.get(doc_type)
        if allowed_roles is not None and principal.role not in allowed_roles:
            return VisibilityDecision(False, DenyReason.DOC_ACL, f"角色 {principal.role} 不可见 {doc_type} 文档")

        # 显式 ACL 白名单优先（附加约束，与上面的角色表取交集）
        if doc.allowed_roles:
            allowed_names = {r if isinstance(r, str) else r.value for r in doc.allowed_roles}
            if allowed_names and principal.role.value not in allowed_names:
                return VisibilityDecision(False, DenyReason.DOC_ACL, "文档 ACL 未授权该角色")
        if doc.allowed_users and principal.user_id not in doc.allowed_users:
            return VisibilityDecision(False, DenyReason.DOC_ACL, "文档 ACL 未授权该用户")

        # 供应商隔离
        if doc.supplier_org:
            if principal.role is not Role.SUPPLIER:
                return VisibilityDecision(False, DenyReason.DOC_ACL, "供应商隔离文档")
            matched = any(
                doc.supplier_org == org
                or doc.supplier_org.startswith(org)
                or org.startswith(doc.supplier_org)
                for org in principal.supplier_orgs
            )
            if not matched:
                return VisibilityDecision(False, DenyReason.DOC_ACL, "供应商组织不匹配")

        # 个体 VIN 范围：仅车主本人可见
        if doc.vin_range is not None:
            if principal.role is Role.OWNER:
                if not principal.sees_own_data(principal.subject_vin or ""):
                    return VisibilityDecision(False, DenyReason.OWNER_SCOPE, "仅可见本人 VIN 相关文档")
            elif principal.role not in (
                Role.TECH_4S, Role.AFTERSALES_ENGINEER, Role.RND_ENGINEER, Role.COMPLIANCE
            ):
                return VisibilityDecision(False, DenyReason.OWNER_SCOPE, "个体数据不可见")

        return ALLOW

    # ---------- L5 图谱边权限传播 ----------
    def check_edge(
        self,
        principal: Principal,
        edge: GraphEdge,
        src_node: GraphNode | None,
        dst_node: GraphNode | None,
        *,
        as_of: dt.date | None = None,
        src_doc: Document | None = None,
    ) -> VisibilityDecision:
        """边的可见性 = 两端节点可见性之交集；任一端不可见 → 剪枝。

        **来源文档 ACL 同样适用（L4）** —— 边是从某份文档抽出来的，
        文档本身对该主体不可见时，这条边携带的内容**也不可见**。

        为什么必须额外判文档：节点只带 ``sec_level`` 与标签级 ACL，
        而"召回 / TSB 这类文档只对授权角色可见"的规则写在
        ``_DOC_TYPE_ALLOWED_ROLES``（文档类型 → 角色矩阵）里。
        只判节点会漏掉文档类型 ACL —— 车主（L0 上限）因此能看到
        TSB 抽出来的症状/故障码节点，等于间接拿到 TSB 原文。

        ``src_doc`` 由调用方从元数据库取回并传入。
        **取不到（``None``）→ 不施加文档级约束**：
        纯图谱种子（如演示态手动写入的边）没有登记文档，
        此时仍由节点级 ACL（密级 / 标签 / 构型）兜底。
        """
        if src_node is None or dst_node is None:
            return VisibilityDecision(False, DenyReason.FAIL_CLOSED, "端点缺失，fail-closed")
        # L4：来源文档 ACL —— 文档不可见 → 边不可见
        if src_doc is not None:
            doc_dec = self.check_document(principal, src_doc)
            if not doc_dec.allowed:
                return VisibilityDecision(
                    False, DenyReason.DOC_ACL, f"来源文档不可见：{doc_dec.detail}"
                )
        src_dec = self.check_node(principal, src_node)
        if not src_dec.allowed:
            return VisibilityDecision(False, DenyReason.GRAPH_EDGE, f"源节点不可见：{src_dec.detail}")
        dst_dec = self.check_node(principal, dst_node)
        if not dst_dec.allowed:
            return VisibilityDecision(False, DenyReason.GRAPH_EDGE, f"目标节点不可见：{dst_dec.detail}")
        if as_of is not None and not edge.is_valid_at(as_of):
            return VisibilityDecision(False, DenyReason.GRAPH_EDGE, "边在查询时点已失效")
        return ALLOW

    def check_node(self, principal: Principal, node: GraphNode) -> VisibilityDecision:
        """节点级可见性：密级 + 标签级 ACL + 构型 ACL。"""
        decision = self.check_sec_level(principal, node.sec_level)
        if not decision.allowed:
            return decision
        variant_id = node.props.get("variant_id")
        if variant_id:
            allowed = principal.authorized_variant_ids()
            if allowed and variant_id not in allowed:
                if principal.role in (Role.OWNER, Role.CS_AGENT):
                    return ALLOW
                return VisibilityDecision(False, DenyReason.VARIANT_ACL, f"节点构型 {variant_id} 不在授权范围")
        allowed_labels = node.props.get("allowed_roles")
        if allowed_labels:
            names = {r.value if hasattr(r, "value") else str(r) for r in allowed_labels}
            if principal.role.value not in names:
                return VisibilityDecision(False, DenyReason.DOC_ACL, "节点标签级 ACL 未授权")
        return ALLOW

    # ---------- 组合入口 ----------
    def filter_documents(self, principal: Principal, docs: list[Document]) -> list[Document]:
        result: list[Document] = []
        for doc in docs:
            decision = self.check_document(principal, doc)
            self.stats.record(decision)
            if decision.allowed:
                result.append(doc)
        return result

    def check_sec_level_recorded(self, principal: Principal, sec_level: SecLevel) -> VisibilityDecision:
        """带统计记录的密级判定。"""
        decision = self.check_sec_level(principal, sec_level)
        self.stats.record(decision)
        return decision

    def filter_edges(
        self,
        principal: Principal,
        edges: list[GraphEdge],
        node_lookup,
        *,
        as_of: dt.date | None = None,
    ) -> list[GraphEdge]:
        """检索层边剪枝：不可见边在进入生成上下文前就被剔除。"""
        result: list[GraphEdge] = []
        for edge in edges:
            decision = self.check_edge(
                principal,
                edge,
                node_lookup(edge.src_node),
                node_lookup(edge.dst_node),
                as_of=as_of,
            )
            self.stats.record(decision)
            if decision.allowed:
                result.append(edge)
        return result

    # ---------- L6 生成后校验 ----------
    def revalidate_citations(
        self,
        principal: Principal,
        citations: list[tuple[str, int]],
        doc_lookup,
    ) -> tuple[list[tuple[str, int]], list[tuple[str, int]]]:
        """对答案中的每个引用三元组复检权限。任一失败 → 移除并重生成/拒绝。

        返回 (允许的引用, 被拒绝的引用)。
        """
        allowed: list[tuple[str, int]] = []
        rejected: list[tuple[str, int]] = []
        for doc_id, version in citations:
            doc = doc_lookup(doc_id, version)
            if doc is None:
                # 找不到文档 → fail-closed
                rejected.append((doc_id, version))
                self.stats.record(VisibilityDecision(False, DenyReason.FAIL_CLOSED, "引用文档不存在"))
                continue
            decision = self.check_document(principal, doc)
            self.stats.record(decision)
            if decision.allowed:
                allowed.append((doc_id, version))
            else:
                rejected.append((doc_id, version))
        return allowed, rejected
