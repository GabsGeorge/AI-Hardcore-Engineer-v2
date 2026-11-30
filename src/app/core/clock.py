"""The merchant's calendar day.

The account data is read by day in America/Sao_Paulo (app/db/support_repo.py, seed.sql), and the
containers run in UTC. With `date.today()` as "today", from 21:00 to midnight in Brazil the
support specialist was told the next day: "yesterday" pointed at the current Brazilian day, and
"Quando cai a venda de ontem?" answered "não encontrei vendas registradas para ontem" for a
merchant with three sales on the day before (measured on 2026-11-29 at 22:20 BRT)."""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

MERCHANT_TZ = ZoneInfo("America/Sao_Paulo")


def merchant_today(now: datetime | None = None) -> date:
    """Today's date where the merchants are. `now` must be timezone-aware."""
    return (now or datetime.now(UTC)).astimezone(MERCHANT_TZ).date()
