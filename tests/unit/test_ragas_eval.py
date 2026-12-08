"""RAGAS 评测采集与本地忠实度口径。"""

from __future__ import annotations

import pytest

from vnokh.services.ragas_eval import (
    FAITHFULNESS_THRESHOLD,
    RagasSample,
    _local_faithfulness_scores,
    _statement_supported,
)


def test_statement_supported_requires_numeric_in_context() -> None:
    assert _statement_supported("紧固扭矩为 25 Nm。", "前制动盘固定螺栓紧固扭矩为 25 Nm。")
    assert not _statement_supported("紧固扭矩为 32 Nm。", "前制动盘固定螺栓紧固扭矩为 25 Nm。")


def test_resolve_judge_endpoint_prefers_minimax(monkeypatch) -> None:
    from vnokh.services.ragas_eval import (
        MINIMAX_DEFAULT_BASE_URL,
        MINIMAX_DEFAULT_MODEL,
        _resolve_judge_endpoint,
    )

    monkeypatch.delenv("VNOKH_RAGAS_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("MINIMAX_API_KEY", "mm-test-key")
    endpoint = _resolve_judge_endpoint()
    assert endpoint is not None
    key, base, model, name = endpoint
    assert key == "mm-test-key"
    assert base == MINIMAX_DEFAULT_BASE_URL
    assert model == MINIMAX_DEFAULT_MODEL
    assert name == "minimax"


def test_local_faithfulness_scores_average() -> None:
    samples = [
        RagasSample(
            case_id="a",
            suite="main",
            user_input="q",
            response="紧固扭矩为 25 Nm。",
            retrieved_contexts=("前制动盘固定螺栓紧固扭矩为 25 Nm。",),
        ),
        RagasSample(
            case_id="b",
            suite="main",
            user_input="q",
            response="紧固扭矩为 99 Nm。",
            retrieved_contexts=("前制动盘固定螺栓紧固扭矩为 25 Nm。",),
            skipped=True,
            skip_reason="x",
        ),
    ]
    rows = _local_faithfulness_scores(samples)
    assert len(rows) == 1
    assert rows[0]["faithfulness"] == 1.0
    assert FAITHFULNESS_THRESHOLD == 0.93


@pytest.mark.asyncio
async def test_run_ragas_on_eval_sandbox() -> None:
    from fastapi.testclient import TestClient

    from vnokh.api.app import build_app, register_routes
    from vnokh.services.evaluation import EvalKind
    from vnokh.services.ragas_eval import run_ragas

    app = build_app()
    register_routes(app)
    with TestClient(app) as client:
        runner = client.app.state.vnokh.eval_runner
        assert runner is not None
        report = await run_ragas(
            runner,
            kinds=[EvalKind.MAIN, EvalKind.NUMERIC],
            limit=10,
            use_ragas_lib=True,
        )
    assert report.sample_count >= 1
    assert "faithfulness" in report.metrics
    assert 0.0 <= report.metrics["faithfulness"] <= 1.0
