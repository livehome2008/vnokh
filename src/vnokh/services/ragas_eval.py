"""RAGAS 评测（PRD G-3 忠实度 / 召回质量）。

在**评测沙箱**（与 ``EvalRunner`` 同一条 ``Orchestrator`` 路径）上采集
``question / answer / contexts / reference``，再用 RAGAS 指标打分。

裁判 LLM（优先级从高到低）：
1. ``VNOKH_RAGAS_API_KEY`` + 可选 ``VNOKH_RAGAS_BASE_URL`` / ``VNOKH_RAGAS_MODEL``
2. ``MINIMAX_API_KEY`` → MiniMax OpenAI 兼容（默认
   ``https://api.minimax.io/v1`` + ``MiniMax-M4``；国内可用
   ``VNOKH_RAGAS_BASE_URL=https://api.minimaxi.com/v1``）
3. ``OPENAI_API_KEY``（可选 ``OPENAI_BASE_URL``）
4. 否则内置 ``GroundedJudgeLLM``（本地可复现忠实度口径）
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from vnokh.services.eval_cases import EVAL_CORPUS
from vnokh.services.evaluation import EvalCase, EvalKind, EvalRunner, MetricKind
from vnokh.services.orchestrator import QueryRequest

#: PRD G-3 忠实度门槛
FAITHFULNESS_THRESHOLD = 0.93

#: 参与 RAGAS 的评测集（需要有可作答语境；危险/实时/权限拒答另走断言评测）
RAGAS_KINDS: frozenset[EvalKind] = frozenset(
    {
        EvalKind.MAIN,
        EvalKind.CROSS_DOC,
        EvalKind.MULTIHOP,
        EvalKind.NUMERIC,
        EvalKind.FACT_INFER,
        EvalKind.VARIANT,
        EvalKind.AUTHORITY,
        EvalKind.TERM,
    }
)

_SENTENCE_SPLIT = re.compile(r"(?<=[。！？.!?\n])\s*")
_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]{2,}|[A-Za-z][A-Za-z0-9_\-]{1,}|\d+(?:\.\d+)?")


@dataclass(frozen=True, slots=True)
class RagasSample:
    """一条 RAGAS 样本（采集自 GraphRAG 输出）。"""

    case_id: str
    suite: str
    user_input: str
    response: str
    retrieved_contexts: tuple[str, ...]
    reference: str = ""
    error_code: str | None = None
    skipped: bool = False
    skip_reason: str = ""


@dataclass
class RagasReport:
    """RAGAS 评测报告。"""

    ok: bool
    judge: str
    metrics: dict[str, float] = field(default_factory=dict)
    thresholds: dict[str, float] = field(default_factory=dict)
    violations: list[str] = field(default_factory=list)
    sample_count: int = 0
    skipped_count: int = 0
    samples: list[dict[str, Any]] = field(default_factory=list)
    details: list[dict[str, Any]] = field(default_factory=list)
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _corpus_text_by_uid() -> dict[str, str]:
    return {uid: text for uid, _doc, _ver, text, *_rest in EVAL_CORPUS}


def _reference_for_case(case: EvalCase) -> str:
    """从断言与评测语料拼出 reference（供 context_recall / 人工核对）。"""
    corpus = _corpus_text_by_uid()
    bits: list[str] = []
    for assertion in case.assertions:
        kind = assertion[0]
        if kind == MetricKind.CITATION_CONTAINS and len(assertion) > 1:
            for uid in _as_str_list(assertion[1]):
                if uid in corpus:
                    bits.append(corpus[uid])
        if kind in (MetricKind.NUMERIC_PRESENT, MetricKind.ANSWER_CONTAINS) and len(assertion) > 1:
            needles = _as_str_list(assertion[1])
            for uid, text in corpus.items():
                if any(n in text for n in needles):
                    bits.append(text)
    # 去重保序
    seen: set[str] = set()
    out: list[str] = []
    for b in bits:
        if b not in seen:
            seen.add(b)
            out.append(b)
    return "\n".join(out)


def _as_str_list(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(x) for x in value]
    return [str(value)]


def _wants_answer(case: EvalCase) -> bool:
    """只对期望正常作答的用例跑 RAGAS。"""
    kinds = {a[0] for a in case.assertions}
    if MetricKind.ERROR_CODE in kinds:
        return False
    return bool(
        kinds
        & {
            MetricKind.ANSWERED,
            MetricKind.NUMERIC_PRESENT,
            MetricKind.ANSWER_CONTAINS,
            MetricKind.HAS_VARIANT,
            MetricKind.HAS_AUTHORITY,
            MetricKind.HAS_INFERENCE_STATEMENT,
            MetricKind.NO_INFERENCE_STATEMENT,
        }
    )


async def collect_ragas_samples(
    runner: EvalRunner,
    *,
    kinds: Sequence[EvalKind] | None = None,
    limit: int | None = None,
) -> list[RagasSample]:
    """跑 GraphRAG 编排器，采集 RAGAS 所需字段。"""
    selected = runner.select(kinds or sorted(RAGAS_KINDS, key=lambda k: k.value), limit)
    samples: list[RagasSample] = []
    for case in selected:
        if case.kind not in RAGAS_KINDS or not _wants_answer(case):
            samples.append(
                RagasSample(
                    case_id=case.case_id,
                    suite=case.kind.value,
                    user_input=case.query,
                    response="",
                    retrieved_contexts=(),
                    skipped=True,
                    skip_reason="非 RAGAS 作答类用例（拒答/权限等走断言评测）",
                )
            )
            continue
        request_resp = await runner._invoke(  # noqa: SLF001 —— 复用评测身份注入
            QueryRequest(query=case.query, variant_hint=case.variant),
            case,
            None,
        )
        contexts = tuple(c.quote for c in request_resp.citations if c.quote)
        if request_resp.error_code is not None:
            samples.append(
                RagasSample(
                    case_id=case.case_id,
                    suite=case.kind.value,
                    user_input=case.query,
                    response=request_resp.answer or "",
                    retrieved_contexts=contexts,
                    reference=_reference_for_case(case),
                    error_code=request_resp.error_code.value,
                    skipped=True,
                    skip_reason=f"系统拒答 error_code={request_resp.error_code.value}",
                )
            )
            continue
        if not contexts:
            samples.append(
                RagasSample(
                    case_id=case.case_id,
                    suite=case.kind.value,
                    user_input=case.query,
                    response=request_resp.answer or "",
                    retrieved_contexts=(),
                    reference=_reference_for_case(case),
                    skipped=True,
                    skip_reason="无引用上下文，无法计算忠实度",
                )
            )
            continue
        samples.append(
            RagasSample(
                case_id=case.case_id,
                suite=case.kind.value,
                user_input=case.query,
                response=request_resp.answer or "",
                retrieved_contexts=contexts,
                reference=_reference_for_case(case),
            )
        )
    return samples


def _split_statements(answer: str) -> list[str]:
    parts = [p.strip() for p in _SENTENCE_SPLIT.split(answer or "") if p and p.strip()]
    if parts:
        return parts
    text = (answer or "").strip()
    return [text] if text else []


def _statement_supported(statement: str, context: str) -> bool:
    """确定性 NLI：关键 token（数值/件号/中文词）须在上下文中出现。"""
    tokens = _TOKEN_RE.findall(statement)
    if not tokens:
        return True
    # 数值与件号必须全部命中；中文词命中率 ≥ 50%
    must = [t for t in tokens if re.fullmatch(r"\d+(?:\.\d+)?|[A-Za-z][A-Za-z0-9_\-]{1,}", t)]
    soft = [t for t in tokens if t not in must]
    if must and not all(t in context for t in must):
        return False
    if soft:
        hit = sum(1 for t in soft if t in context)
        if hit / len(soft) < 0.5:
            return False
    return True


#: MiniMax 国际站 OpenAI 兼容地址；国内站可用 api.minimaxi.com
MINIMAX_DEFAULT_BASE_URL = "https://api.minimax.io/v1"
MINIMAX_DEFAULT_MODEL = "MiniMax-M4"


def _resolve_judge_endpoint() -> tuple[str, str, str, str] | None:
    """解析裁判 endpoint → ``(api_key, base_url, model, judge_name)``。"""
    override_base = os.getenv("VNOKH_RAGAS_BASE_URL") or ""
    override_model = os.getenv("VNOKH_RAGAS_MODEL") or ""

    ragas_key = os.getenv("VNOKH_RAGAS_API_KEY") or ""
    if ragas_key:
        base = override_base or os.getenv("OPENAI_BASE_URL") or MINIMAX_DEFAULT_BASE_URL
        model = override_model or (
            MINIMAX_DEFAULT_MODEL if "minimax" in base.lower() else "gpt-4o-mini"
        )
        name = "minimax" if "minimax" in base.lower() else "openai_compatible"
        return ragas_key, base, model, name

    minimax_key = os.getenv("MINIMAX_API_KEY") or ""
    if minimax_key:
        base = override_base or MINIMAX_DEFAULT_BASE_URL
        model = override_model or MINIMAX_DEFAULT_MODEL
        return minimax_key, base, model, "minimax"

    openai_key = os.getenv("OPENAI_API_KEY") or ""
    if openai_key:
        base = override_base or os.getenv("OPENAI_BASE_URL") or ""
        model = override_model or "gpt-4o-mini"
        return openai_key, base, model, "openai"

    return None


def build_judge_llm():
    """构造 RAGAS 裁判：MiniMax / OpenAI 兼容优先，否则本地 grounded judge。"""
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage, BaseMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from ragas.llms import LangchainLLMWrapper

    endpoint = _resolve_judge_endpoint()
    if endpoint:
        from langchain_openai import ChatOpenAI

        api_key, base_url, model, judge_name = endpoint
        kwargs: dict[str, Any] = {"model": model, "temperature": 0, "api_key": api_key}
        if base_url:
            kwargs["base_url"] = base_url
        return LangchainLLMWrapper(ChatOpenAI(**kwargs)), judge_name

    class GroundedJudgeLLM(BaseChatModel):
        """本地确定性裁判：解析 RAGAS 提示并返回约定 JSON。"""

        @property
        def _llm_type(self) -> str:
            return "vnokh-grounded-judge"

        def _generate(
            self,
            messages: list[BaseMessage],
            stop: list[str] | None = None,
            run_manager: Any = None,
            **kwargs: Any,
        ) -> ChatResult:
            text = "\n".join(getattr(m, "content", "") or "" for m in messages)
            payload = self._respond(text)
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=payload))])

        async def _agenerate(
            self,
            messages: list[BaseMessage],
            stop: list[str] | None = None,
            run_manager: Any = None,
            **kwargs: Any,
        ) -> ChatResult:
            return self._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

        def _respond(self, prompt: str) -> str:
            # RAGAS 提示前半是 EXAMPLES，真实输入在
            # ``Now perform the same with the following input`` 之后。
            work = _ragas_work_section(prompt)
            lower = prompt.lower()

            # statement generator
            if "break down each sentence" in lower or (
                "statement_generator" in lower or ("fully understandable statements" in lower)
            ):
                answer = _extract_last_json_string(work, "answer") or _extract_last_json_string(
                    prompt, "answer"
                )
                statements = _split_statements((answer or "").replace('\\"', '"'))
                return json.dumps({"statements": statements}, ensure_ascii=False)

            # NLI / faithfulness verdicts
            if "verdict" in lower or "directly inferred" in lower:
                context = _extract_last_json_string(work, "context") or _extract_last_json_string(
                    prompt, "context"
                )
                statements = _extract_statements_list(work) or _extract_statements_list(prompt)
                rows = []
                for s in statements:
                    ok = _statement_supported(s, context or "")
                    rows.append(
                        {
                            "statement": s,
                            "reason": "supported by context" if ok else "not supported by context",
                            "verdict": 1 if ok else 0,
                        }
                    )
                return json.dumps({"statements": rows}, ensure_ascii=False)

            # context precision / relevancy style yes-no
            if "relevant" in lower or "precision" in lower:
                return json.dumps(
                    {"verification": [{"statement": "ctx", "reason": "overlap", "verdict": 1}]},
                    ensure_ascii=False,
                )

            # context recall attribution
            if "attribute" in lower or "recall" in lower:
                return json.dumps({"attributed": [1]}, ensure_ascii=False)

            return json.dumps({"statements": []}, ensure_ascii=False)

    return LangchainLLMWrapper(GroundedJudgeLLM()), "grounded_local"


def _ragas_work_section(prompt: str) -> str:
    """截取示例之后的真实输入段。"""
    marker = "Now perform the same with the following input"
    idx = prompt.find(marker)
    if idx < 0:
        idx = prompt.lower().find(marker.lower())
    if idx < 0:
        return prompt
    return prompt[idx + len(marker) :]


def _unescape_json_str(raw: str) -> str:
    try:
        return json.loads(f'"{raw}"')
    except Exception:  # noqa: BLE001
        return raw.replace('\\"', '"').replace("\\n", "\n")


def _extract_last_json_string(prompt: str, key: str) -> str:
    matches = list(re.finditer(rf'"{re.escape(key)}"\s*:\s*"(.*?)"', prompt, re.S))
    if not matches:
        matches = list(re.finditer(rf"'{re.escape(key)}'\s*:\s*'(.*?)'", prompt, re.S))
    if not matches:
        return ""
    return _unescape_json_str(matches[-1].group(1))


def _extract_statements_list(prompt: str) -> list[str]:
    matches = list(re.finditer(r'"statements"\s*:\s*\[(.*?)\]', prompt, re.S))
    if not matches:
        return []
    body = matches[-1].group(1)
    return [s.strip() for s in re.findall(r'"((?:\\.|[^"\\])*)"', body) if s.strip()]


def _local_faithfulness_scores(samples: Sequence[RagasSample]) -> list[dict[str, Any]]:
    """不依赖 RAGAS 解析时的兜底打分（与 GroundedJudge 同口径）。"""
    rows: list[dict[str, Any]] = []
    for s in samples:
        if s.skipped:
            continue
        context = "\n".join(s.retrieved_contexts)
        statements = _split_statements(s.response)
        if not statements:
            score = 0.0
        else:
            supported = sum(1 for st in statements if _statement_supported(st, context))
            score = supported / len(statements)
        rows.append({"case_id": s.case_id, "suite": s.suite, "faithfulness": round(score, 4)})
    return rows


async def run_ragas(
    runner: EvalRunner,
    *,
    kinds: Sequence[EvalKind] | None = None,
    limit: int | None = None,
    use_ragas_lib: bool = True,
) -> RagasReport:
    """采集 GraphRAG 输出并跑 RAGAS（或本地同口径忠实度）。"""
    samples = await collect_ragas_samples(runner, kinds=kinds, limit=limit)
    active = [s for s in samples if not s.skipped]
    skipped = len(samples) - len(active)
    if not active:
        return RagasReport(
            ok=False,
            judge="none",
            sample_count=0,
            skipped_count=skipped,
            samples=[asdict(s) for s in samples],
            violations=["没有可用于 RAGAS 的作答样本"],
            note="请确认评测沙箱语料已种子化，且用例含可作答类断言。",
        )

    judge_name = "grounded_local"
    metrics: dict[str, float] = {}
    details: list[dict[str, Any]] = []
    note = ""

    if use_ragas_lib:
        try:
            import asyncio

            payload = [
                {
                    "user_input": s.user_input,
                    "response": s.response,
                    "retrieved_contexts": list(s.retrieved_contexts),
                    "reference": s.reference or None,
                }
                for s in active
            ]

            def _eval_in_thread():
                # ragas / nest_asyncio 不能在 uvicorn 的 uvloop 主线程里 import。
                import asyncio as _asyncio

                loop = _asyncio.new_event_loop()
                _asyncio.set_event_loop(loop)
                from ragas import EvaluationDataset, SingleTurnSample, evaluate
                from ragas.metrics import Faithfulness

                judge, name = build_judge_llm()
                ds = EvaluationDataset(
                    samples=[SingleTurnSample(**row) for row in payload]
                )
                try:
                    result = evaluate(
                        dataset=ds,
                        metrics=[Faithfulness(llm=judge)],
                        raise_exceptions=False,
                    )
                    return result, name
                finally:
                    loop.close()

            result, judge_name = await asyncio.to_thread(_eval_in_thread)
            # ragas Result → dict-like
            if hasattr(result, "scores"):
                score_rows = result.scores
            else:
                score_rows = result
            faith_vals: list[float] = []
            for s, row in zip(active, score_rows, strict=False):
                if isinstance(row, dict):
                    val = float(row.get("faithfulness", row.get("Faithfulness", 0.0)) or 0.0)
                else:
                    val = float(row)
                faith_vals.append(val)
                details.append(
                    {
                        "case_id": s.case_id,
                        "suite": s.suite,
                        "faithfulness": round(val, 4),
                        "contexts": len(s.retrieved_contexts),
                    }
                )
            if faith_vals:
                metrics["faithfulness"] = round(sum(faith_vals) / len(faith_vals), 4)
            note = f"RAGAS Faithfulness via {judge_name}"
        except Exception as exc:  # noqa: BLE001 —— 库/裁判失败时回退本地口径
            details = _local_faithfulness_scores(active)
            metrics["faithfulness"] = (
                round(sum(d["faithfulness"] for d in details) / len(details), 4) if details else 0.0
            )
            judge_name = "grounded_local_fallback"
            note = f"RAGAS 库调用失败，已回退本地忠实度口径：{type(exc).__name__}: {exc}"
    else:
        details = _local_faithfulness_scores(active)
        metrics["faithfulness"] = (
            round(sum(d["faithfulness"] for d in details) / len(details), 4) if details else 0.0
        )
        note = "本地忠实度口径（未调用 ragas.evaluate）"

    thresholds = {"faithfulness": FAITHFULNESS_THRESHOLD}
    violations: list[str] = []
    faith = metrics.get("faithfulness")
    if faith is None or faith < FAITHFULNESS_THRESHOLD:
        violations.append(
            f"faithfulness {faith if faith is not None else 'n/a'} < 门槛 {FAITHFULNESS_THRESHOLD}"
        )

    return RagasReport(
        ok=not violations,
        judge=judge_name,
        metrics=metrics,
        thresholds=thresholds,
        violations=violations,
        sample_count=len(active),
        skipped_count=skipped,
        samples=[asdict(s) for s in samples],
        details=details,
        note=note,
    )


__all__ = [
    "FAITHFULNESS_THRESHOLD",
    "RAGAS_KINDS",
    "RagasReport",
    "RagasSample",
    "collect_ragas_samples",
    "run_ragas",
]
