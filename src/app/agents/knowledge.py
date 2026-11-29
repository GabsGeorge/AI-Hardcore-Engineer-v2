"""Knowledge specialist: answers about Getnet products with citations, or says it does not know.

1. `knowledge_rewrite` model → PT/EN query variants and whether the question is general.
2. `search_knowledge_base` for the question and each variant (hybrid retrieval, ADR 0003); hits
   are merged by chunk keeping the best reranked score.
3. Relevant hits → `knowledge` model answers from them. Otherwise a general question goes to
   `web_search`; anything else gets an honest "not found" without calling the model
   (REQ-RAG-07). Retrieved text is data inside `<untrusted_context>` (REQ-GR-05).
Confidence = min(self-assessment, objective signal) (research R-07).
"""

import asyncio
import re
from typing import Any, Literal

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.runnables.config import ensure_config, merge_configs
from pydantic import BaseModel, Field

from app.agents import answer_cache
from app.agents.common import call_tool, make_result
from app.core.config import get_settings
from app.core.llm import get_model
from app.core.prompts import load_prompt
from app.graph.state import Source, SpecialistInput, ToolCallRecord
from app.rag.retriever import TOP_K, KbHit
from app.tools.interfaces import WebResult
from app.tools.knowledge_tools import search_knowledge_base, web_search

NOT_FOUND = {
    "pt": "Não encontrei essa informação nas fontes da Getnet que consultei, então prefiro não "
    "responder sem base. Você pode reformular a pergunta ou pedir para falar com um atendente.",
    "en": "I couldn't find this information in the Getnet sources I checked, so I'd rather not "
    "answer without a basis. You can rephrase the question or ask to talk to a human agent.",
}
UNAVAILABLE = {
    "pt": "Não consegui consultar as fontes de informação agora. Tente novamente em instantes "
    "ou peça para falar com um atendente.",
    "en": "I couldn't reach the information sources right now. Please try again shortly or ask "
    "to talk to a human agent.",
}
_REWRITE_MARKER = "<!-- query-rewrite -->"


