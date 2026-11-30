"""A replanned round runs only what did not pass (REQ-ORC-03).

The replan used to run the whole plan again. In the compound fee turn measured on 2026-11-29
("Quando cai a venda de ontem e qual é a taxa de antecipação?") the support specialist had
answered with confidence 1.0 and was called again for the same question in 3 of 3 turns: more
tokens (17.9k of the 20k budget), more time, and in 2 of the 3 a second answer that replaced the
first and differed from it. A specialist whose results passed and that the new plan asks only the
same questions keeps its result; anything new or weak still runs.
"""

from typing import Any

import pytest
from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver

from app.graph.builder import build_graph
from app.graph.state import current_results
from app.graph.supervisor import supervisor
from tests.fakes import FakeLLM

pytestmark = pytest.mark.req("REQ-ORC-03")

CONFIG = {
    "configurable": {"user_id": "cliente1988", "thread_id": "replan-narrow", "trace_id": "0" * 32},
    "recursion_limit": 25,
}
SALE = "Quando cai a venda de ontem?"
FEE = "Qual é a taxa de antecipação?"
QUESTION = "Quando cai a venda de ontem e qual é a taxa de antecipação?"


def _plan(*subtasks: tuple[str, str]) -> dict[str, Any]:
    return {
        "route": list(dict.fromkeys(agent for agent, _ in subtasks)),
        "subtasks": [
            {"id": f"s{i}", "agent": agent, "query": query}
            for i, (agent, query) in enumerate(subtasks, 1)
        ],
        "confidence": 0.9,
        "rationale": "test plan",
        "language": "pt",
        "sensitive": False,
    }


def _result(
    subtask_id: str, agent: str, confidence: float, error: str | None = None
) -> dict[str, Any]:
    return {
        "subtask_id": subtask_id,
        "agent": agent,
        "answer": f"resposta de {agent}",
        "confidence": confidence,
        "sources": [],
        "tools_used": [],
        "error": error,
    }


def _after_round_one(*results: dict[str, Any]) -> dict[str, Any]:
    """The supervisor's second visit: support and knowledge answered the first plan."""
    return {
        "messages": [HumanMessage(content=QUESTION)],
        "summary": None,
        "language": "pt",
        "plan": _plan(("support", SALE), ("knowledge", FEE)),
        "results": list(results),
        "attempts": 0,
        "step": 1,
        "tokens_used": 0,
        "route_trace": [],
        "escalation": None,
        "guardrail_flags": [],
        "final_response": None,
        "input_pii": [],
    }


def _sent(cmd: Any) -> list[tuple[str, str]]:
    return [(send.node, send.arg["subtask"]["id"]) for send in cmd.goto]


async def test_a_specialist_that_passed_is_not_run_again_for_the_same_question(
    fake_llm: FakeLLM,
) -> None:
    fake_llm.script(supervisor=[_plan(("support", SALE), ("knowledge", FEE))])
    state = _after_round_one(_result("s1", "support", 1.0), _result("s2", "knowledge", 0.4))
    cmd = await supervisor(state, CONFIG)  # type: ignore[arg-type]
    assert cmd.update["attempts"] == 1
    assert _sent(cmd) == [("knowledge", "r1-2")]
    # The plan in force still lists both subtasks: the turn is a compound one.
    assert [s["agent"] for s in cmd.update["plan"]["subtasks"]] == ["support", "knowledge"]


async def test_the_same_question_is_recognised_whatever_the_case_or_punctuation(
    fake_llm: FakeLLM,
) -> None:
    fake_llm.script(
        supervisor=[_plan(("support", "quando cai a venda de ontem"), ("knowledge", FEE))]
    )
    state = _after_round_one(_result("s1", "support", 1.0), _result("s2", "knowledge", 0.4))
    cmd = await supervisor(state, CONFIG)  # type: ignore[arg-type]
    assert _sent(cmd) == [("knowledge", "r1-2")]


async def test_a_new_question_for_a_specialist_that_passed_runs_it_again(
    fake_llm: FakeLLM,
) -> None:
    """Another strategy or agent (REQ-ORC-03): the replan moves the weak question to support."""
    fake_llm.script(supervisor=[_plan(("support", "Qual é a taxa de antecipação do meu plano?"))])
    state = _after_round_one(_result("s1", "support", 1.0), _result("s2", "knowledge", 0.4))
    cmd = await supervisor(state, CONFIG)  # type: ignore[arg-type]
    assert _sent(cmd) == [("support", "r1-1")]


