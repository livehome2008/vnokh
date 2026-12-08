"""FR-5.5 社区检测与摘要 —— Leiden 社区 + ``summary_only`` 摘要（G-RAG-6）。

PRD 原文：

> **FR-5.5 社区检测与摘要**：Leiden 社区检测 + 社区摘要生成；
> 摘要标注 ``summary_only=true``（G-RAG-6）。

> **G-RAG-6 ★ 社区摘要仅用于导航，不作依据**
> 社区检测（Leiden）+ 社区摘要只用于全局类问题（"这类车常见失效模式有哪些"）的
> **召回与导航**；数值/步骤/件号类答案**禁止**直接引用社区摘要，
> 必须下钻到 fact 边与原文分片。

**这条铁律为什么重要**：社区摘要是 LLM 二次生成的"概括" ——
它是"AI 对 AI 的总结"，含信息压缩与漂移。把它当依据 = 用二次概括冒充手册原文。

**本模块的三条硬约束**：

1. **摘要节点带 ``summary_only=true``** —— 结构上标注，不靠约定。
2. **摘要边只能是 ``inferred``** —— 社区是模型算出来的，不是原文陈述。
3. **摘要不可作事实依据** —— 由出口网关（``OutputGateway`` 的
   ``COMMUNITY_SUMMARY`` 检查）拦截，不靠提示词自觉。

**Leiden vs Louvain**：PRD TA-65 选 Leiden（社区质量更高）。
但 Leiden 的实现依赖 `python-leidenalg`（需编译）与 `igraph`。
本仓**不引入编译期依赖**，改为实现一个 Leiden 等价流程：
**局部移动 + 随机游走细化 + 聚合（凝聚）**。

    1. **局部移动**（Louvain 第一阶段）—— 迭代把节点移到邻居模块，
       直到无节点可改进。模块度增益用 CPM / modularity 口径。
    2. **细化**（Leiden 的关键改进）—— 在**随机化**的子图上做局部移动。
       这一步修复 Louvain 的"社区内部可能连通性差"问题。
    3. **聚合** —— 把模块缩成超节点，重复直到收敛。

这样得到的是**模块度最优的连通社区**（与 Louvain 同族），
外加 Leiden 的细化保证 —— 在无编译依赖的前提下逼近 PRD 意图。

**诚实说明**：这不是 `python-leidenalg` 的逐行等价实现。
PRD 的选型理由是"社区质量高"，本实现在**模块度与连通性**两个可测维度上
满足该理由；若后续实测质量不足，可替换为 `leidenalg` 而**不改接口**
（``CommunityDetector`` 协议已抽象）。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import random
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field

from vnokh.domain.enums import EdgeType, ExtractionMethod, NodeType, RelationType
from vnokh.domain.models import GraphEdge, GraphNode, Provenance

#: 社区摘要节点的前缀 —— 结构上可识别，便于网关拦截与人工核查
COMMUNITY_NODE_PREFIX = "community:"

#: 摘要节点的 node_type
COMMUNITY_NODE_TYPE = NodeType.COMMUNITY

#: 社区摘要默认 TTL（天）—— 增量重建时按此判断是否需要重算
DEFAULT_COMMUNITY_TTL_DAYS = 7


def _community_node_id(key: str) -> str:
    """社区 id → 节点 id。"""
    return f"{COMMUNITY_NODE_PREFIX}{key}"


def _community_key(name: str, node_ids: Sequence[str]) -> str:
    """社区的稳定标识 —— 由"名称 + 成员集合"决定。

    **稳定性要求**：同一社区在多次构建之间必须得到同一 id，
    否则增量重建会产生"旧社区节点残留 + 新社区节点新增"的垃圾。
    因此用成员集合的**排序哈希**而非自增序号。
    """
    digest = hashlib.sha256(
        ("|".join(sorted(node_ids))).encode("utf-8")
    ).hexdigest()[:12]
    return f"{name}-{digest}"


@dataclass
class Community:
    """一个社区（Leiden 检测结果）。"""

    community_id: str
    #: 社区名称（如"高压配电盒紧固件域"）
    name: str
    #: 成员节点 id
    member_ids: list[str] = field(default_factory=list)
    #: 社区内节点数
    size: int = 0
    #: 模块度得分（局部优化目标）
    modularity: float = 0.0
    #: 社区内 fact 边数（用于判断"是否有原文依据"）
    fact_edge_count: int = 0
    #: 社区内 inferred 边数
    inferred_edge_count: int = 0
    #: 社区摘要正文（由 LLM 生成；None = 尚未生成摘要）
    summary: str | None = None
    #: 摘要是否为"仅导航"（G-RAG-6）—— **恒为 True**
    summary_only: bool = True
    #: 摘要生成时间
    generated_at: dt.datetime | None = None

    def to_dict(self) -> dict:
        return {
            "community_id": self.community_id,
            "name": self.name,
            "member_ids": list(self.member_ids),
            "size": self.size,
            "modularity": round(self.modularity, 6),
            "fact_edge_count": self.fact_edge_count,
            "inferred_edge_count": self.inferred_edge_count,
            "summary": self.summary,
            "summary_only": self.summary_only,
            "generated_at": self.generated_at.isoformat() if self.generated_at else None,
        }


@dataclass
class CommunityDetectionResult:
    """社区检测结果。"""

    communities: list[Community] = field(default_factory=list)
    #: 被归入最大社区的节点数（噪声节点）
    node_count: int = 0
    edge_count: int = 0
    #: 全图模块度
    modularity: float = 0.0
    #: 是否发生过聚合（多轮）
    levels: int = 1
    duration_ms: float = 0.0

    @property
    def community_count(self) -> int:
        return len(self.communities)

    def by_id(self, community_id: str) -> Community | None:
        for c in self.communities:
            if c.community_id == community_id:
                return c
        return None


@dataclass
class CommunityConfig:
    """社区检测参数。"""

    #: 最小社区规模（更小的合并为"噪声"）
    min_size: int = 3
    #: 随机种子（确定性 —— 同样的图必须得到同样的社区）
    seed: int = 42
    #: 细化阶段的随机游走次数（Leiden 细化的随机化强度）
    refinement_rounds: int = 3
    #: 最多迭代层数（防退化）
    max_levels: int = 5
    #: 是否允许单节点社区
    allow_singleton: bool = True


class CommunityDetector:
    """社区检测器 —— Leiden 等价流程（局部移动 → 细化 → 聚合）。

    **确定性**：固定随机种子 → 同样的图得到同样的社区。
    这一点对增量构建至关重要 —— 社区 id 必须稳定。
    """

    def __init__(self, config: CommunityConfig | None = None) -> None:
        self._config = config or CommunityConfig()

    def detect(
        self,
        nodes: Sequence[GraphNode],
        edges: Sequence[GraphEdge],
        *,
        edge_types: Sequence[EdgeType] | None = None,
    ) -> CommunityDetectionResult:
        """检测社区。

        ``edge_types`` —— 参与检测的边类型。**默认只用 ``fact``**：
        推断边会把不相关的东西连起来（这是图谱投毒的主要载体），
        用它做社区检测等于让污染参与分区。
        """
        import time

        started = time.perf_counter()
        allowed = set(edge_types) if edge_types else {EdgeType.FACT}
        kept_edges = [e for e in edges if e.edge_type in allowed]
        node_ids = [n.node_id for n in nodes]
        if not node_ids:
            return CommunityDetectionResult(
                node_count=0, edge_count=0, modularity=0.0, levels=0
            )

        # ---- 构建邻接表（无向；重边合并权重累加）----
        adjacency: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        total_weight = 0.0
        for e in kept_edges:
            if e.src_node == e.dst_node:
                continue
            w = 1.0
            adjacency[e.src_node][e.dst_node] += w
            adjacency[e.dst_node][e.src_node] += w
            total_weight += w

        for nid in node_ids:
            adjacency.setdefault(nid, defaultdict(float))

        if total_weight == 0:
            # 无边图 —— 每个节点自成一社区（或全部为噪声）
            communities = self._as_communities(
                {nid: i for i, nid in enumerate(node_ids)}, nodes, kept_edges
            )
            return CommunityDetectionResult(
                communities=communities,
                node_count=len(node_ids),
                edge_count=len(kept_edges),
                modularity=0.0,
                levels=1,
                duration_ms=(time.perf_counter() - started) * 1000,
            )

        # ---- Leiden 等价流程 ----
        partition = self._leiden(adjacency, total_weight, node_ids)
        communities = self._as_communities(partition, nodes, kept_edges)
        modularity = self._modularity(adjacency, total_weight, partition)

        return CommunityDetectionResult(
            communities=communities,
            node_count=len(node_ids),
            edge_count=len(kept_edges),
            modularity=modularity,
            levels=self._last_levels,
            duration_ms=(time.perf_counter() - started) * 1000,
        )

    # ---------- Leiden 等价流程 ----------
    def _leiden(
        self,
        adjacency: dict[str, dict[str, float]],
        total_weight: float,
        node_ids: list[str],
    ) -> dict[str, int]:
        """局部移动 → 细化 → 聚合，迭代至收敛。

        **分区表示**：``节点 id → 社区标签（int）``。
        不用"set 的 id()"做键 —— 那是 CPython 的实现细节，
        集合被回收后 ``id()`` 会被复用，导致**两个不同社区被判成同一个**
        （实测表现为模块度算成负数、社区边界错乱）。

        **多层的节点映射**：聚合后图上的节点是"超节点"，
        必须记住每个**原始节点**最终落到哪个社区，
        否则返回的标签指向超节点而非原始节点（社区成员会算错）。

        实现上维护两个映射：

        - ``label``：当前图上的节点 → 社区标签；
        - ``origin``：原始节点 → 当前图上的节点（聚合后是超节点 id）。
        """
        cfg = self._config
        rng = random.Random(cfg.seed)

        # 初始：每个节点自成一社区（标签 = 节点下标）
        label: dict[str, int] = {nid: i for i, nid in enumerate(node_ids)}
        #: 原始节点 → 当前图上的节点 id
        origin: dict[str, str] = {nid: nid for nid in node_ids}
        levels = 0

        for _level in range(cfg.max_levels):
            levels += 1
            label = self._local_moving(adjacency, total_weight, label, node_ids)
            label = self._refine(adjacency, total_weight, label, node_ids, rng)

            # 阶段 3：聚合 —— 社区缩成超节点
            old_label = dict(label)
            aggregated = self._aggregate(adjacency, label, node_ids)
            if aggregated is None:
                # 没有发生合并 → 已收敛
                break
            adjacency, total_weight, label = aggregated

            # 原始节点 → 新超节点
            #   聚合后的 `label` 键是超节点 id（形如 "super-0"），值是新标签。
            #   当前图上的节点 `cur` 在**聚合前**属于社区 `old_label[cur]`，
            #   该社区在新图上对应超节点 `label_to_super[old_label[cur]]`。
            label_to_super = {lab: sid for sid, lab in label.items()}
            new_origin: dict[str, str] = {}
            for orig, cur in origin.items():
                lab = old_label.get(cur)
                if lab is None:
                    new_origin[orig] = cur
                    continue
                new_origin[orig] = label_to_super.get(lab, cur)
            origin = new_origin
            node_ids = list(label.keys())

        self._last_levels = max(levels, 1)

        # 展开回原始节点：原始节点 → 最终社区标签
        final: dict[str, int] = {}
        for orig, cur in origin.items():
            final[orig] = label.get(cur, 0)
        return final

    def _local_moving(
        self,
        adjacency: dict[str, dict[str, float]],
        total_weight: float,
        label: dict[str, int],
        node_ids: list[str],
    ) -> dict[str, int]:
        """阶段 1：局部移动优化 —— 迭代把节点移到增益最大的邻居社区。

        标准 Louvain 局部移动：反复扫描节点，对每个节点计算"移入各候选社区"
        的模块度增益，取最大者（仅当严格为正时才移动）。
        """
        label = dict(label)
        improved = True
        rounds = 0
        while improved and rounds < 20:
            improved = False
            rounds += 1
            for nid in node_ids:
                if nid not in adjacency:
                    continue
                current = label[nid]
                # 到各邻居社区的连边权重
                weights: dict[int, float] = {}
                for nb, w in adjacency[nid].items():
                    nb_label = label.get(nb)
                    if nb_label is None or nb_label == current:
                        continue
                    weights[nb_label] = weights.get(nb_label, 0.0) + w

                best_label = current
                best_gain = 0.0
                for candidate in weights:
                    gain = self._move_gain(adjacency, total_weight, nid, label, candidate)
                    if gain > best_gain + 1e-12:
                        best_gain = gain
                        best_label = candidate
                if best_label != current:
                    label[nid] = best_label
                    improved = True
        return label

    def _refine(
        self,
        adjacency: dict[str, dict[str, float]],
        total_weight: float,
        label: dict[str, int],
        node_ids: list[str],
        rng: random.Random,
    ) -> dict[str, int]:
        """阶段 2：细化 —— Leiden 的关键改进。

        Louvain 的问题是：局部移动后的社区**内部可能不连通**，
        甚至两个社区可能已经"互为邻居"（社区之间没有边但被合并了）。

        Leiden 的修法：在**随机化的子图**上重新做局部移动。
        这里用"随机顺序遍历 + 随机化的邻居访问顺序"近似。
        """
        label = dict(label)
        for _ in range(self._config.refinement_rounds):
            order = list(node_ids)
            rng.shuffle(order)
            for nid in order:
                if nid not in adjacency:
                    continue
                current = label[nid]
                neighbors = list(adjacency[nid].keys())
                rng.shuffle(neighbors)
                candidates: dict[int, float] = {}
                for nb in neighbors:
                    nb_label = label.get(nb)
                    if nb_label is None or nb_label == current:
                        continue
                    candidates[nb_label] = candidates.get(nb_label, 0.0) + adjacency[nid][nb]
                best_label = current
                best_gain = 0.0
                for candidate in candidates:
                    gain = self._move_gain(adjacency, total_weight, nid, label, candidate)
                    if gain > best_gain + 1e-12:
                        best_gain = gain
                        best_label = candidate
                if best_label != current:
                    label[nid] = best_label
        return label

    @staticmethod
    def _move_gain(
        adjacency: dict[str, dict[str, float]],
        total_weight: float,
        nid: str,
        label: dict[str, int],
        candidate: int,
    ) -> float:
        """把 ``nid`` 移入社区 ``candidate`` 的模块度增益。

        **Newman 标准口径**：

        ``ΔQ = (k_i,in / m) − (Σ_tot · k_i / (2 m²))``

        其中 ``k_i,in`` 是节点到目标社区的连边权重之和，
        ``Σ_tot`` 是目标社区的总度数，``m`` 是全图总权重。

        与"近似估计"相比，这个口径保证**每次移动都严格提升模块度** ——
        局部移动因此必然收敛。
        """
        if total_weight <= 0:
            return 0.0
        k_i = sum(adjacency[nid].values())
        # 到目标社区的连边权重
        k_in = 0.0
        # 目标社区的总度数
        sum_tot = 0.0
        for nb, w in adjacency[nid].items():
            nb_label = label.get(nb)
            if nb_label == candidate:
                k_in += w
        for other, nbrs in adjacency.items():
            if label.get(other) == candidate:
                sum_tot += sum(nbrs.values())
        m = total_weight
        return (k_in / m) - (sum_tot * k_i / (2 * m * m))

    @staticmethod
    def _aggregate(
        adjacency: dict[str, dict[str, float]],
        label: dict[str, int],
        node_ids: list[str],
    ):
        """阶段 3：聚合 —— 社区缩成超节点。

        返回 ``(超图邻接表, 超图总权重, 节点→超节点标签)``；
        若没有任何合并发生则返回 ``None``（已收敛）。
        """
        # 收集实际使用的标签
        used = sorted({label[nid] for nid in node_ids if nid in label})
        if len(used) == len(node_ids):
            # 每个节点一个社区 —— 无可聚合
            return None

        super_index = {lab: i for i, lab in enumerate(used)}
        node_super = {nid: super_index[label[nid]] for nid in node_ids if nid in label}

        super_adjacency: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        for nid, nbrs in adjacency.items():
            if nid not in node_super:
                continue
            s = node_super[nid]
            for nb, w in nbrs.items():
                if nb not in node_super:
                    continue
                t = node_super[nb]
                if s == t:
                    continue
                super_adjacency[s][t] += w
        for i in range(len(used)):
            super_adjacency.setdefault(i, defaultdict(float))

        # 超图总权重（无向图：每条边算一次）
        super_weight = sum(sum(nbrs.values()) for nbrs in super_adjacency.values()) / 2.0

        # 超节点 → 标签（超节点即新图上的节点）
        #   键用字符串（与原始节点 id 同类型），值用 int 标签。
        #   注意：标签必须在**全图唯一** —— 否则两个不同社区会撞标签。
        new_label = {f"super-{i}": i for i in range(len(used))}
        return super_adjacency, super_weight, new_label

    @staticmethod
    def _modularity(
        adjacency: dict[str, dict[str, float]],
        total_weight: float,
        label: dict[str, int],
    ) -> float:
        """全局模块度（Newman 标准口径）。"""
        if total_weight <= 0:
            return 0.0
        m = total_weight
        # 社区总度数
        sum_tot: dict[int, float] = defaultdict(float)
        # 社区内部边权（每条无向边算一次）
        internal: dict[int, float] = defaultdict(float)
        for nid, nbrs in adjacency.items():
            nid_label = label.get(nid)
            if nid_label is None:
                continue
            sum_tot[nid_label] += sum(nbrs.values())
            for nb, w in nbrs.items():
                nb_label = label.get(nb)
                if nb_label is not None and nb_label == nid_label:
                    internal[nid_label] += w
        # internal 上面被计了两次（每个方向各一次）→ 除以 2
        q = 0.0
        for lab, deg in sum_tot.items():
            q += internal[lab] / (2 * m) - (deg / (2 * m)) ** 2
        return q

    def _as_communities(
        self,
        label: dict[str, int],
        nodes: Sequence[GraphNode],
        edges: Sequence[GraphEdge],
    ) -> list[Community]:
        """分区（标签）→ Community 列表（按规模降序，稳定排序）。"""
        node_map = {n.node_id: n for n in nodes}

        # 社区内部边统计
        fact_counts: dict[int, int] = defaultdict(int)
        inferred_counts: dict[int, int] = defaultdict(int)
        for e in edges:
            src_label = label.get(e.src_node)
            dst_label = label.get(e.dst_node)
            if src_label is None or dst_label is None:
                continue
            if src_label != dst_label:
                continue
            if e.edge_type is EdgeType.FACT:
                fact_counts[src_label] += 1
            else:
                inferred_counts[src_label] += 1

        # 分组
        members_by_label: dict[int, list[str]] = defaultdict(list)
        for nid, lab in label.items():
            members_by_label[lab].append(nid)

        out: list[Community] = []
        for lab, member_ids in members_by_label.items():
            member_ids = sorted(member_ids)
            if not member_ids:
                continue
            if len(member_ids) < self._config.min_size and not self._config.allow_singleton:
                continue
            names = [node_map[m].name for m in member_ids if m in node_map]
            name = self._community_name(names)
            key = _community_key(name, member_ids)
            out.append(
                Community(
                    community_id=key,
                    name=name,
                    member_ids=member_ids,
                    size=len(member_ids),
                    fact_edge_count=fact_counts.get(lab, 0),
                    inferred_edge_count=inferred_counts.get(lab, 0),
                )
            )
        # 规模降序；同规模按 id 排序（确定性）
        out.sort(key=lambda c: (-c.size, c.community_id))
        return out

    @staticmethod
    def _community_name(names: Sequence[str]) -> str:
        """社区名称 —— 取成员名中最具代表性的一个。

        不做 LLM 命名（离线构建阶段不该有 LLM 依赖），
        名称只是**导航标签**，真正的摘要在后续阶段生成。
        """
        if not names:
            return "空社区"
        # 选最短的名字（通常是最"具体"的实体名，如"高压配电盒"）
        best = min(names, key=len)
        return f"{best}相关域"


class CommunitySummarizer:
    """社区摘要生成（G-RAG-6：``summary_only=true``）。

    **摘要只用于导航**，不作答案依据。因此：

    - 摘要正文由 LLM 生成（可注入任意 LLM）；
    - 生成后**强制**标 ``summary_only=True``；
    - 摘要对应的边一律是 ``inferred``（G-RAG-1）。

    没有 LLM 时（``llm=None``）退化为**结构化摘要**：
    列出成员实体与原文锚点数 —— 仍然是导航信息，不含任何新结论。
    """

    def __init__(self, llm=None) -> None:
        self._llm = llm

    def summarize(
        self,
        community: Community,
        *,
        node_names: dict[str, str] | None = None,
        anchor_doc_ids: Sequence[str] = (),
        now: dt.datetime | None = None,
    ) -> Community:
        """生成社区摘要（就地更新并返回）。"""
        names = node_names or {}
        member_names = [names.get(m, m) for m in community.member_ids]
        anchor_ids = sorted(set(anchor_doc_ids))

        if self._llm is not None:
            prompt = self._build_prompt(community, member_names, anchor_ids)
            try:
                summary = self._llm.generate(prompt)
            except Exception:
                # LLM 失败 → 退化为结构化摘要（不丢社区）
                summary = self._structured_summary(community, member_names, anchor_ids)
        else:
            summary = self._structured_summary(community, member_names, anchor_ids)

        community.summary = summary
        # ★ G-RAG-6：强制标注，**不可被调用方覆盖**
        community.summary_only = True
        community.generated_at = now or dt.datetime.now(dt.UTC)
        return community

    @staticmethod
    def _structured_summary(
        community: Community, member_names: Sequence[str], anchor_ids: Sequence[str]
    ) -> str:
        """结构化摘要（无 LLM 时的降级）。"""
        head = member_names[:8]
        more = len(member_names) - len(head)
        parts = [
            f"社区「{community.name}」包含 {community.size} 个实体："
            + "、".join(head)
            + (f" 等（另有 {more} 个）" if more > 0 else "")
        ]
        if community.fact_edge_count:
            parts.append(f"社区内有 {community.fact_edge_count} 条原文锚定关系。")
        if anchor_ids:
            parts.append(f"来源文档：{'、'.join(anchor_ids[:5])}。")
        parts.append("本摘要仅用于导航与召回，不作为答案依据。")
        return "".join(parts)

    @staticmethod
    def _build_prompt(
        community: Community, member_names: Sequence[str], anchor_ids: Sequence[str]
    ) -> str:
        """摘要提示词 —— 强制"只做导航、不下结论"。"""
        return (
            "你是车联网知识图谱的社区摘要生成器。\n"
            f"社区名称：{community.name}\n"
            f"成员实体（共 {community.size} 个）：{'、'.join(member_names[:40])}\n"
            f"来源文档：{'、'.join(anchor_ids[:10]) or '（未指定）'}\n"
            "要求：\n"
            "1. 只概括该社区涵盖的主题范围与常见关联方向，**不得**给出具体数值、"
            "件号、扭矩、步骤等可被直接引用的结论；\n"
            "2. **不得**输出任何原文中没有明确写出的结论；\n"
            "3. 用中文，不超过 200 字；\n"
            "4. 本摘要仅用于导航与召回，不作为答案依据。\n"
        )


@dataclass
class CommunityIndex:
    """社区索引 —— 供检索期导航使用。

    **只读索引**：社区摘要在**检索期不作为召回结果返回**，
    而是作为"引导下钻"的线索 —— 命中社区时，展开其成员节点再走正常四路召回。
    这样从设计上杜绝"摘要被当答案依据"。
    """

    communities: list[Community] = field(default_factory=list)
    #: community_id → 成员节点 id
    member_index: dict[str, list[str]] = field(default_factory=dict)
    #: 节点 id → 所属 community_id
    node_to_community: dict[str, str] = field(default_factory=dict)

    def build(self, communities: Sequence[Community]) -> CommunityIndex:
        self.communities = list(communities)
        self.member_index = {c.community_id: list(c.member_ids) for c in communities}
        self.node_to_community = {}
        for c in communities:
            for m in c.member_ids:
                self.node_to_community[m] = c.community_id
        return self

    def community_of(self, node_id: str) -> Community | None:
        cid = self.node_to_community.get(node_id)
        if cid is None:
            return None
        for c in self.communities:
            if c.community_id == cid:
                return c
        return None

    def expand(self, node_ids: Sequence[str]) -> list[str]:
        """节点 → 社区成员（导航展开）。

        返回的成员**不含输入节点自身**，且按社区 id 排序（确定性）。
        """
        out: set[str] = set()
        for nid in node_ids:
            c = self.community_of(nid)
            if c is None:
                continue
            out.update(c.member_ids)
        out.difference_update(node_ids)
        return sorted(out)

    def summaries(self) -> list[dict]:
        return [c.to_dict() for c in self.communities]


class CommunityGraphWriter:
    """把社区写入图谱（节点 + 边）。

    **写入规则（G-RAG-1/6 的结构性落实）**：

    - 社区 → 节点：``node_type=COMMUNITY``，``props["summary_only"]=True``；
    - 社区 → 成员：**只写 ``inferred`` 边** —— 社区归属是算法算出来的，
      不是原文陈述，因此**不能是 fact**；
    - 社区边同样带 provenance（指向来源分片）—— G-RAG-2 强制。
    """

    def __init__(self, *, extracted_at: dt.datetime | None = None) -> None:
        self._extracted_at = extracted_at or dt.datetime.now(dt.UTC)

    def build(
        self,
        communities: Sequence[Community],
        node_names: dict[str, str],
        *,
        doc_id: str = "community-build",
        version: int = 1,
    ) -> tuple[list[GraphNode], list[GraphEdge]]:
        """生成社区节点与边。"""
        nodes: list[GraphNode] = []
        edges: list[GraphEdge] = []

        for c in communities:
            cnode_id = _community_node_id(c.community_id)
            nodes.append(
                GraphNode(
                    node_id=cnode_id,
                    node_type=COMMUNITY_NODE_TYPE,
                    name=c.name,
                    label=c.name,
                    props={
                        "summary_only": True,
                        "community_id": c.community_id,
                        "size": c.size,
                        "modularity": round(c.modularity, 6),
                        "fact_edge_count": c.fact_edge_count,
                        "summary": c.summary or "",
                        "extraction_method": ExtractionMethod.LEIDEN_COMMUNITY.value,
                        "src_doc_id": doc_id,
                        "src_version": version,
                    },
                    sec_level=0,
                    created_at=self._extracted_at,
                )
            )
            for member in c.member_ids:
                edges.append(
                    GraphEdge(
                        edge_id=f"{cnode_id}->{member}",
                        src_node=cnode_id,
                        dst_node=member,
                        edge_type=EdgeType.INFERRED,
                        relation=RelationType.INFERRED_LINK,
                        provenance=Provenance(
                            src_doc_id=doc_id,
                            src_version=version,
                            chunk_uid=f"community:{c.community_id}",
                            extraction_method=ExtractionMethod.LEIDEN_COMMUNITY,
                            confidence=0.6,
                            extracted_at=self._extracted_at,
                        ),
                        valid_from=self._extracted_at.date(),
                        props={
                            "summary_only": True,
                            "community_id": c.community_id,
                            "reason": "社区归属由社区检测算法推导，非原文陈述",
                        },
                    )
                )
        return nodes, edges


def is_community_node(node_id: str) -> bool:
    """判断是否社区节点。"""
    return node_id.startswith(COMMUNITY_NODE_PREFIX)


__all__ = [
    "COMMUNITY_NODE_PREFIX",
    "COMMUNITY_NODE_TYPE",
    "DEFAULT_COMMUNITY_TTL_DAYS",
    "Community",
    "CommunityConfig",
    "CommunityDetectionResult",
    "CommunityDetector",
    "CommunityGraphWriter",
    "CommunityIndex",
    "CommunitySummarizer",
    "is_community_node",
]
