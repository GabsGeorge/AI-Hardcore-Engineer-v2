"""Cada [n] da resposta é a n-ésima fonte listada (QA-017)."""

from __future__ import annotations

import pytest

from app.agents.knowledge import renumber_citations, renumber_markers
from app.graph.state import Source


def _src(url: str) -> Source:
    return {"title": url.upper(), "url": url, "kind": "kb", "retrieved_at": "2026-11-26"}


@pytest.mark.req("REQ-RAG-06")
def test_markers_follow_the_deduplicated_source_list() -> None:
    # Passagens 1 e 2 são da mesma página "a"; o texto cita [3], [1][2] e [4].
    items = [_src("a"), _src("a"), _src("b"), _src("c")]
    text, sources = renumber_citations("x [3] y [1][2] w [4]", items, [0, 2, 3])
    assert [s["url"] for s in sources] == ["b", "a", "c"]
    assert text == "x [1] y [2] w [3]"


@pytest.mark.req("REQ-RAG-06")
def test_marker_outside_the_passages_is_dropped() -> None:
    text, sources = renumber_citations("fato [7].", [_src("a")], [0])
    assert text == "fato ."
    assert [s["url"] for s in sources] == ["a"]


@pytest.mark.req("REQ-RAG-06")
def test_cited_pages_without_markers_are_still_listed() -> None:
    text, sources = renumber_citations("sem marcadores", [_src("a"), _src("b")], [1])
    assert text == "sem marcadores"
    assert [s["url"] for s in sources] == ["b"]


@pytest.mark.req("REQ-RAG-06")
def test_a_page_is_listed_with_the_passage_that_first_cited_it() -> None:
    # Passages 1 and 2 are the same page, fetched at different times; the answer cites 2 first.
    early: Source = {"title": "A", "url": "a", "kind": "kb", "retrieved_at": "2026-11-01"}
    late: Source = {"title": "A", "url": "a", "kind": "kb", "retrieved_at": "2026-11-20"}
    text, sources = renumber_citations("x [2] y [1] z [3]", [early, late, _src("b")], [0, 1, 2])
    assert text == "x [1] y [1] z [2]"
    assert sources == [late, _src("b")]


@pytest.mark.req("REQ-RAG-06", "REQ-API-07")
def test_markers_of_an_unfinished_answer_already_have_their_final_number() -> None:
    urls = ["a", "a", "b", "c"]
    answer = "taxa [4]. prazo [2][1] e [4]. sem fonte [9]. limite [3]."
    final, first = renumber_markers(answer, urls)
    assert final == "taxa [1]. prazo [2] e [1]. sem fonte . limite [3]."
    assert first == [3, 1, 2]  # passages that introduced pages c, a and b
    # Cut right after any complete marker, the text so far is the beginning of the final text.
    for end in (i + 1 for i, char in enumerate(answer) if char == "]"):
        if answer[end : end + 1] == "[":
            continue  # an adjacent marker is still to come; the stream holds this tail back
        assert final.startswith(renumber_markers(answer[:end], urls)[0]), answer[:end]
