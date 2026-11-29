"""One question N times on `/v1/chat`, alternating a turn that starts with the answer cache empty
and a turn that may reuse a cached knowledge answer: does reuse change how the turn ends?

Before every odd turn the cache entries are deleted (`redis-cli` inside the compose Redis
container), so that turn writes its knowledge answer anew. A turn is counted as "cached" when the
knowledge specialist made a single knowledge-base search (a reused answer searches once; a fresh
one searches the question and its rewrites). Real model, spends tokens.

    export PROBE_TOKEN="$(docker compose exec api python scripts/issue_token.py cliente1988)"
    python evals/cache_ab.py out.json "Minha máquina não conecta e como funciona a antecipação?" 40
"""

from __future__ import annotations

import collections
import json
import os
import subprocess
import sys
import time

import httpx

BASE = os.environ.get("PROBE_BASE", "http://127.0.0.1:8000")
REDIS = os.environ.get("PROBE_REDIS_CONTAINER", "ai-hardcore-engineer-v2-redis-1")
RUNTIME = os.environ.get("PROBE_CONTAINER_RUNTIME", "podman")
FLUSH = "redis-cli --scan --pattern 'kanswer:*' | xargs -r redis-cli del"
HANDOFF = "Encaminhei sua conversa"


def outcome(body: dict) -> str:
    if body.get("response", "").startswith(HANDOFF):
        return "handoff"
    if body["guardrails"]["output"] == "blocked":
        return "blocked"
    return "answered" if body.get("sources") else "answered_no_sources"


def main() -> None:
    out, message, turns = sys.argv[1], sys.argv[2], int(sys.argv[3])
    rows = []
    headers = {"Authorization": f"Bearer {os.environ['PROBE_TOKEN']}"}
    with httpx.Client(base_url=BASE, headers=headers, timeout=120) as client:
        for i in range(turns):
            if i % 2 == 0:
                # Fixed command; the runtime and container names come from the operator's env.
                subprocess.run(  # noqa: S603
                    [RUNTIME, "exec", REDIS, "sh", "-c", FLUSH], check=True
                )
            started = time.perf_counter()
            resp = client.post("/v1/chat", json={"message": message})
            if resp.status_code == 429:
                time.sleep(int(resp.headers.get("Retry-After", "60")))
                resp = client.post("/v1/chat", json={"message": message})
            resp.raise_for_status()
            body = resp.json()
            searches = sum(t["name"] == "search_knowledge_base" for t in body["tools_used"])
            rows.append(
                {
                    "turn": i + 1,
                    "flushed_before": i % 2 == 0,
                    "knowledge": "cached" if searches == 1 else "fresh",
                    "searches": searches,
                    "outcome": outcome(body),
                    "seconds": round(time.perf_counter() - started, 2),
                    "trace_id": body["trace_id"],
                }
            )
            print(rows[-1], flush=True)
    summary: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    for row in rows:
        summary[row["knowledge"]][row["outcome"]] += 1
    result = {
        "message": message,
        "summary": {k: dict(v) for k, v in summary.items()},
        "turns": rows,
    }
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=1)
    print(json.dumps(result["summary"], ensure_ascii=False))


if __name__ == "__main__":
    main()
