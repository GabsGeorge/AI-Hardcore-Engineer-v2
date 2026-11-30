"""How each turn of a load run ended, per question, read back from the stored checkpoints.

k6 reports latency only. This reads the conversations a load run left in the database (users
`k6user01`..`k6user20`) and counts, per question, how many turns were answered with sources,
replaced by the output verifier, sent to a human (and, of those, how many showed the part of
the turn that had been answered) or degraded, and how many needed a replan or used a cached
knowledge answer. Runs INSIDE the api container; calls no model.

    podman cp evals/load_outcomes.py ai-hardcore-engineer-v2-api-1:/tmp/load_outcomes.py
    podman exec ai-hardcore-engineer-v2-api-1 python /tmp/load_outcomes.py \
        2026-11-28T22:41:00+00:00 2026-11-28T22:47:00+00:00
"""

from __future__ import annotations

import asyncio
import collections
import json
import sys
from datetime import datetime
from typing import Any

from langchain_core.messages import HumanMessage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from app.core.config import get_settings
from app.db.pool import close_pool, get_pool, open_pool
from app.graph.builder import build_graph
from app.graph.state import current_results


def outcome(state: dict[str, Any], interrupted: bool) -> str:
    flags = state.get("guardrail_flags") or []
    route = state.get("route_trace") or []
    if interrupted or "escalation" in route:
        return "handoff"
    if "degraded_response" in route:
        return "degraded"
    if "output:blocked" in flags:
        return "blocked"
    if not state.get("final_response"):
        return "unfinished"
    return "answered"


async def main(since: datetime, until: datetime) -> None:
    await open_pool(get_settings().database_url)
    try:
        async with get_pool().connection() as conn:
            cursor = await conn.execute(
                "SELECT user_id, id FROM conversations WHERE user_id LIKE 'k6user%%' "
                "AND created_at >= %s AND created_at < %s ORDER BY created_at",
                (since, until),
            )
            rows = await cursor.fetchall()
        saver = AsyncPostgresSaver(get_pool())  # type: ignore[arg-type]
        graph = build_graph(saver)
        per: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
        for row in rows:
            user, conv = (row["user_id"], row["id"]) if isinstance(row, dict) else row
            snap = await graph.aget_state({"configurable": {"thread_id": f"{user}:{conv}"}})
            state = dict(snap.values)
            human = next(
                (m for m in state.get("messages") or [] if isinstance(m, HumanMessage)), None
            )
            if human is None:
                continue
            counts = per[str(human.content)]
            counts["turns"] += 1
            ended = outcome(state, any(t.interrupts for t in snap.tasks))
            counts[ended] += 1
            if ended == "handoff" and state.get("final_response"):
                # The part of the turn that passed was shown with the handoff notice.
                counts["handoff_with_answer"] += 1
            if state.get("attempts"):
                counts["replanned"] += 1
            if any(r.get("cached") for r in current_results(state)):
                counts["used_cache"] += 1
        total: collections.Counter[str] = collections.Counter()
        for counts in per.values():
            total.update(counts)
        print(
            json.dumps(
                {
                    "since": since.isoformat(),
                    "until": until.isoformat(),
                    "per_question": {q: dict(c) for q, c in sorted(per.items())},
                    "total": dict(total),
                },
                ensure_ascii=False,
                indent=1,
            )
        )
    finally:
        await close_pool()


if __name__ == "__main__":
    asyncio.run(main(datetime.fromisoformat(sys.argv[1]), datetime.fromisoformat(sys.argv[2])))
