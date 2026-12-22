"""Outside-Pool access follows the released Placement, never a Group grant."""

from datetime import time, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.domain.shifts.errors import (
    AgeRequirementNotMetError, OverlappingShiftError,
    AlreadyOnShiftError,
    NotFoundError,
    NotPermittedError,
    PlaceTakenError, ShiftEndedError,
)
from app.domain.shifts.models import Actor, GroupSettings, Template
from app.domain.shifts.repository import ShiftsRepository
from app.domain.shifts.service import ShiftsService
from app.domain.shifts.tables import PlaceKind, WishAnswer
from tests.e2e.conftest import requires_e2e_database
from tests.e2e.test_shifts_service import (
    FRIDAY, GRONDAHLS, SKJENKE, ADMIN, KARI, OLA, STJERNESALEN, WEEK, _places, _service, _setup_stjernesalen, at,
    _leader_of, session,  # noqa: F401
)

pytestmark = requires_e2e_database
HELPER = Actor(auth_user_id=None, volunteer_id=OLA)


@pytest_asyncio.fixture
async def opening(session):  # noqa: F811
    await session.execute(text("DELETE FROM public.role_assignments WHERE volunteer_id=11"))
    service = _service()
    await _setup_stjernesalen(service)
    places = await _places(service)
    placed = await service.place_volunteer(places["skjenker1"], OLA, ADMIN, override=True)
    return service, places, placed.placement.placement_id


async def test_release_withdrawal_and_removal(opening):
    service, _, pid = opening
    assert await service.list_placements(OLA, HELPER) == []
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    assert [p.placement_id for p in await service.list_placements(OLA, HELPER)] == [pid]
    assert await service.get_volunteer_access(OLA, HELPER) == []
    assert await service.get_volunteer_access(KARI, Actor(None, volunteer_id=KARI))
    await service.unpublish_week(STJERNESALEN, WEEK, ADMIN)
    assert await service.list_placements(OLA, HELPER) == []
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    await service.remove_placement(pid, ADMIN)
    assert await service.list_placements(OLA, HELPER) == []


async def test_last_end_is_exclusive(opening):
    service, _, _ = opening
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    for minute, count in [(at(16, 2, 59), 1), (at(16, 3), 0)]:
        timed = ShiftsService(ShiftsRepository(), clock=lambda now=minute: now)
        assert len(await timed.list_placements(OLA, HELPER)) == count


async def test_no_roster_wishes_or_self_placement(opening):
    service, places, _ = opening
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    assert await service.list_free_places(OLA, WEEK, None, HELPER) == []
    assert await service.list_wishes(OLA, WEEK, HELPER) == []
    with pytest.raises(NotPermittedError):
        await service.get_week(STJERNESALEN, WEEK, HELPER)
    with pytest.raises(NotPermittedError):
        await service.find_helper(places["skjenker2"], "Ola N", HELPER)
    with pytest.raises(NotFoundError):
        await service.set_wishes(OLA, [(places["shift"], WishAnswer.WANT)], HELPER)
    with pytest.raises((NotPermittedError, NotFoundError)):
        await service.place_volunteer(places["skjenker2"], OLA, HELPER, override=True)
    with pytest.raises(PlaceTakenError):
        await service.place_volunteer(places["skjenker1"], KARI, ADMIN, override=True)
    with pytest.raises(AlreadyOnShiftError):
        await service.place_volunteer(places["skjenker2"], OLA, ADMIN, override=True)


async def test_withdrawing_week_revokes_absence_write(opening):
    service, _, pid = opening
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    assert (await service.report_absence(pid, HELPER)).absent
    await service.unpublish_week(STJERNESALEN, WEEK, ADMIN)
    with pytest.raises(NotPermittedError):
        await service.withdraw_absence(pid, HELPER)


async def test_helper_cannot_write_weekday_defaults(opening):
    service, _, _ = opening
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    with pytest.raises(NotPermittedError):
        await service.set_weekday_wish(OLA, 4, WishAnswer.WANT, HELPER)
    await service.set_weekday_wish(KARI, 4, WishAnswer.WANT, Actor(None, volunteer_id=KARI))


async def test_only_teammates_on_the_same_released_shift(opening):
    service, places, _ = opening
    await service.place_volunteer(places["skjenker2"], KARI, ADMIN)
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    mine = await service.list_placements(OLA, HELPER, include_teammates=True)
    assert mine[0].teammates == ("Kari B",)
    assert (await service.list_placements(OLA, HELPER))[0].teammates is None


async def test_helper_stays_out_of_pool_and_suggestions(opening):
    service, _, _ = opening
    assert OLA not in {p.volunteer_id for p in await service.get_pool(STJERNESALEN, WEEK, ADMIN)}
    assert OLA not in {
        p.volunteer_id for p in await service.suggest_placements(STJERNESALEN, WEEK, ADMIN)
    }


async def test_override_never_bypasses_venue_age(opening, session):  # noqa: F811
    service, places, pid = opening
    await service.remove_placement(pid, ADMIN)
    await session.execute(text("UPDATE public.shift_venues SET min_age=30 WHERE id=1"))
    assert await service.find_helper(places["skjenker1"], "Ola N", ADMIN) == []
    with pytest.raises(AgeRequirementNotMetError):
        await service.place_volunteer(places["skjenker1"], OLA, ADMIN, override=True)


