"""POST /v1/chat. Order of checks: auth (401) → user_id mismatch (403 + audit, no agent runs)
→ owned conversation (404) → graph. The message is PII-masked here, before it reaches the graph
state, so raw PII is never persisted in checkpoints (constitution X)."""

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator
from typing import Any, get_args
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.types import Overwrite
from sse_starlette.sse import EventSourceResponse

from app.api.auth import CurrentUser, current_user
from app.api.limits import (
    check_rate_limit,
    idempotency_begin,
    idempotency_get_or_claim,
    idempotency_release,
    idempotency_store,
    idempotency_wait,
)
from app.api.schemas import ChatRequest, ChatResponse, GuardrailsResult, HandoffRef, RouteNode
from app.api.token_stream import TokenStream
from app.core.config import get_settings
from app.core.errors import AppError, forbidden
from app.db import repo
from app.db.pool import get_pool
from app.graph.partial import answer_passed
from app.graph.state import current_results
from app.guardrails.pii import mask
from app.observability.logging import get_logger
from app.observability.metrics import CHAT_FIRST_TOKEN, CHAT_TURN_LATENCY
from app.ops.online_eval import schedule_score_turn

router = APIRouter()

_ROUTE_NODES = set(get_args(RouteNode))


def is_http_url(url: str) -> bool:
    """True só para URL absoluta http/https com host: o resto (javascript:, data:, vbscript:,
    relativa) não pode virar link para o lojista."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and bool(parts.netloc)


def graph_config(
    user_id: str, conversation_id: UUID | str, trace_id: str, user_role: str = "merchant"
) -> dict[str, Any]:
    """Identity lives only in `configurable`, never in the state the LLM sees (ADR 0005)."""
    return {
        "configurable": {
            "thread_id": f"{user_id}:{conversation_id}",
            "user_id": user_id,
            "user_role": user_role,
            "trace_id": trace_id,
        },
        "recursion_limit": 25,
    }


def turn_input(message: str) -> dict[str, Any]:
    masked, found = mask(message)
    return {
        "messages": [HumanMessage(content=masked)],
        "input_pii": found,
        "language": None,
        "plan": None,
        "preplan": None,
        "attempts": 0,
        "step": 0,
        "escalation": None,
        "final_response": None,
        # Per-turn accumulators start empty on every new message of the same thread.
        "results": Overwrite([]),
        "route_trace": Overwrite([]),
        "guardrail_flags": Overwrite([]),
        "tokens_used": Overwrite(0),
    }


def _flag(flags: list[str], stage: str, order: tuple[str, ...]) -> str:
    present = {f.split(":", 1)[1] for f in flags if f.startswith(f"{stage}:")}
    return next((v for v in order if v in present), "pass")


# A turn that ends in a pending handoff has no synthesized reply (the graph is paused inside the
# escalation node). Before QA-R3-004 the API returned `response: ""`: the web UI hides that empty
# bubble behind the handoff banner, but an API client got nothing to show the merchant.
# A compound turn whose other part was answered carries that part in `final_response`, with a
# notice of its own (app/graph/partial.py): it is returned as stored and this text is not used.
HANDOFF_ACK = {
    "pt": "Encaminhei sua conversa para um atendente humano. A resposta aparece aqui assim que "
    "ele responder.",
    "en": "I've passed your conversation to a human agent. Their reply will show up here as soon "
    "as they answer.",
}


def build_response(state: dict[str, Any], conversation_id: UUID, trace_id: str) -> ChatResponse:
    results = state.get("results") or []
    # Sources and confidence of the answer given; tools_used lists every call of the turn.
    ok = [r for r in current_results(state) if not r.get("error")]
    flags = state.get("guardrail_flags") or []
    escalation = state.get("escalation") or {}
    text = state.get("final_response") or ""
    if not text and escalation.get("status") == "awaiting_human":
        text = HANDOFF_ACK.get(state.get("language") or "pt", HANDOFF_ACK["pt"])
    output_flag = _flag(flags, "output", ("blocked", "rewritten"))
    sources: dict[str, dict[str, Any]] = {}
    cited = ok
    if state.get("final_response") and escalation.get("status") == "awaiting_human":
        # Part of the turn was answered and the rest went to an operator (app/graph/partial.py):
        # the pages listed are those of the answers shown, not of the part that was passed on.
        settings = get_settings()
        cited = [r for r in ok if answer_passed(r, settings)]
    # A reply the output guard replaced ("não encontrei base suficiente", a rewritten promise) is
    # no longer built on the consulted pages; listing them under it reads as if it were.
    for r in [] if output_flag in ("blocked", "rewritten") else cited:
        for src in r.get("sources", []):
            # Só http/https chega ao navegador: uma página ou resultado web com `javascript:`
            # ou `data:` viraria um link clicável na lista de fontes (A3, LLM05).
            if is_http_url(src.get("url", "")):
                sources.setdefault(src["url"], dict(src))
    return ChatResponse(
        response=text,
        conversation_id=conversation_id,
        route=[n for n in state.get("route_trace") or [] if n in _ROUTE_NODES],
        sources=list(sources.values()),
        tools_used=[t for r in results for t in r.get("tools_used", [])],
        confidence=min((r["confidence"] for r in ok), default=0.0),
        handoff=HandoffRef(
            status=escalation.get("status", "none"), ticket_id=escalation.get("ticket_id")
        ),
        guardrails=GuardrailsResult(
            input=_flag(flags, "input", ("blocked", "masked")),
            output=output_flag,
        ),
        trace_id=trace_id,
    )


async def _reject_foreign_user_id(
    body: ChatRequest, user: CurrentUser, request: Request, trace_id: str
) -> None:
    """403 + audit for a payload user_id that differs from the JWT subject (REQ-SEC-07).

    O endpoint vai na metadata para distinguir /v1/chat de /v1/chat/stream nas auditorias."""
    if body.user_id is None or body.user_id == user.id:
        return
    await repo.insert_audit_event(
        get_pool(),
        actor_id=user.id,
        actor_role=user.role,
        action="forbidden_user_mismatch",
        target=f"user:{body.user_id}",
        outcome="denied",
        trace_id=trace_id,
        metadata={"endpoint": request.url.path},
    )
    raise forbidden("forbidden_user_mismatch", "user_id does not match the authenticated user.")


async def _reflect_open_handoff(
    state: dict[str, Any], user_id: str, conversation_id: UUID
) -> dict[str, Any] | None:
    """interrupt() pauses the run before `escalation` reaches the state; read it from the DB."""
    row = await repo.get_latest_handoff_for_conversation(get_pool(), user_id, conversation_id)
    if row is None or row["status"] != "awaiting_human":
        return None
    state["escalation"] = {
        "reason": row["reason"],
        "status": "awaiting_human",
        "ticket_id": str(row["id"]),
        "summary": row["summary"],
        "pending_action": row.get("pending_action"),
    }
    return row


def _require_chat_identity(user: CurrentUser) -> None:
    """Only merchants chat, and only through an establishment (``users.id``).

    A web merchant account whose establishment link was removed has no ``users`` row to own the
    conversation: say so (409) instead of failing on the conversations FK (QA-021)."""
    if user.role != "merchant":
        raise forbidden("role_not_allowed", "Chat is only available for merchant accounts.")
    if user.account_id is not None and user.id == user.account_id:
        raise AppError(
            409,
            "merchant_not_linked",
            "This account is not linked to an establishment yet. Ask the administrator.",
        )


def _graph_or_503(request: Request) -> Any:
    graph = request.app.state.graph
    if graph is None:
        raise AppError(503, "service_unavailable", "Agents are not available yet.")
    return graph


async def _record_turn(
    state: dict[str, Any], user_id: str, conversation_id: UUID, response: ChatResponse
) -> None:
    """Remember who owns this trace and what it cited, keyed by the reply's message id."""
    last_ai = next(
        (m for m in reversed(state.get("messages") or []) if isinstance(m, AIMessage)), None
    )
    await repo.record_turn(
        get_pool(),
        trace_id=response.trace_id,
        user_id=user_id,
        conversation_id=conversation_id,
        message_id=last_ai.id if last_ai is not None else None,
        sources=[s.model_dump(mode="json") for s in response.sources],
    )


