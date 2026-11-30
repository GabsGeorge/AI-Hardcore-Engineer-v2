"""The support specialist's "today" is the merchants' day (America/Sao_Paulo), not the server's.

The containers run in UTC. From 21:00 to midnight in Brazil `date.today()` is already the next
day, so "yesterday" pointed at the merchant's current day and the sales of the day before were
not found (measured on 2026-11-29 at 22:20 BRT, docs/limitations.md)."""

from datetime import UTC, date, datetime
from typing import Any

import pytest
from langchain_core.messages import AIMessage

from app.agents.support import support_node
from app.core import clock
from app.core.config import get_settings
from app.tools.support_tools import reference_date
from tests.fakes import FakeLLM

pytestmark = pytest.mark.req("REQ-SUP-01")

LATE_EVENING_IN_BRAZIL = datetime(2026, 11, 30, 1, 20, tzinfo=UTC)  # 22:20 on 2026-11-29 BRT


def _freeze(monkeypatch: pytest.MonkeyPatch, instant: datetime) -> None:
    class Frozen(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> "Frozen":
            return cls.fromtimestamp(instant.timestamp(), tz)

    monkeypatch.setattr(clock, "datetime", Frozen)


@pytest.mark.parametrize(
    ("instant", "day"),
    [
        (datetime(2026, 11, 29, 15, 0, tzinfo=UTC), date(2026, 11, 29)),  # noon in Brazil
        (LATE_EVENING_IN_BRAZIL, date(2026, 11, 29)),  # UTC is already on the 30th
        (datetime(2026, 11, 30, 2, 59, tzinfo=UTC), date(2026, 11, 29)),  # 23:59 BRT
        (datetime(2026, 11, 30, 3, 0, tzinfo=UTC), date(2026, 11, 30)),  # midnight in Brazil
    ],
)
def test_merchant_today_is_the_day_in_brazil(instant: datetime, day: date) -> None:
    assert clock.merchant_today(instant) == day


def test_reference_date_follows_the_merchant_day_when_no_seed_date_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "seed_reference_date", None)
    _freeze(monkeypatch, LATE_EVENING_IN_BRAZIL)
    assert reference_date() == date(2026, 11, 29)


def test_a_seed_reference_date_still_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "seed_reference_date", date(2026, 10, 13))
    _freeze(monkeypatch, LATE_EVENING_IN_BRAZIL)
    assert reference_date() == date(2026, 10, 13)


async def test_the_support_specialist_is_told_the_merchant_day(
    monkeypatch: pytest.MonkeyPatch, fake_llm: FakeLLM
) -> None:
    monkeypatch.setattr(get_settings(), "seed_reference_date", None)
    _freeze(monkeypatch, LATE_EVENING_IN_BRAZIL)
    fake_llm.script(support=[AIMessage(content="ok")])
    await support_node(
        {"subtask": {"id": "s1", "agent": "support", "query": "Que dia é hoje?"}, "language": "pt"},
        {"configurable": {"user_id": "cliente1988", "thread_id": "t", "trace_id": "d" * 32}},
    )
    assert "Reference date (today): 2026-11-29." in fake_llm.prompts("support")
    assert "2026-11-30" not in fake_llm.prompts("support")
