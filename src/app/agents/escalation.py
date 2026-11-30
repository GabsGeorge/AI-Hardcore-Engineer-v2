"""Escalation specialist: ticket, pause with interrupt() and resume with the human reply.

Steps:
1. Build a short summary of the situation (one LLM call, bounded).
2. Open a handoff row (repo.create_handoff) and sign off: `handoff.status = awaiting_human`.
3. Pause the graph with `interrupt({ticket_id, reason, summary})`; the API returns 200 with
   the pending handoff. The operator replies via POST /v1/handoffs/{id}/reply, which calls
   `Command(resume={"reply", "action_decision"})` on the same thread_id.
4. On resume, incorporate the operator reply in the final AIMessage of the merchant conversation.
   Identity for the resumed turn comes from the ticket's user_id (ADR 0005).
"""

from typing import Any
from uuid import UUID

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langgraph.types import interrupt

from app.agents.common import make_result
from app.core.config import get_settings
from app.core.llm import get_model
from app.core.prompts import load_prompt
from app.db import repo
from app.db.pool import get_pool
from app.graph.state import AgentState, SubTask
from app.observability.metrics import HANDOFFS
from app.tools.escalation_tools import new_ticket_id

_HUMAN_REPLY = {
    "pt": "Nosso atendente respondeu:",
    "en": "Our human agent replied:",
}
_EXPIRED = {
    "pt": "Não conseguimos atender seu pedido a tempo e o chamado foi encerrado. "
    "Se ainda precisar de ajuda, envie uma nova mensagem.",
    "en": "We couldn't handle your request in time and the ticket was closed. "
    "If you still need help, send a new message.",
}


async def _summarise(state: AgentState, language: str) -> str:
    """One LLM call max; a model failure falls back to the merchant's last question."""
    # The last message of the merchant, not the last of the thread: when part of the turn was
    # answered before the handoff (app/graph/partial.py), the thread ends with that answer.
    last = next(
        (m for m in reversed(state.get("messages") or []) if isinstance(m, HumanMessage)), None
    )
    try:
        reply = await get_model("escalation").ainvoke(
            [
                SystemMessage(content=load_prompt("escalation").replace("{language}", language)),
                HumanMessage(
                    content=f"Last merchant question:\n{last.content}" if last is not None else ""
                ),
            ]
        )
    except Exception:
        return str(getattr(last, "content", "")).strip() or "no question provided"
    return str(getattr(reply, "content", "")).strip() or "no summary"


_CONTEXT_MESSAGES = 6
_CONTEXT_CHARS = 500


async def ticket_context(state: AgentState, user_id: str) -> dict[str, Any]:
    """What the operator needs to pick the ticket up (QA-022): who the merchant is and the last
    messages of the conversation, besides the internal route. The messages are already
    PII-masked by the input/output guardrails; long ones are cut."""
    recent: list[dict[str, str]] = []
    for m in (state.get("messages") or [])[-_CONTEXT_MESSAGES:]:
        if isinstance(m, HumanMessage | AIMessage):
            role = "merchant" if isinstance(m, HumanMessage) else "assistant"
            recent.append({"role": role, "content": str(m.content)[:_CONTEXT_CHARS]})
    return {
        "merchant": {"id": user_id, "name": await repo.get_merchant_name(get_pool(), user_id)},
        "recent_messages": recent,
        "route": state.get("route_trace") or [],
        "tools_used": [t for r in state.get("results") or [] for t in r.get("tools_used", [])],
    }


async def escalation_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    conf = config.get("configurable", {})
    user_id = conf.get("user_id", "")
    thread = conf.get("thread_id", "")
    conversation_id = thread.split(":", 1)[1] if ":" in thread else thread
    language = state.get("language") or "pt"
    esc_in: dict[str, Any] = dict(state.get("escalation") or {})
    reason: str = str(esc_in.get("reason") or "human_request")
    pending_action = esc_in.get("pending_action")
    if pending_action is not None and not isinstance(pending_action, dict):
        pending_action = None

    # Resume re-enters this node from the top; callers close the ticket only after resuming,
    # so an open ticket here means "resume pass" and a closed one means "new escalation".
    existing = await repo.get_latest_handoff_for_conversation(
        get_pool(), user_id, UUID(conversation_id)
    )
    if existing is not None and existing["status"] == "awaiting_human":
        ticket_id = existing["id"]
        summary = existing["summary"]
    else:
        settings = get_settings()
        summary = await _summarise(state, language)
        ticket_id = new_ticket_id()
        await repo.create_handoff(
            get_pool(),
            ticket_id=ticket_id,
            conversation_id=conversation_id,
            user_id=user_id,
            reason=reason,
            summary=summary,
            context=await ticket_context(state, user_id),
            pending_action=pending_action,
            sla_minutes=settings.handoff_sla_minutes,
            expiry_hours=settings.handoff_expiry_hours,
        )
        HANDOFFS.labels(reason).inc()
        # Trilha de escalação (REQ-SEC-07): o target carrega o id do ticket, sem PII.
        await repo.insert_audit_event(
            get_pool(),
            actor_id=user_id,
            actor_role="merchant",
            action="escalated",
            target=f"ticket:{ticket_id}",
            outcome="allowed",
            trace_id=conf.get("trace_id", ""),
            metadata={"reason": reason},
        )

    # Pause the graph: the API will see this and return handoff.status = awaiting_human.
    resume_value = interrupt({"ticket_id": str(ticket_id), "reason": reason, "summary": summary})

    resume = resume_value or {}
    if resume.get("expired"):
        status = "expired"
        final_text = _EXPIRED.get(language, _EXPIRED["pt"])
    else:
        status = "resolved"
        final_text = (
            f"{_HUMAN_REPLY.get(language, _HUMAN_REPLY['pt'])}\n\n{resume.get('reply', '')}"
        )
    subtask: SubTask = {"id": "escalation", "agent": "escalation", "query": ""}
    result = make_result(subtask, "escalation", answer=final_text, confidence=1.0)
    return {
        "results": [result],
        "route_trace": ["escalation"],
        "final_response": final_text,
        "escalation": {
            "reason": reason,
            "status": status,
            "ticket_id": str(ticket_id),
            "summary": summary,
            "pending_action": pending_action,
        },
    }
