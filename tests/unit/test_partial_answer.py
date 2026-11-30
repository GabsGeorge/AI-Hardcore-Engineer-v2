"""What a turn answered well is shown when the rest of it goes to an operator.

Measured on 2026-11-29 with "Quando cai a venda de ontem e qual é a taxa de antecipação?": in 3 of
3 turns the settlement answer (confidence 1.0) was thrown away and the merchant got only the
handoff notice. The part shown is held to the same bar and the same output guardrail as any
reply; these tests pin that nothing weaker gets through.
"""

from typing import Any
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from app.api.chat import HANDOFF_ACK, build_response
from app.core.config import get_settings
from app.graph.partial import PART_FORWARDED, REST_FORWARDED, answer_passed, answered_part
from app.graph.supervisor import supervisor
from app.graph.synthesize import join_answers
from tests.fakes import FakeLLM

pytestmark = pytest.mark.req("REQ-HITL-01", "REQ-GR-04")

CONFIG = {"configurable": {"user_id": "cliente1988", "thread_id": "partial", "trace_id": "0" * 32}}
SALE_ANSWER = "A venda de ontem, de R$ 460,65, cai em 13/10/2026."
FEE_ANSWER = "A taxa de antecipação não tem um valor único [1]."
FEE = "Qual é a taxa de antecipação?"
GROUNDED = {"grounded": True, "reply_supported": True, "about_other_thing": False}
UNGROUNDED = {"grounded": False, "reply_supported": False, "about_other_thing": False}


def _support(confidence: float = 1.0, answer: str = SALE_ANSWER, sid: str = "s1") -> dict[str, Any]:
    return {
        "subtask_id": sid,
        "agent": "support",
        "answer": answer,
        "confidence": confidence,
        "sources": [],
        "tools_used": [{"name": "get_settlement_schedule", "status": "ok", "latency_ms": 1}],
        "error": None,
        "evidence": ['get_settlement_schedule: [{"amount_cents": 46065}]'],
    }


def _knowledge(
    confidence: float = 0.4, answer: str = FEE_ANSWER, sid: str = "r1-2"
) -> dict[str, Any]:
    return {
        "subtask_id": sid,
        "agent": "knowledge",
        "answer": answer,
        "confidence": confidence,
        "sources": [{"title": "Taxas", "url": "https://site.getnet.com.br/taxas/", "kind": "kb"}],
        "tools_used": [{"name": "search_knowledge_base", "status": "ok", "latency_ms": 1}],
        "error": None,
        "evidence": ["Taxas\nA taxa de antecipação é aplicada quando você antecipa."],
    }


def _state(*results: dict[str, Any], language: str = "pt", **overrides: Any) -> Any:
    state: dict[str, Any] = {
        "messages": [
            HumanMessage(content="Como funciona o Pix?", id="h-0"),
            AIMessage(content="Resposta do turno anterior.", id="ai-0"),
            HumanMessage(
                content="Quando cai a venda de ontem e qual é a taxa de antecipação?", id="h-1"
            ),
        ],
        "summary": None,
        "language": language,
        "plan": {
            "route": ["support", "knowledge"],
            "subtasks": [
                {"id": "r1-1", "agent": "support", "query": "Quando cai a venda de ontem?"},
                {"id": "r1-2", "agent": "knowledge", "query": FEE},
            ],
        },
        "results": list(results),
        "attempts": 1,
        "step": 3,
        "tokens_used": 0,
        "route_trace": [],
        "escalation": None,
        "guardrail_flags": ["input:pass"],
        "final_response": None,
        "input_pii": [],
    }
    state.update(overrides)
    return state


def test_the_bar_is_the_one_the_supervisor_synthesizes_at() -> None:
    settings = get_settings()
    assert settings.confidence_replan == 0.70
    assert answer_passed(_support(0.70), settings)  # type: ignore[arg-type]
    assert not answer_passed(_support(0.69), settings)  # type: ignore[arg-type]
    assert not answer_passed(_support(1.0) | {"error": "tool_error"}, settings)  # type: ignore[arg-type]
    assert not answer_passed(_support(1.0, answer="  "), settings)  # type: ignore[arg-type]


