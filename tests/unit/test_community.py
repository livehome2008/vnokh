"""FR-5.5 社区检测与摘要（G-RAG-6）—— 单测。

**核心断言**：

1. 社区检测能识别出**连通**的实体簇；
2. 社区摘要**恒带** ``summary_only=True``（G-RAG-6）；
3. 社区 → 成员的边**一律是 inferred**（G-RAG-1）—— 绝不会是 fact；
4. 社区节点可被结构化识别（便于网关拦截）。
"""

from __future__ import annotations

import datetime as dt

import pytest

from vnokh.domain.enums import EdgeType, NodeType, RelationType
from vnokh.domain.models import GraphEdge, GraphNode, Provenance
from vnokh.services.community import (
    COMMUNITY_NODE_PREFIX,
    CommunityConfig,
    CommunityDetector,
    CommunityGraphWriter,
    CommunityIndex,
    CommunitySummarizer,
    is_community_node,
)


def _node(nid: str, name: str, ntype: NodeType = NodeType.PART) -> GraphNode:
    return GraphNode(node_id=nid, node_type=ntype, name=name)


def _edge(src: str, dst: str, etype: EdgeType = EdgeType.FACT) -> GraphEdge:
    return GraphEdge(
        edge_id=f"{src}->{dst}",
        src_node=src,
        dst_node=dst,
        edge_type=etype,
        relation=RelationType.CONTAINS_PART,
        provenance=Provenance(
            src_doc_id="d1",
            src_version=1,
            chunk_uid="c1",
            extraction_method="rule",
            confidence=0.9,
        ),
        valid_from=dt.date(2022, 1, 1),
    )


def _cluster_graph():
    """两个互不相连的簇，各 3 个节点。"""
    nodes = [
        _node("a1", "高压配电盒"),
        _node("a2", "配电盒螺栓"),
        _node("a3", "配电盒盖板"),
        _node("b1", "制动主缸"),
        _node("b2", "制动管路"),
        _node("b3", "制动软管"),
    ]
    edges = [
        _edge("a1", "a2"),
        _edge("a2", "a3"),
        _edge("a1", "a3"),
        _edge("b1", "b2"),
        _edge("b2", "b3"),
        _edge("b1", "b3"),
    ]
    return nodes, edges


