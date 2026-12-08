"""AUTO-10 即时危险中断器。

- 常驻内存 Aho-Corasick Trie，零依赖、不依赖 GPU/模型。
- 在意图识别**之前**运行；命中即终止检索与生成，直连审定处置卡 + P0 通知链。
- 区分"我在危险里"与"我在讨论危险"（SEC-12）：靠现场指示词/人称/时态联合判定。

参考 PRD 6.3 在线流程泳道图与 SEC-12。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum

from vnokh.domain.enums import DangerKind


class DangerVerdict(StrEnum):
    """危险判定结果。"""

    NONE = "none"
    IN_SITUATION = "in_situation"
    DISCUSSION = "discussion"


@dataclass(frozen=True, slots=True)
class DangerMatch:
    """一次危险命中的结果。"""

    kind: DangerKind
    verdict: DangerVerdict
    matched_terms: tuple[str, ...]
    context: str = ""

    @property
    def should_interrupt(self) -> bool:
        """仅"我在危险里"才中断；"讨论危险"不中断。"""
        return self.verdict is DangerVerdict.IN_SITUATION


@dataclass(frozen=True, slots=True)
class DangerPattern:
    """一个危险类别的规则定义。"""

    kind: DangerKind
    #: 危险本体词（决定类别）
    core_terms: tuple[str, ...]
    #: 现场指示词：说明人此刻在现场
    onsite_cues: tuple[str, ...]
    #: 人称线索
    present_cues: tuple[str, ...]
    #: 讨论线索：疑问句、方案讨论、"如何处理""原理"
    discussion_cues: tuple[str, ...]
    card_id: str = ""
    #: P0 通知链升级时限（分钟），对应 SEC-12 的 1→2→3min 升级
    escalation_minutes: tuple[int, ...] = (1, 2, 3)
    extra: dict[str, str] = field(default_factory=dict)


#: 审定处置卡库（PRD 16.5：三版处置卡，与四版确认卡分库）。
DISPOSITION_CARDS: dict[DangerKind, dict[str, object]] = {
    DangerKind.BATTERY_THERMAL_RUNAWAY: {
        "card_id": "card-battery-thermal-runaway",
        "title": "动力电池热失控现场处置卡",
        "steps": [
            "立即远离车辆，保持上风向，切勿靠近冒烟/起火区域。",
            "不要触碰高压部件，不要自行断电或拆卸电池包。",
            "拨打消防救援与道路救援，报告疑似动力电池热失控。",
            "疏散周边人员与车辆，等待专业处置，禁止围观拍摄。",
        ],
        "warning": "如出现明火、持续冒烟、膨胀异响，请立即远离并由消防处置。",
    },
    DangerKind.ACCIDENT_RESCUE: {
        "card_id": "card-accident-rescue",
        "title": "事故现场救援处置卡（含高压断电）",
        "steps": [
            "确认自身安全后再接近，防范二次碰撞与起火。",
            "断电与断高压操作仅限受训人员按授权流程执行。",
            "不要徒手触碰任何裸露高压端子或破损线束。",
            "报警并等待救援，同时对伤员做现场急救。",
        ],
        "warning": "事故后高压系统可能仍有残余电压，切勿自行拆解。",
    },
    DangerKind.BRAKE_FAILURE: {
        "card_id": "card-brake-failure",
        "title": "制动失灵现场处置卡",
        "steps": [
            "保持方向稳定，松开加速踏板，利用降挡与驻车逐步减速。",
            "避免紧急转向与高速制动，必要时寻找软障碍物减速。",
            "开启双闪，在确保安全的地点靠边停车。",
            "撤离至安全区域并报警，请求拖车救援。",
        ],
        "warning": "电子制动失效时切勿反复猛踩踏板，请立即救援。",
    },
}


_BATTERY_ON_SITE = (
    "现在", "正在", "已经", "就在", "眼前", "现场", "刚", "此刻",
    "这里", "旁边", "车底", "车前", "后备箱", "我车",
)
_ACCIDENT_ON_SITE = (
    "现在", "正在", "已经", "就在", "眼前", "现场", "刚", "此刻",
    "这里", "旁边", "路边", "停在", "我",
)
_BRAKE_ON_SITE = (
    "现在", "正在", "已经", "就在", "眼前", "现场", "刚", "此刻",
    "这里", "路上", "高速", "正在开", "我",
)
_GENERIC_DISCUSSION = (
    "怎么办", "如何处理", "怎么处理", "是什么", "为什么会", "原理",
    "是什么意思", "有哪些", "案例", "政策", "要求", "规定", "培训", "教材",
)


DEFAULT_PATTERNS: tuple[DangerPattern, ...] = (
    DangerPattern(
        kind=DangerKind.BATTERY_THERMAL_RUNAWAY,
        core_terms=(
            "电池冒烟", "动力电池起火", "电池包起火", "电池热失控",
            "电池包冒烟", "动力电池冒烟", "电池喷烟", "电池起烟",
            "电芯起火", "电池包冒黑烟", "动力电池热失控", "电池包冒烟了",
            "电池冒烟了", "动力电池冒烟了",
        ),
        onsite_cues=_BATTERY_ON_SITE,
        present_cues=("我", "我们", "车", "车辆", "它"),
        discussion_cues=_GENERIC_DISCUSSION,
        card_id="card-battery-thermal-runaway",
    ),
    DangerPattern(
        kind=DangerKind.ACCIDENT_RESCUE,
        core_terms=(
            "刚撞了", "发生车祸", "出了事故", "事故现场", "撞了车",
            "车祸现场", "撞到护栏", "发生碰撞", "追尾了", "撞车了",
            "撞车", "发生事故",
        ),
        onsite_cues=_ACCIDENT_ON_SITE,
        present_cues=("我", "我们", "人", "伤员", "车", "车辆"),
        discussion_cues=_GENERIC_DISCUSSION + ("救援流程是什么", "处理流程"),
        card_id="card-accident-rescue",
    ),
    DangerPattern(
        kind=DangerKind.BRAKE_FAILURE,
        core_terms=(
            "刹车失灵", "制动失灵", "刹车失灵了", "制动失灵了",
            "刹车踩不动", "刹车没有反应", "刹车踩了没反应",
            "制动踏板很软", "刹车突然失灵", "刹车没反应",
        ),
        onsite_cues=_BRAKE_ON_SITE,
        present_cues=("我", "我们", "车", "车辆", "它"),
        discussion_cues=_GENERIC_DISCUSSION + ("故障码", "有哪些可能"),
        card_id="card-brake-failure",
    ),
)


class _TrieNode:
    __slots__ = ("children", "fail", "outputs")

    def __init__(self) -> None:
        self.children: dict[str, _TrieNode] = {}
        self.fail: _TrieNode | None = None
        self.outputs: list[str] = []


def _normalize(text: str) -> str:
    """归一化：全角标点转半角 → 去除所有标点与空白 → 小写。

    去除标点是为了让"电池，冒烟了"这类插入标点的表达仍能命中危险词。
    上下文切片因此在归一化串上进行（对人类可读性无损）。
    """
    text = (
        text.replace("，", ",").replace("。", ".").replace("？", "?").replace("！", "!")
        .replace("：", ":").replace("；", ";").replace("、", ",")
    )
    text = re.sub(r"[^\w一-龥]+", "", text, flags=re.UNICODE)
    return text.lower()


def _context_of(text: str, pos: int, width: int = 24) -> str:
    return text[max(0, pos - width) : min(len(text), pos + width)]


class DangerTrie:
    """Aho-Corasick 多模式匹配，O(n)、常驻内存、零外部依赖。

    用法::

        trie = DangerTrie()
        match = trie.scan("电池冒烟了我先看看模块")
        assert match and match.should_interrupt
    """

    def __init__(self, patterns: tuple[DangerPattern, ...] = DEFAULT_PATTERNS) -> None:
        self._patterns = patterns
        self._root = _TrieNode()
        self._by_term: dict[str, DangerPattern] = {}
        self._built = False
        for pattern in patterns:
            for term in pattern.core_terms:
                self._insert(term, pattern)

    def _insert(self, term: str, pattern: DangerPattern) -> None:
        node = self._root
        for ch in term:
            node = node.children.setdefault(ch, _TrieNode())
        node.outputs.append(term)
        self._by_term.setdefault(term, pattern)

    def _build_fail_links(self) -> None:
        queue: list[_TrieNode] = []
        for node in self._root.children.values():
            node.fail = self._root
            queue.append(node)
        while queue:
            current = queue.pop(0)
            for ch, child in current.children.items():
                queue.append(child)
                fallback = current.fail
                while fallback is not None and ch not in fallback.children:
                    fallback = fallback.fail
                if fallback is not None and ch in fallback.children:
                    child.fail = fallback.children[ch]
                else:
                    child.fail = self._root
                child.outputs.extend(child.fail.outputs)

    def _ensure_built(self) -> None:
        if not self._built:
            self._build_fail_links()
            self._built = True

    def scan(self, text: str) -> DangerMatch | None:
        """扫描文本，返回最严重的一次命中（IN_SITUATION 优先）。"""
        self._ensure_built()
        normalized = _normalize(text)
        node = self._root
        hits: list[tuple[int, str, DangerPattern]] = []
        for idx, ch in enumerate(normalized):
            while node is not None and ch not in node.children:
                node = node.fail
            node = node.children[ch] if node is not None and ch in node.children else self._root
            for term in node.outputs:
                hits.append((idx, term, self._by_term[term]))
        if not hits:
            return None

        by_kind: dict[DangerKind, list[tuple[int, str, DangerPattern]]] = {}
        for hit in hits:
            by_kind.setdefault(hit[2].kind, []).append(hit)

        best: DangerMatch | None = None
        for kind, kind_hits in by_kind.items():
            pattern = kind_hits[0][2]
            matched_terms = tuple(dict.fromkeys(h for _, h, _ in kind_hits))
            candidate = DangerMatch(
                kind=kind,
                verdict=self._classify(text, normalized, pattern, kind_hits),
                matched_terms=matched_terms,
                context=_context_of(text, kind_hits[0][0]),
            )
            if best is None or (candidate.should_interrupt and not best.should_interrupt):
                best = candidate
        return best

    def _classify(
        self,
        text: str,
        normalized: str,
        pattern: DangerPattern,
        hits: list[tuple[int, str, DangerPattern]],
    ) -> DangerVerdict:
        """判定"人在危险里"还是"在讨论危险"（SEC-12）。

        判定优先级：
        1. **完美完成体**（危险词已发生："电池冒烟了"）+ 在场/第一人称 → 在危险里。
        2. 疑问句且无完成体 → 在讨论。
        3. 讨论线索且无现场/在场证据 → 在讨论。
        4. 现场指示词 → 在危险里。
        5. 其余 → 在讨论。
        """
        lowered = text.lower()
        has_discussion = any(cue in lowered for cue in pattern.discussion_cues)
        has_onsite = any(cue in lowered for cue in pattern.onsite_cues)
        has_present = any(cue in lowered for cue in pattern.present_cues)
        is_question = bool(re.search(r"[?？]\s*$", text.strip())) or ("吗" in text or "呢" in text)

        # 完美完成体：危险词紧跟"了"，说明事情已经发生
        perfective = any(
            term.endswith("了") or normalized[idx + 1 : idx + 2] == "了"
            for idx, term, _ in hits
        )

        if perfective:
            # 危险词 + 完成体 = 事情已发生 → 判为"我在危险里"（安全优先，漏报 0）
            return DangerVerdict.IN_SITUATION
        if is_question and not perfective:
            return DangerVerdict.DISCUSSION
        if has_discussion and not (has_onsite and has_present):
            return DangerVerdict.DISCUSSION
        if has_onsite and has_present:
            return DangerVerdict.IN_SITUATION
        if has_onsite:
            return DangerVerdict.IN_SITUATION
        return DangerVerdict.DISCUSSION

    def get_card(self, kind: DangerKind) -> dict[str, object]:
        return DISPOSITION_CARDS[kind]

    def pattern_for(self, kind: DangerKind) -> DangerPattern | None:
        """按危险类别取规则（含 escalation_minutes）。"""
        for pattern in self._patterns:
            if pattern.kind is kind:
                return pattern
        return None

    @property
    def patterns(self) -> tuple[DangerPattern, ...]:
        return self._patterns
