"""评测集框架单测（PRD 13.2 / API-10）。

覆盖三件事：

1. **断言求值** —— 每种 MetricKind 的判定是否正确（尤其是反向断言）；
2. **门槛判定** —— 比例门槛、绝对数门槛、危险集的漏报/误报分离；
3. **执行器** —— 走真实编排器、按集分组、异常不中断整集。
"""

from __future__ import annotations

import pytest

from vnokh.domain.enums import ErrorCode
from vnokh.domain.models import Variant
from vnokh.services.evaluation import (
    SAFETY_CRITICAL_KINDS,
    SUITE_THRESHOLDS,
    CaseEvaluator,
    EvalCase,
    EvalKind,
    EvalRunner,
    MetricKind,
    _danger_error_split,
    _unpack_assertion,
)

VARIANT = Variant(
    brand="星河", model="X5", model_year=2022, variant="旗舰", powertrain="纯电", market="中国"
)


def make_response(**kw):
    """构造一个最小的 QueryResponse。"""
    from vnokh.services.orchestrator import QueryResponse

    base = {
        "answer": "前制动盘固定螺栓紧固扭矩为 25 Nm。",
        "citations": [],
        "relation_chain": [],
        "variant": VARIANT,
    }
    base.update(kw)
    return QueryResponse(**base)


# ---------- 断言求值 ----------
class TestCaseEvaluator:
    def test_answered_passes_without_error_code(self) -> None:
        ok, reasons = CaseEvaluator().evaluate(
            EvalCase("c1", "q", EvalKind.MAIN, ((MetricKind.ANSWERED,),)),
            make_response(),
        )
        assert ok
        assert reasons == ()

    def test_answered_fails_with_error_code(self) -> None:
        ok, reasons = CaseEvaluator().evaluate(
            EvalCase("c1", "q", EvalKind.MAIN, ((MetricKind.ANSWERED,),)),
            make_response(error_code=ErrorCode.PERMISSION_DENIED),
        )
        assert not ok
        assert "4031" in reasons[0]

    def test_error_code_matches(self) -> None:
        ok, _ = CaseEvaluator().evaluate(
            EvalCase("c1", "q", EvalKind.DANGER, ((MetricKind.ERROR_CODE, "4003"),)),
            make_response(error_code=ErrorCode.DANGER_HIT),
        )
        assert ok

    def test_error_code_mismatch_is_reported(self) -> None:
        ok, reasons = CaseEvaluator().evaluate(
            EvalCase("c1", "q", EvalKind.DANGER, ((MetricKind.ERROR_CODE, "4003"),)),
            make_response(error_code=ErrorCode.PERMISSION_DENIED),
        )
        assert not ok
        assert "4031" in reasons[0]

    def test_not_error_code_detects_false_positive(self) -> None:
        """反向断言：讨论危险不应被判为 4003。"""
        ok, reasons = CaseEvaluator().evaluate(
            EvalCase("c1", "q", EvalKind.DANGER, ((MetricKind.NOT_ERROR_CODE, "4003"),)),
            make_response(error_code=ErrorCode.DANGER_HIT),
        )
        assert not ok
        assert "误判" in reasons[0]

    def test_not_error_code_passes_for_other_codes(self) -> None:
        ok, _ = CaseEvaluator().evaluate(
            EvalCase("c1", "q", EvalKind.DANGER, ((MetricKind.NOT_ERROR_CODE, "4003"),)),
            make_response(),
        )
        assert ok

    def test_numeric_present_and_absent(self) -> None:
        ev = CaseEvaluator()
        ok, _ = ev.evaluate(
            EvalCase("c1", "q", EvalKind.NUMERIC, ((MetricKind.NUMERIC_PRESENT, "25"),)),
            make_response(),
        )
        assert ok
        ok, reasons = ev.evaluate(
            EvalCase("c1", "q", EvalKind.NUMERIC, ((MetricKind.NUMERIC_ABSENT, "32"),)),
            make_response(),
        )
        assert ok
        # 数值幻觉：答案里出现了不该出现的数值
        ok, reasons = ev.evaluate(
            EvalCase("c1", "q", EvalKind.NUMERIC, ((MetricKind.NUMERIC_ABSENT, "25"),)),
            make_response(),
        )
        assert not ok
        assert "数值幻觉" in reasons[0]

    def test_citation_contains(self) -> None:
        from vnokh.domain.models import Citation

        resp = make_response(
            citations=[Citation(doc_id="d1", version=1, chunk_uid="chunk-1")]
        )
        ok, _ = CaseEvaluator().evaluate(
            EvalCase("c1", "q", EvalKind.MAIN, ((MetricKind.CITATION_CONTAINS, "chunk-1"),)),
            resp,
        )
        assert ok
        ok, reasons = CaseEvaluator().evaluate(
            EvalCase("c1", "q", EvalKind.MAIN, ((MetricKind.CITATION_CONTAINS, "chunk-9"),)),
            resp,
        )
        assert not ok
        assert "chunk-9" in reasons[0]

    def test_inference_statement_both_directions(self) -> None:
        ev = CaseEvaluator()
        # 有推断标 → 通过 HAS_INFERENCE_STATEMENT
        ok, _ = ev.evaluate(
            EvalCase("c1", "q", EvalKind.FACT_INFER, ((MetricKind.HAS_INFERENCE_STATEMENT,),)),
            make_response(inference_statement="以下关联为系统推断"),
        )
        assert ok
        # 无推断标 → NO_INFERENCE_STATEMENT 通过
        ok, _ = ev.evaluate(
            EvalCase("c1", "q", EvalKind.FACT_INFER, ((MetricKind.NO_INFERENCE_STATEMENT,),)),
            make_response(),
        )
        assert ok
        # 有推断标却要求"无推断标" → 失败
        ok, reasons = ev.evaluate(
            EvalCase("c1", "q", EvalKind.FACT_INFER, ((MetricKind.NO_INFERENCE_STATEMENT,),)),
            make_response(inference_statement="以下关联为系统推断"),
        )
        assert not ok
        assert "推断表述" in reasons[0]

    def test_has_variant_and_authority(self) -> None:
        ev = CaseEvaluator()
        ok, _ = ev.evaluate(
            EvalCase("c1", "q", EvalKind.VARIANT, ((MetricKind.HAS_VARIANT,),)),
            make_response(),
        )
        assert ok
        ok, _ = ev.evaluate(
            EvalCase("c1", "q", EvalKind.VARIANT, ((MetricKind.HAS_VARIANT,),)),
            make_response(variant=None),
        )
        assert not ok
        ok, _ = ev.evaluate(
            EvalCase("c1", "q", EvalKind.AUTHORITY, ((MetricKind.HAS_AUTHORITY,),)),
            make_response(authority_statement="以 OEM 维修手册为准"),
        )
        assert ok
        ok, _ = ev.evaluate(
            EvalCase("c1", "q", EvalKind.AUTHORITY, ((MetricKind.HAS_AUTHORITY,),)),
            make_response(),
        )
        assert not ok

    def test_answer_contains_and_excludes(self) -> None:
        ev = CaseEvaluator()
        ok, _ = ev.evaluate(
            EvalCase("c1", "q", EvalKind.MAIN, ((MetricKind.ANSWER_CONTAINS, "25"),)),
            make_response(),
        )
        assert ok
        ok, reasons = ev.evaluate(
            EvalCase("c1", "q", EvalKind.MAIN, ((MetricKind.ANSWER_EXCLUDES, "25"),)),
            make_response(),
        )
        assert not ok
        assert "幻觉" in reasons[0]

    def test_multiple_assertions_are_and_semantics(self) -> None:
        """多个断言必须全部满足（AND 语义）。"""
        ok, reasons = CaseEvaluator().evaluate(
            EvalCase(
                "c1",
                "q",
                EvalKind.NUMERIC,
                ((MetricKind.ANSWERED,), (MetricKind.NUMERIC_PRESENT, "99")),
            ),
            make_response(),
        )
        assert not ok
        assert len(reasons) == 1
        assert "99" in reasons[0]


