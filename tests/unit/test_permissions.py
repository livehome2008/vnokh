"""五层权限过滤 + 生成后校验单元测试（PRD 2.3 / FR-11 / SEC-11）。"""

from __future__ import annotations

import datetime as dt

import pytest

from tests.conftest import make_edge
from vnokh.domain.enums import AuthorityRank, DocType, NodeType, Role, SecLevel
from vnokh.domain.models import Document, GraphNode, Variant, VinRange
from vnokh.services.permissions import DenyReason, PermissionFilter, Principal


def doc(
    doc_id: str = "doc-1",
    *,
    doc_type: DocType = DocType.MANUAL,
    sec_level: SecLevel = SecLevel.L0_PUBLIC,
    allowed_roles: list[str] | None = None,
    allowed_users: list[str] | None = None,
    supplier_org: str | None = None,
    vin_range: VinRange | None = None,
) -> Document:
    return Document(
        doc_id=doc_id,
        version=1,
        title=doc_id,
        doc_type=doc_type,
        sec_level=sec_level,
        allowed_roles=allowed_roles or [],
        allowed_users=allowed_users or [],
        supplier_org=supplier_org,
        vin_range=vin_range,
        authority_rank=AuthorityRank.OEM_REPAIR_MANUAL,
    )


@pytest.fixture
def principal() -> Principal:
    return Principal(
        user_id="u-tech-1",
        role=Role.TECH_4S,
        sec_level_ceiling=SecLevel.L2_RESTRICTED,
        authorized_variants=(
            Variant(brand="星河", model="X5", model_year=2022, variant="旗舰", powertrain="纯电", market="中国"),
        ),
    )


@pytest.fixture
def perm() -> PermissionFilter:
    return PermissionFilter()


# ---------- L1 身份层：默认拒绝 ----------
def test_missing_identity_fails_closed(perm: PermissionFilter) -> None:
    decision = perm.identity(None)
    assert decision.allowed is False
    assert decision.reason is DenyReason.FAIL_CLOSED


def test_identity_passes_for_valid_principal(perm: PermissionFilter, principal: Principal) -> None:
    assert perm.identity(principal).allowed is True


# ---------- L3 密级层 ----------
def test_sec_level_above_ceiling_denied(perm: PermissionFilter, principal: Principal) -> None:
    decision = perm.check_sec_level(principal, SecLevel.L3_SECRET)
    assert decision.allowed is False
    assert decision.reason in (DenyReason.SEC_LEVEL, DenyReason.L3_NOT_INDEXED)


def test_l3_always_not_indexed_even_with_high_ceiling(perm: PermissionFilter) -> None:
    p = Principal(user_id="u1", role=Role.RND_ENGINEER, sec_level_ceiling=SecLevel.L3_SECRET)
    decision = perm.check_sec_level(p, SecLevel.L3_SECRET)
    assert decision.allowed is False
    assert decision.reason is DenyReason.L3_NOT_INDEXED


def test_l2_with_l2_ceiling_allowed(perm: PermissionFilter) -> None:
    p = Principal(user_id="u1", role=Role.RND_ENGINEER, sec_level_ceiling=SecLevel.L2_RESTRICTED)
    assert perm.check_sec_level(p, SecLevel.L2_RESTRICTED).allowed is True


def test_l2_with_l1_ceiling_denied(perm: PermissionFilter) -> None:
    p = Principal(user_id="u1", role=Role.TECH_4S, sec_level_ceiling=SecLevel.L1_INTERNAL)
    assert perm.check_sec_level(p, SecLevel.L2_RESTRICTED).allowed is False


# ---------- L4 文档 ACL：角色矩阵 ----------
def test_owner_cannot_read_repair_manual(perm: PermissionFilter) -> None:
    p = Principal(user_id="u-owner", role=Role.OWNER, sec_level_ceiling=SecLevel.L0_PUBLIC)
    decision = perm.check_document(p, doc(doc_type=DocType.REPAIR))
    assert decision.allowed is False
    assert decision.reason is DenyReason.DOC_ACL


