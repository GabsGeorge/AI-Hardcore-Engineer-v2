"""A replanned round replaces the round before it (REQ-ORC-03).

`results` accumulates over the turn, so after a replan it still holds the first round. Judged
together, the first round's low confidence escalated every replanned turn, even when the second
round was good: "Quais as taxas do Pix?" got 0.6, was replanned, got 0.8 and still went to a
human (docs/reports/data/chat-repeat-2026-11-28-before.json).
"""

from typing import Any
from uuid import uuid4

import pytest
from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver

from app.api.chat import build_response
from app.graph.builder import build_graph
from app.graph.state import current_results
from app.graph.supervisor import supervisor
from app.graph.synthesize import synthesize
from tests.fakes import FakeLLM, make_plan

pytestmark = pytest.mark.req("REQ-ORC-03")

CONFIG = {
    "configurable": {"user_id": "cliente1988", "thread_id": "replan-round", "trace_id": "0" * 32},
    "recursion_limit": 25,
}


def _result(subtask_id: str, confidence: float, answer: str, url: str) -> dict[str, Any]:
    return {
        "subtask_id": subtask_id,
        "agent": "knowledge",
        "answer": answer,
        "confidence": confidence,
        "sources": [{"title": "t", "url": url, "kind": "kb"}],
        "tools_used": [{"name": "search_knowledge_base", "status": "ok", "latency_ms": 1}],
        "error": None,
    }


def _replanned_state() -> dict[str, Any]:
    """State after round 2: the first round's result (id `s1`) is still in `results`."""
    return {
        "messages": [HumanMessage(content="Quais as taxas do Pix?")],
        "summary": None,
        "language": "pt",
        "plan": {
            **make_plan("knowledge"),
            "subtasks": [{"id": "r1-1", "agent": "knowledge", "query": "Quais as taxas do Pix?"}],
        },
        "results": [
            _result("s1", 0.6, "Resposta parcial [1].", "https://a.example/primeira"),
            _result("r1-1", 0.8, "Resposta completa [1].", "https://a.example/segunda"),
        ],
        "attempts": 1,
        "step": 3,
        "tokens_used": 0,
        "route_trace": [],
        "escalation": None,
        "guardrail_flags": ["input:pass", "output:pass"],
        "final_response": "Resposta completa [1].",
        "input_pii": [],
    }


async def test_a_good_second_round_is_synthesized_not_escalated(fake_llm: FakeLLM) -> None:
    cmd = await supervisor(_replanned_state(), CONFIG)  # type: ignore[arg-type]
    assert cmd.goto == "synthesize"


async def test_a_weak_second_round_still_escalates(fake_llm: FakeLLM) -> None:
    state = _replanned_state()
    state["results"][1]["confidence"] = 0.5
    cmd = await supervisor(state, CONFIG)  # type: ignore[arg-type]
    assert cmd.goto == "escalation"
    assert cmd.update["escalation"]["reason"] == "low_confidence"


async def test_a_replan_gives_its_subtasks_ids_of_their_own(fake_llm: FakeLLM) -> None:
    fake_llm.script(supervisor=[make_plan("knowledge", "support")])
    state = _replanned_state() | {"attempts": 0, "results": [_result("s1", 0.6, "a", "u")]}
    cmd = await supervisor(state, CONFIG)  # type: ignore[arg-type]
    assert [s["id"] for s in cmd.update["plan"]["subtasks"]] == ["r1-1", "r1-2"]
    assert [send.arg["subtask"]["id"] for send in cmd.goto] == ["r1-1", "r1-2"]


async def test_the_answer_sources_and_confidence_come_from_the_round_in_force(
    fake_llm: FakeLLM,
) -> None:
    state = _replanned_state()
    out = await synthesize(state)  # type: ignore[arg-type]
    assert out["final_response"] == "Resposta completa [1]."  # one answer: no merge, no model
    assert fake_llm.calls == []
    response = build_response(state, uuid4(), "0" * 32)
    assert [s.url for s in response.sources] == ["https://a.example/segunda"]
    assert response.confidence == 0.8
    assert len(response.tools_used) == 2  # every call of the turn is still listed


def test_without_a_replan_every_result_counts() -> None:
    state = _replanned_state() | {"attempts": 0}
    assert len(current_results(state)) == 2


async def test_the_graph_answers_after_a_replan_that_worked(
    fake_llm: FakeLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end over the real graph: weak first round → replan → good second round → the
    merchant gets the second answer, with no handoff."""
    import app.graph.builder as builder

    confidences = iter([0.6, 0.8])

    async def knowledge(state: Any, config: RunnableConfig) -> dict[str, Any]:
        confidence = next(confidences)
        return {
            "results": [
                {
                    "subtask_id": state["subtask"]["id"],
                    "agent": "knowledge",
                    "answer": f"Resposta com confiança {confidence}.",
                    "confidence": confidence,
                    "sources": [],
                    "tools_used": [],
                    "error": None,
                }
            ],
            "route_trace": ["knowledge"],
        }

    monkeypatch.setattr(builder, "knowledge_node", knowledge)
    fake_llm.script(supervisor=[make_plan("knowledge"), make_plan("knowledge")])
    graph = build_graph(InMemorySaver())
    out = await graph.ainvoke(
        {
            "messages": [HumanMessage(content="Quais as taxas do Pix?")],
            "plan": None,
            "step": 0,
            "attempts": 0,
        },
        CONFIG,
    )
    assert out["route_trace"][-2:] == ["synthesize", "output_guardrail"]
    assert "escalation" not in out["route_trace"]
    assert out["final_response"] == "Resposta com confiança 0.8."
    assert out["attempts"] == 1
