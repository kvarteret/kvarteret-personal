"""Absence messages and week notes are cleared one week after their week ended."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import text

from app.domain.shifts.models import DeletedMessages
from app.domain.shifts.repository import ShiftsRepository
from app.domain.shifts.rules import OSLO
from app.domain.shifts.service import ShiftsService
from tests.e2e.conftest import requires_e2e_database
from tests.e2e.test_shifts_service import EVEN, GRONDAHLS, KARI, OLA, STJERNESALEN, session

__all__ = ["session"]  # the fixture

pytestmark = requires_e2e_database


def oslo(day: date, hour: int = 0, minute: int = 0, second: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=OSLO)


def _service_at(now: datetime) -> ShiftsService:
    return ShiftsService(ShiftsRepository(), clock=lambda: now)


async def _absence(session, group_id: int, volunteer_id: int, starts_at: datetime) -> int:
    """Someone absent, with a message, on a five-hour shift."""
    shift_id = await session.scalar(
        text("INSERT INTO public.shifts (group_id, venue_id, title, starts_at, ends_at) "
             "VALUES (:g, 1, 'Kveld', :s, :e) RETURNING id"),
        {"g": group_id, "s": starts_at, "e": starts_at + timedelta(hours=5)},
    )
    place_id = await session.scalar(
        text("INSERT INTO public.shift_places (shift_id, place_kind, position) "
             "VALUES (:s, 'skjenker', 0) RETURNING id"),
        {"s": shift_id},
    )
    return await session.scalar(
        text("INSERT INTO public.shift_placements (place_id, volunteer_id, absent, absence_message) "
             "VALUES (:p, :v, true, 'Syk') RETURNING id"),
        {"p": place_id, "v": volunteer_id},
    )


async def _note(session, volunteer_id: int, monday: date) -> None:
    await session.execute(
        text("INSERT INTO public.shift_volunteer_weeks (volunteer_id, week_start, off, note) "
             "VALUES (:v, :w, true, 'Eksamen')"),
        {"v": volunteer_id, "w": monday},
    )


async def _messages(session) -> set[int]:
    rows = await session.execute(
        text("SELECT id FROM public.shift_placements WHERE absence_message IS NOT NULL")
    )
    return set(rows.scalars())


async def _noted_weeks(session) -> set[date]:
    rows = await session.execute(
        text("SELECT week_start FROM public.shift_volunteer_weeks WHERE note IS NOT NULL")
    )
    return set(rows.scalars())


async def _everything(session) -> dict[str, list[dict]]:
    """Every shift table, without the two texts."""
    tables = await session.execute(
        text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename LIKE 'shift%'")
    )
    result = {}
    for table in sorted(tables.scalars()):
        rows = await session.execute(
            text(f"SELECT to_jsonb(t) - 'absence_message' - 'note' FROM public.{table} t ORDER BY 1")
        )
        result[table] = list(rows.scalars())
    return result


@pytest.mark.parametrize(
    "monday",
    [
        date(2027, 1, 11),
        date(2027, 3, 22),  # summer time starts on its Sunday
        date(2027, 3, 29),  # the first whole week of summer time
        date(2027, 10, 25),  # winter time starts on its Sunday
    ],
)
async def test_texts_go_one_week_after_the_week_ended(session, monday) -> None:
    friday = await _absence(session, STJERNESALEN, KARI, oslo(monday + timedelta(days=4), 20))
    # A Sunday shift past midnight belongs to the week it starts in.
    sunday = await _absence(session, STJERNESALEN, OLA, oslo(monday + timedelta(days=6), 22))
    next_monday = await _absence(session, STJERNESALEN, EVEN, oslo(monday + timedelta(days=7), 0))
    await _note(session, KARI, monday)
    await _note(session, OLA, monday + timedelta(days=7))
    limit = monday + timedelta(days=14)

    before = _service_at(oslo(limit - timedelta(days=1), 23, 59, 59))
    assert await before.delete_old_messages() == DeletedMessages(absence_messages=0, week_notes=0)
    assert await _messages(session) == {friday, sunday, next_monday}

    deleted = await _service_at(oslo(limit)).delete_old_messages()
    assert (deleted.absence_messages, deleted.week_notes) == (2, 1)
    assert await _messages(session) == {next_monday}
    assert await _noted_weeks(session) == {monday + timedelta(days=7)}


async def test_only_the_texts_go_in_every_group_and_once(session) -> None:
    """Grøndahls does not use Skiftlista here; the rule is the same for every group."""
    old = date(2026, 11, 2)  # several weeks of missed runs are caught up
    await _absence(session, STJERNESALEN, KARI, oslo(old, 20))
    await _absence(session, GRONDAHLS, OLA, oslo(old + timedelta(days=9), 20))
    await _note(session, KARI, old)
    before = await _everything(session)
    service = _service_at(oslo(date(2027, 1, 4), 4, 30))

    first = await service.delete_old_messages()
    assert (first.absence_messages, first.week_notes) == (2, 1)
    second = await service.delete_old_messages()
    assert (second.absence_messages, second.week_notes) == (0, 0)

    # Absent, the week off, the placements and who changed what and when are as they were.
    assert await _everything(session) == before
    assert await _messages(session) == set()
    assert await _noted_weeks(session) == set()