_JUDGE_EVIDENCE_CHARS = 8000


def judge_sources(state: dict[str, Any], response: ChatResponse) -> str:
    """What the online judge reads as "sources": the passages and account data the answer was
    built from, not only titles and URLs. With titles alone the judge could verify nothing and
    scored faithfulness ~0.25 on correct answers (QA-042). Bounded, so one turn never sends a
    huge prompt."""
    lines = [f"- [{s.kind}] {s.title} — {s.url}" for s in response.sources]
    for result in current_results(state):
        if result.get("error"):
            continue
        lines.extend(result.get("evidence") or [])
    return "\n\n".join(lines)[:_JUDGE_EVIDENCE_CHARS]


def _schedule_eval(message: str, response: ChatResponse, state: dict[str, Any]) -> None:
    if response.guardrails.input == "blocked":
        return
    schedule_score_turn(
        mask(message)[0], response.response, judge_sources(state, response), response.trace_id
    )


@router.post("/v1/chat", response_model=ChatResponse)
async def chat(
    body: ChatRequest,
    request: Request,
    user: CurrentUser = Depends(current_user),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> ChatResponse:
    trace_id: str = request.state.trace_id
    started = time.perf_counter()
    _require_chat_identity(user)
    await _reject_foreign_user_id(body, user, request, trace_id)
    await check_rate_limit(request, user.id)
    body_dict = body.model_dump(mode="json", exclude_none=True)
    cached = await idempotency_get_or_claim(request, user.id, idempotency_key, body_dict)
    if cached is not None:
        return ChatResponse.model_validate(cached)

    graph = _graph_or_503(request)
    conversation_id = await repo.get_or_create_conversation(
        get_pool(), user.id, body.conversation_id
    )
    state = await graph.ainvoke(
        turn_input(body.message), config=graph_config(user.id, conversation_id, trace_id, user.role)
    )
    if state.get("__interrupt__"):
        await _reflect_open_handoff(state, user.id, conversation_id)
    response = build_response(state, conversation_id, trace_id)
    await _record_turn(state, user.id, conversation_id, response)
    await idempotency_store(
        request, user.id, idempotency_key, body_dict, response.model_dump(mode="json")
    )
    _schedule_eval(body.message, response, state)
    CHAT_TURN_LATENCY.labels("/v1/chat").observe(time.perf_counter() - started)
    return response


# Turns of `/v1/chat/stream` that are still running. A turn is a task of its own, not part of the
# HTTP response: when the merchant's connection drops, the turn still finishes, is recorded once
# and leaves its response under the Idempotency-Key for the request that reconnects.
_TURNS: set[asyncio.Task[None]] = set()
_STREAM_END = None  # queue marker: the turn has nothing more to send


def _sse(event: str, data: Any) -> dict[str, str]:
    return {"event": event, "data": json.dumps(data)}


def _stream_error(trace_id: str) -> dict[str, str]:
    """The `error` event of contracts/events.md: same body as an HTTP 500, no exception text."""
    error = {"code": "internal_error", "message": "Unexpected error."}
    return _sse("error", {"error": error, "trace_id": trace_id})


async def wait_for_stream_turns(max_wait: float = 30.0) -> None:
    """Waits for the turns still running (shutdown, and tests that drop a connection); what is
    left after ``max_wait`` seconds is cancelled."""
    pending = list(_TURNS)
    if not pending:
        return
    _, late = await asyncio.wait(pending, timeout=max_wait)
    for task in late:
        task.cancel()
    if late:
        await asyncio.gather(*late, return_exceptions=True)


@router.post("/v1/chat/stream")
async def chat_stream(
    body: ChatRequest,
    request: Request,
    user: CurrentUser = Depends(current_user),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> EventSourceResponse:
    """SSE variant of /v1/chat: agent_step per node, the answer text as it is generated (token),
    handoff, then done with the verified response (contracts/events.md).

    With an ``Idempotency-Key`` the request can be sent again after the connection drops: the
    turn runs once, and the repeated request gets the `done` of the first one (waiting for it
    when it is still running) instead of a second run and a duplicated message."""
    trace_id: str = request.state.trace_id
    started = time.perf_counter()
    _require_chat_identity(user)
    await _reject_foreign_user_id(body, user, request, trace_id)
    await check_rate_limit(request, user.id)
    body_dict = body.model_dump(mode="json", exclude_none=True)
    found, cached = await idempotency_begin(request, user.id, idempotency_key, body_dict)
    if found == "replay":
        return EventSourceResponse(_replay(cached))
    if found == "running" and idempotency_key is not None:
        return EventSourceResponse(_await_first_run(request, user.id, idempotency_key, trace_id))
    try:
        graph = _graph_or_503(request)
        conversation_id = await repo.get_or_create_conversation(
            get_pool(), user.id, body.conversation_id
        )
    except BaseException:
        await idempotency_release(request, user.id, idempotency_key)
        raise
    config = graph_config(user.id, conversation_id, trace_id, user.role)

    async def _events() -> AsyncIterator[dict[str, str]]:
        seen: set[str] = set()
        # With token streaming on, the turn is also read in "messages" mode: the chunks of every
        # model call, of which TokenStream forwards only the answer text (masked, held back).
        tokens = TokenStream() if get_settings().chat_stream_tokens else None
        modes = ["updates", "messages"] if tokens is not None else ["updates"]
        async for mode, item in graph.astream(
            turn_input(body.message), config=config, stream_mode=modes
        ):
            if mode == "messages":
                if tokens is None:
                    continue
                first = not tokens.sent_any
                for event in tokens.feed(*item):
                    if first and event["event"] == "token":
                        first = False
                        CHAT_FIRST_TOKEN.observe(time.perf_counter() - started)
                    yield _sse(event["event"], event["data"])
                continue
            if tokens is not None:
                tokens.observe_update(item)
            for node in item:
                if node not in seen:
                    seen.add(node)
                    yield _sse("agent_step", {"node": node})
        # Read the reduced state from the checkpoint: stream updates are per-node deltas and
        # merging them by hand would drop the accumulated results/route of earlier nodes.
        snapshot = await graph.aget_state(config)
        state = dict(snapshot.values)
        if any(task.interrupts for task in snapshot.tasks):
            row = await _reflect_open_handoff(state, user.id, conversation_id)
            if row is not None:
                yield _sse("handoff", {"status": "awaiting_human", "ticket_id": str(row["id"])})
        response = build_response(state, conversation_id, trace_id)
        await _record_turn(state, user.id, conversation_id, response)
        payload = response.model_dump(mode="json")
        await idempotency_store(request, user.id, idempotency_key, body_dict, payload)
        _schedule_eval(body.message, response, state)
        CHAT_TURN_LATENCY.labels("/v1/chat/stream").observe(time.perf_counter() - started)
        yield _sse("done", payload)

    queue: asyncio.Queue[dict[str, str] | None] = asyncio.Queue()

    async def _turn() -> None:
        try:
            async for event in _events():
                queue.put_nowait(event)
        except BaseException as exc:
            # The key is given up so the same request can run again; the stream says it failed.
            with contextlib.suppress(Exception):
                await asyncio.shield(idempotency_release(request, user.id, idempotency_key))
            queue.put_nowait(_stream_error(trace_id))
            if not isinstance(exc, Exception):
                raise  # cancelled (shutdown): let the task end as cancelled
            get_logger().error("chat_stream_turn_failed", error=type(exc).__name__)
        finally:
            queue.put_nowait(_STREAM_END)

    task = asyncio.create_task(_turn())
    _TURNS.add(task)
    task.add_done_callback(_TURNS.discard)

    async def _forward() -> AsyncIterator[dict[str, str]]:
        # Cancelled when the client disconnects; the turn keeps running in its own task.
        while (event := await queue.get()) is not _STREAM_END:
            yield event

    return EventSourceResponse(_forward())


async def _replay(response: dict[str, Any] | None) -> AsyncIterator[dict[str, str]]:
    """The turn already finished: its response again, without running anything."""
    yield _sse("done", response)


async def _await_first_run(
    request: Request, user_id: str, key: str, trace_id: str
) -> AsyncIterator[dict[str, str]]:
    """The first request with this key is still running (its connection dropped, or the client
    reconnected early): wait for its response and send it as this stream's `done`."""
    response = await idempotency_wait(request, user_id, key)
    if response is None:
        yield _stream_error(trace_id)
        return
    yield _sse("done", response)
