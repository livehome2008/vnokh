"""FR-5.2 权威源导入单元测试。

覆盖：
- 记录 → 节点转换（fact 语义）
- 词表校验（错件号拒收）
- 构型适配校验（AUTO-3）
- 替代关系 → temporal 边（G-RAG-5）
- provenance 锚定权威源记录 id（G-RAG-2）
"""

from __future__ import annotations

import datetime as dt

from vnokh.domain.enums import (
    AuthorityRank,
    DocType,
    EdgeType,
    ExtractionMethod,
    NodeType,
    SecLevel,
)
from vnokh.domain.models import Document, GraphNode
from vnokh.services.authoritative import (
    AuthoritativeImporter,
    AuthoritativeRecord,
)


def _doc(doc_id: str = "epc-1", **kwargs) -> Document:
    base = {
        "doc_id": doc_id,
        "version": 1,
        "title": "件号表",
        "doc_type": DocType.EPC,
        "authority_rank": AuthorityRank.OEM_REPAIR_MANUAL,
        "sec_level": SecLevel.L1_INTERNAL,
    }
    base.update(kwargs)
    return Document(**base)


def _record(**kwargs) -> AuthoritativeRecord:
    base = {
        "source": "epc",
        "record_id": "R1",
        "record_type": "part",
        "name": "高压配电盒总成",
        "part_no": "P-1108-01-A",
    }
    base.update(kwargs)
    return AuthoritativeRecord(**base)


# ============================ 节点转换 ============================
def test_record_becomes_node_with_part_no() -> None:
    importer = AuthoritativeImporter()
    result = importer.import_records([_record()], doc=_doc())
    assert result.imported_count == 1
    node = result.nodes[0]
    assert node.node_id == "Part:p-1108-01-a"
    assert node.node_type is NodeType.PART
    assert node.props["part_no"] == "P-1108-01-A"
    assert node.props["authoritative_source"] == "epc"
    assert node.props["authoritative_record_id"] == "R1"


def test_node_is_marked_as_authoritative_source() -> None:
    """权威源节点必须标明来源（区别于三路抽取）。"""
    importer = AuthoritativeImporter()
    result = importer.import_records([_record()], doc=_doc())
    assert result.nodes[0].props["extraction_method"] == "authoritative_source"


def test_duplicate_records_merge_into_one_node() -> None:
    """同节点重复记录 → 合并属性，不重复建节点。"""
    importer = AuthoritativeImporter()
    result = importer.import_records(
        [_record(), _record(record_id="R2", attrs={"price": 100})], doc=_doc()
    )
    assert result.imported_count == 1
    assert result.nodes[0].props["price"] == 100


# ============================ 词表校验 ============================
def test_part_no_outside_lexicon_is_rejected() -> None:
    """错件号比查不到危险 → 拒收。"""
    importer = AuthoritativeImporter(lexicon={"part": {"P-1108-01-A"}})
    result = importer.import_records(
        [_record(part_no="P-9999-99-Z", name="错误件号")], doc=_doc()
    )
    assert result.imported_count == 0
    assert result.rejected_count == 1
    assert "词表" in result.rejected[0]["reason"]


def test_part_no_inside_lexicon_is_accepted() -> None:
    importer = AuthoritativeImporter(lexicon={"part": {"P-1108-01-A"}})
    result = importer.import_records([_record()], doc=_doc())
    assert result.imported_count == 1
    assert result.rejected_count == 0


def test_non_strict_mode_allows_out_of_lexicon() -> None:
    """非严格模式：仍导入（词表不符仅是运营问题）。"""
    importer = AuthoritativeImporter(
        lexicon={"part": {"P-1108-01-A"}}, strict=False
    )
    result = importer.import_records(
        [_record(part_no="P-9999-99-Z", name="错误件号")], doc=_doc()
    )
    assert result.imported_count == 1


def test_record_without_name_is_rejected() -> None:
    importer = AuthoritativeImporter()
    result = importer.import_records([_record(name="  ")], doc=_doc())
    assert result.rejected_count == 1
    assert "名称" in result.rejected[0]["reason"]


def test_part_record_without_part_no_is_rejected() -> None:
    importer = AuthoritativeImporter()
    result = importer.import_records([_record(part_no=None)], doc=_doc())
    assert result.rejected_count == 1
    assert "part_no" in result.rejected[0]["reason"]


# ============================ 构型校验 ============================
def test_variant_mismatch_is_rejected() -> None:
    """构型不适配 → 拒收（AUTO-3）。"""
    importer = AuthoritativeImporter()
    doc = _doc(variants=["X5-2022"])
    record = _record(variant_id="星河-X5-2021-X5-2021-纯电-中国")
    result = importer.import_records([record], doc=doc)
    assert result.imported_count == 0
    assert "构型" in result.rejected[0]["reason"]


def test_variant_match_is_accepted() -> None:
    importer = AuthoritativeImporter()
    doc = _doc(variants=["X5-2022"])
    record = _record(variant_id="X5-2022")
    result = importer.import_records([record], doc=doc)
    assert result.imported_count == 1


