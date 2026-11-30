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


# A replan may run fewer specialists than the round before it. The planner never did in the 49
# replanned turns measured on 2026-11-28 (same agents every time), but the code must not drop the
# answer of a specialist the replan did not run.


def _support(subtask_id: str, confidence: float) -> dict[str, Any]:
    return {
        "subtask_id": subtask_id,
        "agent": "support",
        "answer": "Sua Get Mini está offline (NO_SIGNAL).",
        "confidence": confidence,
        "sources": [],
        "tools_used": [{"name": "diagnose_terminal", "status": "ok", "latency_ms": 1}],
        "error": None,
    }


def _narrower_replan(support_confidence: float) -> dict[str, Any]:
    """Round 1: support + knowledge (0.6). The replan runs knowledge only (0.8)."""
    state = _replanned_state()
    state["messages"] = [
        HumanMessage(content="Minha máquina não conecta e como funciona a antecipação?")
    ]
    state["results"] = [
        _support("s1", support_confidence),
        _result("s2", 0.6, "Antecipação parcial [1].", "https://a.example/primeira"),
        _result("r1-1", 0.8, "Antecipação completa [1].", "https://a.example/segunda"),
    ]
    return state


def test_an_agent_the_replan_did_not_run_keeps_its_result() -> None:
    kept = current_results(_narrower_replan(0.9))
    assert [(r["agent"], r["subtask_id"]) for r in kept] == [
        ("support", "s1"),
        ("knowledge", "r1-1"),
    ]


@pytest.mark.usefixtures("model_synthesis")
async def test_its_good_answer_is_still_synthesized(fake_llm: FakeLLM) -> None:
    state = _narrower_replan(0.9)
    cmd = await supervisor(state, CONFIG)  # type: ignore[arg-type]
    assert cmd.goto == "synthesize"
    fake_llm.script(synthesize=["Resposta composta."])
    out = await synthesize(state)  # type: ignore[arg-type]
    assert out["final_response"] == "Resposta composta."
    prompt = fake_llm.prompts("synthesize")
    assert "Sua Get Mini está offline" in prompt
    assert "Antecipação completa" in prompt and "Antecipação parcial" not in prompt


async def test_its_good_answer_is_joined_with_the_replanned_one(fake_llm: FakeLLM) -> None:
    """Default mode (no model call): the support answer of round 1 and the knowledge answer
    of the replan, never the answer the replan replaced."""
    out = await synthesize(_narrower_replan(0.9))  # type: ignore[arg-type]
    assert out["final_response"] == (
        "Sua Get Mini está offline (NO_SIGNAL).\n\nAntecipação completa [1]."
    )
    assert fake_llm.calls == []


async def test_its_weak_result_still_escalates(fake_llm: FakeLLM) -> None:
    cmd = await supervisor(_narrower_replan(0.5), CONFIG)  # type: ignore[arg-type]
    assert cmd.goto == "escalation"


async def test_a_first_round_id_shaped_like_a_replan_id_is_renamed(fake_llm: FakeLLM) -> None:
    plan = make_plan("knowledge")
    plan["subtasks"][0]["id"] = "r1-1"
    fake_llm.script(supervisor=[plan])
    state = _replanned_state() | {"plan": None, "results": [], "attempts": 0, "step": 0}
    cmd = await supervisor(state, CONFIG)  # type: ignore[arg-type]
    assert [send.arg["subtask"]["id"] for send in cmd.goto] == ["s1"]


async def _narrower_replan_turn(
    fake_llm: FakeLLM, monkeypatch: pytest.MonkeyPatch, thread: str, **scripts: Any
) -> dict[str, Any]:
    """The real graph: support + knowledge (0.6), then a replan that runs knowledge only."""
    import app.graph.builder as builder

    confidences = iter([0.6, 0.8])

    async def knowledge(state: Any, config: RunnableConfig) -> dict[str, Any]:
        confidence = next(confidences)
        result = _result(state["subtask"]["id"], confidence, f"Antecipação {confidence}.", "")
        return {"results": [result | {"sources": []}], "route_trace": ["knowledge"]}

    async def support(state: Any, config: RunnableConfig) -> dict[str, Any]:
        return {"results": [_support(state["subtask"]["id"], 1.0)], "route_trace": ["support"]}

    monkeypatch.setattr(builder, "knowledge_node", knowledge)
    monkeypatch.setattr(builder, "support_node", support)
    fake_llm.script(
        supervisor=[make_plan("support", "knowledge"), make_plan("knowledge")], **scripts
    )
    graph = build_graph(InMemorySaver())
    result: dict[str, Any] = await graph.ainvoke(
        {
            "messages": [
                HumanMessage(content="Minha máquina não conecta e como funciona a antecipação?")
            ],
            "plan": None,
            "step": 0,
            "attempts": 0,
        },
        CONFIG | {"configurable": {**CONFIG["configurable"], "thread_id": thread}},
    )
    return result


@pytest.mark.usefixtures("model_synthesis")
async def test_the_graph_keeps_the_support_answer_after_a_narrower_replan(
    fake_llm: FakeLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = await _narrower_replan_turn(
        fake_llm, monkeypatch, "narrower", synthesize=["Resposta composta."]
    )
    assert out["route_trace"][-2:] == ["synthesize", "output_guardrail"]
    assert out["final_response"] == "Resposta composta."
    prompt = fake_llm.prompts("synthesize")
    assert "Sua Get Mini está offline" in prompt and "Antecipação 0.8." in prompt
    assert "Antecipação 0.6." not in prompt


async def test_the_graph_joins_the_support_answer_after_a_narrower_replan(
    fake_llm: FakeLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same turn in the default mode: the reply is the two answers in force, joined."""
    out = await _narrower_replan_turn(fake_llm, monkeypatch, "narrower-join")
    assert out["route_trace"][-2:] == ["synthesize", "output_guardrail"]
    assert out["final_response"] == "Sua Get Mini está offline (NO_SIGNAL).\n\nAntecipação 0.8."
    assert "synthesize" not in [role for role, _ in fake_llm.calls]
