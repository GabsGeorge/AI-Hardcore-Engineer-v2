"""Load-test merchants (`k6user01`..`k6user20`) with the account data a real merchant has.

Runs INSIDE the api container, local/test only (it needs the mock seed of `cliente1988`):

    docker compose exec -T api python - < evals/load_seed.py

Each load user gets a merchant row, two card machines (one online, one offline with NO_SIGNAL),
the sales of the last days and their settlements: a copy of the seed merchant `cliente1988`, with
ids of its own. Until 2026-11-29 the load users were bare `users` rows, so every account question
of the load run was answered "no records" and the compound scenario never measured a turn that
ends in an answer (docs/reports/load-test.md). Safe to run again: the copies are rebuilt.
"""

from __future__ import annotations

import asyncio

from app.core.config import get_settings
from app.db.pool import close_pool, get_pool, open_pool

SOURCE = "cliente1988"
USERS = 20


async def main() -> None:
    settings = get_settings()
    if settings.app_env not in ("local", "test"):
        raise SystemExit("load_seed.py only runs with APP_ENV=local or test")
    await open_pool(settings.database_url)
    try:
        async with get_pool().connection() as conn:
            cur = await conn.execute(
                "SELECT count(*) AS n FROM terminals WHERE merchant_id = %s", (SOURCE,)
            )
            row = await cur.fetchone()
            if not row or not (row["n"] if isinstance(row, dict) else row[0]):
                raise SystemExit(f"{SOURCE} has no mock data: run the ingest job first")
            for i in range(1, USERS + 1):
                uid, tag = f"k6user{i:02d}", f"k6{i:02d}"
                await conn.execute(
                    "INSERT INTO users (id, role, display_name) VALUES (%s, 'merchant', %s) "
                    "ON CONFLICT (id) DO NOTHING",
                    (uid, f"K6 User {i:02d}"),
                )
                await conn.execute(
                    "INSERT INTO merchants (user_id, trade_name, document_masked, plan, "
                    "settlement_days, anticipation_enabled) "
                    "SELECT %s, %s, document_masked, plan, settlement_days, anticipation_enabled "
                    "FROM merchants WHERE user_id = %s "
                    "ON CONFLICT (user_id) DO UPDATE SET plan = EXCLUDED.plan, "
                    "settlement_days = EXCLUDED.settlement_days, "
                    "anticipation_enabled = EXCLUDED.anticipation_enabled",
                    (uid, f"Loja de Carga {i:02d}", SOURCE),
                )
                for table in ("settlements", "transactions", "terminals"):
                    await conn.execute(
                        f"DELETE FROM {table} WHERE merchant_id = %s",  # noqa: S608 (fixed names)
                        (uid,),
                    )
                await conn.execute(
                    "INSERT INTO terminals (id, merchant_id, model, serial, connectivity, status, "
                    "last_seen_at, last_error) "
                    "SELECT replace(id, '1988', %s), %s, model, replace(serial, '1988', %s), "
                    "connectivity, status, last_seen_at, last_error "
                    "FROM terminals WHERE merchant_id = %s",
                    (tag, uid, tag, SOURCE),
                )
                await conn.execute(
                    "INSERT INTO transactions (id, merchant_id, terminal_id, created_at, "
                    "amount_cents, method, installments, status, decline_code) "
                    "SELECT replace(id, '1988', %s), %s, replace(terminal_id, '1988', %s), "
                    "created_at, amount_cents, method, installments, status, decline_code "
                    "FROM transactions WHERE merchant_id = %s",
                    (tag, uid, tag, SOURCE),
                )
                await conn.execute(
                    "INSERT INTO settlements (id, merchant_id, transaction_id, expected_date, "
                    "amount_cents, status) "
                    "SELECT replace(id, '1988', %s), %s, replace(transaction_id, '1988', %s), "
                    "expected_date, amount_cents, status "
                    "FROM settlements WHERE merchant_id = %s",
                    (tag, uid, tag, SOURCE),
                )
        print(f"seeded {USERS} load merchants from {SOURCE}")
    finally:
        await close_pool()


asyncio.run(main())
