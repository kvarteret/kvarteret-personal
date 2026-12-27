"""Two leaders at the same moment, each on their own database connection."""

from __future__ import annotations

import asyncio
from datetime import date
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import reset_request_session, set_request_session
from app.domain.shifts.errors import (
    NotFoundError, OverlappingShiftError, ShiftsError, WeekChangedError, WishChangedError,
)
from app.domain.shifts.models import Actor, GroupSettings
from app.domain.shifts.repository import ShiftsRepository
from app.domain.shifts.tables import WishAnswer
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


async def _shift_ids(service) -> tuple[int, int]:
    this, following = [
        (await service.get_week(STJERNESALEN, week, ADMIN)).shifts[0].shift_id
        for week in (WEEK, NEXT_WEEK)
    ]
    return this, following


@pytest.mark.parametrize("copy_first", [True, False])
async def test_saving_wishes_and_copying_serialize_without_partial_writes(
    e2e_engine, places, copy_first
) -> None:
    kari = Actor(auth_user_id=uuid4(), volunteer_id=KARI)
    this, following = await _in_own_transaction(e2e_engine, _shift_ids)
    answers = [(this, WishAnswer.CAN), (following, WishAnswer.WANT)]

    async def copy(service):
        await service.copy_week(STJERNESALEN, WEEK, NEXT_WEEK, ADMIN)

    async def save(service):
        await service.set_wishes(KARI, answers, kari)

    first, second = (copy, save) if copy_first else (save, copy)
    ended = await _while_first_is_open(e2e_engine, first, second)
    if copy_first:
        # Copy bumped the target version while the batch waited. Retry as a whole.
        assert isinstance(ended, WeekChangedError)
        async with e2e_engine.connect() as conn:
            assert await conn.scalar(text("SELECT count(*) FROM public.shift_wishes")) == 0
        await _in_own_transaction(e2e_engine, save)
    else:
        assert ended is None

    async with e2e_engine.connect() as conn:
        saved = await conn.execute(text("SELECT shift_id, answer FROM public.shift_wishes"))
        assert dict(tuple(row) for row in saved) == {this: "can", following: "want"}


async def test_two_saves_of_the_same_wishes_do_not_deadlock(
    e2e_engine, places, monkeypatch
) -> None:
    """The same person on two phones, with the answers in opposite orders."""
    kari = Actor(auth_user_id=uuid4(), volunteer_id=KARI)
    answers = [(s, WishAnswer.CAN) for s in await _in_own_transaction(e2e_engine, _shift_ids)]
    set_wish = ShiftsRepository.set_wish

    async def slowly(self, *args, **kwargs):
        await set_wish(self, *args, **kwargs)
        await asyncio.sleep(0.3)

    monkeypatch.setattr(ShiftsRepository, "set_wish", slowly)

    await asyncio.wait_for(
        asyncio.gather(
            _in_own_transaction(e2e_engine, lambda s: s.set_wishes(KARI, answers, kari)),
            _in_own_transaction(e2e_engine, lambda s: s.set_wishes(KARI, answers[::-1], kari)),
        ),
        15,
    )


@pytest.mark.parametrize("moving", [False, True])
async def test_a_place_removed_at_the_same_moment_is_not_found(e2e_engine, places, moving) -> None:
    async def place_kari(service):
        return (await service.place_volunteer(places["skjenker1"], KARI, ADMIN)).placement

    if moving:
        kari = await _in_own_transaction(e2e_engine, place_kari)

    async def take(service):
        if moving:
            return await service.move_placement(kari.placement_id, places["skjenker2"], ADMIN)
        return await service.place_volunteer(places["skjenker2"], KARI, ADMIN)

    ended = await _while_first_is_open(
        e2e_engine, lambda service: service.remove_place(places["skjenker2"], ADMIN), take
    )

    assert isinstance(ended, NotFoundError)


async def test_someone_removed_at_the_same_moment_is_not_found(e2e_engine, places) -> None:
    async def place_kari(service):
        return (await service.place_volunteer(places["skjenker1"], KARI, ADMIN)).placement

    kari = await _in_own_transaction(e2e_engine, place_kari)

    ended = await _while_first_is_open(
        e2e_engine,
        lambda service: service.remove_placement(kari.placement_id, ADMIN),
        lambda service: service.set_placement_times(kari.placement_id, None, None, ADMIN),
    )

    assert isinstance(ended, NotFoundError)


