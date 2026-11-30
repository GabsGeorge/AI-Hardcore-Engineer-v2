"""Support specialist: resolves the authenticated merchant's case with their own data.

Tool loop of at most MAX_ROUNDS model calls. Every tool call goes through `call_tool` (Support
allowlist, validation, 2 s timeout, audit). Identity never reaches the prompt: tools read it from
`config` (ADR 0005). Confidence comes from tool outcomes only (research R-07).

When the specialist reads the knowledge base (`search_knowledge_base`, REQ-SUP-04), the passages
go into the result as passages, with their pages as `sources`: the output guardrail then checks
the reply against them, as it does for the knowledge specialist."""

import json
from typing import Any

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from pydantic_core import to_jsonable_python

from app.agents.common import KB_SEARCH, call_tool, make_result
from app.core.config import get_settings
from app.core.llm import get_model
from app.core.prompts import load_prompt
from app.graph.state import Source, SpecialistInput, ToolCallRecord
from app.tools.interfaces import openai_tool_specs
from app.tools.knowledge_tools import search_knowledge_base
from app.tools.support_tools import SUPPORT_TOOLS, reference_date

# search_knowledge_base is on the Support allowlist (contracts/tools.md) and wired here so the
# model does not waste a round calling a tool that nobody runs (block review finding 4).
_SUPPORT_TOOLS = {**SUPPORT_TOOLS, "search_knowledge_base": search_knowledge_base}

MAX_ROUNDS = 4

NO_DATA = {
    "pt": "Não consegui consultar seus dados agora, então não posso responder com segurança. "
    "Tente novamente em instantes ou peça para falar com um atendente.",
    "en": "I couldn't retrieve your data right now, so I can't answer reliably. "
    "Please try again shortly or ask to talk to a human agent.",
}


def _confidence(records: list[ToolCallRecord]) -> float:
    ok = sum(r["status"] == "ok" for r in records)
    if not records or not ok:
        return 0.0
    return 1.0 if ok == len(records) else 0.5


def account_evidence(tool: str, content: Any) -> str:
    """What the output verifier reads for one support tool call. An empty result is spelled out:
    with a bare ``[]`` the verifier judged "não encontrei maquininha cadastrada na sua conta" as
    an unsupported claim and replaced the whole compound reply."""
    if content in ([], {}, None):
        return (
            f"(account data from tool {tool})\n"
            "No records: the tool ran successfully and the merchant's account has no matching "
            "data (for diagnose_terminal: no card machine registered)."
        )
    return f"(account data from tool {tool})\n{json.dumps(content, ensure_ascii=False)}"


NO_PASSAGES = (
    "(knowledge base search)\nNo passages: the search ran successfully and the knowledge base "
    "has nothing on this topic."
)


def kb_passage(hit: Any) -> str:
    """One knowledge-base hit as the output verifier reads it: a passage, in the same form the
    knowledge specialist uses, never "account data". Until 2026-11-30 the hits were filed as
    account data and the result had no sources, so a product answer written by this specialist
    left with no grounding check (2 of 72 turns of one question in the load run of that day,
    docs/reports/load-test.md)."""
    return f"{hit.title} — {hit.section} ({hit.url})\n{hit.content}"


def kb_source(hit: Any) -> Source:
    return {
        "title": hit.title,
        "url": hit.url,
        "kind": "kb",
        "retrieved_at": hit.fetched_at.isoformat(),
    }


async def support_node(state: SpecialistInput, config: RunnableConfig) -> dict[str, Any]:
    subtask, language = state["subtask"], state["language"]
    lang = "en" if language.startswith("en") else "pt"
    # Tools localise their texts to the subtask language; user_id stays as the API set it.
    tool_config: RunnableConfig = {
        **config,
        "configurable": {**config.get("configurable", {}), "language": lang},
    }
    plain = get_model("support")
    tooled = plain.bind_tools(openai_tool_specs("support"))
    messages: list[BaseMessage] = [
        SystemMessage(
            content=f"{load_prompt('support')}\nReference date (today): "
            f"{reference_date().isoformat()}.\nReply in the language with ISO code `{language}`."
        ),
        HumanMessage(content=subtask["query"]),
    ]
    records: list[ToolCallRecord] = []
    # The account data each tool returned, as the model saw it: the output guardrail checks a
    # composed reply (knowledge + support) against it, not only against the knowledge passages.
    evidence: list[str] = []
    # Knowledge-base passages the model was given, once each, and the page of each one.
    passages: dict[int, str] = {}
    sources: dict[str, Source] = {}
    searched_kb = False
    tokens, answer = 0, ""

    budget = get_settings().token_budget_per_run
    for round_index in range(MAX_ROUNDS):
        # Stop early if the per-run budget is spent; the supervisor still owns the final decision.
        if tokens >= budget:
            break
        # Last round: no tools, the model MUST answer with the data it already has.
        model = plain if round_index == MAX_ROUNDS - 1 else tooled
        try:
            reply = await model.ainvoke(messages)
        except Exception:
            result = make_result(subtask, "support", tools_used=records, error="model_error")
            return {"results": [result], "route_trace": ["support"], "tokens_used": tokens}
        tokens += int((getattr(reply, "usage_metadata", None) or {}).get("total_tokens", 0))
        if not reply.tool_calls:
            answer = str(reply.content)
            break
        messages.append(reply)
        for call in reply.tool_calls:
            impl = _SUPPORT_TOOLS.get(call["name"])
            output, record = await call_tool(
                "support", call["name"], impl, call["args"], tool_config
            )
            records.append(record)
            ok = record["status"] == "ok"
            content = to_jsonable_python(output) if ok else {"error": record["status"]}
            if ok and call["name"] == KB_SEARCH:
                searched_kb = True
                for hit in output or []:
                    passages.setdefault(hit.chunk_id, kb_passage(hit))
                    sources.setdefault(hit.url, kb_source(hit))
            elif ok:
                evidence.append(account_evidence(call["name"], content))
            messages.append(
                ToolMessage(
                    content=json.dumps(content, ensure_ascii=False), tool_call_id=call["id"] or ""
                )
            )

    if searched_kb:
        evidence.extend(passages.values() or [NO_PASSAGES])
    confidence = _confidence(records)
    if confidence == 0.0 or not answer.strip():
        # No data behind the answer: say so honestly instead of passing a guess along.
        answer, confidence = NO_DATA[lang], 0.0
    result = make_result(
        subtask,
        "support",
        answer=answer,
        confidence=confidence,
        sources=sources.values() if confidence > 0.0 else (),
        tools_used=records,
        evidence=evidence if confidence > 0.0 else (),
    )
    return {"results": [result], "route_trace": ["support"], "tokens_used": tokens}
