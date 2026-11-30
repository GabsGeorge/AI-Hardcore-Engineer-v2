"""Terminal reply nodes: synthesize, degraded_response and safe_response (REQ-ORC-04/07)."""

import re
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage

from app.core.config import get_settings
from app.core.llm import get_model
from app.core.prompts import load_prompt
from app.graph.state import AgentResult, AgentState, current_results

DEGRADED = {
    "pt": "Não consegui concluir sua solicitação com segurança agora. Tente reformular a "
    "pergunta ou peça para falar com um atendente.",
    "en": "I couldn't complete your request reliably right now. Please rephrase the question "
    "or ask to talk to a human agent.",
}
SAFE = {
    "pt": "Não posso ajudar com esse pedido. Posso tirar dúvidas sobre produtos Getnet "
    "(maquininhas, Pix, antecipação, Link de Pagamento) e sobre seus recebíveis, terminais e "
    "transações.",
    "en": "I can't help with that request. I can answer questions about Getnet products "
    "(card machines, Pix, receivables advance, Payment Link) and about your settlements, "
    "terminals and transactions.",
}


def _as_data(text: str) -> str:
    """Answers may quote retrieved text: escaped so they can never form a delimiter tag."""
    return text.replace("<", "&lt;").replace(">", "&gt;")


# EN-only cues: common English function words that don't collide with Portuguese articles.
_EN_HINTS = re.compile(
    r"\b(the|what|when|how|can|my|is|are|do|does|will|with|which|why|you|today|please|"
    r"write|about|short|would|should|could|from|their|there|they|we|weather|forecast|rate|"
    r"exchange|work|works|installments|receivables|advance|money|arrive|yesterday|"
    r"yesterday's|sales|tomorrow|and|of|to|in|for)\b",
    re.I,
)
# PT-only cues: words that don't appear in English; bare 'a'/'o' are left out (also EN articles).
_PT_HINTS = re.compile(
    r"\b(que|como|quando|meu|minha|é|está|posso|com|qual|hoje|não|para|de|do|da|dos|das|"
    r"você|voce|escreva|poema|sobre|olá|ola|oi)\b",
    re.I,
)


def guess_language(text: str) -> str:
    """Cheap fallback used before the planner has detected the language."""
    en = len(_EN_HINTS.findall(text))
    pt = len(_PT_HINTS.findall(text))
    return "pt" if pt > en else "en" if en else "pt"


def language_cues(text: str) -> str | None:
    """ "en" or "pt" when the word cues clearly favour one (twice as many hits), else None."""
    en = len(_EN_HINTS.findall(text))
    pt = len(_PT_HINTS.findall(text))
    if en and en >= 2 * pt:
        return "en"
    if pt and pt >= 2 * en:
        return "pt"
    return None


def settle_language(text: str, planned: str) -> str:
    """The planner model (gpt-4o-mini) calls English questions about Brazilian topics ("How do
    installments work in crediário?") Portuguese, and the whole answer then comes back in the wrong
    language. When the word cues of the message point one way only, they overrule it."""
    # "do" is a Portuguese word and an English auxiliary, so one stray cue must not decide.
    return language_cues(text) or planned


def _language(state: AgentState) -> str:
    if state.get("language"):
        return str(state["language"])
    last_user = next(
        (m for m in reversed(state.get("messages", [])) if isinstance(m, HumanMessage)), None
    )
    return guess_language(str(last_user.content)) if last_user else "pt"


def _reply(text: str, node: str, tokens: int = 0) -> dict[str, Any]:
    return {
        "final_response": text,
        "messages": [AIMessage(content=text)],
        "route_trace": [node],
        "tokens_used": tokens,
    }


def join_answers(state: AgentState, answers: list[AgentResult]) -> str:
    """One reply out of several specialists' answers, with no model call: each answer as its
    specialist wrote it, in the order the plan lists the subtasks (the order of the question).

    Nothing is rewritten, so the reply carries exactly the facts, citation markers and wording
    the specialists produced. An answer whose subtask is not in the plan in force (a specialist
    the replan did not run again) takes the place the plan gives that specialist, or comes before
    the others when the plan does not name it."""
    order: dict[str, int] = {}
    by_agent: dict[str, int] = {}
    for index, subtask in enumerate((state.get("plan") or {}).get("subtasks") or []):
        order[str(subtask.get("id"))] = index
        by_agent.setdefault(str(subtask.get("agent")), index)
    ranked = sorted(answers, key=lambda r: order.get(r["subtask_id"], by_agent.get(r["agent"], -1)))
    return "\n\n".join(r["answer"].strip() for r in ranked)


async def synthesize(state: AgentState) -> dict[str, Any]:
    language = _language(state)
    answers = [r for r in current_results(state) if not r["error"] and r["answer"]]
    if not answers:
        return _reply(DEGRADED.get(language, DEGRADED["en"]), "synthesize")
    if len(answers) == 1:
        return _reply(answers[0]["answer"], "synthesize")
    settings = get_settings()
    # Over budget there is never a model call, whatever the mode (REQ-ORC-04).
    over_budget = state.get("tokens_used", 0) >= settings.token_budget_per_run
    if settings.synthesis_mode == "join" or over_budget:
        return _reply(join_answers(state, answers), "synthesize")
    question = next(
        (str(m.content) for m in reversed(state["messages"]) if isinstance(m, HumanMessage)), ""
    )
    # Delimited as data: answers may quote retrieved web or knowledge-base text (REQ-GR-05).
    parts = "\n".join(
        f'<specialist_answer agent="{r["agent"]}">\n{_as_data(r["answer"])}\n</specialist_answer>'
        for r in answers
    )
    messages: list[BaseMessage] = [
        SystemMessage(content=load_prompt("synthesize").replace("{language}", language)),
        HumanMessage(content=f"Merchant question:\n{question}\n\nSpecialist answers:\n{parts}"),
    ]
    reply = await get_model("synthesize").ainvoke(messages)
    usage = getattr(reply, "usage_metadata", None) or {}
    return _reply(str(reply.content), "synthesize", int(usage.get("total_tokens", 0)))


async def degraded_response(state: AgentState) -> dict[str, Any]:
    language = _language(state)
    return _reply(DEGRADED.get(language, DEGRADED["en"]), "degraded_response")


async def safe_response(state: AgentState) -> dict[str, Any]:
    language = _language(state)
    return _reply(SAFE.get(language, SAFE["en"]), "safe_response")