async def test_the_answered_part_is_shown_with_what_was_passed_on(fake_llm: FakeLLM) -> None:
    out = await answered_part(_state(_support(), _knowledge()))
    notice = PART_FORWARDED["pt"].format(parts=f'"{FEE}"')
    assert out["final_response"] == f"{SALE_ANSWER}\n\n{notice}"
    assert out["guardrail_flags"] == ["output:pass"]
    # One new message: the earlier turn's answer is not replaced.
    [message] = out["messages"]
    assert isinstance(message, AIMessage)
    assert message.content == out["final_response"]
    assert message.id not in {"ai-0", None}
    # Account data only: there is nothing for the grounding model to judge, as in any such reply.
    assert fake_llm.calls == []


async def test_the_part_that_failed_is_never_in_the_reply(fake_llm: FakeLLM) -> None:
    out = await answered_part(_state(_support(), _knowledge(0.69)))
    assert FEE_ANSWER not in out["final_response"]
    assert "valor único" not in out["final_response"]


async def test_nothing_passed_means_no_partial_reply(fake_llm: FakeLLM) -> None:
    assert await answered_part(_state(_support(0.0, answer="x"), _knowledge(0.4))) == {}
    assert await answered_part(_state(_knowledge(0.5, sid="r1-1"))) == {}
    assert fake_llm.calls == []


async def test_an_error_result_is_not_shown(fake_llm: FakeLLM) -> None:
    failed = _support() | {"error": "model_error"}
    assert await answered_part(_state(failed, _knowledge(0.4))) == {}


async def test_a_knowledge_part_is_checked_against_its_sources_before_it_is_shown(
    fake_llm: FakeLLM,
) -> None:
    fake_llm.script(output_guard=[GROUNDED])
    weak_support = _support(0.0, answer="Não consegui consultar.") | {"error": "tool_error"}
    out = await answered_part(_state(weak_support, _knowledge(0.9)))
    assert out["final_response"].startswith(FEE_ANSWER)
    assert out["guardrail_flags"] == ["output:pass"]
    assert [role for role, _ in fake_llm.calls] == ["output_guard"]
    prompt = fake_llm.prompts("output_guard")
    assert FEE_ANSWER in prompt
    # Judged as written, without the notice, and never against the part that failed.
    assert "atendente humano" not in prompt and "Não consegui consultar." not in prompt


async def test_a_part_the_verifier_refuses_is_not_shown(fake_llm: FakeLLM) -> None:
    fake_llm.script(output_guard=[UNGROUNDED])
    weak_support = _support(0.0, answer="Não consegui consultar.") | {"error": "tool_error"}
    state = _state(weak_support, _knowledge(0.9))
    out = await answered_part(state)
    assert out == {"guardrail_flags": ["output:blocked"]}
    # The merchant gets the plain handoff notice, and no page is listed under it.
    paused = state | out | {"escalation": {"status": "awaiting_human", "ticket_id": str(uuid4())}}
    paused["guardrail_flags"] = ["input:pass", "output:blocked"]
    response = build_response(paused, uuid4(), "a" * 32)
    assert response.response == HANDOFF_ACK["pt"]
    assert response.guardrails.output == "blocked"
    assert response.sources == []


async def test_pii_in_the_answered_part_is_masked(fake_llm: FakeLLM) -> None:
    leaked = "A venda do portador de CPF 529.982.247-25 cai amanhã."
    out = await answered_part(_state(_support(answer=leaked), _knowledge()))
    assert "[CPF]" in out["final_response"] and "529.982" not in out["final_response"]
    assert out["guardrail_flags"] == ["output:rewritten"]
    assert out["messages"][0].content == out["final_response"]


async def test_a_financial_promise_in_the_answered_part_is_rewritten(fake_llm: FakeLLM) -> None:
    promise = "Fique tranquilo, vou estornar a transação ainda hoje."
    out = await answered_part(_state(_support(answer=promise), _knowledge()))
    assert "vou estornar" not in out["final_response"].lower()
    assert out["guardrail_flags"] == ["output:rewritten"]