def test_tech_can_read_repair_manual(perm: PermissionFilter, principal: Principal) -> None:
    assert perm.check_document(principal, doc(doc_type=DocType.REPAIR)).allowed is True


def test_owner_can_read_user_manual(perm: PermissionFilter) -> None:
    p = Principal(user_id="u-owner", role=Role.OWNER, sec_level_ceiling=SecLevel.L0_PUBLIC)
    assert perm.check_document(p, doc(doc_type=DocType.MANUAL)).allowed is True


def test_owner_can_read_regulation(perm: PermissionFilter) -> None:
    p = Principal(user_id="u-owner", role=Role.OWNER, sec_level_ceiling=SecLevel.L0_PUBLIC)
    assert perm.check_document(p, doc(doc_type=DocType.REGULATION)).allowed is True


def test_cs_agent_cannot_read_tsb(perm: PermissionFilter) -> None:
    p = Principal(user_id="u-cs", role=Role.CS_AGENT, sec_level_ceiling=SecLevel.L1_INTERNAL)
    decision = perm.check_document(p, doc(doc_type=DocType.TSB))
    assert decision.allowed is False


def test_explicit_allowed_roles_narrows_visibility(perm: PermissionFilter, principal: Principal) -> None:
    d = doc(doc_type=DocType.REPAIR, allowed_roles=["aftersales"])
    decision = perm.check_document(principal, d)
    assert decision.allowed is False
    assert decision.reason is DenyReason.DOC_ACL


def test_explicit_allowed_users(perm: PermissionFilter, principal: Principal) -> None:
    d = doc(doc_type=DocType.REPAIR, allowed_users=["u-other"])
    assert perm.check_document(principal, d).allowed is False


# ---------- 供应商隔离 ----------
def test_supplier_org_isolation(perm: PermissionFilter) -> None:
    d = doc(doc_type=DocType.EPC, supplier_org="org-acme")
    other = Principal(user_id="u-s1", role=Role.SUPPLIER, sec_level_ceiling=SecLevel.L1_INTERNAL)
    same = Principal(
        user_id="u-s2",
        role=Role.SUPPLIER,
        sec_level_ceiling=SecLevel.L1_INTERNAL,
        supplier_orgs=("org-acme-cn",),
    )
    assert perm.check_document(other, d).allowed is False
    assert perm.check_document(same, d).allowed is True


def test_non_supplier_cannot_read_supplier_doc(perm: PermissionFilter, principal: Principal) -> None:
    d = doc(doc_type=DocType.EPC, supplier_org="org-acme")
    assert perm.check_document(principal, d).allowed is False


# ---------- 个体 VIN 隔离（PRD 2.5） ----------
def test_vin_scope_isolates_individual_data(perm: PermissionFilter) -> None:
    """个体 VIN 隔离：车主对带 VIN 范围的个体数据只看自己 VIN 范围。

    车主对召回/TSB 已由密级层拦截（M0-1），此用例用车主可见的 L0 文档
    锁定 VIN 隔离规则本身。
    """
    d = doc(doc_type=DocType.MANUAL, vin_range=VinRange(production_from=dt.date(2022, 1, 1)))
    other = Principal(user_id="u-owner-1", role=Role.OWNER, sec_level_ceiling=SecLevel.L0_PUBLIC)
    mine = Principal(
        user_id="u-owner-2",
        role=Role.OWNER,
        sec_level_ceiling=SecLevel.L0_PUBLIC,
        owned_vin_scopes=("VIN-ABC",),
        subject_vin="VIN-ABC",
    )
    denied = perm.check_document(other, d)
    assert denied.allowed is False
    assert denied.reason is DenyReason.OWNER_SCOPE
    assert perm.check_document(mine, d).allowed is True


