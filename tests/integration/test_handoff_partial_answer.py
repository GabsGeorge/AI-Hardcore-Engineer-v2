"""The compound fee turn through the API, with the real nodes: the settlement answer is shown,
the fee question goes to an operator, and the support specialist runs once.

Measured on 2026-11-29 with the real model: 3 of 3 turns of "Quando cai a venda de ontem e qual é
a taxa de antecipação?" ended with only the handoff notice after two full rounds
(docs/reports/load-test.md).
"""

from datetime import date
from typing import Any
from uuid import UUID

import httpx
import pytest

from app.api.auth import create_token
from app.db.migrate import apply_seed
from app.db.pool import Pool
from app.graph.partial import PART_FORWARDED
from tests.contract.test_stream import _parse_events
from tests.fakes import FakeLLM
from tests.fixtures.kb import add_document, answer, fresh_retriever, rewrite  # noqa: F401
from tests.integration.scenarios import SAFE, reply, tool_calls

pytestmark = [
    pytest.mark.req("REQ-HITL-01", "REQ-HITL-02", "REQ-HITL-03", "REQ-ORC-03"),
    pytest.mark.usefixtures("fresh_retriever"),
]

SALE = "Quando cai a venda de ontem?"
FEE = "Qual é a taxa de antecipação?"
QUESTION = "Quando cai a venda de ontem e qual é a taxa de antecipação?"
SALE_ANSWER = "O valor de R$ 460,65 das vendas de ontem cai em 13/10/2026."
FEE_ANSWER = "A taxa de antecipação não tem um valor único nas fontes [1]."
PLAN: dict[str, Any] = {
    "route": ["support", "knowledge"],
    "subtasks": [
        {"id": "s1", "agent": "support", "query": SALE},
        {"id": "s2", "agent": "knowledge", "query": FEE},
    ],
    "confidence": 0.9,
    "rationale": "two intents",
    "language": "pt",
    "sensitive": False,
}


@pytest.fixture
def operator_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {create_token('operador01', 'operator')}"}


async def _prepare(db_pool: Pool, fake_llm: FakeLLM) -> None:
    await apply_seed(db_pool, date(2026, 10, 13))
    await add_document(
        db_pool,
        "https://site.getnet.com.br/ajuda/taxas/",
        "Central de Ajuda Getnet",
        "pt",
        [(FEE, f"{FEE} A taxa de antecipação é aplicada quando você antecipa os recebíveis.")],
    )
    fake_llm.script(
        input_guard=[SAFE],
        # The same plan twice, as the planner did in every replanned turn that was measured.
        supervisor=[PLAN, PLAN],
        # One round only: a second support call would find no script and fail the turn.
        support=[
            tool_calls(
                ("get_settlement_schedule", {"from_date": "2026-10-13", "to_date": "2026-10-13"})
            ),
            reply(SALE_ANSWER),
        ],
        knowledge_rewrite=[rewrite(), rewrite()],
        knowledge=[answer(FEE_ANSWER, 0.4), answer(FEE_ANSWER, 0.4)],
        escalation=[reply("Lojista pergunta a taxa de antecipação do contrato.")],
    )


async def _ask(
    client: httpx.AsyncClient, db_pool: Pool, fake_llm: FakeLLM, headers: dict[str, str]
) -> dict[str, Any]:
    await _prepare(db_pool, fake_llm)
    resp = await client.post("/v1/chat", json={"message": QUESTION}, headers=headers)
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body


async def test_the_merchant_gets_the_settlement_answer_and_the_fee_goes_to_an_operator(
    client: httpx.AsyncClient,
    db_pool: Pool,
    fake_llm: FakeLLM,
    auth_headers: dict[str, dict[str, str]],
) -> None:
    body = await _ask(client, db_pool, fake_llm, auth_headers["cliente1988"])
    notice = PART_FORWARDED["pt"].format(parts=f'"{FEE}"')
    assert body["response"] == f"{SALE_ANSWER}\n\n{notice}"
    assert body["handoff"]["status"] == "awaiting_human"
    assert body["handoff"]["ticket_id"] is not None
    assert body["guardrails"] == {"input": "pass", "output": "pass"}
    # The fee answer was not good enough to show, and neither are its pages.
    assert FEE_ANSWER not in body["response"]
    assert body["sources"] == []
    assert body["confidence"] == 0.4