@pytest.mark.parametrize("override", [False, True])
async def test_manual_ask_save_waits_for_withdrawal(e2e_engine, places, override):
    actor = Actor(uuid4(), volunteer_id=KARI)
    sid = places["shift"]
    place = places["skjenker1"]

    async def ask(service):
        await service.set_wishes(KARI, [(sid, WishAnswer.CAN)], actor)
        await service.publish_week(STJERNESALEN, WEEK, ADMIN)
        await service.set_wishes(KARI, [(sid, WishAnswer.WANT)], actor)
        return await service.get_week(STJERNESALEN, WEEK, ADMIN)

    board = await _in_own_transaction(e2e_engine, ask)
    assert board.shifts[0].requested_by == [KARI]
    result = await _while_first_is_open(
        e2e_engine,
        lambda s: s.set_wishes(KARI, [(sid, WishAnswer.CANNOT)], actor),
        lambda s: s.place_volunteer(
            place, KARI, ADMIN, from_ask=True, override=override, expected_version=board.version
        ),
    )
    assert isinstance(result, WishChangedError)
    fresh = await _in_own_transaction(e2e_engine, lambda s: s.get_week(STJERNESALEN, WEEK, ADMIN))
    assert fresh.version == board.version
    assert not fresh.shifts[0].requested_by and not fresh.shifts[0].previous_wishes
    assert not fresh.shifts[0].places[1].placements

    # A new decision based on the refreshed board remains a normal manual Placement.
    placed = await _in_own_transaction(
        e2e_engine, lambda s: s.place_volunteer(place, KARI, ADMIN, expected_version=fresh.version)
    )
    assert placed.placement.volunteer_id == KARI


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("reopen", [False, True])
async def test_generation_waits_for_closed_period_change(e2e_engine, places, dry_run, reopen):
    bar = STJERNESALEN
    day = date(2027, 1, 29)
    generator_pid = asyncio.get_running_loop().create_future()

    async def close(service):
        return await service.add_closed_period(bar, day, day, "Closed", ADMIN)

    if reopen:
        period = await _in_own_transaction(e2e_engine, close)

    async def generate(service):
        generator_pid.set_result(await service.repository.session.scalar(text("SELECT pg_backend_pid()")))
        return await service.generate_shifts(bar, day, day, ADMIN, dry_run=dry_run)

    async def change_period(service):
        if reopen:
            await service.remove_closed_period(bar, period.period_id, ADMIN)
        else:
            await close(service)

        pending = tasks.create_task(_in_own_transaction(e2e_engine, generate))
        # Commit only after PostgreSQL confirms the generator is waiting on this transaction.
        blocked = text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))")
        async with asyncio.timeout(5):
            pid = await generator_pid
            while not await service.repository.session.scalar(blocked, {"pid": pid}):
                assert not pending.done(), "Generation did not wait for the Bar lock"
                await asyncio.sleep(0.01)
        return pending

    async with asyncio.TaskGroup() as tasks:
        pending = await _in_own_transaction(e2e_engine, change_period)

    result = pending.result()
    assert len(result.blocked) == (0 if reopen else 1)
    assert len(result.created) == (1 if reopen else 0)

    async def verify(service):
        week = await service.get_week(bar, date(2027, 1, 25), ADMIN)
        assert len(week.shifts) == (1 if reopen and not dry_run else 0)

    await _in_own_transaction(e2e_engine, verify)


@pytest.mark.parametrize("mode", ["ask", "override", "suggestion"])
async def test_replaced_ask_under_shift_lock(e2e_engine, places, mode):
    sid = places["shift"]
    actor = Actor(uuid4(), volunteer_id=KARI)

    async def prepare(service):
        await service.publish_week(STJERNESALEN, WEEK, ADMIN)
        await service.set_wishes(KARI, [(sid, WishAnswer.WANT)], actor)
        return await service.get_week(STJERNESALEN, WEEK, ADMIN)

    async def replace(service):
        await service.set_wishes(KARI, [(sid, WishAnswer.CANNOT)], actor)
        await service.set_wishes(KARI, [(sid, WishAnswer.WANT)], actor)

    board = await _in_own_transaction(e2e_engine, prepare)
    original = board.shifts[0].ask_revisions[KARI]

    def save(service, revision):
        return service.place_volunteer(
            places["skjenker1"], KARI, ADMIN, from_ask=mode != "suggestion",
            override=mode == "override", from_suggestion=mode == "suggestion",
            ask_revision=revision, expected_version=board.version,
        )

    result = await _while_first_is_open(e2e_engine, replace, lambda s: save(s, original))
    assert isinstance(result, WishChangedError)
    fresh = await _in_own_transaction(e2e_engine, lambda s: s.get_week(STJERNESALEN, WEEK, ADMIN))
    assert fresh.version == board.version
    assert fresh.shifts[0].requested_by == [KARI]
    revision = fresh.shifts[0].ask_revisions[KARI]
    assert revision != original
    await _in_own_transaction(
        e2e_engine, lambda s: s.set_wishes(OLA, [(sid, WishAnswer.WANT)], Actor(uuid4(), volunteer_id=OLA))
    )
    placed = await _in_own_transaction(e2e_engine, lambda s: save(s, revision))
    assert placed.placement.volunteer_id == KARI
    after = await _in_own_transaction(e2e_engine, lambda s: s.get_week(STJERNESALEN, WEEK, ADMIN))
    assert set(after.shifts[0].ask_revisions) == {OLA}
