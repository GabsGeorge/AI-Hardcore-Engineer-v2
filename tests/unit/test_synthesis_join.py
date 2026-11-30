"""A compound reply with no model call (SYNTHESIS_MODE=join, the default).

Until 2026-11-29 the answers of several specialists were rewritten as one text by the model: one
more model call in sequence on every compound turn (4,6 s on average under load,
docs/reports/load-test.md). The default now puts the answers one after the other, as written.
"""

from typing import Any

import pytest
from langchain_core.messages import HumanMessage

from app.core.config import get_settings
from app.graph.synthesize import join_answers, synthesize
from tests.fakes import FakeLLM

pytestmark = pytest.mark.req("REQ-ORC-02")


def _result(subtask_id: str, agent: str, answer: str, error: str | None = None) -> dict[str, Any]:
    return {
        "subtask_id": subtask_id,
        "agent": agent,
        "answer": answer,
        "confidence": 0.9,
        "sources": [],
        "tools_used": [],
        "error": error,
    }


def _state(results: list[dict[str, Any]], order: list[tuple[str, str]]) -> Any:
    return {
        "messages": [HumanMessage(content="Quando cai a venda de ontem e como antecipar?")],
        "language": "pt",
        "plan": {"subtasks": [{"id": i, "agent": a, "query": "q"} for i, a in order]},
        "results": results,
        "tokens_used": 0,
        "attempts": 0,
    }


def test_the_default_mode_is_join() -> None:
    assert get_settings().synthesis_mode == "join"


async def test_the_answers_are_joined_as_written_with_no_model_call(fake_llm: FakeLLM) -> None:
    results = [
        _result("s1", "support", "A venda de R$ 460,65 cai em 13/10."),
        _result("s2", "knowledge", "A antecipação adianta os recebíveis [1]."),
    ]
    out = await synthesize(_state(results, [("s1", "support"), ("s2", "knowledge")]))
    assert out["final_response"] == (
        "A venda de R$ 460,65 cai em 13/10.\n\nA antecipação adianta os recebíveis [1]."
    )
    assert out["route_trace"] == ["synthesize"]
    assert out["tokens_used"] == 0
    assert fake_llm.calls == []


def test_the_order_is_the_plans_not_the_order_the_specialists_finished() -> None:
    # The specialists run in parallel; the knowledge one (cached) often finishes first.
    results = [
        _result("s2", "knowledge", "Parte dois."),
        _result("s1", "support", "Parte um."),
    ]
    state = _state(results, [("s1", "support"), ("s2", "knowledge")])
    assert join_answers(state, results) == "Parte um.\n\nParte dois."  # type: ignore[arg-type]


def test_blank_lines_around_an_answer_do_not_pile_up() -> None:
    results = [
        _result("s1", "support", "Parte um.\n\n"),
        _result("s2", "knowledge", "\nParte dois."),
    ]
    state = _state(results, [("s1", "support"), ("s2", "knowledge")])
    assert join_answers(state, results) == "Parte um.\n\nParte dois."  # type: ignore[arg-type]


async def test_a_failed_or_empty_part_is_left_out(fake_llm: FakeLLM) -> None:
    results = [
        _result("s1", "support", "Parte um."),
        _result("s2", "knowledge", "", error="timeout"),
        _result("s3", "knowledge", "Parte três."),
    ]
    order = [("s1", "support"), ("s2", "knowledge"), ("s3", "knowledge")]
    out = await synthesize(_state(results, order))
    assert out["final_response"] == "Parte um.\n\nParte três."
    assert fake_llm.calls == []


@pytest.mark.usefixtures("model_synthesis")
async def test_model_mode_still_asks_the_model(fake_llm: FakeLLM) -> None:
    fake_llm.script(synthesize=["Resposta única."])
    results = [_result("s1", "support", "Parte um."), _result("s2", "knowledge", "Parte dois.")]
    out = await synthesize(_state(results, [("s1", "support"), ("s2", "knowledge")]))
    assert out["final_response"] == "Resposta única."
    assert [role for role, _ in fake_llm.calls] == ["synthesize"]
