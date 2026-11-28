"""Typed graph state (data-model.md §3). FROZEN after the base graph block.

`user_id` is deliberately absent: identity travels in `config["configurable"]` (ADR 0005).
Per-turn accumulators (results, route_trace, guardrail_flags, tokens_used) use reducers so
parallel specialists can write to them; the API resets them with `Overwrite` on every turn.
"""

import operator
import re
from collections.abc import Mapping
from typing import Annotated, Any, Literal, NotRequired, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages
from pydantic import BaseModel, Field, model_validator

AgentName = Literal["knowledge", "support", "escalation"]


class Source(TypedDict):
    title: str
    url: str
    kind: Literal["kb", "web"]
    retrieved_at: NotRequired[str]


class ToolCallRecord(TypedDict):
    name: str
    status: Literal["ok", "error", "timeout", "denied"]
    latency_ms: int


class SubTask(TypedDict):
    id: str
    agent: AgentName
    query: str
    search_queries: NotRequired[list[dict[str, str]]]


class AgentResult(TypedDict):
    subtask_id: str
    agent: AgentName
    answer: str
    confidence: float
    sources: list[Source]
    tools_used: list[ToolCallRecord]
    error: str | None
    # Texto das passagens que o modelo de resposta viu (chunks KB / snippets web). Uso interno
    # da checagem de grounding (REQ-GR-04); nunca exposto em `sources`, que é contrato da API.
    evidence: NotRequired[list[str]]
    # Verified-answer cache (app/agents/answer_cache.py): the key of this knowledge question, and
    # whether the result was read from the cache instead of searched and written in this turn.
    cache_key: NotRequired[str]
    cached: NotRequired[bool]


class Escalation(TypedDict):
    reason: str
    status: Literal["awaiting_human", "resolved", "expired"]
    ticket_id: str | None
    summary: str
    pending_action: dict[str, Any] | None


class AgentState(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]
    input_pii: list[str]
    summary: str | None
    language: str | None
    plan: dict[str, Any] | None
    # Plan computed by input_guardrail in parallel with the classifier (latency, REQ-REL-04);
    # the supervisor uses it on its first visit of the turn instead of planning again.
    preplan: dict[str, Any] | None
    results: Annotated[list[AgentResult], operator.add]
    attempts: int
    step: int
    tokens_used: Annotated[int, operator.add]
    route_trace: Annotated[list[str], operator.add]
    escalation: Escalation | None
    guardrail_flags: Annotated[list[str], operator.add]
    final_response: str | None


class SpecialistInput(TypedDict):
    """Payload sent by the Supervisor to a specialist with `Send` (one subtask each)."""

    subtask: SubTask
    language: str


class SearchQueryModel(BaseModel):
    query: str = Field(min_length=1, max_length=300)
    lang: Literal["pt", "en"]


class SubTaskModel(BaseModel):
    id: str = Field(min_length=1, max_length=20)
    agent: AgentName
    query: str = Field(min_length=1, max_length=1000)
    # Knowledge subtasks only: keyword queries for the knowledge base, written by the planner in
    # the same call, so the specialist skips its own rewrite call (latency, docs/limitations.md
    # §11). Empty → the specialist rewrites the query itself, as before.
    search_queries: list[SearchQueryModel] = Field(default_factory=list, max_length=3)


class PlanModel(BaseModel):
    """Structured output of the Supervisor planner (REQ-ORC-01)."""

    route: list[AgentName] = Field(min_length=1, max_length=3)
    subtasks: list[SubTaskModel] = Field(min_length=1, max_length=4)
    confidence: float = Field(ge=0, le=1)
    rationale: str = Field(max_length=500)
    language: str = Field(min_length=2, max_length=5, description="ISO 639-1 of the user message")
    sensitive: bool = Field(description="dispute, fraud, cancellation or other sensitive topic")

    @model_validator(mode="after")
    def _route_matches_subtasks(self) -> "PlanModel":
        if set(self.route) != {s.agent for s in self.subtasks}:
            raise ValueError("route must list exactly the agents of the subtasks")
        return self


# Subtask id of a replanned round: ``r<round>-<n>`` (set by the supervisor). Anything else is the
# first round's (the planner's own ids; one shaped like this is renamed before dispatch).
REPLAN_ID = re.compile(r"^r(\d+)-\d+$")


def result_round(result: Mapping[str, Any]) -> int:
    """0 for the first round, n for the n-th replan."""
    match = REPLAN_ID.match(str(result.get("subtask_id", "")))
    return int(match.group(1)) if match else 0


def current_results(state: Mapping[str, Any]) -> list[AgentResult]:
    """The results the turn is decided, answered and verified with: per specialist, those of the
    latest round that ran it (plus a human operator's reply).

    ``results`` accumulates over the whole turn (reducer), so after a replan it still holds the
    first round. Judged together, the first round's confidence (the reason for the replan)
    escalated every replanned turn: "Quais as taxas do Pix?" got 0.6 then 0.8 and went to a
    human (docs/reports/data/chat-repeat-2026-11-28-before.json). A replanned round replaces the
    earlier results of the specialists it runs again. A specialist the replan does not run keeps
    its earlier result: a good one is still part of the answer (dropping it lost the support half
    of a compound reply), a weak one still counts in `decide` and escalates the turn. Rounds are
    told apart by subtask id (``result_round``)."""
    results = list(state.get("results") or [])
    if not state.get("attempts"):
        return results
    latest: dict[str, int] = {}
    for r in results:
        latest[r["agent"]] = max(latest.get(r["agent"], 0), result_round(r))
    return [
        r for r in results if r["agent"] == "escalation" or result_round(r) == latest[r["agent"]]
    ]