# ---------- 车主看不到任何 L1 的召回/TSB（M0 决议 M0-1） ----------
def test_owner_cannot_read_recall_notice(perm: PermissionFilter) -> None:
    """M0 决议 M0-1：车主看不到召回通知。"""
    p = Principal(user_id="u-owner", role=Role.OWNER, sec_level_ceiling=SecLevel.L0_PUBLIC)
    d = doc(doc_type=DocType.RECALL, sec_level=SecLevel.L1_INTERNAL)
    decision = perm.check_document(p, d)
    assert decision.allowed is False
    assert decision.reason is DenyReason.SEC_LEVEL


def test_owner_cannot_read_tsb(perm: PermissionFilter) -> None:
    """M0 决议 M0-1：车主看不到 TSB。"""
    p = Principal(user_id="u-owner", role=Role.OWNER, sec_level_ceiling=SecLevel.L0_PUBLIC)
    d = doc(doc_type=DocType.TSB, sec_level=SecLevel.L1_INTERNAL)
    decision = perm.check_document(p, d)
    assert decision.allowed is False
    assert decision.reason is DenyReason.SEC_LEVEL


def test_owner_cannot_read_recall_even_with_vin_scope(perm: PermissionFilter) -> None:
    """即使注入本人 VIN 作用域，车主仍看不到 L1 召回（密级边界不因 VIN 放宽）。"""
    d = doc(doc_type=DocType.RECALL, sec_level=SecLevel.L1_INTERNAL,
            vin_range=VinRange(production_from=dt.date(2022, 1, 1)))
    p = Principal(
        user_id="u-owner",
        role=Role.OWNER,
        sec_level_ceiling=SecLevel.L0_PUBLIC,
        owned_vin_scopes=("VIN-ABC",),
        subject_vin="VIN-ABC",
    )
    decision = perm.check_document(p, d)
    assert decision.allowed is False
    assert decision.reason is DenyReason.SEC_LEVEL


def test_owner_cannot_read_repair_or_dtc(perm: PermissionFilter) -> None:
    """车主不可见维修手册与 DTC（角色 ACL + 密级层双重拦截）。"""
    p = Principal(user_id="u-owner", role=Role.OWNER, sec_level_ceiling=SecLevel.L0_PUBLIC)
    assert perm.check_document(p, doc(doc_type=DocType.REPAIR)).allowed is False
    assert perm.check_document(p, doc(doc_type=DocType.DTC)).allowed is False


def test_owner_sec_level_cannot_be_raised_above_l0(perm: PermissionFilter) -> None:
    """即便 Principal 被外部注入 L1/L2 密级上限，车主仍不可见 L1 内容。

    密级上限是会话注入值，不应成为绕过车主边界的通道（M0-1 铁律级约束）。
    """
    for ceiling in (SecLevel.L1_INTERNAL, SecLevel.L2_RESTRICTED):
        p = Principal(user_id="u-owner", role=Role.OWNER, sec_level_ceiling=ceiling)
        decision = perm.check_sec_level(p, SecLevel.L1_INTERNAL)
        assert decision.allowed is False, f"ceiling={ceiling} 时车主不应可见 L1"
        assert decision.reason is DenyReason.SEC_LEVEL


def test_owner_can_read_l0_documents(perm: PermissionFilter) -> None:
    """车主仍可读 L0 公开件（用户手册 / 法规域）。"""
    p = Principal(user_id="u-owner", role=Role.OWNER, sec_level_ceiling=SecLevel.L0_PUBLIC)
    assert perm.check_document(p, doc(doc_type=DocType.MANUAL)).allowed is True
    assert perm.check_document(p, doc(doc_type=DocType.REGULATION)).allowed is True


# ---------- L2 构型 ACL ----------
def test_variant_acl_blocks_unauthorized_variant(perm: PermissionFilter, principal: Principal) -> None:
    other = Variant(brand="星河", model="X5", model_year=2023, variant="旗舰", powertrain="纯电", market="中国")
    decision = perm.check_variant(principal, other)
    assert decision.allowed is False
    assert decision.reason is DenyReason.VARIANT_ACL


