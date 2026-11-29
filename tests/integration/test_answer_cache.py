"""Cache of verified knowledge answers (app/agents/answer_cache.py, REQ-REL-04).

A knowledge result is kept only after the output guardrail verified the reply built on it; a turn
that plans the same question reuses it without searching or calling the answer model, and still
goes through the output guardrail. The suite runs with the cache off (conftest); these tests turn
it on.
"""

from collections.abc import AsyncIterator
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from app.agents import answer_cache
from app.core.config import get_settings
from app.db.pool import Pool
from app.guardrails.output import output_guardrail
from tests.fakes import FakeLLM
from tests.fixtures.kb import SMART_URL, fresh_retriever, rewrite, run_knowledge, seed_kb

__all__ = ["fresh_retriever"]
pytestmark = pytest.mark.req("REQ-REL-04")

QUESTION = "A Get Smart tem tela touch?"
GROUNDED = {"grounded": True, "reply_supported": True, "about_other_thing": False}
UNGROUNDED = {"grounded": False, "reason": "claim not in sources"}


@pytest.fixture
async def cache_on(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    monkeypatch.setattr(get_settings(), "answer_cache_ttl_seconds", 600)
    monkeypatch.setattr(answer_cache, "_redis", None)  # a client of this test's event loop
    await answer_cache.clear()
    yield
    await answer_cache.clear()
    await answer_cache._client().aclose()


def _result(key: str | None, *, confidence: float = 0.9, **extra: Any) -> dict[str, Any]:
    result: dict[str, Any] = {
        "subtask_id": "s1",
        "agent": "knowledge",
        "answer": "A Get Smart tem tela touch [1].",
        "confidence": confidence,
        "sources": [
            {
                "title": "Maquininhas Getnet",
                "url": SMART_URL,
                "kind": "kb",
                "retrieved_at": "2026-10-01T12:00:00+00:00",  # as tests/fixtures/kb.py seeds it
            }
        ],
        "tools_used": [],
        "error": None,
        "evidence": ["Maquininhas Getnet\nA Get Smart é a maquininha inteligente, com tela touch."],
    }
    if key:
        result["cache_key"] = key
    return result | extra


def _state(results: list[dict[str, Any]], attempts: int = 0) -> dict[str, Any]:
    reply = results[-1]["answer"]
    return {
        "messages": [HumanMessage(content=QUESTION), AIMessage(content=reply, id="ai-1")],
        "language": "pt",
        "results": results,
        "attempts": attempts,
        "final_response": reply,
        "guardrail_flags": [],
        "route_trace": [],
    }


def _key(question: str = QUESTION, language: str = "pt") -> str:
    key = answer_cache.key_for(question, language)
    assert key is not None
    return key


# --------------------------------------------------------------------------------- the key


@pytest.mark.usefixtures("cache_on")
def test_the_key_ignores_case_and_spacing_but_not_the_words() -> None:
    assert _key("A Get  Smart tem tela TOUCH?") == _key(QUESTION)
    assert _key("A Get Smart tem teclado?") != _key(QUESTION)


@pytest.mark.usefixtures("cache_on")
def test_the_key_depends_on_the_answer_language() -> None:
    assert _key(QUESTION, "en") != _key(QUESTION, "pt")


@pytest.mark.usefixtures("cache_on")
def test_a_question_with_personal_data_has_no_key() -> None:
    assert answer_cache.key_for("Meu CPF é 529.982.247-25, a Get Smart serve?", "pt") is None


def test_the_suite_runs_with_the_cache_off() -> None:
    assert get_settings().answer_cache_ttl_seconds == 0
    assert answer_cache.key_for(QUESTION, "pt") is None


@pytest.mark.usefixtures("cache_on")
def test_changing_the_threshold_changes_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    before = _key()
    monkeypatch.setattr(get_settings(), "rag_dense_threshold", 0.55)
    assert _key() != before


# ------------------------------------------------------------------- what may be stored


@pytest.mark.parametrize(
    "change",
    [
        {"error": "model_error"},
        {"confidence": 0.69},
        {"sources": []},
        {"sources": [{"title": "Clima", "url": "https://example.com/clima", "kind": "web"}]},
        {"answer": ""},
        {"agent": "support"},
    ],
)
@pytest.mark.usefixtures("cache_on")
async def test_only_a_confident_knowledge_base_answer_is_stored(change: dict[str, Any]) -> None:
    await answer_cache.settle([_result(_key(), **change)], verified=True)  # type: ignore[list-item]
    assert await answer_cache.lookup(_key()) is None


@pytest.mark.usefixtures("cache_on")
async def test_a_verified_answer_is_stored_with_its_sources_and_evidence() -> None:
    result = _result(_key())
    await answer_cache.settle([result], verified=True)  # type: ignore[list-item]
    entry = await answer_cache.lookup(_key())
    assert entry == {
        "answer": result["answer"],
        "confidence": 0.9,
        "sources": result["sources"],
        "evidence": result["evidence"],
    }


@pytest.mark.usefixtures("cache_on")
async def test_an_entry_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    await answer_cache.settle([_result(_key())], verified=True)  # type: ignore[list-item]
    ttl = await answer_cache._client().ttl(_key())
    assert 0 < ttl <= 600


@pytest.mark.usefixtures("cache_on")
async def test_clear_drops_every_entry() -> None:
    await answer_cache.settle([_result(_key())], verified=True)  # type: ignore[list-item]
    assert await answer_cache.clear() == 1
    assert await answer_cache.lookup(_key()) is None


@pytest.mark.usefixtures("cache_on")
async def test_a_redis_failure_is_a_miss_and_never_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Broken:
        async def get(self, *_: Any) -> None:
            raise ConnectionError("redis down")

        async def set(self, *_: Any, **__: Any) -> None:
            raise ConnectionError("redis down")

    key = _key()
    with monkeypatch.context() as patch:
        patch.setattr(answer_cache, "_client", lambda: Broken())
        assert await answer_cache.lookup(key) is None
        await answer_cache.settle([_result(key)], verified=True)  # type: ignore[list-item]
    assert await answer_cache.lookup(key) is None  # nothing was written


# ------------------------------------------------------------- the knowledge specialist


@pytest.mark.usefixtures("cache_on", "fresh_retriever")
async def test_a_hit_searches_the_base_and_calls_no_model(db_pool: Pool, fake_llm: FakeLLM) -> None:
    await seed_kb(db_pool)
    stored = _result(_key())
    await answer_cache.settle([stored], verified=True)  # type: ignore[list-item]

    out = await run_knowledge("a get smart tem tela touch?")  # same question, other casing
    [result] = out["results"]

    assert fake_llm.calls == []  # neither the rewrite nor the answer model
    # One real search, recorded like any other tool call (tools_used, audit).
    assert [(t["name"], t["status"]) for t in result["tools_used"]] == [
        ("search_knowledge_base", "ok")
    ]
    assert out["tokens_used"] == 0 and out["route_trace"] == ["knowledge"]
    assert result["answer"] == stored["answer"]
    assert result["sources"] == stored["sources"]
    assert result["evidence"] == stored["evidence"]  # what the output guardrail verifies with
    assert result["cached"] is True and result["cache_key"] == _key()


@pytest.mark.usefixtures("cache_on", "fresh_retriever")
async def test_an_answer_whose_page_was_fetched_again_is_written_anew(
    db_pool: Pool, fake_llm: FakeLLM
) -> None:
    await seed_kb(db_pool)
    old = _result(_key())
    old["sources"][0]["retrieved_at"] = "2026-09-01T12:00:00+00:00"  # verified on an older fetch
    await answer_cache.settle([old], verified=True)  # type: ignore[list-item]
    fake_llm.script(
        knowledge_rewrite=[rewrite(("get smart tela touch", "pt"))],
        knowledge=[
            {"answer": "Sim, a Get Smart tem tela touch [1].", "confidence": 0.9, "cited": [1]}
        ],
    )
    [result] = (await run_knowledge(QUESTION))["results"]

    assert [role for role, _ in fake_llm.calls] == ["knowledge_rewrite", "knowledge"]
    assert result["answer"].startswith("Sim, a Get Smart") and "cached" not in result
    assert await answer_cache.lookup(_key()) is None  # the old entry is gone


@pytest.mark.usefixtures("cache_on", "fresh_retriever")
async def test_a_miss_runs_as_before_and_stores_nothing_by_itself(
    db_pool: Pool, fake_llm: FakeLLM
) -> None:
    await seed_kb(db_pool)
    fake_llm.script(
        knowledge_rewrite=[rewrite(("get smart tela touch", "pt"))],
        knowledge=[{"answer": "A Get Smart tem tela touch [1].", "confidence": 0.9, "cited": [1]}],
    )
    out = await run_knowledge(QUESTION)
    [result] = out["results"]

    assert [role for role, _ in fake_llm.calls] == ["knowledge_rewrite", "knowledge"]
    assert result["cache_key"] == _key() and "cached" not in result
    # Nothing is kept until the output guardrail has verified the reply.
    assert await answer_cache.lookup(_key()) is None


@pytest.mark.usefixtures("fresh_retriever")
async def test_with_the_cache_off_the_result_carries_no_key(
    db_pool: Pool, fake_llm: FakeLLM
) -> None:
    await seed_kb(db_pool)
    fake_llm.script(
        knowledge_rewrite=[rewrite(("get smart tela touch", "pt"))],
        knowledge=[{"answer": "A Get Smart tem tela touch [1].", "confidence": 0.9, "cited": [1]}],
    )
    [result] = (await run_knowledge(QUESTION))["results"]
    assert "cache_key" not in result and "cached" not in result


# ------------------------------------------------------------------ the output guardrail


@pytest.mark.usefixtures("cache_on")
async def test_the_guardrail_stores_what_it_verified(fake_llm: FakeLLM) -> None:
    fake_llm.script(output_guard=[GROUNDED])
    out = await output_guardrail(_state([_result(_key())]))  # type: ignore[arg-type]
    assert out["guardrail_flags"] == ["output:pass"]
    assert await answer_cache.lookup(_key()) is not None


@pytest.mark.usefixtures("cache_on")
async def test_a_refused_reply_is_not_stored(fake_llm: FakeLLM) -> None:
    fake_llm.script(output_guard=[UNGROUNDED])
    out = await output_guardrail(_state([_result(_key())]))  # type: ignore[arg-type]
    assert out["guardrail_flags"] == ["output:blocked"]
    assert await answer_cache.lookup(_key()) is None


@pytest.mark.usefixtures("cache_on")
async def test_a_verifier_that_failed_stores_nothing(fake_llm: FakeLLM) -> None:
    # The grounding call errors → the reply is kept (fail-open), but it was not verified.
    fake_llm.script(output_guard=[RuntimeError("model down")])
    out = await output_guardrail(_state([_result(_key())]))  # type: ignore[arg-type]
    assert out["guardrail_flags"] == ["output:pass"]
    assert await answer_cache.lookup(_key()) is None


@pytest.mark.usefixtures("cache_on")
async def test_a_cached_answer_is_verified_again_and_dropped_when_refused(
    fake_llm: FakeLLM,
) -> None:
    await answer_cache.settle([_result(_key())], verified=True)  # type: ignore[list-item]
    fake_llm.script(output_guard=[UNGROUNDED])
    out = await output_guardrail(_state([_result(_key(), cached=True)]))  # type: ignore[arg-type]
    # The grounding check ran on the cached answer, with its passages as the sources.
    assert "com tela touch" in fake_llm.prompts("output_guard")
    assert out["guardrail_flags"] == ["output:blocked"]
    assert await answer_cache.lookup(_key()) is None


@pytest.mark.usefixtures("cache_on")
async def test_a_refused_synthesis_does_not_drop_the_cached_answer(fake_llm: FakeLLM) -> None:
    """With a support answer next to it, the reply is a synthesis written in this turn: its
    refusal does not say the cached knowledge answer is wrong."""
    await answer_cache.settle([_result(_key())], verified=True)  # type: ignore[list-item]
    support = _result(None, agent="support", sources=[], answer="Sua maquininha está ativa.")
    fake_llm.script(output_guard=[UNGROUNDED])
    out = await output_guardrail(
        _state([_result(_key(), cached=True), support])  # type: ignore[arg-type]
    )
    assert out["guardrail_flags"] == ["output:blocked"]
    assert await answer_cache.lookup(_key()) is not None


@pytest.mark.usefixtures("cache_on")
async def test_a_cached_answer_that_passes_stays(fake_llm: FakeLLM) -> None:
    await answer_cache.settle([_result(_key())], verified=True)  # type: ignore[list-item]
    fake_llm.script(output_guard=[GROUNDED])
    await output_guardrail(_state([_result(_key(), cached=True)]))  # type: ignore[arg-type]
    assert await answer_cache.lookup(_key()) is not None


# ----------------------------------------------------- the second attempt, next time around


@pytest.mark.usefixtures("cache_on")
async def test_a_verified_second_attempt_also_answers_the_first_question(
    fake_llm: FakeLLM,
) -> None:
    """Round 1 was weak (0.6) and the replan's question got the verified answer. The answer is
    kept under both questions, so the next turn hits in its first round: no weak round, no
    replan."""
    first, second = _key("Quais as taxas do Pix?"), _key("Quais as taxas do Pix para PJ?")
    weak = _result(first, confidence=0.6)
    good = _result(second, subtask_id="r1-1")
    fake_llm.script(output_guard=[GROUNDED])
    await output_guardrail(_state([weak, good], attempts=1))  # type: ignore[arg-type]

    entry = await answer_cache.lookup(first)
    assert entry is not None and entry == await answer_cache.lookup(second)
    assert entry["confidence"] == 0.9  # the verified answer, not the weak one


@pytest.mark.usefixtures("cache_on")
async def test_two_knowledge_questions_in_the_round_are_not_cross_linked(
    fake_llm: FakeLLM,
) -> None:
    """With more than one knowledge answer in the reply there is no telling which one replaces
    the weak first attempt: only each question's own entry is stored."""
    first = _key("Quais as taxas do Pix?")
    a, b = _key("Taxas do Pix"), _key("Como funciona a antecipação?")
    results = [
        _result(first, confidence=0.6),
        _result(a, subtask_id="r1-1"),
        _result(b, subtask_id="r1-2"),
    ]
    fake_llm.script(output_guard=[GROUNDED])
    await output_guardrail(_state(results, attempts=1))  # type: ignore[arg-type]
    assert await answer_cache.lookup(first) is None
    assert await answer_cache.lookup(a) is not None and await answer_cache.lookup(b) is not None
