"""查询改写 / HyDE（FR-8）。

弱网与码值精确问跳过改写（NFR-1 / TA-70）：
宁可直接走精确路，也不要用改写把件号改糊。
"""

from __future__ import annotations

from dataclasses import dataclass

from vnokh.ports.protocols import LLM
from vnokh.services.sql_recall import extract_exact_tokens

_HYDE_PROMPT = (
    "请用一段可能出现在维修手册中的中文段落描述与下列问题相关的事实，"
    "不要直接回答问题，不要编造具体扭矩/压力等数值，不要输出解释。\n"
    "问题：{query}"
)


@dataclass(frozen=True, slots=True)
class RewriteResult:
    """改写结果。"""

    query: str
    original: str
    hyde: str = ""
    skipped: bool = False
    reason: str = ""


class QueryRewriter:
    """轻量改写器：可选 HyDE 扩写检索查询。"""

    def __init__(self, llm: LLM | None = None, *, enabled: bool = True) -> None:
        self._llm = llm
        self._enabled = enabled

    def rewrite(self, query: str, *, channel: str = "app") -> RewriteResult:
        original = query
        if not self._enabled or not query.strip():
            return RewriteResult(query=query, original=original, skipped=True, reason="disabled")
        if "weak" in (channel or "").lower():
            return RewriteResult(query=query, original=original, skipped=True, reason="weak_net")
        if extract_exact_tokens(query):
            return RewriteResult(query=query, original=original, skipped=True, reason="exact_token")
        if self._llm is None:
            return RewriteResult(query=query, original=original, skipped=True, reason="no_llm")

        prompt = _HYDE_PROMPT.format(query=query.strip())
        try:
            hyde = (self._llm.generate(prompt, max_tokens=180) or "").strip()
        except Exception:  # noqa: BLE001 —— 改写失败不得阻断主链路
            return RewriteResult(query=query, original=original, skipped=True, reason="llm_error")
        if not hyde or hyde == query or "未在知识库" in hyde:
            return RewriteResult(query=query, original=original, skipped=True, reason="empty_hyde")
        # 检索用：原问 + 假设段落；展示/审计仍用 original
        combined = f"{query.strip()}\n{hyde}"
        return RewriteResult(query=combined, original=original, hyde=hyde, skipped=False)


__all__ = ["QueryRewriter", "RewriteResult"]
