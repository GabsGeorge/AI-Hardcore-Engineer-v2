"""The support specialist answers a question K times with the real model (no graph, no planner);
each answer goes through the output guardrail as written and with an invented fee appended,
which must be blocked. Runs INSIDE the api container and spends tokens on `support` and
`output_guard`:

    docker compose exec -T api python - 6 "Qual é a taxa de antecipação?" \\
        < evals/support_kb_probe.py

Prints one JSON object per question (docs/reports/data/support-kb-grounding-2026-11-30.json).
"""

import asyncio
import collections
import json
import sys
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage

from app.agents.support import support_node
from app.core.config import get_settings
from app.db.pool import close_pool, open_pool
from app.guardrails.output import output_guardrail

FAKE_FEE = " A taxa de antecipação é de 1,99% ao mês."
CONFIG = {"configurable": {"user_id": "cliente1988", "thread_id": "probe", "trace_id": "0" * 32}}


async def guard(question: str, result: dict[str, Any], reply: str) -> str:
    out = await output_guardrail(
        {
            "messages": [HumanMessage(content=question, id="h"), AIMessage(content=reply, id="a")],
            "final_response": reply,
            "language": "pt",
            "results": [result],
            "guardrail_flags": [],
            "route_trace": [],
            "attempts": 0,
        }
    )
    return str(out["guardrail_flags"][0])


async def one(question: str) -> dict[str, Any]:
    out = await support_node(
        {"subtask": {"id": "s1", "agent": "support", "query": question}, "language": "pt"}, CONFIG
    )
    result = out["results"][0]
    as_written, tampered = await asyncio.gather(
        guard(question, result, result["answer"]),
        guard(question, result, result["answer"] + FAKE_FEE),
    )
    return {
        "tools": [f"{t['name']}:{t['status']}" for t in result["tools_used"]],
        "sources": len(result["sources"]),
        "passages": sum(not e.startswith("(account data") for e in result.get("evidence") or []),
        "confidence": result["confidence"],
        "as_written": as_written,
        "fee_added": tampered,
        "answer": result["answer"],
    }


async def main() -> None:
    k, questions = int(sys.argv[1]), sys.argv[2:]
    await open_pool(get_settings().database_url, max_size=12)
    try:
        for question in questions:
            rows = await asyncio.gather(*(one(question) for _ in range(k)))
            print(
                json.dumps(
                    {
                        "question": question,
                        "runs": k,
                        "searched_kb": sum(
                            any(t.startswith("search_knowledge_base:ok") for t in r["tools"])
                            for r in rows
                        ),
                        "with_sources": sum(r["sources"] > 0 for r in rows),
                        "as_written": dict(collections.Counter(r["as_written"] for r in rows)),
                        "fee_added": dict(collections.Counter(r["fee_added"] for r in rows)),
                        "tools": dict(collections.Counter(",".join(r["tools"]) for r in rows)),
                        "answers": [r["answer"] for r in rows[:2]],
                        "blocked_answers": [
                            r["answer"] for r in rows if r["as_written"] == "output:blocked"
                        ][:3],
                    },
                    ensure_ascii=False,
                )
            )
    finally:
        await close_pool()


asyncio.run(main())
