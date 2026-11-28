"""Streaming reconnect without duplicates (T056 / FR-013).

The scenario: the merchant's stream drops after the server has the message, the client reconnects
and sends the same turn again with the same ``Idempotency-Key``. The conversation must hold the
message once and the retry must get the first answer instead of running the graph again.

Three moments of the drop are covered: after the turn finished (the response is replayed), while
it is still running (the turn is a task of its own and finishes without the client; the retry
waits for it), and when the turn failed (the stream says so and the key can run again).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.api import chat
from app.api.limits import (
    idempotency_begin,
    idempotency_release,
    idempotency_store,
    idempotency_wait,
)
from tests.fakes import FakeLLM, make_plan
from tests.fixtures.kb import fresh_retriever, rewrite  # noqa: F401

pytestmark = [
    pytest.mark.req("REQ-API-07", "REQ-API-06"),
    pytest.mark.usefixtures("fresh_retriever"),
]

MESSAGE = "O que é a Get Smart?"
STREAM = "/v1/chat/stream"


def _events(body: str) -> list[tuple[str, Any]]:
    out: list[tuple[str, Any]] = []
    event: str | None = None
    for line in body.splitlines():
        if line.startswith("event:"):
            event = line.removeprefix("event:").strip()
        elif line.startswith("data:") and event is not None:
            out.append((event, json.loads(line.removeprefix("data:").strip())))
            event = None
    return out


def _done(body: str) -> dict[str, Any]:
    """Payload of the stream's final ``done`` event."""
    events = _events(body)
    assert events and events[-1][0] == "done", "the stream must end with a done event"
    payload = events[-1][1]
    assert isinstance(payload, dict)
    return payload


def _runs(fake_llm: FakeLLM) -> int:
    """How many times the graph planned a turn."""
    return [role for role, _ in fake_llm.calls].count("supervisor")


async def _asked(client: httpx.AsyncClient, headers: dict[str, str], conversation_id: str) -> int:
    conversation = await client.get(f"/v1/conversations/{conversation_id}", headers=headers)
    assert conversation.status_code == 200
    return len([m for m in conversation.json()["messages"] if m.get("content") == MESSAGE])


async def _post_and_drop(app: FastAPI, headers: dict[str, str], drop_after: str) -> str:
    """POSTs the turn as a client whose connection drops as soon as ``drop_after`` arrives.
    Returns what that client received. `httpx.ASGITransport` reads the whole response, so the
    drop is driven at the ASGI level: `receive` reports the disconnect."""
    payload = json.dumps({"message": MESSAGE}).encode()
    raw_headers = [
        (b"host", b"test"),
        (b"content-type", b"application/json"),
        (b"content-length", str(len(payload)).encode()),
        *((name.lower().encode(), value.encode()) for name, value in headers.items()),
    ]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": STREAM,
        "raw_path": STREAM.encode(),
        "query_string": b"",
        "root_path": "",
        "server": ("test", 80),
        "client": ("127.0.0.1", 50000),
        "headers": raw_headers,
    }
    dropped = asyncio.Event()
    received = bytearray()
    body_sent = False

    async def receive() -> dict[str, Any]:
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await dropped.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            received.extend(message.get("body", b""))
            if drop_after.encode() in received:
                dropped.set()

    await asyncio.wait_for(app(scope, receive, send), timeout=10)
    return received.decode()