async def test_one_new_question_runs_every_subtask_of_that_specialist(fake_llm: FakeLLM) -> None:
    """Results are replaced per specialist (`current_results`): running only the new subtask
    would drop the answer that had passed."""
    fake_llm.script(
        supervisor=[_plan(("support", SALE), ("support", "Minha máquina está online?"))]
    )
    state = _after_round_one(_result("s1", "support", 1.0), _result("s2", "knowledge", 0.4))
    cmd = await supervisor(state, CONFIG)  # type: ignore[arg-type]
    assert _sent(cmd) == [("support", "r1-1"), ("support", "r1-2")]


@pytest.mark.parametrize(
    "support",
    [
        _result("s1", "support", 0.69),  # just below CONFIDENCE_REPLAN
        _result("s1", "support", 0.0, error="tool_error"),
    ],
    ids=["below_the_bar", "error"],
)
async def test_a_specialist_that_did_not_pass_runs_again(
    fake_llm: FakeLLM, support: dict[str, Any]
) -> None:
    fake_llm.script(supervisor=[_plan(("support", SALE), ("knowledge", FEE))])
    state = _after_round_one(support, _result("s2", "knowledge", 0.9))
    cmd = await supervisor(state, CONFIG)  # type: ignore[arg-type]
    assert ("support", "r1-1") in _sent(cmd)
    # Knowledge passed and is asked the same question: it keeps its result.
    assert _sent(cmd) == [("support", "r1-1")]


async def test_a_confidence_at_the_bar_counts_as_passed(fake_llm: FakeLLM) -> None:
    fake_llm.script(supervisor=[_plan(("support", SALE), ("knowledge", FEE))])
    state = _after_round_one(_result("s1", "support", 0.70), _result("s2", "knowledge", 0.4))
    cmd = await supervisor(state, CONFIG)  # type: ignore[arg-type]
    assert _sent(cmd) == [("knowledge", "r1-2")]


async def test_a_plan_with_nothing_left_to_run_runs_as_planned(fake_llm: FakeLLM) -> None:
    """The replan dropped the weak specialist and repeats the one that passed: the round is not
    left empty (the graph would have no specialist to wait for)."""
    fake_llm.script(supervisor=[_plan(("support", SALE))])
    state = _after_round_one(_result("s1", "support", 1.0), _result("s2", "knowledge", 0.4))
    cmd = await supervisor(state, CONFIG)  # type: ignore[arg-type]
    assert _sent(cmd) == [("support", "r1-1")]


async def test_a_replan_to_a_human_is_not_filtered(fake_llm: FakeLLM) -> None:
    plan = _plan(("escalation", "falar com atendente"))
    fake_llm.script(supervisor=[plan])
    state = _after_round_one(_result("s1", "support", 1.0), _result("s2", "knowledge", 0.4))
    cmd = await supervisor(state, CONFIG)  # type: ignore[arg-type]
    assert cmd.goto == "escalation"


async def test_the_graph_runs_support_once_and_keeps_its_answer(
    fake_llm: FakeLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end over the real graph: knowledge is weak, the replan repeats the plan, only
    knowledge runs again, and the reply is the first support answer and the second knowledge
    answer, in the order of the question."""
    import app.graph.builder as builder

    runs: list[str] = []
    confidences = iter([0.6, 0.8])

    async def knowledge(state: Any, config: RunnableConfig) -> dict[str, Any]:
        runs.append("knowledge")
        confidence = next(confidences)
        result = _result(state["subtask"]["id"], "knowledge", confidence)
        return {
            "results": [result | {"answer": f"Antecipação {confidence}."}],
            "route_trace": ["knowledge"],
        }

    async def support(state: Any, config: RunnableConfig) -> dict[str, Any]:
        runs.append("support")
        result = _result(state["subtask"]["id"], "support", 1.0)
        return {
            "results": [result | {"answer": f"Venda, resposta {runs.count('support')}."}],
            "route_trace": ["support"],
        }

    monkeypatch.setattr(builder, "knowledge_node", knowledge)
    monkeypatch.setattr(builder, "support_node", support)
    plan = _plan(("support", SALE), ("knowledge", FEE))
    fake_llm.script(supervisor=[plan, plan])
    out = await build_graph(InMemorySaver()).ainvoke(
        {"messages": [HumanMessage(content=QUESTION)], "plan": None, "step": 0, "attempts": 0},
        CONFIG,
    )
    assert sorted(runs) == ["knowledge", "knowledge", "support"]
    assert out["attempts"] == 1
    assert [(r["agent"], r["subtask_id"]) for r in current_results(out)] == [
        ("support", "s1"),
        ("knowledge", "r1-2"),
    ]
    assert out["final_response"] == "Venda, resposta 1.\n\nAntecipação 0.8."
    assert out["route_trace"][-2:] == ["synthesize", "output_guardrail"]
