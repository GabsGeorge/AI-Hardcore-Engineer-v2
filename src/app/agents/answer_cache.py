"""Cache of verified knowledge answers (latency, docs/limitations.md §11).

The knowledge specialist is the longest step of a turn (query rewrite, search, answer: two model
calls), and its result depends only on the question and on the knowledge base, never on the
merchant. A result is kept here once the output guardrail has verified the reply built on it, and
the next turn that plans the same knowledge question in the same language reuses it instead of
rewriting the query and writing the answer again (two model calls).

What a hit does NOT skip: the knowledge base is still searched with the question (the tool call
is recorded and audited as usual), and an entry whose cited page was fetched again since it was
verified is dropped. The input guardrail, the planner, the support specialist, the synthesis and
the output guardrail (PII, financial promise and the grounding check) run on every turn, with the
cached passages as evidence. If the grounding check refuses a reply that is a cached answer, the
entry is dropped.

Never cached: web answers (weather, exchange rates), "not found", results with an error, results
below CONFIDENCE_REPLAN, and questions in which the PII mask finds anything. Entries expire after
ANSWER_CACHE_TTL_SECONDS (0 turns the cache off); the key also carries the answering model, the
prompt and the retrieval settings, so changing any of them starts from an empty cache. A Redis
failure is a miss, never an error.
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from typing import Any

from redis.asyncio import Redis

from app.core.config import get_settings
from app.core.llm import model_for
from app.core.prompts import load_prompt
from app.graph.state import AgentResult
from app.guardrails.pii import mask
from app.observability.logging import get_logger
from app.observability.metrics import ANSWER_CACHE

_PREFIX = "kanswer:"
_redis: Redis | None = None


def _client() -> Redis:
    global _redis
    if _redis is None:
        _redis = Redis.from_url(get_settings().redis_url)
    return _redis


def enabled() -> bool:
    return get_settings().answer_cache_ttl_seconds > 0


def _fingerprint() -> str:
    """What the answer depends on besides the question: a change in any of it empties the cache."""
    settings = get_settings()
    parts = [
        load_prompt("knowledge"),
        model_for("knowledge"),
        settings.rag_strategy,
        f"{settings.rag_dense_threshold}|{settings.rag_dense_strong}",
        f"{settings.rag_relevance_threshold}|{settings.confidence_replan}",
    ]
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:16]


def normalize(question: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", question).casefold().split())


def key_for(question: str, language: str) -> str | None:
    """Cache key of a knowledge question, or None when it must not be cached (cache off, or the
    question carries personal data)."""
    if not enabled() or mask(question)[1]:
        return None
    material = f"{_fingerprint()}\x1f{language}\x1f{normalize(question)}"
    return _PREFIX + hashlib.sha256(material.encode("utf-8")).hexdigest()


async def lookup(key: str) -> dict[str, Any] | None:
    """The stored answer, sources, evidence and confidence, or None."""
    try:
        raw = await _client().get(key)
    except Exception as exc:  # the cache must never break a turn
        get_logger().warning("answer_cache_unavailable", error=type(exc).__name__)
        raw = None
    if not raw:
        ANSWER_CACHE.labels("miss").inc()
        return None
    try:
        entry = json.loads(raw)
    except ValueError:
        ANSWER_CACHE.labels("miss").inc()
        return None
    ANSWER_CACHE.labels("hit").inc()
    return dict(entry)


def cacheable(result: AgentResult) -> bool:
    """A knowledge-base answer good enough to be given without another round."""
    sources = result.get("sources") or []
    return (
        result.get("agent") == "knowledge"
        and not result.get("error")
        and bool(result.get("answer"))
        and bool(sources)
        and all(s.get("kind") == "kb" for s in sources)
        and result.get("confidence", 0.0) >= get_settings().confidence_replan
    )


async def settle(
    results: list[AgentResult],
    *,
    verified: bool,
    superseded: list[AgentResult] | None = None,
) -> None:
    """Called by the output guardrail with the knowledge results the reply was built on.

    ``verified`` → the results computed in this turn are stored. Otherwise the entries this turn
    read from the cache are dropped, so a refused answer is written again next time.

    ``superseded`` are the knowledge results of a round that was replanned. When the turn had one
    knowledge question and its second attempt gave the verified answer, that answer is also kept
    under the first attempt's question: the next turn that asks it gets the answer in its first
    round, with no weak round and no replan before it."""
    if not enabled():
        return
    ttl = get_settings().answer_cache_ttl_seconds
    try:
        stored: list[tuple[str, str]] = []
        for result in results:
            key = result.get("cache_key")
            if not key or not cacheable(result):
                continue
            if not verified:
                if result.get("cached"):
                    await _client().delete(key)
                    ANSWER_CACHE.labels("drop").inc()
                continue
            entry = json.dumps(
                {
                    "answer": result["answer"],
                    "confidence": result["confidence"],
                    "sources": result["sources"],
                    "evidence": result.get("evidence") or [],
                },
                ensure_ascii=False,
            )
            stored.append((key, entry))
            if not result.get("cached"):
                await _client().set(key, entry, ex=ttl)
                ANSWER_CACHE.labels("store").inc()
        earlier = {str(r["cache_key"]) for r in superseded or [] if r.get("cache_key")}
        if len(stored) == 1 and len(earlier) == 1 and earlier != {stored[0][0]}:
            await _client().set(earlier.pop(), stored[0][1], ex=ttl)
            ANSWER_CACHE.labels("store").inc()
    except Exception as exc:  # the cache must never break a turn
        get_logger().warning("answer_cache_unavailable", error=type(exc).__name__)


async def forget(key: str) -> None:
    """Drops one entry whose page was fetched again since it was verified."""
    try:
        await _client().delete(key)
        ANSWER_CACHE.labels("stale").inc()
    except Exception as exc:  # the cache must never break a turn
        get_logger().warning("answer_cache_unavailable", error=type(exc).__name__)


async def clear() -> int:
    """Drops every entry (after the knowledge base is ingested again). Returns how many."""
    removed = 0
    try:
        async for key in _client().scan_iter(match=f"{_PREFIX}*", count=500):
            removed += int(await _client().delete(key))
    except Exception as exc:
        get_logger().warning("answer_cache_unavailable", error=type(exc).__name__)
    return removed