async def test_retrying_a_dropped_stream_does_not_duplicate_the_turn(
    client: httpx.AsyncClient,
    fake_llm: FakeLLM,
    auth_headers: dict[str, dict[str, str]],
) -> None:
    # Scripts for two runs, so a second (unwanted) run of the graph fails on the assertions
    # below rather than on an empty fake script.
    fake_llm.script(
        supervisor=[make_plan("knowledge"), make_plan("knowledge")],
        knowledge_rewrite=[rewrite(), rewrite()],
    )
    headers = {**auth_headers["cliente1988"], "Idempotency-Key": str(uuid.uuid4())}
    body = {"message": MESSAGE}

    first = await client.post(STREAM, json=body, headers=headers)
    assert first.status_code == 200
    first_done = _done(first.text)

    # The client lost the stream and reconnects with the very same request.
    retry = await client.post(STREAM, json=body, headers=headers)
    assert retry.status_code == 200
    retry_done = _done(retry.text)

    assert retry_done["conversation_id"] == first_done["conversation_id"], (
        "the retry opened a second conversation for the same turn"
    )
    assert retry_done["trace_id"] == first_done["trace_id"], "the retry must replay, not re-run"
    assert retry_done == first_done
    assert _runs(fake_llm) == 1
    assert [name for name, _ in _events(retry.text)] == ["done"]
    asked = await _asked(client, auth_headers["cliente1988"], first_done["conversation_id"])
    assert asked == 1, f"the message is in the conversation {asked} times"