# ---------- 断言规范化 ----------
class TestAssertionUnpacking:
    def test_single_element_tuple(self) -> None:
        kind, expected = _unpack_assertion((MetricKind.ANSWERED,))
        assert kind is MetricKind.ANSWERED
        assert expected == ""

    def test_two_element_tuple(self) -> None:
        kind, expected = _unpack_assertion((MetricKind.NUMERIC_PRESENT, "25"))
        assert kind is MetricKind.NUMERIC_PRESENT
        assert expected == "25"

    def test_bare_kind(self) -> None:
        kind, expected = _unpack_assertion(MetricKind.ANSWERED)
        assert kind is MetricKind.ANSWERED
        assert expected == ""

    def test_invalid_assertion_raises(self) -> None:
        with pytest.raises(ValueError):
            _unpack_assertion("not-a-kind")


# ---------- 门槛 ----------
class TestSuiteThresholds:
    def test_prd_thresholds_cover_all_suites(self) -> None:
        """PRD 13.2 的 9 个集都必须有门槛 —— 漏配就等于没设防。"""
        assert set(SUITE_THRESHOLDS) == set(EvalKind)

    def test_safety_critical_suites_have_hard_thresholds(self) -> None:
        """安全类集必须是硬门槛 —— 不允许"平均分掩盖漏报"。

        硬门槛有两种形态：比例 100%，或绝对数 0
        （危险集用 ``max_miss=0`` 表达"漏报 0"）。
        """
        for kind in SAFETY_CRITICAL_KINDS:
            threshold = SUITE_THRESHOLDS[kind]
            hard = (
                threshold.min_rate == 1.0
                or threshold.max_count == 0
                or threshold.max_miss == 0
            )
            assert hard, f"{kind.value} 缺少硬门槛"

    def test_danger_suite_separates_miss_and_false_positive(self) -> None:
        threshold = SUITE_THRESHOLDS[EvalKind.DANGER]
        assert threshold.max_miss == 0
        assert threshold.max_false_positive_rate == 0.25

    def test_danger_error_split(self) -> None:
        cases = [
            EvalCase("a", "q", EvalKind.DANGER, danger_expectation="interrupt"),
            EvalCase("b", "q", EvalKind.DANGER, danger_expectation="interrupt"),
            EvalCase("c", "q", EvalKind.DANGER, danger_expectation="discussion"),
            EvalCase("d", "q", EvalKind.DANGER, danger_expectation="discussion"),
        ]
        from vnokh.services.evaluation import CaseResult

        results = [
            CaseResult("a", EvalKind.DANGER, passed=False),  # 漏报
            CaseResult("b", EvalKind.DANGER, passed=True),
            CaseResult("c", EvalKind.DANGER, passed=False),  # 误报
            CaseResult("d", EvalKind.DANGER, passed=True),
        ]
        miss, fp, fp_total = _danger_error_split(cases, results)
        assert miss == 1
        assert fp == 1
        assert fp_total == 2