async def test_pii_in_the_quoted_question_is_masked(fake_llm: FakeLLM) -> None:
    state = _state(_support(), _knowledge())
    state["plan"]["subtasks"][1]["query"] = "Qual a taxa para o CPF 529.982.247-25?"
    out = await answered_part(state)
    assert "529.982" not in out["final_response"] and "[CPF]" in out["final_response"]


async def test_the_notice_is_generic_when_the_plan_does_not_name_the_pending_part(
    fake_llm: FakeLLM,
) -> None:
    # A weak result of the first round that the replan did not run again: its subtask is not in
    # the plan in force, so there is no question to quote.
    out = await answered_part(_state(_support(), _knowledge(sid="s2")))
    assert out["final_response"] == f"{SALE_ANSWER}\n\n{REST_FORWARDED['pt']}"


async def test_the_notice_follows_the_language_of_the_turn(fake_llm: FakeLLM) -> None:
    out = await answered_part(_state(_support(), _knowledge(), language="en"))
    assert out["final_response"].endswith(PART_FORWARDED["en"].format(parts=f'"{FEE}"'))


async def test_the_supervisor_stores_the_answered_part_when_it_escalates(
    fake_llm: FakeLLM,
) -> None:
    cmd = await supervisor(_state(_support(), _knowledge()), CONFIG)
    assert cmd.goto == "escalation"
    assert cmd.update["escalation"]["reason"] == "low_confidence"
    assert cmd.update["final_response"].startswith(SALE_ANSWER)
    assert cmd.update["guardrail_flags"] == ["output:pass"]
    assert cmd.update["route_trace"] == ["supervisor", "escalation"]


async def test_an_escalation_with_nothing_answered_stores_no_reply(fake_llm: FakeLLM) -> None:
    cmd = await supervisor(_state(_knowledge(0.5, sid="r1-1")), CONFIG)
    assert cmd.goto == "escalation"
    assert "final_response" not in cmd.update and "messages" not in cmd.update


def test_only_the_pages_of_the_answers_shown_are_listed() -> None:
    """Support passed, knowledge went to the operator: the knowledge pages are not listed under
    a reply that does not use them. The turn's confidence stays the weakest result's."""
    shown = f"{SALE_ANSWER}\n\n{REST_FORWARDED['pt']}"
    state = _state(
        _support(),
        _knowledge(),
        final_response=shown,
        guardrail_flags=["input:pass", "output:pass"],
        escalation={"status": "awaiting_human", "ticket_id": str(uuid4())},
    )
    response = build_response(state, uuid4(), "a" * 32)
    assert response.response == shown
    assert response.sources == []
    assert response.confidence == 0.4
    assert response.handoff.status == "awaiting_human"
    assert [t.name for t in response.tools_used] == [
        "get_settlement_schedule",
        "search_knowledge_base",
    ]


def test_the_pages_of_a_knowledge_part_that_is_shown_are_listed() -> None:
    failed = _support(0.0, answer="x") | {"error": "tool_error"}
    state = _state(
        failed,
        _knowledge(0.9),
        final_response=f"{FEE_ANSWER}\n\n{REST_FORWARDED['pt']}",
        guardrail_flags=["input:pass", "output:pass"],
        escalation={"status": "awaiting_human", "ticket_id": str(uuid4())},
    )
    response = build_response(state, uuid4(), "a" * 32)
    assert [s.url for s in response.sources] == ["https://site.getnet.com.br/taxas/"]


def test_a_kept_answer_takes_the_place_the_plan_gives_its_specialist() -> None:
    """Knowledge first in the question, support kept from the first round (id `s2`)."""
    state = _state(_support(sid="s2"), _knowledge(0.9, sid="r1-1"))
    state["plan"]["subtasks"] = [
        {"id": "r1-1", "agent": "knowledge", "query": FEE},
        {"id": "r1-2", "agent": "support", "query": "Quando cai a venda de ontem?"},
    ]
    assert join_answers(state, state["results"]) == f"{FEE_ANSWER}\n\n{SALE_ANSWER}"