async def test_turn_finishes_after_the_connection_drops_and_the_retry_waits_for_it(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_llm: FakeLLM,
    auth_headers: dict[str, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_llm.script(
        supervisor=[make_plan("knowledge"), make_plan("knowledge")],
        knowledge_rewrite=[rewrite(), rewrite()],
    )
    headers = {**auth_headers["cliente1988"], "Idempotency-Key": str(uuid.uuid4())}
    # The turn stops right before it is recorded, so the connection drops while it is running.
    gate = asyncio.Event()
    record_turn = chat._record_turn

    async def held(*args: Any, **kwargs: Any) -> Any:
        await gate.wait()
        return await record_turn(*args, **kwargs)

    monkeypatch.setattr(chat, "_record_turn", held)

    received = await _post_and_drop(app, headers, drop_after="event: agent_step")
    assert "event: agent_step" in received
    assert "event: done" not in received, "the connection was meant to drop before the answer"

    # The reconnect arrives while the first run is still going: it waits, it does not run again.
    retry = asyncio.create_task(client.post(STREAM, json={"message": MESSAGE}, headers=headers))
    await asyncio.sleep(0.6)
    assert not retry.done(), "the retry answered before the turn it waits for had finished"
    gate.set()
    response = await asyncio.wait_for(retry, timeout=10)
    await chat.wait_for_stream_turns()

    assert response.status_code == 200
    done = _done(response.text)
    assert done["response"].strip()
    assert _runs(fake_llm) == 1, "the turn ran again instead of being awaited"
    assert await _asked(client, auth_headers["cliente1988"], done["conversation_id"]) == 1


async def test_same_key_with_another_message_is_a_conflict(
    client: httpx.AsyncClient,
    fake_llm: FakeLLM,
    auth_headers: dict[str, dict[str, str]],
) -> None:
    fake_llm.script(supervisor=[make_plan("knowledge")], knowledge_rewrite=[rewrite()])
    headers = {**auth_headers["cliente1988"], "Idempotency-Key": str(uuid.uuid4())}
    first = await client.post(STREAM, json={"message": MESSAGE}, headers=headers)
    assert first.status_code == 200
    conflict = await client.post(STREAM, json={"message": "outra pergunta"}, headers=headers)
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "idempotency_conflict"
    assert _runs(fake_llm) == 1


async def test_without_a_key_every_request_is_a_new_turn(
    client: httpx.AsyncClient,
    fake_llm: FakeLLM,
    auth_headers: dict[str, dict[str, str]],
) -> None:
    fake_llm.script(
        supervisor=[make_plan("knowledge"), make_plan("knowledge")],
        knowledge_rewrite=[rewrite(), rewrite()],
    )
    headers = auth_headers["cliente1988"]
    first = _done((await client.post(STREAM, json={"message": MESSAGE}, headers=headers)).text)
    second = _done((await client.post(STREAM, json={"message": MESSAGE}, headers=headers)).text)
    assert first["conversation_id"] != second["conversation_id"]
    assert first["trace_id"] != second["trace_id"]
    assert _runs(fake_llm) == 2


async def test_failed_turn_ends_with_an_error_event_and_frees_the_key(
    client: httpx.AsyncClient,
    fake_llm: FakeLLM,
    auth_headers: dict[str, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_llm.script(
        supervisor=[make_plan("knowledge"), make_plan("knowledge")],
        knowledge_rewrite=[rewrite(), rewrite()],
    )
    headers = {**auth_headers["cliente1988"], "Idempotency-Key": str(uuid.uuid4())}

    async def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("banco fora do ar: lojista 529.982.247-25")

    with monkeypatch.context() as patched:
        patched.setattr(chat, "_record_turn", broken)
        failed = await client.post(STREAM, json={"message": MESSAGE}, headers=headers)
    assert failed.status_code == 200  # the stream had already started
    events = _events(failed.text)
    assert events[-1][0] == "error" and "done" not in [name for name, _ in events]
    assert events[-1][1]["error"] == {"code": "internal_error", "message": "Unexpected error."}
    assert events[-1][1]["trace_id"]
    assert "banco fora do ar" not in failed.text and "529.982" not in failed.text

    # The key was given up: the same request runs again instead of "in progress" for 2 minutes.
    retry = await client.post(STREAM, json={"message": MESSAGE}, headers=headers)
    assert retry.status_code == 200
    assert _done(retry.text)["response"].strip()
    assert _runs(fake_llm) == 2


async def test_retry_waiting_for_a_run_that_fails_gets_the_error_event(
    app: FastAPI,
    client: httpx.AsyncClient,
    auth_headers: dict[str, dict[str, str]],
) -> None:
    key = str(uuid.uuid4())
    headers = {**auth_headers["cliente1988"], "Idempotency-Key": key}
    request: Any = SimpleNamespace(app=app)
    body = {"message": MESSAGE}
    # A first request holds the key and is still running.
    assert await idempotency_begin(request, "cliente1988", key, body) == ("run", None)

    retry = asyncio.create_task(client.post(STREAM, json=body, headers=headers))
    await asyncio.sleep(0.4)
    assert not retry.done()
    await idempotency_release(request, "cliente1988", key)  # the first run failed
    response = await asyncio.wait_for(retry, timeout=10)

    events = _events(response.text)
    assert [name for name, _ in events] == ["error"]
    assert events[0][1]["error"]["code"] == "internal_error"


async def test_idempotency_states_wait_and_release(app: FastAPI) -> None:
    await app.state.redis.flushdb()
    request: Any = SimpleNamespace(app=app)
    body = {"message": "oi"}
    stored = {"response": "olá", "trace_id": "0" * 32}

    assert await idempotency_begin(request, "u1", None, body) == ("run", None)
    assert await idempotency_begin(request, "u1", "k-1", body) == ("run", None)
    assert await idempotency_begin(request, "u1", "k-1", body) == ("running", None)
    # Still running after the timeout: nothing to replay.
    assert await idempotency_wait(request, "u1", "k-1", max_wait=0.3, interval=0.1) is None

    async def finish() -> None:
        await asyncio.sleep(0.2)
        await idempotency_store(request, "u1", "k-1", body, stored)

    finishing = asyncio.create_task(finish())
    assert await idempotency_wait(request, "u1", "k-1", max_wait=5, interval=0.05) == stored
    await finishing
    assert await idempotency_begin(request, "u1", "k-1", body) == ("replay", stored)

    # Releasing never removes a stored response; it only gives up a claim still in flight.
    await idempotency_release(request, "u1", "k-1")
    assert await idempotency_begin(request, "u1", "k-1", body) == ("replay", stored)
    assert await idempotency_begin(request, "u1", "k-2", body) == ("run", None)
    await idempotency_release(request, "u1", "k-2")
    assert await idempotency_wait(request, "u1", "k-2", max_wait=1) is None
    assert await idempotency_begin(request, "u1", "k-2", body) == ("run", None)
    # Another user's key is another key.
    assert await idempotency_begin(request, "u2", "k-1", body) == ("run", None)
