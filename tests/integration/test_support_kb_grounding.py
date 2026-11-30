"""A product answer written by the support specialist is checked against the passages it read.

The support specialist may search the knowledge base (REQ-SUP-04). Its hits used to be filed as
"account data" and its result had no sources, and the output guardrail ran the grounding check
only for the knowledge specialist. In the load run of 2026-11-30 the planner sent "qual é a taxa
de antecipação?" to support in 2 of 72 turns: the answer left with confidence 1.0, no grounding
check and no source list (docs/reports/load-test.md).
"""

from typing import Any

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.runnables import RunnableConfig

from app.agents.support import NO_PASSAGES, support_node
from app.db.pool import Pool
from app.guardrails.output import _UNGROUNDED, output_guardrail, read_knowledge_base
from tests.fakes import FakeLLM, make_plan
from tests.fixtures.kb import add_document, fresh_retriever  # noqa: F401

pytestmark = [
    pytest.mark.req("REQ-GR-04", "REQ-SUP-04"),
    pytest.mark.usefixtures("fresh_retriever"),
]

URL = "https://site.getnet.com.br/ajuda/antecipacao/"
OTHER_URL = "https://site.getnet.com.br/ajuda/taxas/"
PASSAGE = "A taxa de antecipação é aplicada quando você antecipa os recebíveis das vendas."
QUESTION = "Qual é a taxa de antecipação?"
ANSWER = "A taxa de antecipação é aplicada quando você antecipa os recebíveis."
INVENTED = "A taxa de antecipação é de 1,99% ao mês."
GROUNDED = {"grounded": True, "reply_supported": True, "about_other_thing": False}
UNGROUNDED = {"grounded": False, "reply_supported": False, "about_other_thing": False}
CONFIG: RunnableConfig = {
    "configurable": {"user_id": "cliente1988", "thread_id": "t", "trace_id": "d" * 32}
}


def _search(query: str, call_id: str = "c1") -> AIMessage:
    call = {"name": "search_knowledge_base", "args": {"query": query}, "id": call_id}
    return AIMessage(content="", tool_calls=[call | {"type": "tool_call"}])


def _input(query: str = QUESTION) -> Any:
    return {"subtask": {"id": "s1", "agent": "support", "query": query}, "language": "pt"}


async def _seed(db_pool: Pool) -> None:
    await add_document(db_pool, URL, "Antecipação de vendas", "pt", [("Taxa", PASSAGE)])


# --- what the support specialist hands on -----------------------------------------------------


async def test_the_passages_it_read_become_sources_and_passage_evidence(
    db_pool: Pool, fake_llm: FakeLLM
) -> None:
    await _seed(db_pool)
    fake_llm.script(support=[_search("taxa de antecipação"), AIMessage(content=ANSWER)])
    [result] = (await support_node(_input(), CONFIG))["results"]
    assert [(s["url"], s["kind"]) for s in result["sources"]] == [(URL, "kb")]
    assert result["sources"][0]["title"] == "Antecipação de vendas"
    assert result["sources"][0]["retrieved_at"]
    [passage] = result["evidence"]
    assert passage == f"Antecipação de vendas — Taxa ({URL})\n{PASSAGE}"
    # A passage, not account data: the verifier treats the two kinds differently.
    assert "account data" not in passage
    assert read_knowledge_base(result)


async def test_a_passage_read_twice_is_handed_on_once(db_pool: Pool, fake_llm: FakeLLM) -> None:
    await _seed(db_pool)
    fake_llm.script(
        support=[
            _search("taxa de antecipação"),
            _search("antecipação de vendas taxa", "c2"),
            AIMessage(content=ANSWER),
        ]
    )
    [result] = (await support_node(_input(), CONFIG))["results"]
    assert len(result["evidence"]) == 1
    assert [s["url"] for s in result["sources"]] == [URL]
    assert [t["name"] for t in result["tools_used"]] == ["search_knowledge_base"] * 2


async def test_a_search_that_finds_nothing_says_so_to_the_verifier(
    db_pool: Pool, fake_llm: FakeLLM
) -> None:
    """An empty knowledge base: the specialist has nothing to build a product claim on, and
    the reply is still checked (against that)."""
    fake_llm.script(support=[_search("taxa de antecipação"), AIMessage(content=INVENTED)])
    [result] = (await support_node(_input(), CONFIG))["results"]
    assert result["sources"] == []
    assert result["evidence"] == [NO_PASSAGES]
    assert read_knowledge_base(result)


async def test_account_tools_alone_are_unchanged(db_pool: Pool, fake_llm: FakeLLM) -> None:
    profile = {"name": "get_customer_profile", "args": {}, "id": "c1", "type": "tool_call"}
    fake_llm.script(
        support=[AIMessage(content="", tool_calls=[profile]), AIMessage(content="Seu plano.")]
    )
    [result] = (await support_node(_input("Qual é o meu plano?"), CONFIG))["results"]
    assert result["sources"] == []
    assert not read_knowledge_base(result)
    assert all(e.startswith("(account data from tool ") for e in result.get("evidence", []))


# --- what the output guardrail does with it ---------------------------------------------------