async def test_override_never_bypasses_overlap(opening):
    service, _, _ = opening
    await service.save_group_settings(GroupSettings(GRONDAHLS, True, SKJENKE), ADMIN)
    await service.save_template(
        Template(None, GRONDAHLS, 1, "Kveld", 4, time(22), time(2), True,
                 [PlaceKind.SKIFTLEDER, PlaceKind.SKJENKER]),
        ADMIN,
    )
    await service.generate_shifts(GRONDAHLS, WEEK, FRIDAY, ADMIN)
    board = await service.get_week(GRONDAHLS, WEEK, ADMIN)
    place = board.shifts[0].places[1].place_id
    assert await service.find_helper(place, "Ola N", ADMIN) == []
    with pytest.raises(OverlappingShiftError):
        await service.place_volunteer(place, OLA, ADMIN, override=True)


async def test_cancelled_shift_revokes_absence_write(opening):
    service, places, pid = opening
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    await service.cancel_shift(places["shift"], ADMIN)
    assert await service.list_placements(OLA, HELPER) == []
    with pytest.raises((NotPermittedError, NotFoundError)):
        await service.report_absence(pid, HELPER)


async def test_partial_departure_ends_only_that_grant(opening):
    service, _, pid = opening
    await service.set_placement_times(pid, None, at(15, 23), ADMIN)
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    later = WEEK + timedelta(days=7)
    board = await service.get_week(STJERNESALEN, later, ADMIN)
    place = board.shifts[0].places[1].place_id
    second = await service.place_volunteer(place, OLA, ADMIN, override=True)
    await service.publish_week(STJERNESALEN, later, ADMIN)
    timed = ShiftsService(ShiftsRepository(), clock=lambda: at(15, 23))
    assert [p.placement_id for p in await timed.list_placements(OLA, HELPER)] == [
        second.placement.placement_id
    ]
    with pytest.raises(ShiftEndedError):
        await timed.report_absence(pid, HELPER)


async def test_leader_scope_and_ambiguous_names(opening, session):  # noqa: F811
    service, places, pid = opening
    await service.remove_placement(pid, ADMIN)
    place = places["skjenker1"]
    unrelated = await _leader_of(session, GRONDAHLS)
    with pytest.raises(NotPermittedError):
        await service.find_helper(place, "Ola N", unrelated)
    planner = await _leader_of(session, SKJENKE)
    assert await service.find_helper(place, " ola  n ", planner) == [
        {"volunteer_id": OLA, "name": "Ola N"}
    ]
    await session.execute(text("""
        INSERT INTO public.volunteer_records (id, first_name, last_name, gender, created_at)
        VALUES (88, 'Ola', 'N', 'U', now())
    """))
    assert await service.find_helper(place, "Ola N", planner) == []


async def test_independent_bar_survives_revocation(opening, session):  # noqa: F811
    service, _, pid = opening
    await session.execute(text("""
        INSERT INTO public.role_assignments (volunteer_id, group_id, role_id, semester, contract_signed)
        VALUES (11, 3, 2, 20271, true)
    """))
    await service.save_group_settings(GroupSettings(STJERNESALEN, True, STJERNESALEN), ADMIN)
    await service.save_group_settings(GroupSettings(GRONDAHLS, True, GRONDAHLS), ADMIN)
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    await service.remove_placement(pid, ADMIN)
    assert await service.list_placements(OLA, HELPER) == []
    assert [g.group_id for g in await service.get_volunteer_access(OLA, HELPER)] == [GRONDAHLS]
    await service.set_weekday_wish(OLA, 4, WishAnswer.WANT, HELPER)


async def test_still_assigned_helper_keeps_plain_roster_during_absence(opening):
    service, places, pid = opening
    await service.place_volunteer(places["skjenker2"], KARI, ADMIN)
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    await service.report_absence(pid, HELPER)
    [row] = await service.list_placements(OLA, HELPER, include_teammates=True)
    assert row.placement_id == pid and row.absent
    assert row.teammates == ("Kari B",)
    await service.withdraw_absence(pid, HELPER)
    [row] = await service.list_placements(OLA, HELPER, include_teammates=True)
    assert row.teammates == ("Kari B",)


@pytest.mark.parametrize("departing", [OLA, KARI])
async def test_early_departure_ends_both_sides_of_the_roster(opening, departing):
    service, places, helper_id = opening
    regular = await service.place_volunteer(places["skjenker2"], KARI, ADMIN)
    ids = {OLA: helper_id, KARI: regular.placement.placement_id}
    await service.set_placement_times(ids[departing], None, at(15, 23), ADMIN)
    await service.publish_week(STJERNESALEN, WEEK, ADMIN)
    for now in (at(15, 17), at(15, 22, 59), at(15, 23), at(15, 23, 1)):
        timed = ShiftsService(ShiftsRepository(), clock=lambda: now)
        for viewer, other in ((KARI, OLA), (OLA, KARI)):
            rows = await timed.list_placements(
                viewer, Actor(None, volunteer_id=viewer), include_teammates=True
            )
            if now < at(15, 23):
                assert rows[0].teammate_ids == (other,)
                expected = (at(15, 23),) if other == departing else None
                assert rows[0].teammate_ends_at == expected
                assert rows[0].teammates == (("Kari B",) if other == KARI else ("Ola N",))
            elif viewer == departing:
                assert rows == []
            else:
                assert rows[0].placement_id == ids[viewer]
                assert rows[0].teammates == rows[0].teammate_ids == ()