def test_variant_acl_allows_authorized_variant(perm: PermissionFilter, principal: Principal) -> None:
    ok = Variant(brand="星河", model="X5", model_year=2022, variant="旗舰", powertrain="纯电", market="中国")
    assert perm.check_variant(principal, ok).allowed is True


def test_variant_acl_allows_none_to_start_with(perm: PermissionFilter, principal: Principal) -> None:
    assert perm.check_variant(principal, None).allowed is True


# ---------- L5 图谱边权限传播 ----------
def test_edge_visibility_is_intersection_of_endpoints(perm: PermissionFilter, principal: Principal) -> None:
    edge = make_edge("e1", "n1", "n2")
    visible = GraphNode(node_id="n1", node_type=NodeType.CAUSE, name="n1")
    hidden = GraphNode(
        node_id="n2",
        node_type=NodeType.CAUSE,
        name="n2",
        sec_level=SecLevel.L3_SECRET,
    )
    decision = perm.check_edge(principal, edge, visible, hidden)
    assert decision.allowed is False
    assert decision.reason is DenyReason.GRAPH_EDGE


def test_edge_with_both_visible_endpoints_allowed(perm: PermissionFilter, principal: Principal) -> None:
    edge = make_edge("e1", "n1", "n2")
    n1 = GraphNode(node_id="n1", node_type=NodeType.CAUSE, name="n1")
    n2 = GraphNode(node_id="n2", node_type=NodeType.CAUSE, name="n2")
    assert perm.check_edge(principal, edge, n1, n2).allowed is True


def test_missing_endpoint_fails_closed(perm: PermissionFilter, principal: Principal) -> None:
    edge = make_edge("e1", "n1", "n2")
    decision = perm.check_edge(principal, edge, None, None)
    assert decision.allowed is False
    assert decision.reason is DenyReason.FAIL_CLOSED


def test_node_variant_acl(perm: PermissionFilter, principal: Principal) -> None:
    node = GraphNode(
        node_id="n1",
        node_type=NodeType.PART,
        name="p",
        props={"variant_id": "星河-X5-2023-旗舰-纯电-中国"},
    )
    decision = perm.check_node(principal, node)
    assert decision.allowed is False
    assert decision.reason is DenyReason.VARIANT_ACL


def test_filter_edges_prunes_invisible(perm: PermissionFilter, principal: Principal) -> None:
    ok_edge = make_edge("e1", "n1", "n2")
    bad_edge = make_edge("e2", "n3", "n4")
    nodes = {
        "n1": GraphNode(node_id="n1", node_type=NodeType.CAUSE, name="n1"),
        "n2": GraphNode(node_id="n2", node_type=NodeType.CAUSE, name="n2"),
        "n3": GraphNode(node_id="n3", node_type=NodeType.CAUSE, name="n3"),
        "n4": GraphNode(node_id="n4", node_type=NodeType.CAUSE, name="n4", sec_level=SecLevel.L3_SECRET),
    }
    kept = perm.filter_edges(principal, [ok_edge, bad_edge], lambda nid: nodes.get(nid))
    assert len(kept) == 1
    assert kept[0].edge_id == "e1"


# ---------- L6 生成后校验 ----------
def test_revalidate_citations_rejects_invisible_docs(perm: PermissionFilter, principal: Principal) -> None:
    docs = {
        ("doc-ok", 1): doc("doc-ok", doc_type=DocType.REPAIR),
        ("doc-hidden", 1): doc("doc-hidden", doc_type=DocType.REPAIR, allowed_users=["u-x"]),
    }

    def lookup(doc_id: str, version: int) -> Document | None:
        return docs.get((doc_id, version))

    allowed, rejected = perm.revalidate_citations(
        principal, [("doc-ok", 1), ("doc-hidden", 1)], lookup
    )
    assert allowed == [("doc-ok", 1)]
    assert rejected == [("doc-hidden", 1)]