def _support(answer: str, *, evidence: list[str], status: str = "ok") -> dict[str, Any]:
    return {
        "subtask_id": "s1",
        "agent": "support",
        "answer": answer,
        "confidence": 1.0,
        "sources": [{"title": "Antecipação", "url": URL, "kind": "kb"}],
        "tools_used": [{"name": "search_knowledge_base", "status": status, "latency_ms": 3}],
        "error": None,
        "evidence": evidence,
    }


def _state(result: dict[str, Any]) -> Any:
    return {
        "messages": [
            HumanMessage(content=QUESTION, id="h-1"),
            AIMessage(content=result["answer"], id="ai-1"),
        ],
        "final_response": result["answer"],
        "language": "pt",
        "results": [result],
        "guardrail_flags": [],
        "route_trace": [],
    }


async def test_a_support_answer_from_the_knowledge_base_is_grounding_checked(
    fake_llm: FakeLLM,
) -> None:
    fake_llm.script(output_guard=[GROUNDED])
    out = await output_guardrail(_state(_support(ANSWER, evidence=[f"Antecipação\n{PASSAGE}"])))
    assert out["guardrail_flags"] == ["output:pass"]
    assert out["final_response"] == ANSWER
    prompt = fake_llm.prompts("output_guard")
    assert PASSAGE in prompt and ANSWER in prompt and QUESTION in prompt


async def test_an_unsupported_support_answer_is_blocked(fake_llm: FakeLLM) -> None:
    fake_llm.script(output_guard=[UNGROUNDED])
    out = await output_guardrail(_state(_support(INVENTED, evidence=[f"Antecipação\n{PASSAGE}"])))
    assert out["guardrail_flags"] == ["output:blocked"]
    assert out["final_response"] == _UNGROUNDED["pt"]
    assert INVENTED not in out["messages"][0].content


async def test_an_answer_after_an_empty_search_is_checked_too(fake_llm: FakeLLM) -> None:
    fake_llm.script(output_guard=[UNGROUNDED])
    out = await output_guardrail(_state(_support(INVENTED, evidence=[NO_PASSAGES])))
    assert out["guardrail_flags"] == ["output:blocked"]
    assert "No passages" in fake_llm.prompts("output_guard")


async def test_a_negative_claim_about_getnet_needs_the_passage_to_say_it(
    fake_llm: FakeLLM,
) -> None:
    """The deterministic rule the knowledge specialist is held to: no model call needed."""
    claim = "A Getnet não oferece antecipação para o seu plano."
    out = await output_guardrail(_state(_support(claim, evidence=[f"Antecipação\n{PASSAGE}"])))
    assert out["guardrail_flags"] == ["output:blocked"]
    assert fake_llm.calls == []


async def test_a_failed_search_does_not_make_it_a_knowledge_answer(fake_llm: FakeLLM) -> None:
    """Nothing was read from the knowledge base: the reply is account data, as before."""
    result = _support("Seu terminal está offline.", evidence=["(account data from tool x)\n{}"])
    result["tools_used"] = [
        {"name": "search_knowledge_base", "status": "timeout", "latency_ms": 5000},
        {"name": "diagnose_terminal", "status": "ok", "latency_ms": 4},
    ]
    result["sources"] = []
    out = await output_guardrail(_state(result))
    assert out["guardrail_flags"] == ["output:pass"]
    assert fake_llm.calls == []


# --- the whole turn, through the API ----------------------------------------------------------


async def _fee_turn(
    client: httpx.AsyncClient,
    db_pool: Pool,
    fake_llm: FakeLLM,
    headers: dict[str, str],
    answer: str,
    verdict: dict[str, Any],
) -> dict[str, Any]:
    """The turn of the load run: the planner sends the fee question to support alone."""
    await _seed(db_pool)
    await add_document(db_pool, OTHER_URL, "Taxas Getnet", "pt", [("MDR", "Taxa por transação.")])
    fake_llm.script(
        input_guard=[{"classification": "safe"}],
        supervisor=[make_plan("support", query=QUESTION)],
        support=[_search("taxa de antecipação"), AIMessage(content=answer)],
        output_guard=[verdict],
    )
    resp = await client.post("/v1/chat", json={"message": QUESTION}, headers=headers)
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body


async def test_the_turn_lists_the_pages_and_passes_when_the_verifier_agrees(
    client: httpx.AsyncClient,
    db_pool: Pool,
    fake_llm: FakeLLM,
    auth_headers: dict[str, dict[str, str]],
) -> None:
    body = await _fee_turn(client, db_pool, fake_llm, auth_headers["cliente1988"], ANSWER, GROUNDED)
    assert body["response"] == ANSWER
    assert body["guardrails"]["output"] == "pass"
    assert URL in [s["url"] for s in body["sources"]]
    assert all(s["kind"] == "kb" for s in body["sources"])
    assert "output_guard" in [role for role, _ in fake_llm.calls]
    assert PASSAGE in fake_llm.prompts("output_guard")


async def test_the_turn_is_replaced_when_the_verifier_refuses_it(
    client: httpx.AsyncClient,
    db_pool: Pool,
    fake_llm: FakeLLM,
    auth_headers: dict[str, dict[str, str]],
) -> None:
    body = await _fee_turn(
        client, db_pool, fake_llm, auth_headers["cliente1988"], INVENTED, UNGROUNDED
    )
    assert body["response"] == _UNGROUNDED["pt"]
    assert "1,99%" not in body["response"]
    assert body["guardrails"]["output"] == "blocked"
    assert body["sources"] == []
