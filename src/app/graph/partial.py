"""What a turn already answered well, when the rest of it goes to a human operator.

A compound turn was all or nothing: with one part below the confidence bar the whole turn was
escalated, and the merchant got only "encaminhei sua conversa" after two rounds, although the
other specialist had answered. Measured on 2026-11-29 with "Quando cai a venda de ontem e qual é
a taxa de antecipação?": 3 of 3 turns ended like that, with the settlement answer (confidence
1.0) thrown away (docs/reports/load-test.md).

Nothing is relaxed here: the confidence bar that sends a part to the operator is the same
(`CONFIDENCE_REPLAN`), only results at or above it are shown, and the text passes the same output
guardrail as any reply (PII mask, financial promise, grounding) before it is stored. A text the
guardrail refuses is not shown: the merchant gets the plain handoff notice, as before.
"""

from typing import Any
from uuid import uuid4

from langchain_core.messages import AIMessage

from app.core.config import Settings, get_settings
from app.graph.state import AgentResult, AgentState, current_results
from app.graph.synthesize import _language, join_answers
from app.guardrails.output import output_guardrail
from app.guardrails.pii import mask

_QUERY_CHARS = 200
REST_FORWARDED = {
    "pt": "Encaminhei o restante da sua pergunta para um atendente humano. A resposta aparece "
    "aqui assim que ele responder.",
    "en": "I've passed the rest of your question to a human agent. Their reply will show up "
    "here as soon as they answer.",
}
PART_FORWARDED = {
    "pt": "Encaminhei para um atendente humano a parte que não consegui responder com "
    "segurança: {parts}. A resposta aparece aqui assim que ele responder.",
    "en": "I've passed the part I could not answer with confidence to a human agent: {parts}. "
    "Their reply will show up here as soon as they answer.",
}


def answer_passed(result: AgentResult, settings: Settings) -> bool:
    """A specialist's result that needs no second attempt: no error, an answer, and confidence
    at or above the bar `decide` uses to synthesize (`CONFIDENCE_REPLAN`)."""
    return (
        not result["error"]
        and bool(result["answer"].strip())
        and result["confidence"] >= settings.confidence_replan
    )


def _forwarded_notice(state: AgentState, pending: list[AgentResult], language: str) -> str:
    """Names the questions that went to the operator, as the plan in force wrote them. A pending
    result whose subtask is not in that plan has no question to quote: the notice stays generic."""
    lang = "en" if language.startswith("en") else "pt"
    queries = {
        str(s.get("id")): str(s.get("query") or "").strip()
        for s in (state.get("plan") or {}).get("subtasks") or []
    }
    named = [queries.get(r["subtask_id"], "") for r in pending]
    if not named or not all(named):
        return REST_FORWARDED[lang]
    quoted = "; ".join(f'"{mask(q[:_QUERY_CHARS])[0]}"' for q in dict.fromkeys(named))
    return PART_FORWARDED[lang].format(parts=quoted)


async def answered_part(state: AgentState) -> dict[str, Any]:
    """State update for a turn the supervisor is escalating: the answers that passed, verified
    by the output guardrail, followed by the notice of what was passed on. Empty when no result
    passed (the turn keeps the plain handoff notice the API writes)."""
    settings = get_settings()
    results = [r for r in current_results(state) if r["agent"] != "escalation"]
    good = [r for r in results if answer_passed(r, settings)]
    pending = [r for r in results if not answer_passed(r, settings)]
    if not good or not pending:
        return {}
    draft = AIMessage(content=join_answers(state, good), id=str(uuid4()))
    # The same guardrail node function, on the part being shown only: it is judged against the
    # evidence of the results it is made of, never against the result that failed.
    checked = await output_guardrail(
        {
            **state,
            "results": good,
            "attempts": 0,
            "final_response": str(draft.content),
            "messages": [*state["messages"], draft],
        }
    )
    flags = checked["guardrail_flags"]
    if "output:blocked" in flags:
        return {"guardrail_flags": flags}
    reply = f"{checked['final_response']}\n\n{_forwarded_notice(state, pending, _language(state))}"
    return {
        "final_response": reply,
        "messages": [AIMessage(content=reply, id=draft.id)],
        "guardrail_flags": flags,
    }
