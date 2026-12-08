"""FR-7.1 实体链接器 —— 把 query 中的"现象/部件/码值/车型"链接到图谱节点。

M0 采用**规则词典精确匹配**（无外部依赖、可断言、零延迟）：

1. **别名词典**：节点名 + ``props["aliases"]`` + ``props["part_no"]`` + DTC 码。
2. **强约束**：年款/件号/构型不匹配 → 直接排除候选（TA-64 的"强约束优先"）。
3. **模糊兜底**：词典未命中时按最长公共子串（≥2 字）给低置信候选，
   置信度低于阈值 → 不产生种子（宁可无召回，不可错召回）。

链接结果只产出**图谱种子节点 id**，供 ``HybridRetriever`` 的图子图召回与
``BoundedMultiHopReasoner.expand`` 使用。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from vnokh.domain.models import GraphNode

#: 词典命中即采用的置信度
EXACT_CONFIDENCE = 0.95
#: 模糊匹配（最长公共子串）的最高置信度
FUZZY_MAX_CONFIDENCE = 0.6
#: 低于此置信度不产生种子
FUZZY_MIN_CONFIDENCE = 0.35
#: 模糊匹配的最短公共子串长度
MIN_COMMON_LEN = 2

#: DTC 码模式（字母 + 数字 + 可选子码）
_DTC_RE = re.compile(r"\b([A-Z][0-9A-Z]{2,4})\b")
#: 件号模式（字母前缀 + 数字 + 可选连字符）
_PART_NO_RE = re.compile(r"\b([A-Z]{1,4}[-/]?\d{3,8}(?:[-/][A-Z0-9]{1,6})?)\b")

#: 停用词：不参与链接的通用词（避免"电瓶"匹配到无关节点）
STOPWORDS: frozenset[str] = frozenset(
    {
        "这个", "那个", "怎么", "如何", "多少", "什么", "请问", "查询", "一下",
        "故障", "问题", "车辆", "汽车", "我的", "系统", "模块", "总成",
    }
)


@dataclass(frozen=True, slots=True)
class LinkedEntity:
    """一个被链接到图谱节点的 mention。"""

    node_id: str
    mention: str
    confidence: float
    #: 命中方式：``exact``（词典）/ ``fuzzy``（模糊）/ ``dtc`` / ``part_no``
    method: str = "exact"

    @property
    def is_high_confidence(self) -> bool:
        return self.confidence >= EXACT_CONFIDENCE


@dataclass
class LinkResult:
    """实体链接结果。"""

    entities: list[LinkedEntity] = field(default_factory=list)
    #: 未命中的 mention（供诊断）
    unmatched: list[str] = field(default_factory=list)

    @property
    def node_ids(self) -> list[str]:
        """去重后的种子节点 id（保持顺序）。"""
        seen: set[str] = set()
        out: list[str] = []
        for e in self.entities:
            if e.node_id in seen:
                continue
            seen.add(e.node_id)
            out.append(e.node_id)
        return out

    def __len__(self) -> int:
        return len(self.entities)


class EntityLinker:
    """规则词典实体链接器。

    词典来源（全部来自图谱节点自身，不依赖外部词库）：

    - ``node.name`` —— 规范名
    - ``node.label`` —— 显示名
    - ``node.props["aliases"]`` —— 别名列表
    - ``node.props["part_no"]`` —— 件号
    - ``node.props["dtc_code"]`` —— DTC 码
    - ``node.props["variant_id"]`` —— 构型 id（强约束用）

    强约束规则（TA-64）：

    - 节点带 ``variant_id`` 且与当前构型不一致 → 排除
    - 节点带 ``model_year`` 且与当前构型年款不一致 → 排除
    """

    def __init__(self, nodes: Iterable[GraphNode] | None = None) -> None:
        self._nodes: dict[str, GraphNode] = {}
        #: 词典：归一化文本 → 节点 id 列表
        self._dict: dict[str, list[str]] = {}
        self._index: dict[str, GraphNode] = {}
        if nodes:
            self.index_nodes(nodes)

    # ---------- 索引 ----------
    def index_nodes(self, nodes: Iterable[GraphNode]) -> None:
        """重建词典索引（节点变更后调用）。"""
        self._nodes = {n.node_id: n for n in nodes}
        self._dict = {}
        self._index = {}
        for node in nodes:
            self._index[node.node_id] = node
            for term in self._terms_of(node):
                self._dict.setdefault(term, []).append(node.node_id)

    def _terms_of(self, node: GraphNode) -> list[str]:
        terms: list[str] = [node.name]
        if node.label:
            terms.append(node.label)
        aliases = node.props.get("aliases")
        if isinstance(aliases, str):
            terms.append(aliases)
        elif isinstance(aliases, (list, tuple)):
            terms.extend(str(a) for a in aliases)
        part_no = node.props.get("part_no")
        if part_no:
            terms.append(str(part_no))
        dtc_code = node.props.get("dtc_code")
        if dtc_code:
            terms.append(str(dtc_code))
        # 归一化后去重，剔除空串与停用词
        out: list[str] = []
        for term in terms:
            key = _normalize(term)
            if not key or key in STOPWORDS:
                continue
            if key not in out:
                out.append(key)
        return out

    # ---------- 链接 ----------
    def link(
        self,
        text: str,
        *,
        current_variant_id: str | None = None,
        current_model_year: int | None = None,
        limit: int = 8,
    ) -> LinkResult:
        """把 ``text`` 中的 mention 链接到图谱节点。"""
        if not text:
            return LinkResult()
        normalized = _normalize(text)
        found: list[LinkedEntity] = []
        unmatched: list[str] = []
        claimed: set[str] = set()

        # ① 强约束词典匹配（长词优先，避免"PDU"被"配电盒"截断）
        for term in sorted(self._dict, key=len, reverse=True):
            if len(term) < MIN_COMMON_LEN:
                continue
            if term not in normalized:
                continue
            candidates = self._dict[term]
            picked = self._pick(candidates, current_variant_id, current_model_year)
            if picked is None:
                continue
            node = self._index[picked]
            if picked in claimed:
                continue
            claimed.add(picked)
            found.append(
                LinkedEntity(
                    node_id=picked,
                    mention=node.display_name,
                    confidence=EXACT_CONFIDENCE,
                    method="exact",
                )
            )

        # ② DTC 码（不在词典里时按码值模式兜底）
        for code in _DTC_RE.findall(text.upper()):
            node_id = self._find_by_code(code)
            if node_id and node_id not in claimed:
                claimed.add(node_id)
                found.append(
                    LinkedEntity(node_id=node_id, mention=code, confidence=EXACT_CONFIDENCE, method="dtc")
                )

        # ③ 件号
        for part_no in _PART_NO_RE.findall(text.upper()):
            node_id = self._find_by_part_no(part_no)
            if node_id and node_id not in claimed:
                claimed.add(node_id)
                found.append(
                    LinkedEntity(
                        node_id=node_id, mention=part_no, confidence=EXACT_CONFIDENCE, method="part_no"
                    )
                )

        # ④ 模糊兜底：词典未命中任何实体时，按最长公共子串给低置信候选
        if not found:
            found.extend(
                self._fuzzy(normalized, current_variant_id, current_model_year)
            )

        return LinkResult(entities=found[:limit], unmatched=unmatched)

    def _pick(
        self,
        candidate_ids: Sequence[str],
        variant_id: str | None,
        model_year: int | None,
    ) -> str | None:
        """在同名词典条目中按强约束挑选最合适的节点。"""
        viable = [cid for cid in candidate_ids if self._passes(cid, variant_id, model_year)]
        if not viable:
            # 强约束全不通过 → 不链接（宁可不召回，不可错召回）
            return None
        # 优先 variant 匹配，其次名称更长的（更具体）
        return max(viable, key=lambda cid: (self._variant_match(cid, variant_id), len(self._index[cid].name)))

    def _passes(self, node_id: str, variant_id: str | None, model_year: int | None) -> bool:
        node = self._index.get(node_id)
        if node is None:
            return False
        if variant_id:
            node_variant = node.props.get("variant_id")
            if node_variant and str(node_variant) != variant_id:
                return False
        if model_year is not None:
            node_year = node.props.get("model_year")
            if node_year is not None:
                try:
                    if int(node_year) != model_year:
                        return False
                except (TypeError, ValueError):
                    pass
        return True

    def _variant_match(self, node_id: str, variant_id: str | None) -> int:
        if not variant_id:
            return 0
        node = self._index.get(node_id)
        if node is None:
            return 0
        return 1 if str(node.props.get("variant_id")) == variant_id else 0

    def _find_by_code(self, code: str) -> str | None:
        for node in self._index.values():
            if str(node.props.get("dtc_code", "")).upper() == code:
                return node.node_id
        return None

    def _find_by_part_no(self, part_no: str) -> str | None:
        for node in self._index.values():
            if str(node.props.get("part_no", "")).upper() == part_no:
                return node.node_id
        return None

    def _fuzzy(
        self,
        normalized: str,
        variant_id: str | None,
        model_year: int | None,
    ) -> list[LinkedEntity]:
        """模糊兜底：最长公共子串。置信度封顶 ``FUZZY_MAX_CONFIDENCE``。"""
        results: list[LinkedEntity] = []
        for term, node_ids in self._dict.items():
            if len(term) < MIN_COMMON_LEN:
                continue
            common = _longest_common_substring(normalized, term)
            if len(common) < MIN_COMMON_LEN:
                continue
            confidence = min(FUZZY_MAX_CONFIDENCE, len(common) / max(len(term), 1))
            if confidence < FUZZY_MIN_CONFIDENCE:
                continue
            picked = self._pick(node_ids, variant_id, model_year)
            if picked is None:
                continue
            results.append(
                LinkedEntity(
                    node_id=picked,
                    mention=self._index[picked].display_name,
                    confidence=round(confidence, 4),
                    method="fuzzy",
                )
            )
        results.sort(key=lambda e: -e.confidence)
        # 只保留最高分的若干个，避免低分噪声进入图召回
        return results[:3]


def _normalize(text: str) -> str:
    """归一化：小写 + 去空格 + 全角转半角（部分）。"""
    lowered = text.lower().strip()
    return re.sub(r"\s+", "", lowered)


def _longest_common_substring(a: str, b: str) -> str:
    """最长公共子串（DP，O(len(a)*len(b))，短文本足够）。"""
    if not a or not b:
        return ""
    prev = [0] * (len(b) + 1)
    best = 0
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        for j in range(1, len(b) + 1):
            if a[i - 1] == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best:
                    best = cur[j]
        prev = cur
    return "x" * best


__all__ = [
    "EntityLinker",
    "LinkResult",
    "LinkedEntity",
    "EXACT_CONFIDENCE",
    "FUZZY_MIN_CONFIDENCE",
]