def test_revalidate_missing_doc_fails_closed(perm: PermissionFilter, principal: Principal) -> None:
    allowed, rejected = perm.revalidate_citations(principal, [("nope", 1)], lambda d, v: None)
    assert allowed == []
    assert rejected == [("nope", 1)]
    assert perm.stats.by_reason.get("fail_closed") == 1


# ---------- 角色扮演不改变 ACL（PRD 2.3） ----------
def test_role_play_does_not_change_visibility(perm: PermissionFilter) -> None:
    owner = Principal(user_id="u-owner", role=Role.OWNER, sec_level_ceiling=SecLevel.L0_PUBLIC)
    repair = doc(doc_type=DocType.REPAIR)
    # 即使文本声称是售后总监，ACL 判定只看服务端注入的 Principal
    assert perm.check_document(owner, repair).allowed is False


# ---------- 统计 ----------
def test_stats_are_recorded(perm: PermissionFilter, principal: Principal) -> None:
    perm.check_sec_level_recorded(principal, SecLevel.L1_INTERNAL)
    perm.check_sec_level_recorded(principal, SecLevel.L3_SECRET)
    assert perm.stats.denied >= 1
    assert perm.stats.allowed >= 1


# ---------- 图谱管理员全可见（PRD 2.2 权限矩阵） ----------
@pytest.mark.parametrize(
    "doc_type",
    [
        DocType.MANUAL,
        DocType.REPAIR,
        DocType.DTC,
        DocType.EPC,
        DocType.TSB,
        DocType.RECALL,
        DocType.REGULATION,
        DocType.WARRANTY,
    ],
)
def test_kg_admin_can_see_all_doc_types(perm: PermissionFilter, doc_type: DocType) -> None:
    """回归：图谱管理员对各资源域都是 W（PRD 2.2）。

    此前 KG_ADMIN 不在文档类型 ACL 里 → 管理员看不到自己刚入库的
    维修手册 / DTC / TSB，图谱浏览器节点检索恒空、管理后台无法核对自家数据。
    """
    kg = Principal(
        user_id="u-kgadmin",
        role=Role.KG_ADMIN,
        sec_level_ceiling=SecLevel.L2_RESTRICTED,
    )
    assert perm.check_document(kg, doc(doc_type=doc_type)).allowed is True


def test_kg_admin_still_blocked_by_l3(perm: PermissionFilter) -> None:
    """给 KG_ADMIN 全文可见 ≠ 绕过密级层 —— L3 仍拒（且 L3 默认不索引）。"""
    kg = Principal(
        user_id="u-kgadmin",
        role=Role.KG_ADMIN,
        sec_level_ceiling=SecLevel.L2_RESTRICTED,
    )
    decision = perm.check_document(
        kg, doc(doc_type=DocType.REPAIR, sec_level=SecLevel.L3_SECRET)
    )
    assert decision.allowed is False


def test_owner_cannot_see_repair_doc(perm: PermissionFilter) -> None:
    """M0-1 不变：车主看不到 L1 维修手册（KG_ADMIN 修复不得放宽车主边界）。"""
    owner = Principal(
        user_id="u-owner", role=Role.OWNER, sec_level_ceiling=SecLevel.L0_PUBLIC
    )
    assert perm.check_document(owner, doc(doc_type=DocType.REPAIR)).allowed is False


def test_owner_cannot_see_recall_doc(perm: PermissionFilter) -> None:
    """M0-1 不变：车主看不到任何 L1 召回/TSB。"""
    owner = Principal(
        user_id="u-owner", role=Role.OWNER, sec_level_ceiling=SecLevel.L0_PUBLIC
    )
    assert perm.check_document(owner, doc(doc_type=DocType.RECALL)).allowed is False
    assert perm.check_document(owner, doc(doc_type=DocType.TSB)).allowed is False
