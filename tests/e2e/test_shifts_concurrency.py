"""Two leaders at the same moment, each on their own database connection."""

from __future__ import annotations

import asyncio
from datetime import date

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import reset_request_session, set_request_session
from app.domain.shifts.errors import OverlappingShiftError, ShiftsError
from app.domain.shifts.models import GroupSettings
from tests.e2e.conftest import requires_e2e_database
from tests.e2e.test_shifts_service import (
    ADMIN,
    GRONDAHLS,
    KARI,
    OLA,
    SKJENKE,
    STJERNESALEN,
    WEEK,
    _places,
    _seed,
    _service,
    _setup_stjernesalen,
)

pytestmark = requires_e2e_database

NEXT_WEEK = date(2027, 1, 18)


@pytest_asyncio.fixture
async def places(e2e_engine, clean_database) -> dict[str, int]:
    """Friday's shift in Stjernesalen, and one in Grøndahls at the same time (``other1`` and
    ``other2``), committed so that both connections see them."""
    async with e2e_engine.begin() as conn:
        await conn.execute(text("TRUNCATE public.shift_venues, public.courses RESTART IDENTITY CASCADE"))

    async def set_up() -> dict[str, int]:
        session = AsyncSession(e2e_engine)
        async with session, session.begin():
            token = set_request_session(session)
            try:
                await _seed(session)
                service = _service()
                await _setup_stjernesalen(service)
                await service.save_group_settings(GroupSettings(GRONDAHLS, True, SKJENKE), ADMIN)
                found = await _places(service)
                shift = await session.scalar(text("""
                    INSERT INTO public.shifts (group_id, venue_id, title, starts_at, ends_at)
                    VALUES (3, 1, 'Pub', '2027-01-15 21:00+01', '2027-01-16 02:00+01') RETURNING id
                """))
                for n in (1, 2):
                    found[f"other{n}"] = await session.scalar(text(
                        "INSERT INTO public.shift_places (shift_id, place_kind, position) "
                        "VALUES (:shift, 'skjenker', :n) RETURNING id"
                    ), {"shift": shift, "n": n})
                return found
            finally:
                reset_request_session(token)

    return await set_up()


async def _in_own_transaction(engine, change, *, hold: asyncio.Event | None = None, done=None):
    """Runs ``change`` on its own connection. With ``hold``, it says ``done`` and keeps the
    transaction open until ``hold`` is set."""
    async with AsyncSession(engine) as session, session.begin():
        token = set_request_session(session)
        try:
            result = await change(_service())
            if hold is not None:
                done.set()
                await hold.wait()
            return result
        finally:
            reset_request_session(token)


async def _while_first_is_open(engine, first, second):
    """Starts ``second`` while ``first`` has changed something but not committed. Returns what
    ``second`` ended with, after ``first`` committed."""
    hold, done = asyncio.Event(), asyncio.Event()
    one = asyncio.create_task(_in_own_transaction(engine, first, hold=hold, done=done))
    await asyncio.wait_for(done.wait(), 10)
    two = asyncio.create_task(_in_own_transaction(engine, second))
    finished, _ = await asyncio.wait({two}, timeout=1)
    assert not finished, "the second change did not wait for the first"
    hold.set()
    await asyncio.wait_for(one, 10)
    return (await asyncio.wait_for(asyncio.gather(two, return_exceptions=True), 10))[0]


async def test_two_placements_at_the_same_moment_cannot_double_book(e2e_engine, places) -> None:
    ended = await _while_first_is_open(
        e2e_engine,
        lambda service: service.place_volunteer(places["skjenker1"], KARI, ADMIN),
        lambda service: service.place_volunteer(places["other1"], KARI, ADMIN),
    )

    assert isinstance(ended, OverlappingShiftError)


@pytest.mark.parametrize("exchange", [False, True])
async def test_moving_and_swapping_cannot_double_book(e2e_engine, places, exchange) -> None:
    """Kari is on the next Friday. While someone places her on Grøndahls' shift this Friday, she
    cannot be moved, or swapped, to Stjernesalen's at the same time."""
    async def prepare(service):
        week = await service.get_week(STJERNESALEN, NEXT_WEEK, ADMIN)
        next_place = week.shifts[0].places[1].place_id
        kari = await service.place_volunteer(next_place, KARI, ADMIN)
        if not exchange:
            return kari.placement.placement_id, places["skjenker1"]
        # Ola is moved to Kari's place, so Kari is the other one in the swap.
        ola = await service.place_volunteer(places["skjenker1"], OLA, ADMIN)
        return ola.placement.placement_id, next_place

    placement_id, target = await _in_own_transaction(e2e_engine, prepare)

    ended = await _while_first_is_open(
        e2e_engine,
        lambda service: service.place_volunteer(places["other1"], KARI, ADMIN),
        lambda service: service.move_placement(placement_id, target, ADMIN, exchange=exchange),
    )

    assert isinstance(ended, OverlappingShiftError)


async def test_changes_in_opposite_directions_do_not_deadlock(e2e_engine, places) -> None:
    async def prepare(service):
        week = await service.get_week(STJERNESALEN, NEXT_WEEK, ADMIN)
        there = week.shifts[0].places[1].place_id
        kari = await service.place_volunteer(places["skjenker1"], KARI, ADMIN)
        ola = await service.place_volunteer(there, OLA, ADMIN)
        return kari.placement.placement_id, ola.placement.placement_id, there

    kari, ola, there = await _in_own_transaction(e2e_engine, prepare)
    here = places["skjenker1"]
    place_of = {kari: here, ola: there}

    for _ in range(15):
        ended = await asyncio.wait_for(
            asyncio.gather(
                _in_own_transaction(
                    e2e_engine, lambda s: s.move_placement(kari, place_of[ola], ADMIN, exchange=True)
                ),
                _in_own_transaction(
                    e2e_engine, lambda s: s.move_placement(ola, place_of[kari], ADMIN, exchange=True)
                ),
                _in_own_transaction(
                    e2e_engine, lambda s: s.copy_week(STJERNESALEN, WEEK, NEXT_WEEK, ADMIN)
                ),
                _in_own_transaction(
                    e2e_engine, lambda s: s.copy_week(STJERNESALEN, NEXT_WEEK, WEEK, ADMIN)
                ),
                return_exceptions=True,
            ),
            30,
        )
        # The rules may refuse one of them; the database must not have to.
        assert [e for e in ended if isinstance(e, Exception) and not isinstance(e, ShiftsError)] == []
        async with e2e_engine.connect() as conn:
            rows = await conn.execute(text("SELECT id, place_id FROM public.shift_placements"))
            place_of = {row.id: row.place_id for row in rows if row.id in (kari, ola)}