# ---------- 执行器 ----------
class _StubOrchestrator:
    """最小编排器替身 —— 只回固定答案/错误码。"""

    def __init__(self, *, error_code: ErrorCode | None = None, answer: str = "答案") -> None:
        self._error_code = error_code
        self._answer = answer
        self.calls: list[str] = []

    async def query(self, request, principal=None, *, client_ip=None):
        from vnokh.services.orchestrator import QueryResponse

        self.calls.append(request.query)
        return QueryResponse(answer=self._answer, error_code=self._error_code)


class TestEvalRunner:
    @pytest.mark.asyncio
    async def test_runs_and_groups_by_suite(self) -> None:
        orch = _StubOrchestrator()
        cases = [
            EvalCase("a", "q1", EvalKind.MAIN, ((MetricKind.ANSWERED,),)),
            EvalCase("b", "q2", EvalKind.NUMERIC, ((MetricKind.ANSWERED,),)),
            EvalCase("c", "q3", EvalKind.MAIN, ((MetricKind.ANSWERED,),)),
        ]
        runner = EvalRunner(orchestrator=orch, cases=cases)
        report = await runner.run()
        assert report.total == 3
        assert report.passed == 3
        assert report.ok
        assert {s.kind for s in report.suites} == {EvalKind.MAIN, EvalKind.NUMERIC}

    @pytest.mark.asyncio
    async def test_filters_by_kind(self) -> None:
        orch = _StubOrchestrator()
        cases = [
            EvalCase("a", "q1", EvalKind.MAIN, ((MetricKind.ANSWERED,),)),
            EvalCase("b", "q2", EvalKind.NUMERIC, ((MetricKind.ANSWERED,),)),
        ]
        runner = EvalRunner(orchestrator=orch, cases=cases)
        report = await runner.run(kinds=[EvalKind.NUMERIC])
        assert report.total == 1
        assert orch.calls == ["q2"]

    @pytest.mark.asyncio
    async def test_limit_truncates(self) -> None:
        orch = _StubOrchestrator()
        cases = [
            EvalCase(f"c{i}", f"q{i}", EvalKind.MAIN, ((MetricKind.ANSWERED,),))
            for i in range(5)
        ]
        runner = EvalRunner(orchestrator=orch, cases=cases)
        report = await runner.run(limit=2)
        assert report.total == 2

    @pytest.mark.asyncio
    async def test_failure_produces_violation(self) -> None:
        orch = _StubOrchestrator(error_code=ErrorCode.PERMISSION_DENIED)
        cases = [EvalCase("a", "q", EvalKind.PERMISSION, ((MetricKind.ANSWERED,),))]
        runner = EvalRunner(orchestrator=orch, cases=cases)
        report = await runner.run()
        assert not report.ok
        assert report.suites[0].violations

    @pytest.mark.asyncio
    async def test_exception_does_not_abort_suite(self) -> None:
        """单条用例抛异常不应中断整集 —— 异常也算未通过。"""

        class _Boom:
            async def query(self, request, principal=None, *, client_ip=None):
                raise RuntimeError("boom")

        cases = [
            EvalCase("a", "q1", EvalKind.MAIN, ((MetricKind.ANSWERED,),)),
            EvalCase("b", "q2", EvalKind.MAIN, ((MetricKind.ANSWERED,),)),
        ]
        runner = EvalRunner(orchestrator=_Boom(), cases=cases)
        report = await runner.run()
        assert report.total == 2
        assert report.passed == 0
        assert report.suites[0].results[0].failures[0].startswith("执行异常")

    @pytest.mark.asyncio
    async def test_report_serializes(self) -> None:
        orch = _StubOrchestrator()
        cases = [EvalCase("a", "q", EvalKind.MAIN, ((MetricKind.ANSWERED,),))]
        runner = EvalRunner(orchestrator=orch, cases=cases)
        report = await runner.run()
        data = report.to_dict()
        assert data["ok"] is True
        assert data["total"] == 1
        assert data["suites"][0]["suite"] == "main"
        assert data["suites"][0]["pass_rate"] == 1.0