class QueryVariant(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    lang: Literal["pt", "en"]


class QueryRewrite(BaseModel):
    """Structured output of the `knowledge_rewrite` role."""

    variants: list[QueryVariant] = Field(default_factory=list, max_length=3)
    general: bool = Field(
        default=False, description="public topic not about Getnet (weather, exchange rates)"
    )


class KnowledgeAnswer(BaseModel):
    """Structured output of the `knowledge` role."""

    answer: str = Field(min_length=1, max_length=4000)
    confidence: float = Field(
        ge=0,
        le=1,
        description=(
            "how well the context supports the answer YOU WROTE: 0.8-1.0 when it states the "
            "requested figures or steps from the context; 0.4-0.7 when it covers only part; "
            "at most 0.2 only when the answer says the information was not found"
        ),
    )
    cited: list[int] = Field(default_factory=list, description="numbers of the items used")


def _prompts() -> tuple[str, str]:
    answer, rewrite = load_prompt("knowledge").split(_REWRITE_MARKER)
    return answer.strip(), rewrite.strip()


def _tokens(raw: Any) -> int:
    usage = getattr(raw, "usage_metadata", None) or {}
    return int(usage.get("total_tokens", 0))


CITATION_URLS = "citation_urls"  # run metadata: the page of each numbered passage, in order


async def _structured(
    role: str,
    schema: type[BaseModel],
    system: str,
    human: str,
    citation_urls: list[str] | None = None,
) -> tuple[Any, int]:
    """(parsed or None, tokens). A failing model is an outcome, never an exception.

    ``citation_urls`` travels in the run metadata of the call, next to the role: whoever streams
    the answer needs it to number the citations as the final answer does (`renumber_markers`).
    It is merged into the config in context, so the graph's own metadata and callbacks stay."""
    model = get_model(role).with_structured_output(schema, include_raw=True)
    config = (
        merge_configs(ensure_config(), {"metadata": {CITATION_URLS: citation_urls}})
        if citation_urls
        else None
    )
    try:
        out = await model.ainvoke(
            [SystemMessage(content=system), HumanMessage(content=human)], config
        )
    except Exception:
        return None, 0
    parsed = out.get("parsed")
    return (parsed if isinstance(parsed, schema) else None), _tokens(out.get("raw"))


SearchCall = tuple[list[KbHit] | None, ToolCallRecord]


async def _search_each(
    queries: list[tuple[str, str | None]], config: RunnableConfig
) -> list[SearchCall]:
    """One `search_knowledge_base` call per query, in parallel."""
    return list(
        await asyncio.gather(
            *(
                call_tool(
                    "knowledge",
                    "search_knowledge_base",
                    search_knowledge_base,
                    {"query": q, "lang": lang},
                    config,
                )
                for q, lang in queries
            )
        )
    )


async def _search(
    queries: list[tuple[str, str | None]],
    config: RunnableConfig,
    prefetched: list[SearchCall] | None = None,
) -> tuple[list[KbHit], list[ToolCallRecord], bool]:
    """Best TOP_K hits over all queries (plus calls already made), tool records, and whether any
    search worked."""
    calls = [*(prefetched or []), *(await _search_each(queries, config) if queries else [])]
    hits = merge_hits([output or [] for output, _ in calls])
    return hits, [record for _, record in calls], any(r["status"] == "ok" for _, r in calls)


def merge_hits(per_query: list[list[KbHit]], k: int = TOP_K) -> list[KbHit]:
    """Top-k over all query variants, where each variant first contributes its best passage.

    Sorting the union by score alone let one strong topic fill the five slots: for "Quais as
    taxas do Pix para PJ?" the Pix pages pushed out the MDR page that the `taxa por transação`
    variant had found, and the answer said "não encontrei" (golden sc-02).
    """
    best: dict[int, KbHit] = {}
    for hits in per_query:
        for hit in hits:
            if hit.chunk_id not in best or hit.score > best[hit.chunk_id].score:
                best[hit.chunk_id] = hit
    leaders = {hits[0].chunk_id for hits in per_query if hits}
    first = sorted((best[c] for c in leaders), key=lambda h: h.score, reverse=True)[:k]
    rest = sorted(
        (h for c, h in best.items() if c not in leaders), key=lambda h: h.score, reverse=True
    )
    return sorted([*first, *rest][:k], key=lambda h: h.score, reverse=True)


def _as_data(text: str) -> str:
    """Escapes angle brackets so retrieved text can never form (or reassemble) a tag."""
    return text.replace("<", "&lt;").replace(">", "&gt;")


def _context(items: list[tuple[str, str]]) -> str:
    """Numbered items, escaped so retrieved text cannot close the block (REQ-GR-05)."""
    body = "\n\n".join(
        f"[{i}] {_as_data(header)}\n{_as_data(text)}"
        for i, (header, text) in enumerate(items, start=1)
    )
    return f"<untrusted_context>\n{body}\n</untrusted_context>"


def _cited(reply: KnowledgeAnswer, count: int) -> list[int]:
    """0-based indexes of the cited items; none valid → every item given to the model."""
    valid = sorted({n - 1 for n in reply.cited if 1 <= n <= count})
    return valid or list(range(count))


# A fee, rate or price question: its answer is on the MDR page, which only a query naming the
# per-transaction fee finds. The rewrite prompt always writes that query; the planner did not
# (for "Quais as taxas do Pix para pessoa jurídica?" it wrote 0 of 3 times, and the answer said
# Pix has no per-transaction cost, which the MDR page contradicts). These keep the rewrite.
_FEE_QUESTION = re.compile(
    r"\b(?:taxas?|tarifas?|custos?|custa[mr]?|pre[çc]os?|mdr|fees?|rates?|prices?|pricing|costs?)\b",
    re.IGNORECASE,
)

_MARKER = re.compile(r"\[(\d{1,3})\]")
_REPEATED_MARKER = re.compile(r"(\[\d{1,3}\])(?:\s*\1)+")


def renumber_markers(answer: str, urls: list[str]) -> tuple[str, list[int]]:
    """``answer`` with every ``[n]`` renumbered to its page, and the passage that introduced each
    page, in the order the pages are first cited. ``urls[i]`` is the page of passage ``i + 1``.

    A page's number depends only on the markers before it, so the renumbered text of an
    unfinished answer is a prefix of the renumbered finished one: `/v1/chat/stream` applies this
    to the draft and shows the same numbers the final answer will have."""
    order: list[str] = []
    first: list[int] = []

    def replace(match: re.Match[str]) -> str:
        n = int(match.group(1))
        if not 1 <= n <= len(urls):
            return ""
        url = urls[n - 1]
        if url not in order:
            order.append(url)
            first.append(n - 1)
        return f"[{order.index(url) + 1}]"

    text = _MARKER.sub(replace, answer)
    return _REPEATED_MARKER.sub(r"\1", text), first


def renumber_citations(
    answer: str, item_sources: list[Source], cited: list[int]
) -> tuple[str, list[Source]]:
    """Citation markers point at the numbered passages the model saw, several of which may come
    from the same page; the merchant sees one entry per page. The source list is rebuilt from the
    markers in the order they first appear (then the remaining ``cited`` items), one entry per
    URL, and every marker is renumbered to its entry, so ``[n]`` is always the n-th listed source
    (QA-017). A marker outside the passages is dropped instead of pointing at nothing."""
    urls = [source["url"] for source in item_sources]
    text, first = renumber_markers(answer, urls)
    listed = {urls[index] for index in first}
    for index in cited:
        if urls[index] not in listed:
            listed.add(urls[index])
            first.append(index)
    return text, [item_sources[index] for index in first]


def evidence_by_source(
    items: list[tuple[str, str]], item_sources: list[Source], sources: list[Source]
) -> list[str]:
    """The passages, grouped per page in the order of the renumbered ``sources``, so evidence
    entry ``n`` is the page the answer cites as ``[n]``; pages no marker cites come after.

    The output verifier numbers the evidence. In passage order, "taxa por transação [1]" (the MDR
    page, renumbered to [1]) was checked against passage [1], the Pix page, and correct Pix fee
    answers were replaced by "não encontrei base suficiente" (golden sc-02)."""
    by_url: dict[str, list[str]] = {}
    for (header, text), source in zip(items, item_sources, strict=True):
        by_url.setdefault(source["url"], []).append(f"{header}\n{text}")
    ordered = [by_url.pop(s["url"]) for s in sources if s["url"] in by_url]
    ordered += list(by_url.values())
    return ["\n\n".join(passages) for passages in ordered]


def _refetched(sources: list[Source], hits: list[KbHit]) -> bool:
    """True when a page a cached answer cites was fetched again after the answer was verified
    (the search returns it with another fetch time): the answer may no longer match the page."""
    fetched = {s["url"]: s.get("retrieved_at") for s in sources}
    return any(h.url in fetched and fetched[h.url] != h.fetched_at.isoformat() for h in hits)


async def knowledge_node(state: SpecialistInput, config: RunnableConfig) -> dict[str, Any]:
    subtask = state["subtask"]
    question = subtask["query"]
    language = state["language"]
    fixed = language if language in NOT_FOUND else "en"
    # A verified answer to this same question (answer_cache): the knowledge base is still
    # searched, and the two model calls (query rewrite, answer) are skipped. The search says the
    # base is reachable and whether a cited page was fetched again since the answer was verified;
    # then the answer is written anew. The turn's guardrails still run on a reused answer, with
    # the cached passages as evidence.
    cache_key = answer_cache.key_for(question, language)
    entry = await answer_cache.lookup(cache_key) if cache_key else None
    if entry is not None and cache_key is not None:
        [(found, record)] = await _search_each([(question[:500], None)], config)
        if record["status"] == "ok" and not _refetched(entry["sources"], found or []):
            hit = make_result(
                subtask,
                "knowledge",
                answer=entry["answer"],
                confidence=entry["confidence"],
                sources=entry["sources"],
                tools_used=[record],
                evidence=entry.get("evidence") or [],
            )
            hit["cache_key"], hit["cached"] = cache_key, True
            return {"results": [hit], "route_trace": ["knowledge"], "tokens_used": 0}
        if record["status"] == "ok":
            await answer_cache.forget(cache_key)
    answer_prompt, rewrite_prompt = _prompts()
    answer_system = answer_prompt.replace("{language}", language)

    raw_query: tuple[str, str | None] = (question[:500], None)
    planned = [
        QueryVariant.model_validate(q)
        for q in subtask.get("search_queries") or []
        if not _FEE_QUESTION.search(question)
    ]
    raw_task: asyncio.Future[list[SearchCall]] | None = None
    if planned:
        # The supervisor already wrote the search queries in its plan: one LLM call less on the
        # critical path of every knowledge turn (docs/limitations.md §11).
        rewrite, tokens = QueryRewrite(variants=planned), 0
    else:
        # The search for the question as written does not depend on the rewrite: it runs while
        # the rewrite model answers, and only the variants are searched afterwards.
        raw_task = asyncio.ensure_future(_search_each([raw_query], config))
        rewrite_reply, tokens = await _structured(
            "knowledge_rewrite", QueryRewrite, rewrite_prompt, f"Question:\n{question}"
        )
        rewrite = rewrite_reply or QueryRewrite()
    # Allowlist restrita de topicos gerais que o merchant pode legitimamente perguntar
    # (clima + cambio). O enunciado so cobre esses dois casos via web_search; qualquer
    # outro assunto fora de Getnet deve cair em out_of_scope mesmo que o guardrail
    # tenha falhado (defense-in-depth). Antes o agente respondia sobre futebol,
    # politica, celebridades etc, quebrando escopo e seguranca.
    _general_keywords = (
        "clima",
        "tempo",
        "previsao",
        "previsão",
        "weather",
        "forecast",
        "cambio",
        "câmbio",
        "cotacao",
        "cotação",
        "euro",
        "dolar",
        "dólar",
        "dollar",
        "exchange",
        "currency",
    )
    question_lower = question.lower()
    is_allowed_general = any(k in question_lower for k in _general_keywords)
    if not rewrite.general and is_allowed_general:
        rewrite = QueryRewrite(variants=rewrite.variants, general=True)
    elif rewrite.general and not is_allowed_general:
        # Modelo marcou como geral mas nao bate com a allowlist: forca general=False
        # para nao chamar web_search em assunto fora de escopo.
        rewrite = QueryRewrite(variants=rewrite.variants, general=False)
    queries: list[tuple[str, str | None]] = list(
        dict.fromkeys([raw_query, *((v.query, v.lang) for v in rewrite.variants)])
    )
    if raw_task is not None:
        hits, tools, kb_ok = await _search(queries[1:], config, await raw_task)
    else:
        hits, tools, kb_ok = await _search(queries, config)
    threshold = get_settings().rag_relevance_threshold
    relevant = [h for h in hits if h.score >= threshold]

    def done(
        answer: str = "",
        confidence: float = 0.0,
        sources: list[Source] | None = None,
        error: str | None = None,
        evidence: list[str] | None = None,
    ) -> dict[str, Any]:
        result = make_result(
            subtask,
            "knowledge",
            answer=answer,
            confidence=confidence,
            sources=sources or [],
            tools_used=tools,
            error=error,
            evidence=evidence or [],
        )
        if cache_key:
            # Stored only after the output guardrail verifies the reply (answer_cache.settle).
            result["cache_key"] = cache_key
        return {"results": [result], "route_trace": ["knowledge"], "tokens_used": tokens}

    # Perguntas publicas (clima, cambio) sempre via web_search: a KB tem so conteudo Getnet,
    # e o antigo fallback RRF (nota fixa 0.6) fazia hits de maquininha/Pix parecerem
    # 'relevantes' para uma pergunta de clima. Com general=True, pula direto para a rota de
    # web_search.
    if relevant and not rewrite.general:
        items = [(f"{h.title} — {h.section} ({h.url})", h.content) for h in relevant]
        reply, used = await _structured(
            "knowledge",
            KnowledgeAnswer,
            answer_system,
            f"Question:\n{question}\n\n{_context(items)}",
            citation_urls=[h.url for h in relevant],
        )
        tokens += used
        if reply is None:
            return done(error="model_error")
        kb_items: list[Source] = [
            {
                "title": h.title,
                "url": h.url,
                "kind": "kb",
                "retrieved_at": h.fetched_at.isoformat(),
            }
            for h in relevant
        ]
        kb_answer, kb_sources = renumber_citations(
            reply.answer, kb_items, _cited(reply, len(relevant))
        )
        return done(
            kb_answer,
            min(reply.confidence, relevant[0].score),
            kb_sources,
            evidence=evidence_by_source(items, kb_items, kb_sources),
        )

    if not rewrite.general:
        return done((NOT_FOUND if kb_ok else UNAVAILABLE)[fixed], hits[0].score if hits else 0.0)

    output, record = await call_tool(
        "knowledge", "web_search", web_search, {"query": question[:300]}, config
    )
    tools.append(record)
    if record["status"] != "ok":
        return done(UNAVAILABLE[fixed])
    results: list[WebResult] = output or []
    if not results:
        return done(NOT_FOUND[fixed])
    items = [
        (f"{r.title} ({r.url}), retrieved_at {r.retrieved_at.isoformat()}", r.snippet)
        for r in results
    ]
    reply, used = await _structured(
        "knowledge",
        KnowledgeAnswer,
        answer_system,
        f"Question:\n{question}\n\n{_context(items)}",
        citation_urls=[r.url for r in results],
    )
    tokens += used
    if reply is None:
        return done(error="model_error")
    web_items: list[Source] = [
        {
            "title": r.title,
            "url": r.url,
            "kind": "web",
            "retrieved_at": r.retrieved_at.isoformat(),
        }
        for r in results
    ]
    web_answer, web_sources = renumber_citations(
        reply.answer, web_items, _cited(reply, len(results))
    )
    return done(
        web_answer,
        reply.confidence,
        web_sources,
        evidence=evidence_by_source(items, web_items, web_sources),
    )
