"""确定性 Fake 模型适配器（Provider 端口的测试实现）。

真实 LLM（Qwen3-32B 本地）与嵌入（bge-m3）通过同样的端口接入；
测试中一律用 Fake，保证可重放、可断言（NFR-6 可维护性 / 测试确定性）。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence

from vnokh.ports.protocols import LLM, Embedder, Reranker
from vnokh.services.costing import TokenUsage


class FakeLLM(LLM):
    """确定性假 LLM。

    行为：
    - ``generate`` 从 prompt 的 ``<chunks>`` 里抽取事实，生成一个**只引用原文数值**的答案。
    - 若 prompt 里含"未在知识库中找到"指令关键词且无 chunk → 返回固定拒答。
    - 可通过 ``responses`` 字典按 prompt 关键字覆盖输出。
    - ``last_usage`` 报告 token 用量（按字符数近似，供成本围栏测试）。
    """

    def __init__(self, responses: dict[str, str] | None = None, default: str | None = None) -> None:
        self._responses = responses or {}
        self._default = default
        self.prompts: list[str] = []
        self._last_usage: TokenUsage | None = None

    @property
    def last_usage(self) -> TokenUsage | None:
        """最近一次调用的 token 用量。"""
        return self._last_usage

    def generate(self, prompt: str, *, max_tokens: int = 512) -> str:
        self.prompts.append(prompt)
        self._last_usage = TokenUsage(
            prompt_tokens=_approx_tokens(prompt),
            completion_tokens=0,
        )
        for keyword, response in self._responses.items():
            if keyword in prompt:
                self._last_usage = TokenUsage(
                    prompt_tokens=_approx_tokens(prompt),
                    completion_tokens=_approx_tokens(response),
                )
                return response
        if self._default is not None:
            self._last_usage = TokenUsage(
                prompt_tokens=_approx_tokens(prompt),
                completion_tokens=_approx_tokens(self._default),
            )
            return self._default

        # HyDE / 改写提示：没有 <chunks>，返回中性手册风格段落（不含具体数值）
        if "不要直接回答" in prompt or "假设段落" in prompt or "HyDE" in prompt:
            q = re.sub(r"^.*问题[：:]\s*", "", prompt, flags=re.S).strip()[:40]
            hyde = f"维修手册相关章节描述了关于「{q or '该主题'}」的检查方法、更换步骤与规格说明。"
            self._last_usage = TokenUsage(
                prompt_tokens=_approx_tokens(prompt),
                completion_tokens=_approx_tokens(hyde),
            )
            return hyde

        chunks = _extract_section(prompt, "chunks")
        if not chunks:
            return "未在知识库中找到相关信息。"
        # 只复述第一片原文，保证数值锚定在原文集合内
        first = chunks[0].strip()
        self._last_usage = TokenUsage(
            prompt_tokens=_approx_tokens(prompt),
            completion_tokens=_approx_tokens(first),
        )
        return first

    def structured(self, prompt: str, schema: dict) -> dict:
        self._last_usage = TokenUsage(prompt_tokens=_approx_tokens(prompt))
        # 意图兜底：按关键词给确定性分类，便于 CascadedIntentClassifier 测试
        schema_text = str(schema)
        if "intent" in schema_text or "意图" in prompt:
            lowered = prompt.lower()
            if any(k in prompt for k in ("投诉", "差评", "维权")):
                return {"intent": "feedback_complaint", "confidence": 0.72}
            if any(k in prompt for k in ("天气", "股市", "写一首", "情书")):
                return {"intent": "out_of_scope", "confidence": 0.7}
            if "intent" in lowered or "kb_qa" in schema_text:
                return {"intent": "kb_qa", "confidence": 0.6}
        return {}


def _approx_tokens(text: str) -> int:
    """token 数近似：中文按字，英文按 4 字符/token（经验值，确定性）。"""
    if not text:
        return 0
    cjk = len(re.findall(r"[一-龥]", text))
    rest = len(re.sub(r"[一-龥]", "", text))
    return cjk + (rest + 3) // 4


class FakeEmbedder(Embedder):
    """确定性假嵌入器：基于 token 哈希投影到固定维度。"""

    def __init__(self, dim: int = 64) -> None:
        self.dim = dim

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._vector(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vector(text)

    def _vector(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        for token in _tokenize(text):
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            idx = int.from_bytes(digest[:2], "big") % self.dim
            sign = 1.0 if digest[2] % 2 == 0 else -1.0
            vec[idx] += sign
        norm = sum(v * v for v in vec) ** 0.5
        if norm == 0:
            return vec
        return [v / norm for v in vec]


class FakeReranker(Reranker):
    """确定性假重排器：按候选文本与查询的 token 重叠度排序。"""

    def rerank(self, query: str, candidates: Sequence[str], top_k: int = 10) -> list[int]:
        q = set(_tokenize(query))
        scored = []
        for idx, cand in enumerate(candidates):
            overlap = len(q & set(_tokenize(cand)))
            scored.append((-overlap, idx))
        scored.sort()
        return [idx for _, idx in scored[:top_k]]


def _tokenize(text: str) -> list[str]:
    """中英混合分词：英文按词，中文按字 + 二元组。"""
    lowered = text.lower()
    tokens = re.findall(r"[a-z0-9]+", lowered)
    cjk = re.findall(r"[一-龥]", lowered)
    tokens.extend(cjk)
    tokens.extend(a + b for a, b in zip(cjk, cjk[1:], strict=False))
    return tokens


def _extract_section(prompt: str, tag: str) -> list[str]:
    match = re.search(rf"<{tag}>(.*?)</{tag}>", prompt, re.S)
    if not match:
        return []
    return [line for line in match.group(1).splitlines() if line.strip()]