def test_record_without_variant_is_accepted() -> None:
    """无构型信息 = 通用件 → 放行。"""
    importer = AuthoritativeImporter()
    result = importer.import_records([_record()], doc=_doc(variants=["X5-2022"]))
    assert result.imported_count == 1


# ============================ 替代关系 ============================
def test_supersede_edge_created_when_old_node_exists() -> None:
    """旧件节点存在 → 建 temporal 边（G-RAG-5）。"""
    importer = AuthoritativeImporter()
    importer.register_existing_nodes(
        [GraphNode(node_id="Part:p-1107-00-a", node_type=NodeType.PART, name="P-1107-00-A")]
    )
    result = importer.import_records(
        [_record(supersedes=("P-1107-00-A",))], doc=_doc()
    )
    assert len(result.edges) == 1
    edge = result.edges[0]
    assert edge.edge_type is EdgeType.TEMPORAL
    assert edge.src_node == "Part:p-1108-01-a"
    assert edge.dst_node == "Part:p-1107-00-a"


def test_no_supersede_edge_when_old_node_missing() -> None:
    """旧件节点不存在 → 不建边（不凭空造节点 = 不污染图谱）。"""
    importer = AuthoritativeImporter()
    result = importer.import_records(
        [_record(supersedes=("P-1107-00-A",))], doc=_doc()
    )
    assert result.edges == []


def test_supersede_edge_provenance_anchors_record_id() -> None:
    """provenance 锚定权威源记录 id（G-RAG-2 铁律仍然适用）。"""
    importer = AuthoritativeImporter()
    importer.register_existing_nodes(
        [GraphNode(node_id="Part:p-1107-00-a", node_type=NodeType.PART, name="P-1107-00-A")]
    )
    result = importer.import_records(
        [_record(supersedes=("P-1107-00-A",))], doc=_doc()
    )
    prov = result.edges[0].provenance
    assert prov.extraction_method is ExtractionMethod.AUTHORITATIVE_SOURCE
    assert prov.chunk_uid == "authority:epc:R1"
    assert prov.confidence == 1.0


def test_self_supersede_is_skipped() -> None:
    importer = AuthoritativeImporter()
    importer.register_existing_nodes(
        [GraphNode(node_id="Part:p-1108-01-a", node_type=NodeType.PART, name="P-1108-01-A")]
    )
    result = importer.import_records(
        [_record(supersedes=("P-1108-01-A",))], doc=_doc()
    )
    assert result.edges == []


# ============================ 其他记录类型 ============================
def test_dtc_record_uses_code_as_key() -> None:
    importer = AuthoritativeImporter()
    result = importer.import_records(
        [
            _record(
                record_type="dtc",
                name="P0300",
                part_no=None,
                code="P0300",
            )
        ],
        doc=_doc(),
    )
    assert result.nodes[0].node_id == "DTC:p0300"


def test_variant_record_uses_name_as_key() -> None:
    importer = AuthoritativeImporter()
    result = importer.import_records(
        [_record(record_type="variant", name="X5 2022 旗舰版", part_no=None)],
        doc=_doc(),
    )
    assert result.nodes[0].node_type is NodeType.VARIANT


def test_attrs_are_preserved() -> None:
    importer = AuthoritativeImporter()
    result = importer.import_records(
        [_record(attrs={"price": 1234.5, "supplier": "ACME"})], doc=_doc()
    )
    assert result.nodes[0].props["price"] == 1234.5
    assert result.nodes[0].props["supplier"] == "ACME"


def test_import_result_counts_are_consistent() -> None:
    importer = AuthoritativeImporter(lexicon={"part": {"P-1108-01-A"}})
    result = importer.import_records(
        [_record(), _record(record_id="R2", part_no="P-9999", name="错件")], doc=_doc()
    )
    assert result.imported_count == 1
    assert result.rejected_count == 1
    assert result.rejected[0]["record_id"] == "R2"


def test_empty_record_list_is_safe() -> None:
    importer = AuthoritativeImporter()
    result = importer.import_records([], doc=_doc())
    assert result.imported_count == 0
    assert result.rejected_count == 0


def test_sec_level_defaults_to_internal_when_doc_is_public() -> None:
    """公开文档导入权威件 → 仍按内部件处理（不因文档公开而降密）。"""
    importer = AuthoritativeImporter()
    doc = _doc(sec_level=SecLevel.L0_PUBLIC)
    result = importer.import_records([_record()], doc=doc)
    assert result.nodes[0].sec_level is SecLevel.L1_INTERNAL


def test_valid_from_is_recorded() -> None:
    importer = AuthoritativeImporter()
    importer.register_existing_nodes(
        [GraphNode(node_id="Part:p-1107-00-a", node_type=NodeType.PART, name="P-1107-00-A")]
    )
    as_of = dt.date(2026, 6, 1)
    result = importer.import_records(
        [_record(supersedes=("P-1107-00-A",))], doc=_doc(), as_of=as_of
    )
    assert result.edges[0].valid_from == as_of
