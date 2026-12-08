"""意图三级漏斗 + 查询改写。"""

from __future__ import annotations

from vnokh.adapters.fake_models import FakeLLM
from vnokh.domain.enums import Intent
from vnokh.services.intent import CascadedIntentClassifier, HeuristicIntentClassifier
from vnokh.services.query_rewrite import QueryRewriter


def test_cascade_rules_still_win() -> None:
    clf = CascadedIntentClassifier(llm=FakeLLM())
    assert clf.classify("现在胎压多少").intent is Intent.REALTIME_PROBE


def test_cascade_heuristic_feedback() -> None:
    clf = CascadedIntentClassifier(llm=FakeLLM())
    assert clf.classify("我要投诉你们的服务太差了").intent is Intent.FEEDBACK_COMPLAINT


def test_cascade_defaults_to_kb_qa() -> None:
    clf = CascadedIntentClassifier(llm=FakeLLM())
    result = clf.classify("前制动盘紧固扭矩是多少？")
    assert result.intent is Intent.KB_QA


def test_heuristic_out_of_scope() -> None:
    assert HeuristicIntentClassifier().classify("写一首诗吧").intent is Intent.OUT_OF_SCOPE


def test_rewrite_skips_weak_and_exact() -> None:
    llm = FakeLLM()
    rw = QueryRewriter(llm)
    weak = rw.rewrite("前制动盘扭矩", channel="tablet_weak")
    assert weak.skipped and weak.reason == "weak_net"
    exact = rw.rewrite("查一下 P0300", channel="app")
    assert exact.skipped and exact.reason == "exact_token"


def test_rewrite_hyde_combines_query() -> None:
    llm = FakeLLM()
    rw = QueryRewriter(llm)
    result = rw.rewrite("火花塞间隙怎么查", channel="app")
    assert not result.skipped
    assert result.original in result.query
    assert result.hyde
    assert result.hyde in result.query


def test_cascade_smalltalk_and_out_of_scope() -> None:
    clf = CascadedIntentClassifier(llm=FakeLLM())
    assert clf.classify("你好").intent is Intent.SMALLTALK
    assert clf.classify("今天天气怎么样").intent is Intent.OUT_OF_SCOPE
