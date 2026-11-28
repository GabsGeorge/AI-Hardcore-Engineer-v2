"""The same question several times on `/v1/chat`, with the real model: how each turn ended.

A golden-set pass asks each question once; this shows how often one question is answered with
sources, replaced by the output verifier ("não encontrei base") or sent to a human. Spends
tokens (one turn per repetition).

    export PROBE_TOKEN="$(docker compose exec api python scripts/issue_token.py cliente1988)"
    python evals/chat_repeat.py /tmp/chat-repeat.json
"""

from __future__ import annotations

import collections
import json
import os
import sys
import time

import httpx

BASE = os.environ.get("PROBE_BASE", "http://127.0.0.1:8000")
TOKEN = os.environ["PROBE_TOKEN"]
# PROBE_REPEAT overrides the count of every case; PROBE_ONLY keeps the cases containing it.
CASES = [
    ("Quais as taxas do Pix para pessoa jurídica?", 10),
    ("Quais as taxas do Pix?", 10),
    ("Minha máquina não conecta e como funciona a antecipação?", 10),
    ("Quando cai a venda de ontem e qual é a taxa de antecipação?", 10),  # deploy/k6/chat.js
]
if os.environ.get("PROBE_REPEAT"):
    CASES = [(m, int(os.environ["PROBE_REPEAT"])) for m, _ in CASES]
if os.environ.get("PROBE_ONLY"):
    CASES = [(m, n) for m, n in CASES if os.environ["PROBE_ONLY"] in m]
HANDOFF = "Encaminhei sua conversa"
NO_BASE = "Não encontrei base"


def outcome(body: dict) -> str:
    text = body.get("response", "")
    if text.startswith(HANDOFF):
        return "handoff"
    if body["guardrails"]["output"] == "blocked" or text.startswith(NO_BASE):
        return "blocked"
    return "answered" if body.get("sources") else "answered_no_sources"


def main() -> None:
    rows = []
    with httpx.Client(
        base_url=BASE, headers={"Authorization": f"Bearer {TOKEN}"}, timeout=120
    ) as client:
        for message, times in CASES:
            for i in range(times):
                started = time.perf_counter()
                resp = client.post("/v1/chat", json={"message": message})
                if resp.status_code == 429:
                    time.sleep(int(resp.headers.get("Retry-After", "60")))
                    resp = client.post("/v1/chat", json={"message": message})
                if resp.status_code in (401, 403):  # expired token: no turn was measured
                    resp.raise_for_status()
                # A server error is an outcome of the turn too: counted, not a reason to lose the
                # turns already measured.
                body = resp.json() if resp.is_success else {}
                row = {
                    "message": message,
                    "outcome": outcome(body) if resp.is_success else f"http_{resp.status_code}",
                    "seconds": round(time.perf_counter() - started, 2),
                    "sources": len(body.get("sources", [])),
                    "route": body.get("route"),
                    "guardrails": body.get("guardrails"),
                    "confidence": body.get("confidence"),
                    "response": body.get("response"),
                    "trace_id": body.get("trace_id") or resp.headers.get("x-trace-id"),
                    "conversation_id": body.get("conversation_id"),
                }
                rows.append(row)
                print(
                    f"{message[:44]:44} #{i + 1} {row['outcome']:20} {row['seconds']}s", flush=True
                )
    summary = {
        message: dict(collections.Counter(r["outcome"] for r in rows if r["message"] == message))
        for message, _ in CASES
    }
    with open(sys.argv[1], "w", encoding="utf-8") as fh:
        json.dump({"summary": summary, "turns": rows}, fh, ensure_ascii=False, indent=2)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