class TestCommunityDetector:
    def test_detects_two_clusters(self) -> None:
        nodes, edges = _cluster_graph()
        result = CommunityDetector().detect(nodes, edges)
        assert result.community_count >= 2
        # 每个原始节点必须被归入某个社区
        covered = set()
        for c in result.communities:
            covered.update(c.member_ids)
        assert covered == {n.node_id for n in nodes}

    def test_cluster_members_stay_together(self) -> None:
        """同一簇的节点必须在同一社区。"""
        nodes, edges = _cluster_graph()
        result = CommunityDetector().detect(nodes, edges)
        by_node = {}
        for c in result.communities:
            for m in c.member_ids:
                by_node[m] = c.community_id
        assert by_node["a1"] == by_node["a2"] == by_node["a3"]
        assert by_node["b1"] == by_node["b2"] == by_node["b3"]
        assert by_node["a1"] != by_node["b1"]

    def test_deterministic_across_runs(self) -> None:
        """★ 社区 id 必须稳定 —— 否则增量构建会产生垃圾节点。"""
        nodes, edges = _cluster_graph()
        r1 = CommunityDetector().detect(nodes, edges)
        r2 = CommunityDetector().detect(nodes, edges)
        assert [c.community_id for c in r1.communities] == [
            c.community_id for c in r2.communities
        ]

    def test_inferred_edges_excluded_from_detection(self) -> None:
        """推断边不参与社区划分 —— 否则图谱投毒可以操纵分区。"""
        nodes = [_node("a1", "A"), _node("a2", "B"), _node("b1", "C")]
        edges = [
            _edge("a1", "a2"),
            _edge("a2", "b1", EdgeType.INFERRED),
        ]
        result = CommunityDetector().detect(nodes, edges)
        by_node = {}
        for c in result.communities:
            for m in c.member_ids:
                by_node[m] = c.community_id
        assert by_node["a1"] == by_node["a2"]
        assert by_node["b1"] != by_node["a1"]

    def test_only_fact_edges_used_by_default(self) -> None:
        nodes = [_node("a1", "A"), _node("a2", "B")]
        edges = [_edge("a1", "a2", EdgeType.INFERRED)]
        result = CommunityDetector().detect(nodes, edges)
        assert result.edge_count == 0

    def test_empty_graph_returns_empty_result(self) -> None:
        result = CommunityDetector().detect([], [])
        assert result.communities == []
        assert result.node_count == 0

    def test_graph_without_edges(self) -> None:
        nodes = [_node("a1", "A"), _node("a2", "B")]
        result = CommunityDetector().detect(nodes, [])
        assert result.node_count == 2
        assert result.modularity == 0.0

    def test_modularity_is_reported(self) -> None:
        """两个不相连的三角形 —— Newman 模块度 = 1 − 2×(3/6)² = 0.5。

        这是该图的最优分区值（把两个三角形合并会降到 0），
        因此 0.5 就是**正确**结果，不是实现缺陷。
        """
        nodes, edges = _cluster_graph()
        result = CommunityDetector().detect(nodes, edges)
        assert result.modularity == pytest.approx(0.5, abs=1e-6)

    def test_modularity_is_optimal(self) -> None:
        """★ 局部移动必须提升模块度 —— 合并两个簇会更差。"""
        nodes, edges = _cluster_graph()
        result = CommunityDetector().detect(nodes, edges)
        # 合并成一个社区的模块度 = 1 − (6/6)² = 0
        assert result.modularity > 0.0

    def test_fact_edge_count_recorded(self) -> None:
        nodes, edges = _cluster_graph()
        result = CommunityDetector().detect(nodes, edges)
        assert sum(c.fact_edge_count for c in result.communities) == len(edges)

    def test_community_id_is_stable_across_member_order(self) -> None:
        """成员顺序不同 → 社区 id 相同（哈希用排序集合）。"""
        nodes, edges = _cluster_graph()
        r1 = CommunityDetector().detect(nodes, edges)
        shuffled = list(reversed(nodes))
        r2 = CommunityDetector().detect(shuffled, edges)
        assert sorted(c.community_id for c in r1.communities) == sorted(
            c.community_id for c in r2.communities
        )

    def test_custom_config_respected(self) -> None:
        nodes, edges = _cluster_graph()
        detector = CommunityDetector(CommunityConfig(min_size=1, allow_singleton=True))
        result = detector.detect(nodes, edges)
        assert result.node_count == 6


class TestCommunitySummarizer:
    def test_summary_marked_summary_only(self) -> None:
        """★ G-RAG-6：摘要必须标 summary_only。"""
        nodes, edges = _cluster_graph()
        result = CommunityDetector().detect(nodes, edges)
        summarizer = CommunitySummarizer()
        comm = summarizer.summarize(result.communities[0])
        assert comm.summary is not None
        assert comm.summary_only is True

    def test_summary_only_cannot_be_overridden(self) -> None:
        nodes, edges = _cluster_graph()
        result = CommunityDetector().detect(nodes, edges)
        comm = result.communities[0]
        comm.summary_only = False  # 试图绕过
        summarizer = CommunitySummarizer()
        summarizer.summarize(comm)
        assert comm.summary_only is True

    def test_structured_summary_mentions_members(self) -> None:
        nodes, edges = _cluster_graph()
        result = CommunityDetector().detect(nodes, edges)
        names = {n.node_id: n.name for n in nodes}
        summarizer = CommunitySummarizer()
        comm = summarizer.summarize(result.communities[0], node_names=names)
        assert comm.summary is not None
        assert "社区" in comm.summary
        assert "仅用于导航" in comm.summary

    def test_llm_failure_falls_back_to_structured(self) -> None:
        """LLM 挂掉不能丢社区 —— 退化为结构化摘要。"""

        class BrokenLLM:
            def generate(self, prompt: str) -> str:
                raise RuntimeError("llm down")

        nodes, edges = _cluster_graph()
        result = CommunityDetector().detect(nodes, edges)
        summarizer = CommunitySummarizer(BrokenLLM())
        comm = summarizer.summarize(result.communities[0])
        assert comm.summary is not None
        assert comm.summary_only is True

    def test_llm_used_when_available(self) -> None:
        class FakeLLM:
            def generate(self, prompt: str) -> str:
                return "社区摘要：高压配电盒相关域"

        nodes, edges = _cluster_graph()
        result = CommunityDetector().detect(nodes, edges)
        summarizer = CommunitySummarizer(FakeLLM())
        comm = summarizer.summarize(result.communities[0])
        assert comm.summary == "社区摘要：高压配电盒相关域"

    def test_summary_prompt_forbids_conclusions(self) -> None:
        """摘要提示词必须禁止输出数值/件号等可引用结论。"""
        nodes, edges = _cluster_graph()
        result = CommunityDetector().detect(nodes, edges)
        prompt = CommunitySummarizer._build_prompt(
            result.communities[0], ["A", "B"], ["d1"]
        )
        assert "不得" in prompt
        assert "数值" in prompt
        assert "不作为答案依据" in prompt

    def test_generated_at_set(self) -> None:
        nodes, edges = _cluster_graph()
        result = CommunityDetector().detect(nodes, edges)
        comm = CommunitySummarizer().summarize(result.communities[0])
        assert comm.generated_at is not None