async def test_the_second_round_runs_only_the_part_that_failed(
    client: httpx.AsyncClient,
    db_pool: Pool,
    fake_llm: FakeLLM,
    auth_headers: dict[str, dict[str, str]],
) -> None:
    body = await _ask(client, db_pool, fake_llm, auth_headers["cliente1988"])
    assert body["route"] == [
        "input_guardrail",
        "supervisor",
        "support",
        "knowledge",
        "supervisor",
        "knowledge",
        "supervisor",
        "escalation",
    ] or body["route"] == [
        "input_guardrail",
        "supervisor",
        "knowledge",
        "support",
        "supervisor",
        "knowledge",
        "supervisor",
        "escalation",
    ]
    roles = [role for role, _ in fake_llm.calls]
    assert roles.count("support") == 2  # the tool call and the answer, once
    assert roles.count("knowledge") == 2  # the weak part had its two attempts (REQ-HITL-01)
    assert [t["name"] for t in body["tools_used"]].count("get_settlement_schedule") == 1
    # The part shown is account data: no grounding call, as in any support-only reply.
    assert "output_guard" not in roles and "synthesize" not in roles


async def test_the_operator_sees_what_was_answered_and_the_merchants_question(
    client: httpx.AsyncClient,
    db_pool: Pool,
    fake_llm: FakeLLM,
    auth_headers: dict[str, dict[str, str]],
) -> None:
    body = await _ask(client, db_pool, fake_llm, auth_headers["cliente1988"])
    async with db_pool.connection() as conn:
        row = await (
            await conn.execute(
                "SELECT reason, summary, context FROM handoffs WHERE id = %s",
                (UUID(body["handoff"]["ticket_id"]),),
            )
        ).fetchone()
    assert row is not None and row["reason"] == "low_confidence"
    recent = row["context"]["recent_messages"]
    assert recent[-2] == {"role": "merchant", "content": QUESTION}
    assert recent[-1] == {"role": "assistant", "content": body["response"]}
    # The summary is written from the merchant's question, not from the assistant's answer.
    prompt = fake_llm.prompts("escalation")
    assert f"Last merchant question:\n{QUESTION}" in prompt
    assert SALE_ANSWER not in prompt


async def test_the_conversation_keeps_the_answer_and_then_the_operators_reply(
    client: httpx.AsyncClient,
    db_pool: Pool,
    fake_llm: FakeLLM,
    auth_headers: dict[str, dict[str, str]],
    operator_headers: dict[str, str],
) -> None:
    headers = auth_headers["cliente1988"]
    body = await _ask(client, db_pool, fake_llm, headers)
    conversation = f"/v1/conversations/{body['conversation_id']}"
    before = (await client.get(conversation, headers=headers)).json()
    assert [(m["role"], m["content"]) for m in before["messages"]] == [
        ("user", QUESTION),
        ("assistant", body["response"]),
    ]
    assert before["handoff"]["status"] == "awaiting_human"

    answered = await client.post(
        f"/v1/handoffs/{body['handoff']['ticket_id']}/reply",
        json={"reply": "A taxa de antecipação do seu contrato é de 1,89% ao mês."},
        headers=operator_headers,
    )
    assert answered.status_code == 200, answered.text
    after = (await client.get(conversation, headers=headers)).json()
    assert after["handoff"]["status"] == "resolved"
    contents = [m["content"] for m in after["messages"]]
    assert contents[:2] == [QUESTION, body["response"]]
    assert len(contents) == 3 and "1,89% ao mês" in contents[2]


@pytest.mark.req("REQ-API-07")
async def test_the_stream_ends_with_the_same_reply_and_no_draft(
    client: httpx.AsyncClient,
    db_pool: Pool,
    fake_llm: FakeLLM,
    auth_headers: dict[str, dict[str, str]],
) -> None:
    """`/v1/chat/stream` (what the web chat uses): the handoff event, then `done` with the part
    answered and the notice. A compound turn has no draft, so no `token` is sent."""
    await _prepare(db_pool, fake_llm)
    resp = await client.post(
        "/v1/chat/stream", json={"message": QUESTION}, headers=auth_headers["cliente1988"]
    )
    assert resp.status_code == 200, resp.text
    events = _parse_events(resp.text)
    names = [name for name, _ in events]
    assert "handoff" in names and names[-1] == "done"
    assert "token" not in names and "token_reset" not in names
    done = events[-1][1]
    assert isinstance(done, dict)
    notice = PART_FORWARDED["pt"].format(parts=f'"{FEE}"')
    assert done["response"] == f"{SALE_ANSWER}\n\n{notice}"
    assert done["handoff"]["status"] == "awaiting_human"
    assert done["sources"] == []
