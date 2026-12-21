"""Stjernesalen staffing limits on the leader's write paths."""

import asyncio
from contextlib import asynccontextmanager
from datetime import date, time

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import reset_request_session, set_request_session

from app.api.v1.shifts_responses import error_body, status_of
from app.domain.qualifications.tables import PlaceKind
from app.domain.shifts.errors import (
    InvalidInputError,
    NotPermittedError,
    PlaceKindNotAllowedError,
    WeekChangedError,
)
from app.domain.shifts.models import GroupSettings, Template
from app.domain.shifts.repository import ShiftsRepository
from app.domain.shifts.service import ShiftsService
from tests.e2e.conftest import requires_e2e_database
from tests.e2e.test_shifts_service import (
    ADMIN,
    GRONDAHLS,
    STJERNESALEN,
    WEEK,
    _leader_of,
    _places,
    _seed,
    _service,
    _setup_stjernesalen,
    at,
    session as session,
)

pytestmark = requires_e2e_database
LEAD, BAR, COOK = PlaceKind.SKIFTLEDER, PlaceKind.SKJENKER, PlaceKind.KOKK


async def rename_pilot(session):
    await session.execute(
        text("UPDATE public.groups SET name='Stjernesalen Bar' WHERE id=:id"),
        {"id": STJERNESALEN},
    )


@pytest.mark.parametrize("kind", [LEAD, BAR, COOK, None])
async def test_refused_edit_keeps_places_and_version(session, kind):
    service = _service()
    await _setup_stjernesalen(service)
    await rename_pilot(session)
    places = await _places(service)
    if kind == BAR:
        await service.add_place(places["shift"], BAR, ADMIN)
    before = await service.get_week(STJERNESALEN, WEEK, ADMIN)
    with pytest.raises(PlaceKindNotAllowedError) as refused:
        if kind is None:
            await service.remove_place(places["skiftleder"], ADMIN)
        else:
            await service.add_place(places["shift"], kind, ADMIN)
    assert status_of(refused.value) == 409
    assert error_body(refused.value).model_dump() == {
        "code": "place_kind_not_allowed",
        "data": {},
    }
    assert await service.get_week(STJERNESALEN, WEEK, ADMIN) == before


async def test_completed_shift_correction_and_stale_second_planner(session):
    await _setup_stjernesalen(_service())
    service = ShiftsService(ShiftsRepository(), clock=lambda: at(17, 12))
    leader = await _leader_of(session, STJERNESALEN)
    places = await _places(service)
    read = await service.get_week(STJERNESALEN, WEEK, leader)
    with pytest.raises(NotPermittedError):
        await service.add_place(
            places["shift"], LEAD, await _leader_of(session, GRONDAHLS)
        )
    version = await service.remove_place(
        places["skjenker2"], leader, expected_version=read.version
    )
    with pytest.raises(WeekChangedError) as stale:
        await service.add_place(
            places["shift"], BAR, ADMIN, expected_version=read.version
        )
    assert error_body(stale.value).model_dump() == {
        "code": "week_changed",
        "data": {"version": version},
    }
    saved = await service.get_week(STJERNESALEN, WEEK, leader)
    assert saved.version == version
    assert len(saved.shifts[0].places) == 2
    with pytest.raises(InvalidInputError) as minimum:
        await service.remove_place(places["skjenker1"], leader)
    assert error_body(minimum.value).model_dump() == {
        "code": "invalid_input",
        "data": {"field": "places"},
    }


def template(group_id, kinds):
    return Template(None, group_id, 1, "Kveld", 4, time(20), time(3), True, kinds)


@pytest.mark.parametrize("name", ["Kitchen", "Stjernesalen"])
async def test_kitchen_at_same_venue_keeps_its_own_places(session, name):
    service = _service()
    await rename_pilot(session)
    await session.execute(
        text("UPDATE public.groups SET name=:name, slug='kitchen' WHERE id=3"),
        {"name": name},
    )
    await service.save_group_settings(GroupSettings(3, True, None), ADMIN)
    await service.save_template(template(3, [COOK, COOK]), ADMIN)
    await service.generate_shifts(3, WEEK, date(2027, 1, 17), ADMIN)
    shift = (await service.get_week(3, WEEK, ADMIN)).shifts[0]
    await service.add_place(shift.shift_id, COOK, ADMIN)
    assert len((await service.get_week(3, WEEK, ADMIN)).shifts[0].places) == 3


async def test_invalid_template_and_legacy_generation(session):
    service = _service()
    await _setup_stjernesalen(service)
    await rename_pilot(session)
    with pytest.raises(PlaceKindNotAllowedError):
        await service.save_template(template(STJERNESALEN, [BAR, BAR]), ADMIN)
    await session.execute(
        text("UPDATE public.shift_template_places SET place_kind='skjenker'")
    )
    for dry_run in (True, False):
        with pytest.raises(PlaceKindNotAllowedError):
            await service.generate_shifts(
                STJERNESALEN,
                date(2027, 1, 29),
                date(2027, 1, 29),
                ADMIN,
                dry_run=dry_run,
            )


async def test_copy_cannot_import_legacy_overstaffing(session):
    service = _service()
    await _setup_stjernesalen(service)
    await rename_pilot(session)
    places = await _places(service)
    await service.repository.add_place(places["shift"], LEAD.value)
    target = date(2027, 1, 18)
    before = await service.get_week(STJERNESALEN, target, ADMIN)
    with pytest.raises(PlaceKindNotAllowedError):
        await service.copy_week(STJERNESALEN, WEEK, target, ADMIN)
    assert await service.get_week(STJERNESALEN, target, ADMIN) == before


async def test_two_planners_edit_the_same_shift_concurrently(
    e2e_engine, clean_database
):
    @asynccontextmanager
    async def request():
        async with AsyncSession(e2e_engine) as db, db.begin():
            token = set_request_session(db)
            try:
                yield db
            finally:
                reset_request_session(token)

    async with request() as db:
        await db.execute(
            text(
                "TRUNCATE public.shift_venues, public.courses RESTART IDENTITY CASCADE"
            )
        )
        await _seed(db)
        service = _service()
        await _setup_stjernesalen(service)
        leader = await _leader_of(db, STJERNESALEN)
        places = await _places(service)
        version = (await service.get_week(STJERNESALEN, WEEK, ADMIN)).version

    ready = asyncio.Barrier(2)

    async def edit(add):
        async with request():
            await ready.wait()
            if add:
                await _service().add_place(
                    places["shift"], BAR, leader, expected_version=version
                )
            else:
                await _service().remove_place(
                    places["skjenker1"], ADMIN, expected_version=version
                )

    results = await asyncio.gather(edit(True), edit(False), return_exceptions=True)
    assert results.count(None) == 1
    refused = next(result for result in results if result is not None)
    assert isinstance(refused, WeekChangedError)
    async with request():
        saved = await _service().get_week(STJERNESALEN, WEEK, ADMIN)
        assert saved.version == refused.version == version + 1
        assert len(saved.shifts[0].places) == (4 if results[0] is None else 2)