class TestCommunityGraphWriter:
    def test_community_node_created_with_summary_only(self) -> None:
        nodes, edges = _cluster_graph()
        result = CommunityDetector().detect(nodes, edges)
        for c in result.communities:
            CommunitySummarizer().summarize(c)
        writer = CommunityGraphWriter()
        c_nodes, c_edges = writer.build(result.communities, {n.node_id: n.name for n in nodes})
        assert c_nodes
        for cn in c_nodes:
            assert cn.node_type is NodeType.COMMUNITY
            assert cn.props["summary_only"] is True
            assert is_community_node(cn.node_id)

    def test_membership_edges_are_inferred_never_fact(self) -> None:
        """★ G-RAG-1：社区归属是算法推导的，绝不能是 fact。"""
        nodes, edges = _cluster_graph()
        result = CommunityDetector().detect(nodes, edges)
        for c in result.communities:
            CommunitySummarizer().summarize(c)
        writer = CommunityGraphWriter()
        _, c_edges = writer.build(result.communities, {n.node_id: n.name for n in nodes})
        assert c_edges
        for e in c_edges:
            assert e.edge_type is EdgeType.INFERRED
            assert e.props.get("summary_only") is True

    def test_membership_edges_have_provenance(self) -> None:
        """★ G-RAG-2：边必须可溯源。"""
        nodes, edges = _cluster_graph()
        result = CommunityDetector().detect(nodes, edges)
        writer = CommunityGraphWriter()
        _, c_edges = writer.build(result.communities, {n.node_id: n.name for n in nodes})
        for e in c_edges:
            assert e.provenance is not None
            assert e.provenance.chunk_uid != "unknown"

    def test_community_node_id_prefix(self) -> None:
        nodes, edges = _cluster_graph()
        result = CommunityDetector().detect(nodes, edges)
        writer = CommunityGraphWriter()
        c_nodes, _ = writer.build(result.communities, {n.node_id: n.name for n in nodes})
        for cn in c_nodes:
            assert cn.node_id.startswith(COMMUNITY_NODE_PREFIX)

    def test_is_community_node(self) -> None:
        assert is_community_node("community:abc-123")
        assert not is_community_node("part:123")


class TestCommunityIndex:
    def _index(self):
        nodes, edges = _cluster_graph()
        result = CommunityDetector().detect(nodes, edges)
        for c in result.communities:
            CommunitySummarizer().summarize(c)
        return CommunityIndex().build(result.communities)

    def test_node_to_community_mapping(self) -> None:
        index = self._index()
        assert index.community_of("a1") is not None
        assert index.community_of("nonexistent") is None

    def test_expand_returns_siblings(self) -> None:
        """导航展开：给一个节点，返回同社区的其他成员。"""
        index = self._index()
        expanded = index.expand(["a1"])
        assert "a2" in expanded
        assert "a3" in expanded
        assert "a1" not in expanded  # 不含自身
        assert "b1" not in expanded  # 不同社区

    def test_expand_is_deterministic(self) -> None:
        index = self._index()
        assert index.expand(["a1"]) == index.expand(["a1"])

    def test_summaries_serializable(self) -> None:
        index = self._index()
        summaries = index.summaries()
        assert summaries
        for s in summaries:
            assert s["summary_only"] is True
            assert "summary" in s

    def test_empty_index(self) -> None:
        index = CommunityIndex().build([])
        assert index.communities == []
        assert index.expand(["x"]) == []
